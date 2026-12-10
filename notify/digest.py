"""确定性盘后复盘卡片生成器（纯标准库，零 LLM 依赖）。

设计要点：

* **一屏看全**：汇总交易日、数据源覆盖率徽章（`DataAudit.badge()`）、账户净值/现金/收益、
  当日成交、当前持仓、风控拦截计数与双账本对账结论。
* **100% 确定性**：同一份输入永远产出逐字一致的 Markdown 文本，无外部 AI 接口依赖、
  无 token 成本、不引入幻觉。
* **无缝对接推送**：返回 `(title, body)`，可直接通过 `send_digest(...)` 喂给
  `notify.webhook.send_text`（支持 generic / 飞书 / 钉钉 / Slack，默认 `dry_run=True`）。

CLI：

    python3 -m notify.digest --db runtime/demo.db --preview
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys

import config
from data.resilience import DataAudit
from notify import webhook

__all__ = [
    "build_digest",
    "build_digest_from_db",
    "send_digest",
]


def _fmt_pct(val: float | None) -> str:
    if val is None:
        return "—"
    return f"{float(val) * 100:+.2f}%"


def _fmt_money(val: float | None) -> str:
    if val is None:
        return "—"
    return f"{float(val):,.2f}"


def _audit_badge(data_audit: DataAudit | dict | None) -> str:
    if data_audit is None:
        return ""
    if isinstance(data_audit, DataAudit):
        return data_audit.badge()
    if isinstance(data_audit, dict):
        primary = str(data_audit.get("primary_source") or "unknown")
        actual = tuple(str(x) for x in (data_audit.get("actual_sources") or ()))
        audit = DataAudit.from_batch(
            trade_date=str(data_audit.get("trade_date") or ""),
            primary_source=primary,
            actual_sources=actual,
            expected=int(data_audit.get("expected") or 0),
            ok=int(data_audit.get("ok") or 0),
            degrade_reason=str(data_audit.get("degrade_reason") or ""),
        )
        return audit.badge()
    return ""


def build_digest(
    *,
    trade_date: str,
    account_id: str = "main",
    cash: float = 0.0,
    equity: float | None = None,
    initial_cash: float | None = None,
    daily_return: float | None = None,
    max_drawdown: float | None = None,
    positions: list[dict] | None = None,
    trades: list[dict] | None = None,
    blocked_signals: list[str] | None = None,
    reconcile_ok: bool | None = None,
    data_audit: DataAudit | dict | None = None,
) -> tuple[str, str]:
    """根据确定性账本与审计输入生成 `(title, markdown_body)`。"""
    pos_list = list(positions or [])
    trade_list = list(trades or [])
    blocked_list = list(blocked_signals or [])

    audit_unhealthy = False
    if isinstance(data_audit, DataAudit):
        audit_unhealthy = not data_audit.healthy
    elif isinstance(data_audit, dict) and data_audit.get("healthy") is False:
        audit_unhealthy = True

    has_warn = (reconcile_ok is False) or audit_unhealthy
    icon = "⚠️" if has_warn else "✅"
    title = f"{icon} 盘后复盘 | {trade_date} | 账户 {account_id}"

    total_ret = None
    if equity is not None and initial_cash and initial_cash > 0:
        total_ret = (float(equity) - float(initial_cash)) / float(initial_cash)

    lines: list[str] = []

    badge = _audit_badge(data_audit)
    if badge:
        lines.append(f"数据源：{badge}")

    if reconcile_ok is not None:
        lines.append(f"双账对账：{'一致 ✅' if reconcile_ok else '发现差异 ❌（请立即运行 ops.reconcile）'}")

    lines.append("")
    lines.append("【账户概览】")
    lines.append(
        f"- 现金：{_fmt_money(cash)}"
        + (f"｜总权益：{_fmt_money(equity)}" if equity is not None else "")
        + (f"｜累计收益：{_fmt_pct(total_ret)}" if total_ret is not None else "")
    )
    if daily_return is not None or max_drawdown is not None:
        lines.append(
            f"- 当日收益：{_fmt_pct(daily_return)}｜最大回撤：{_fmt_pct(max_drawdown)}"
        )

    lines.append("")
    lines.append(f"【当日成交（{len(trade_list)} 笔）】")
    if not trade_list:
        lines.append("- 无成交")
    else:
        for t in trade_list[:10]:
            side = str(t.get("side") or "").upper()
            code = str(t.get("code") or "")
            name = str(t.get("name") or "")
            shares = int(t.get("shares") or 0)
            price = float(t.get("price") or 0.0)
            reason = str(t.get("reason") or "")
            label = f"{code} {name}".strip()
            suffix = f"（{reason}）" if reason else ""
            lines.append(f"- {side} {label} {shares}股 @ {price:.3f}{suffix}")
        if len(trade_list) > 10:
            lines.append(f"- … 其余 {len(trade_list) - 10} 笔已省略")

    lines.append("")
    lines.append(f"【当前持仓（{len(pos_list)} 只）】")
    if not pos_list:
        lines.append("- 空仓")
    else:
        for p in pos_list[:10]:
            code = str(p.get("code") or "")
            name = str(p.get("name") or "")
            shares = int(p.get("shares") or 0)
            sellable = int(p.get("sellable_shares", shares))
            avg_cost = float(p.get("avg_cost") or 0.0)
            label = f"{code} {name}".strip()
            lines.append(f"- {label}：{shares}股（可卖 {sellable}）｜成本 {avg_cost:.3f}")
        if len(pos_list) > 10:
            lines.append(f"- … 其余 {len(pos_list) - 10} 只已省略")

    if blocked_list:
        lines.append("")
        lines.append(f"【风控拦截（{len(blocked_list)} 条）】")
        for b in blocked_list[:8]:
            lines.append(f"- {b}")
        if len(blocked_list) > 8:
            lines.append(f"- … 其余 {len(blocked_list) - 8} 条已省略")

    return title, "\n".join(lines)


def build_digest_from_db(
    db_path: Path | str | None = None,
    account_id: str = "main",
    *,
    trade_date: str | None = None,
    blocked_signals: list[str] | None = None,
    data_audit: DataAudit | dict | None = None,
) -> tuple[str, str]:
    """直接从只读账本快照生成盘后复盘卡片。"""
    from ops.readonly_api import build_snapshot

    snap = build_snapshot(db_path, account_id, include_health=False, include_reconcile=True, recent_trades=50)
    acc = snap["account"]
    latest = acc.get("latest_snapshot") or {}
    day = trade_date or str(latest.get("trade_date") or datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d"))

    day_trades = [t for t in acc.get("recent_trades") or [] if str(t.get("trade_date")) == day]
    equity = latest.get("equity")
    if equity is None and latest.get("total_equity") is not None:
        equity = latest.get("total_equity")

    rec = snap.get("reconcile") or {}
    reconcile_ok = rec.get("ok") if "ok" in rec else None

    return build_digest(
        trade_date=day,
        account_id=account_id,
        cash=float(acc.get("cash") or 0.0),
        equity=None if equity is None else float(equity),
        initial_cash=float(acc.get("initial_cash") or 0.0),
        daily_return=latest.get("day_return", latest.get("daily_return")),
        max_drawdown=latest.get("drawdown", latest.get("max_drawdown")),
        positions=acc.get("positions") or [],
        trades=day_trades,
        blocked_signals=blocked_signals,
        reconcile_ok=reconcile_ok,
        data_audit=data_audit,
    )


def send_digest(
    title: str,
    body: str,
    *,
    dry_run: bool | None = None,
    url: str | None = None,
    fmt: str | None = None,
) -> dict:
    """把盘后复盘卡片通过通用 `notify.webhook` 发出（默认遵循 `PAPER_DRY_RUN`）。"""
    return webhook.send_text(body, title=title, dry_run=dry_run, url=url, fmt=fmt)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成确定性盘后复盘卡片（纯标准库，零 LLM）")
    ap.add_argument("--db", default=None, help="账本 sqlite 路径（默认 DATA_DIR/paper.db）")
    ap.add_argument("--account", default="main", help="账户 id（默认 main）")
    ap.add_argument("--date", dest="trade_date", default=None, help="指定交易日 YYYY-MM-DD（默认取最新快照日期）")
    ap.add_argument("--preview", action="store_true", help="仅打印复盘卡片文本，不发送")
    ap.add_argument("--send", action="store_true", help="通过 notify.webhook 发送（仍受 PAPER_DRY_RUN 保护）")
    ap.add_argument("--format", dest="fmt", default=None, choices=webhook.SUPPORTED_FORMATS, help="webhook 格式")
    args = ap.parse_args(argv)

    db_path = Path(args.db).expanduser() if args.db else Path(config.DATA_DIR) / "paper.db"
    try:
        title, body = build_digest_from_db(db_path, args.account, trade_date=args.trade_date)
    except (FileNotFoundError, RuntimeError, sqlite3.Error) as exc:
        print(f"[digest] 生成失败：{exc}", file=sys.stderr)
        return 2

    if args.send and not args.preview:
        res = send_digest(title, body, fmt=args.fmt)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    print(title)
    print(body)
    return 0


if __name__ == "__main__":
    sys.exit(main())
