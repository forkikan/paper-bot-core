"""只读交易复盘分析原语：持仓周期、四态买卖标记与双模式日度盈亏热力图。

本模块位于 ``core/``，import 时不做 IO、不读环境变量、不联网，与具体策略完全解耦：
- ``build_holding_spans()``：按时间重放成交流水，还原每笔成交的四态动作
  （``open`` / ``add`` / ``reduce`` / ``close``）与完整持仓周期（含持仓天数、均价、盈亏）；
- ``group_bar_marks()``：将四态成交按 ``(bar_index, side)`` 归并到日线/60m K 线柱上，
  同柱合并保留 ``open`` / ``close`` 优先级，便于复盘可视化直接消费；
- ``build_daily_pnl_heatmap()`` 与 ``load_heatmap_from_db()``：产出 ``equity``（每日总权益变动）
  与 ``realized``（每日已实现盈亏）双模式日度热力图及胜率/极值统计。
"""

from __future__ import annotations

from bisect import bisect_left
import datetime as dt
import math
from pathlib import Path
import re
import sqlite3
from typing import Any, Sequence

__all__ = [
    "build_holding_spans",
    "group_bar_marks",
    "summarize_heatmap_days",
    "build_daily_pnl_heatmap",
    "load_heatmap_from_db",
]


def _parse_iso_date(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    digits = re.sub(r"[^0-9]", "", s)
    if len(digits) >= 8:
        d = f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
        try:
            dt.date.fromisoformat(d)
            return d
        except ValueError:
            return ""
    return ""


def _parse_hhmm(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    m = re.search(r"(\d{2}):(\d{2})", s)
    if m:
        return f"{m.group(1)}:{m.group(2)}"
    digits = re.sub(r"[^0-9]", "", s)
    if len(digits) >= 12:
        return f"{digits[8:10]}:{digits[10:12]}"
    return ""


def _finite_float(raw: Any, default: float = 0.0) -> float:
    if raw is None or isinstance(raw, bool):
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    return val if math.isfinite(val) else default


def _hold_days_between(open_date: str, close_date: str) -> int:
    try:
        d0 = dt.date.fromisoformat(open_date)
        d1 = dt.date.fromisoformat(close_date)
        return max(0, (d1 - d0).days)
    except ValueError:
        return 0


def build_holding_spans(
    trades: Sequence[dict[str, Any]],
    *,
    latest_price: float | None = None,
    today_iso: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按时间顺序重放单标的成交流水，产出 ``(annotated_trades, holding_spans)``。

    - ``annotated_trades``：保留有效流水并附加 ``action``（``open`` / ``add`` / ``reduce`` / ``close``）；
    - ``holding_spans``：按最新周期在前的顺序返回全部已清仓与仍持仓周期汇总。
    """
    pos = 0
    avg_cost = 0.0
    annotated: list[dict[str, Any]] = []
    spans: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    span_seq = 0
    today_s = _parse_iso_date(today_iso) or dt.date.today().isoformat()

    for t in trades:
        side = str(t.get("side") or "").upper()
        try:
            shares = int(t.get("shares") or 0)
        except (TypeError, ValueError):
            continue
        price = _finite_float(t.get("price"), 0.0)
        if shares <= 0 or price <= 0.0 or side not in ("BUY", "SELL"):
            continue
        amount = _finite_float(t.get("amount"), shares * price)
        if amount <= 0.0:
            amount = shares * price
        fee = max(0.0, _finite_float(t.get("fee"), 0.0))
        tax = max(0.0, _finite_float(t.get("tax"), 0.0))
        d = _parse_iso_date(t.get("trade_date") or "")
        reason = str(t.get("reason") or t.get("rule_reason") or "").strip()

        if side == "BUY":
            action = "open" if pos == 0 else "add"
            if pos == 0:
                span_seq += 1
                cur = {
                    "span_no": span_seq,
                    "state": "open",
                    "open_date": d,
                    "close_date": "",
                    "buy_count": 0,
                    "sell_count": 0,
                    "buy_shares": 0,
                    "sell_shares": 0,
                    "buy_cost": 0.0,
                    "sell_net": 0.0,
                    "peak_shares": 0,
                    "rem_shares": 0,
                    "entry_reason": reason,
                    "last_reason": reason,
                }
            total_cost = pos * avg_cost + amount + fee
            pos += shares
            avg_cost = total_cost / pos if pos > 0 else 0.0
            if cur is not None:
                cur["buy_count"] += 1
                cur["buy_shares"] += shares
                cur["buy_cost"] += amount + fee
                cur["peak_shares"] = max(cur["peak_shares"], pos)
                cur["rem_shares"] = pos
        else:
            sell_qty = min(shares, pos) if pos > 0 else shares
            pos_after = max(0, pos - sell_qty)
            action = "close" if pos_after == 0 else "reduce"
            pos = pos_after
            if pos == 0:
                avg_cost = 0.0
            if cur is not None:
                cur["sell_count"] += 1
                cur["sell_shares"] += shares
                cur["sell_net"] += amount - fee - tax
                cur["rem_shares"] = pos
                if reason:
                    cur["last_reason"] = reason
                if pos == 0:
                    cur["state"] = "closed"
                    cur["close_date"] = d
                    spans.append(cur)
                    cur = None

        annotated.append({**t, "trade_date": d, "action": action})

    if cur is not None:
        spans.append(cur)

    ref_latest = _finite_float(latest_price, 0.0)
    formatted: list[dict[str, Any]] = []
    for sp in reversed(spans):
        buy_cost = float(sp["buy_cost"])
        buy_sh = int(sp["buy_shares"])
        sell_sh = int(sp["sell_shares"])
        rem_sh = int(sp["rem_shares"])
        avg_buy = round(buy_cost / buy_sh, 3) if buy_sh > 0 else 0.0
        is_closed = sp["state"] == "closed"
        if is_closed:
            avg_exit = round(float(sp["sell_net"]) / sell_sh, 3) if sell_sh > 0 else 0.0
            pnl = round(float(sp["sell_net"]) - buy_cost, 2)
            ret_pct = round(pnl * 100.0 / buy_cost, 2) if buy_cost > 0 else 0.0
            hd = _hold_days_between(sp["open_date"], sp["close_date"])
        else:
            ref_px = ref_latest if ref_latest > 0.0 else avg_buy
            avg_exit = round(ref_px, 3)
            cur_val = rem_sh * ref_px + float(sp["sell_net"])
            pnl = round(cur_val - buy_cost, 2)
            ret_pct = round(pnl * 100.0 / buy_cost, 2) if buy_cost > 0 else 0.0
            hd = _hold_days_between(sp["open_date"], today_s)
        formatted.append(
            {
                "span_no": sp["span_no"],
                "state": sp["state"],
                "state_label": "已清仓" if is_closed else "持仓中",
                "open_date": sp["open_date"],
                "close_date": sp["close_date"] if is_closed else "持仓中",
                "hold_days": hd,
                "buy_count": sp["buy_count"],
                "sell_count": sp["sell_count"],
                "peak_shares": sp["peak_shares"],
                "rem_shares": rem_sh,
                "avg_buy": avg_buy,
                "avg_exit": avg_exit,
                "buy_cost": round(buy_cost, 2),
                "pnl": pnl,
                "return_pct": ret_pct,
                "last_reason": sp["last_reason"],
            }
        )

    return annotated, formatted


def _match_bar_index(bar_keys: list[str], target_key: str, period: str) -> int | None:
    if not bar_keys or not target_key:
        return None
    if period == "daily":
        idx = bisect_left(bar_keys, target_key)
        if idx < len(bar_keys) and bar_keys[idx] == target_key:
            return idx
        if idx > 0 and bar_keys[idx - 1][:7] == target_key[:7]:
            return idx - 1
        return None
    idx = bisect_left(bar_keys, target_key)
    if idx < len(bar_keys) and bar_keys[idx][:10] == target_key[:10]:
        return idx
    if idx > 0 and bar_keys[idx - 1][:10] == target_key[:10]:
        return idx - 1
    return None


def group_bar_marks(
    annotated_trades: Sequence[dict[str, Any]],
    bars: Sequence[dict[str, Any]],
    *,
    period: str = "daily",
) -> list[dict[str, Any]]:
    """将四态成交流水按 ``(bar_index, side)`` 归并到 K 线柱上。

    同柱多笔同向成交自动合并加权均价，并保留 ``open`` / ``close`` 优先级。
    """
    per = "m60" if str(period or "").strip().lower() in ("m60", "60m", "60") else "daily"
    bar_keys = [
        str(b.get("date") if per == "daily" else (b.get("dt") or b.get("date") or ""))
        for b in bars
    ]
    buckets: dict[tuple[int, str], dict[str, Any]] = {}
    for t in annotated_trades:
        d = _parse_iso_date(t.get("trade_date") or "")
        tm = _parse_hhmm(t.get("time") or t.get("ts") or "") or "15:00"
        key = d if per == "daily" else f"{d} {tm}"
        idx = _match_bar_index(bar_keys, key, per)
        if idx is None:
            continue
        side = str(t.get("side") or "BUY").upper()
        bk = (idx, side)
        if bk not in buckets:
            buckets[bk] = {
                "index": idx,
                "date": str(bars[idx].get("date") or ""),
                "dt": str(bars[idx].get("dt") or bars[idx].get("date") or ""),
                "side": side,
                "action": str(t.get("action") or ("open" if side == "BUY" else "close")),
                "shares": 0,
                "amount": 0.0,
                "count": 0,
                "times": [],
                "reasons": [],
            }
        g = buckets[bk]
        sh = int(t.get("shares") or 0)
        px = _finite_float(t.get("price"), 0.0)
        g["shares"] += sh
        g["amount"] += sh * px
        g["count"] += 1
        if tm and tm not in g["times"]:
            g["times"].append(tm)
        rsn = str(t.get("reason") or t.get("rule_reason") or "").strip()
        if rsn and rsn not in g["reasons"]:
            g["reasons"].append(rsn)
        act = str(t.get("action") or "")
        if act == "open":
            g["action"] = "open"
        elif act == "close":
            g["action"] = "close"

    out: list[dict[str, Any]] = []
    for (_idx, _side), g in sorted(buckets.items()):
        avg_px = round(g["amount"] / g["shares"], 3) if g["shares"] > 0 else 0.0
        out.append(
            {
                "index": g["index"],
                "date": g["date"],
                "dt": g["dt"],
                "side": g["side"],
                "action": g["action"],
                "avg_price": avg_px,
                "shares": g["shares"],
                "count": g["count"],
                "time": g["times"][-1] if g["times"] else "",
                "reasons": g["reasons"][:3],
            }
        )
    return out


def summarize_heatmap_days(days: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """汇总日度盈亏序列：胜率、红/绿/平天数以及最佳/最差单日。"""
    win_days = sum(1 for d in days if _finite_float(d.get("pnl")) > 0.0)
    loss_days = sum(1 for d in days if _finite_float(d.get("pnl")) < 0.0)
    flat_days = len(days) - win_days - loss_days
    active = win_days + loss_days
    best = max(days, key=lambda x: _finite_float(x.get("pnl"))) if days else None
    worst = min(days, key=lambda x: _finite_float(x.get("pnl"))) if days else None
    return {
        "total_days": len(days),
        "win_days": win_days,
        "loss_days": loss_days,
        "flat_days": flat_days,
        "win_day_rate_pct": round(win_days * 100.0 / active, 1) if active else 0.0,
        "max_win_day": (
            {"date": best["date"], "pnl": best["pnl"], "pct": best.get("pct")}
            if best and _finite_float(best.get("pnl")) > 0.0
            else None
        ),
        "max_loss_day": (
            {"date": worst["date"], "pnl": worst["pnl"], "pct": worst.get("pct")}
            if worst and _finite_float(worst.get("pnl")) < 0.0
            else None
        ),
    }


def build_daily_pnl_heatmap(
    snapshots: Sequence[dict[str, Any]],
    trades: Sequence[dict[str, Any]] | None = None,
    *,
    since: str | None = None,
    until: str | None = None,
) -> dict[str, Any]:
    """构建双模式日度盈亏热力图数据（纯函数）。

    - ``equity``：按 ``daily_snapshots`` 计算每日权益变化（含浮盈浮亏）与日收益率；
    - ``realized``：按 ``trades`` 卖出流水聚合每日已实现盈亏与卖出笔数。
    """
    since_d = _parse_iso_date(since) if since else ""
    until_d = _parse_iso_date(until) if until else ""

    # 1. equity 模式
    sorted_snaps = sorted(
        (
            {
                "date": _parse_iso_date(s.get("trade_date") or s.get("date") or ""),
                "equity": _finite_float(s.get("equity"), 0.0),
                "day_return": _finite_float(s.get("day_return"), 0.0),
            }
            for s in snapshots
        ),
        key=lambda x: x["date"],
    )
    sorted_snaps = [s for s in sorted_snaps if s["date"] and s["equity"] > 0.0]

    equity_days: list[dict[str, Any]] = []
    prev_eq: float | None = None
    for s in sorted_snaps:
        d = s["date"]
        eq = s["equity"]
        if prev_eq is not None and prev_eq > 0.0:
            pnl = round(eq - prev_eq, 2)
            pct = round((eq - prev_eq) * 100.0 / prev_eq, 2)
        else:
            pct = round(s["day_return"] * 100.0, 2)
            pnl = round(eq - eq / (1.0 + s["day_return"]), 2) if (1.0 + s["day_return"]) > 0 else 0.0
        prev_eq = eq
        if since_d and d < since_d:
            continue
        if until_d and d > until_d:
            continue
        equity_days.append({"date": d, "pnl": pnl, "pct": pct, "equity": round(eq, 2)})

    # 2. realized 模式
    realized_map: dict[str, dict[str, Any]] = {}
    for t in trades or ():
        if str(t.get("side") or "").upper() != "SELL":
            continue
        d = _parse_iso_date(t.get("trade_date") or "")
        if not d:
            continue
        if since_d and d < since_d:
            continue
        if until_d and d > until_d:
            continue
        rec = realized_map.setdefault(d, {"date": d, "pnl": 0.0, "sell_count": 0})
        rec["pnl"] = round(rec["pnl"] + _finite_float(t.get("realized_pnl"), 0.0), 2)
        rec["sell_count"] += 1
    realized_days = [realized_map[d] for d in sorted(realized_map)]

    return {
        "equity": {
            "days": equity_days,
            "summary": summarize_heatmap_days(equity_days),
        },
        "realized": {
            "days": realized_days,
            "summary": summarize_heatmap_days(realized_days),
        },
    }


def load_heatmap_from_db(
    db_path: Path | str,
    *,
    account_id: str = "main",
    since: str | None = None,
    until: str | None = None,
) -> dict[str, Any]:
    """以严格只读方式从账本 SQLite 加载并构建双模式日度盈亏热力图。"""
    p = Path(db_path)
    if not p.is_file():
        return build_daily_pnl_heatmap([], [], since=since, until=until)
    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        snaps = [
            dict(r)
            for r in conn.execute(
                "SELECT trade_date, equity, day_return FROM daily_snapshots "
                "WHERE account_id=? ORDER BY trade_date ASC",
                (account_id,),
            ).fetchall()
        ]
        trades = [
            dict(r)
            for r in conn.execute(
                "SELECT trade_date, side, realized_pnl FROM trades "
                "WHERE account_id=? ORDER BY trade_date ASC, id ASC",
                (account_id,),
            ).fetchall()
        ]
    finally:
        conn.close()
    return build_daily_pnl_heatmap(snaps, trades, since=since, until=until)
