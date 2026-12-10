"""统一只读状态快照与可选本地只读 JSON API（纯 Python 标准库，零第三方依赖）。

一模块两用：

1. **CLI 一次性快照（默认 `--once`）**：把账户现金、持仓、最近成交、净值摘要、
   `ops.health_check` 与 `ops.reconcile` 聚合成一份结构化只读 JSON 打印到 stdout，
   不常驻进程、不写任何文件，适合脚本与 AI 助手（Claude Code / Codex / Gemini CLI）
   按需调用。
2. **可选本地只读 HTTP 服务（`--serve`）**：基于标准库 `http.server.ThreadingHTTPServer`，
   默认强制仅监听本机回环地址（`localhost` 或任意回环 IP），严格只允许 `GET`
   （其余方法一律 `405 Method Not Allowed`），提供以下只读路由：

       GET /                接口索引
       GET /api/snapshot    统一聚合快照（账户 + 持仓 + 成交 + 健康 + 对账）
       GET /api/positions   当前现金与持仓明细
       GET /api/health      健康巡检（等价 `ops.health_check --json`）
       GET /api/reconcile   双账本对账（等价 `ops.reconcile --json`）

用法：

    python3 -m ops.readonly_api --db runtime/demo.db --once
    python3 -m ops.readonly_api --db runtime/demo.db --account main --serve --port 8790
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
from pathlib import Path
import sqlite3
import sys
import urllib.parse

import config
from data.resilience import DataAudit
from ops.health_check import run_health_check
from ops.reconcile import reconcile

__all__ = [
    "is_loopback_host",
    "build_snapshot",
    "dispatch_request",
    "create_server",
    "read_account_view",
]


def is_loopback_host(host: str) -> bool:
    """判定监听地址是否为本机回环（`localhost` 或回环 IPv4/IPv6）。"""
    h = str(host or "").strip().lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise FileNotFoundError(f"账本不存在：{db_path}")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def read_account_view(
    db_path: Path | str,
    account_id: str = "main",
    *,
    recent_trades: int = 10,
) -> dict:
    """严格只读地提取单个账户的现金、持仓、最新净值快照与近期成交。"""
    path = Path(db_path).expanduser()
    conn = _connect_ro(path)
    try:
        acc = conn.execute(
            "SELECT * FROM accounts WHERE account_id=?", (account_id,)
        ).fetchone()
        if acc is None:
            raise RuntimeError(f"账本里没有账户 {account_id!r}")

        pos_rows = conn.execute(
            """
            SELECT code, name, shares, sellable_shares, avg_cost, entry_date
            FROM positions
            WHERE account_id=? AND shares > 0
            ORDER BY code
            """,
            (account_id,),
        ).fetchall()
        positions = [
            {
                "code": str(r["code"]),
                "name": str(r["name"] or ""),
                "shares": int(r["shares"]),
                "sellable_shares": int(r["sellable_shares"]),
                "avg_cost": round(float(r["avg_cost"]), 4),
                "entry_date": str(r["entry_date"] or ""),
            }
            for r in pos_rows
        ]

        limit = max(0, int(recent_trades))
        trade_rows = (
            conn.execute(
                """
                SELECT id, trade_date, side, code, name, shares, price, amount, fee, tax, rule_reason
                FROM trades
                WHERE account_id=?
                ORDER BY id DESC
                LIMIT ?
                """,
                (account_id, limit),
            ).fetchall()
            if limit > 0
            else []
        )
        trades = [
            {
                "id": int(r["id"]),
                "trade_date": str(r["trade_date"]),
                "side": str(r["side"]),
                "code": str(r["code"]),
                "name": str(r["name"] or ""),
                "shares": int(r["shares"]),
                "price": round(float(r["price"]), 4),
                "amount": round(float(r["amount"]), 2),
                "fee": round(float(r["fee"]), 2),
                "tax": round(float(r["tax"]), 2),
                "reason": str(r["rule_reason"] or ""),
            }
            for r in trade_rows
        ]

        latest_snapshot = None
        if _has_table(conn, "daily_snapshots"):
            snap = conn.execute(
                """
                SELECT *
                FROM daily_snapshots
                WHERE account_id=?
                ORDER BY trade_date DESC
                LIMIT 1
                """,
                (account_id,),
            ).fetchone()
            if snap is not None:
                latest_snapshot = {k: snap[k] for k in snap.keys()}

        initial_cash = round(float(acc["initial_cash"]), 2)
        cash = round(float(acc["cash"]), 2)
        return {
            "account_id": account_id,
            "initial_cash": initial_cash,
            "cash": cash,
            "positions_count": len(positions),
            "positions": positions,
            "latest_snapshot": latest_snapshot,
            "recent_trades": trades,
        }
    finally:
        conn.close()


def build_snapshot(
    db_path: Path | str | None = None,
    account_id: str = "main",
    *,
    include_health: bool = True,
    include_reconcile: bool = True,
    recent_trades: int = 10,
    data_audit: DataAudit | dict | None = None,
) -> dict:
    """构建统一的只读 JSON 状态快照（不写库、不联网）。"""
    path = Path(db_path).expanduser() if db_path else Path(config.DATA_DIR) / "paper.db"
    generated_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

    account_view = read_account_view(path, account_id, recent_trades=recent_trades)
    health_rep = run_health_check(db=path, online=False) if include_health else None
    rec_rep = reconcile(path, account_id).as_dict() if include_reconcile else None

    audit_dict: dict | None = None
    if isinstance(data_audit, DataAudit):
        audit_dict = data_audit.to_dict()
    elif isinstance(data_audit, dict):
        audit_dict = dict(data_audit)

    ok = True
    if health_rep is not None and not health_rep.get("ok"):
        ok = False
    if rec_rep is not None and not rec_rep.get("ok"):
        ok = False

    return {
        "schema": "paper-bot-core.readonly.v1",
        "ok": ok,
        "generated_at": generated_at,
        "db_path": str(path),
        "account": account_view,
        "reconcile": rec_rep,
        "health": health_rep,
        "data_audit": audit_dict,
    }


def dispatch_request(
    db_path: Path | str,
    method: str,
    raw_path: str,
    *,
    default_account: str = "main",
) -> tuple[int, dict]:
    """纯函数只读路由分发器，返回 `(http_status, json_payload)`，无 socket 依赖。"""
    if str(method).strip().upper() != "GET":
        return 405, {"ok": False, "error": "read-only API: only GET is allowed"}

    parsed = urllib.parse.urlparse(raw_path or "/")
    qs = urllib.parse.parse_qs(parsed.query)
    account = (qs.get("account") or [default_account])[0] or default_account
    route = parsed.path.rstrip("/") or "/"
    path = Path(db_path).expanduser()

    try:
        if route == "/":
            return 200, {
                "ok": True,
                "schema": "paper-bot-core.readonly.v1",
                "read_only": True,
                "routes": [
                    "/api/snapshot",
                    "/api/positions",
                    "/api/health",
                    "/api/reconcile",
                ],
            }
        if route == "/api/snapshot":
            limit_raw = (qs.get("recent_trades") or ["10"])[0]
            limit = max(0, min(100, int(limit_raw)))
            return 200, build_snapshot(path, account, recent_trades=limit)
        if route == "/api/positions":
            view = read_account_view(path, account, recent_trades=0)
            return 200, {
                "ok": True,
                "account_id": view["account_id"],
                "cash": view["cash"],
                "initial_cash": view["initial_cash"],
                "positions_count": view["positions_count"],
                "positions": view["positions"],
            }
        if route == "/api/health":
            return 200, run_health_check(db=path, online=False)
        if route == "/api/reconcile":
            return 200, reconcile(path, account).as_dict()
        return 404, {"ok": False, "error": f"unknown route: {route}"}
    except (FileNotFoundError, RuntimeError, ValueError, sqlite3.Error) as exc:
        return 400, {"ok": False, "error": str(exc)}


def _make_handler(db_path: Path, default_account: str):
    class _ReadOnlyHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def _handle(self, method: str) -> None:
            status, payload = dispatch_request(
                db_path, method, self.path, default_account=default_account
            )
            body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

        def do_PUT(self) -> None:
            self._handle("PUT")

        def do_PATCH(self) -> None:
            self._handle("PATCH")

        def do_DELETE(self) -> None:
            self._handle("DELETE")

    return _ReadOnlyHandler


def create_server(
    db_path: Path | str,
    *,
    host: str = "localhost",
    port: int = 8790,
    account_id: str = "main",
    allow_non_loopback: bool = False,
) -> ThreadingHTTPServer:
    """创建仅只读的本地 HTTP JSON 服务；默认拒绝非回环监听地址。"""
    bind_host = str(host).strip()
    if not allow_non_loopback and not is_loopback_host(bind_host):
        raise ValueError(
            "安全限制：只读 API 默认仅允许监听本机回环地址（localhost / loopback IP），"
            f"收到 {bind_host!r}（如确需暴露请显式传 allow_non_loopback=True）"
        )
    path = Path(db_path).expanduser()
    handler = _make_handler(path, account_id)
    return ThreadingHTTPServer((bind_host, int(port)), handler)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="统一只读 JSON 快照与可选本地只读 HTTP API")
    ap.add_argument("--db", default=None, help="账本 sqlite 路径（默认 DATA_DIR/paper.db）")
    ap.add_argument("--account", default="main", help="账户 id（默认 main）")
    ap.add_argument("--recent-trades", type=int, default=10, help="快照附带的最近成交条数（默认 10）")
    ap.add_argument("--once", action="store_true", help="打印一次聚合 JSON 快照并退出（默认模式）")
    ap.add_argument("--serve", action="store_true", help="启动本地只读 HTTP JSON 服务")
    ap.add_argument("--host", default="localhost", help="监听地址（默认 localhost）")
    ap.add_argument("--port", type=int, default=8790, help="监听端口（默认 8790）")
    ap.add_argument(
        "--allow-non-loopback",
        action="store_true",
        help="显式允许非回环地址监听（默认禁止）",
    )
    args = ap.parse_args(argv)

    db_path = Path(args.db).expanduser() if args.db else Path(config.DATA_DIR) / "paper.db"

    if args.serve:
        try:
            srv = create_server(
                db_path,
                host=args.host,
                port=args.port,
                account_id=args.account,
                allow_non_loopback=args.allow_non_loopback,
            )
        except ValueError as exc:
            print(f"[readonly-api] 参数拒绝：{exc}", file=sys.stderr)
            return 2
        actual_port = srv.server_address[1]
        print(
            f"[readonly-api] 只读服务已启动：http://{args.host}:{actual_port}/api/snapshot",
            flush=True,
        )
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.server_close()
        return 0

    try:
        snap = build_snapshot(db_path, args.account, recent_trades=args.recent_trades)
    except (FileNotFoundError, RuntimeError, sqlite3.Error) as exc:
        print(f"[readonly-api] 读取失败：{exc}", file=sys.stderr)
        return 2

    print(json.dumps(snap, ensure_ascii=False, indent=2))
    return 0 if snap["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
