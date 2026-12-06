"""健康巡检骨架：把「感觉不太对」变成一份可 diff 的清单。

巡检项按**故障后果**排序，而不是按子系统排序——先查那些「坏了会静默出错」的：

    ① 存储     磁盘写满时账本写入会失败，但进程还活着，净值继续用陈旧估值
    ② 账本     库能打开？表和账户在不在？(schema 漂移比数据错更难发现)
    ③ 对账     trades 回放 vs 汇总，见 `ops.reconcile`
    ④ 交易日历  日历过期会让引擎把交易日当休市，或反过来
    ⑤ 进程     `config.PROCESS_PATTERNS` 里登记的常驻进程是否在跑
    ⑥ 行情源   可选联网探测（`--online`），默认跳过，保证离线环境可跑

另有三项「通用硬检」按 `--hardening` 显式启用（默认关闭，保证既有输出逐字不变）：
数据目录可写探针（`fsync`）、SQLite `quick_check`、HTTP Date 时钟偏差（仅 `--online`）。

设计口径：

* 每项独立 `try/except`，**一项炸不影响其它项**——巡检自己崩掉是最糟的情况。
* 每项给 `ok / warn / fail` 三档。`warn` 表示「还能跑但该看了」。
* 默认不联网、不写任何文件；退出码 0 = 全 ok，1 = 有 warn/fail，2 = 参数错误。

用法：

    python3 -m ops.health_check
    python3 -m ops.health_check --db runtime/paper.db --json
    python3 -m ops.health_check --online        # 额外探测行情源（需要联网）
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import date, datetime, timezone
from pathlib import Path

import config

__all__ = [
    "check_calendar", "check_clock_drift", "check_db", "check_db_integrity",
    "check_disk", "check_disk_write", "check_processes", "check_reconcile",
    "run_health_check",
]

LEVELS = {"ok": 0, "warn": 1, "fail": 2}


def _item(key: str, title: str, level: str, lines: list[str]) -> dict:
    return {"key": key, "title": title, "level": level, "lines": lines}


def _worst(*levels: str) -> str:
    return max(levels, key=lambda lv: LEVELS.get(lv, 0)) if levels else "ok"


def _human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


def _days_to_year_end(today8: str, year: int) -> int | None:
    """`YYYYMMDD` 距 `year-12-31` 的天数；日期非法返回 None（交给上层跳过预警）。"""
    try:
        today = date(int(today8[0:4]), int(today8[4:6]), int(today8[6:8]))
    except (ValueError, IndexError, TypeError):
        return None
    return (date(year, 12, 31) - today).days


# ---------------------------------------------------------------- ① 存储


def check_disk(paths: list[Path] | None = None, warn_pct: float = 90.0) -> dict:
    """检查数据目录所在盘的使用率。写满之前就要知道，而不是等写入报错。"""
    configured = getattr(config, "DISK_PATHS", None) or [config.DATA_DIR]
    targets = paths or [Path(p) for p in configured]
    lines: list[str] = []
    level = "ok"
    for p in targets:
        probe = p
        while not probe.exists() and probe.parent != probe:   # 目录还没建，往上看
            probe = probe.parent
        try:
            usage = shutil.disk_usage(probe)
        except OSError as exc:
            lines.append(f"{p}：无法读取容量（{exc}）")
            level = _worst(level, "warn")
            continue
        pct = usage.used / usage.total * 100 if usage.total else 0.0
        line = f"{p}：{pct:.1f}% 已用，余 {_human_size(usage.free)}"
        lines.append(line)
        if pct >= 95:
            level = _worst(level, "fail")
        elif pct >= warn_pct:
            level = _worst(level, "warn")
    return _item("disk", "存储", level, lines)


# ---------------------------------------------------------------- ② 账本


def check_db(db_path: Path | str | None = None) -> dict:
    """库能否只读打开、关键表和账户是否齐全。不读全量数据。"""
    path = Path(db_path).expanduser() if db_path else Path(config.DATA_DIR) / "paper.db"
    if not path.is_file():
        # 首次运行还没建库是正常状态，不是故障
        return _item("db", "账本", "warn", [f"{path} 不存在（首次运行会创建）"])

    need = ("accounts", "positions", "trades", "daily_snapshots")
    lines: list[str] = [str(path)]
    level = "ok"
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            have = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            missing = [t for t in need if t not in have]
            if missing:
                level = "fail"
                lines.append(f"缺表：{', '.join(missing)}")
            else:
                accs = [r[0] for r in conn.execute("SELECT account_id FROM accounts ORDER BY account_id")]
                n_trades = conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
                lines.append(f"账户 {len(accs)} 个（{', '.join(accs) or '无'}）｜流水 {n_trades} 笔")
                if not accs:
                    level = "fail"
                    lines.append("没有任何账户，引擎无法入账")
        finally:
            conn.close()
    except sqlite3.Error as exc:
        level = "fail"
        lines.append(f"打开失败：{exc}")
    return _item("db", "账本", level, lines)


# ---------------------------------------------------------------- ③ 对账


def check_reconcile(db_path: Path | str | None = None, account: str | None = None) -> dict:
    """直接复用 ops.reconcile，巡检里出现差异就是 fail（净值基数已经不可信）。"""
    path = Path(db_path).expanduser() if db_path else Path(config.DATA_DIR) / "paper.db"
    if not path.is_file():
        return _item("reconcile", "双账对账", "warn", ["账本不存在，跳过"])
    try:
        from ops.reconcile import reconcile

        if account is not None:
            accounts = [account]
        else:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                accounts = [r[0] for r in conn.execute("SELECT account_id FROM accounts ORDER BY account_id")]
            finally:
                conn.close()
            accounts = accounts or ["main"]

        reports = [reconcile(path, acc) for acc in accounts]
    except Exception as exc:  # noqa: BLE001
        return _item("reconcile", "双账对账", "warn", [f"无法对账：{type(exc).__name__}: {exc}"])

    failed = [r for r in reports if not r.ok]
    if not failed:
        total_trades = sum(r.trades for r in reports)
        suffix = f"（{len(reports)} 个账户）" if len(reports) > 1 else ""
        return _item("reconcile", "双账对账", "ok", [f"流水 {total_trades} 笔，现金与持仓一致{suffix}"])
    lines = [
        f"账户 {r.account_id}：{len(r.diffs)} 处差异（详见 python3 -m ops.reconcile --db {path} --account {r.account_id}）"
        for r in failed
    ]
    return _item("reconcile", "双账对账", "fail", lines)


# ---------------------------------------------------------------- ④ 交易日历


def check_calendar() -> dict:
    """日历还能不能信：今天怎么判、静态表覆盖到哪年、override 文件新不新。

    日历的失效是**静默**的：静态假日表只写到某一年，跨年后既不报错也不抛异常，
    只是把新年份的每一天都按「工作日 = 交易日」处理——听起来还行，直到春节。
    所以这里除了「今天是不是交易日」，还要看覆盖年份和 override 的年龄。

    覆盖年份三档：已过期 → `fail`；最后覆盖年正是今年且距年底不足 30 天 →
    `warn`（提前催补次年公告，而不是元旦当天才炸）；其余 → 不升级。
    """
    try:
        from core import trading_calendar as cal

        today = cal.today8()
        lines = [
            f"今天 {today}｜{'交易日' if cal.is_trading_day(today, allow_probe=False) else '休市'}"
            f"（{cal.holiday_reason(today) or '非节假日'}）"
        ]
        level = "ok"

        # 静态表覆盖年份（读模块内部表只为展示；取不到就跳过，不影响结论）
        years = sorted({str(k)[:4] for k in getattr(cal, "_HOLIDAY", {}) if str(k).isdigit()})
        if years:
            last_year = years[-1]
            lines.append(f"静态假日表覆盖 {years[0]}–{last_year}")
            if last_year < today[:4]:
                level = _worst(level, "fail")
                lines.append("静态表未覆盖今年，跨年数据必须补")
            elif last_year == today[:4] and last_year.isdigit():
                # 最后覆盖年正是今年：年底前 30 天提前 warn，别等元旦当天才 fail。
                days_left = _days_to_year_end(today, int(last_year))
                if days_left is not None and 0 <= days_left < 30:
                    level = _worst(level, "warn")
                    lines.append(
                        f"静态表覆盖到 {last_year} 年底，仅剩 {days_left} 天；"
                        "请用 cn_holidays.json 提前补次年休市安排（无需改代码）"
                    )

        ov = cal.override_path()
        if ov.is_file():
            age_days = (time.time() - ov.stat().st_mtime) / 86400
            lines.append(f"override 文件 {ov.name}，{age_days:.0f} 天前更新")
            if age_days > 400:
                level = _worst(level, "warn")
                lines.append("override 一年多没更新，确认是否还需要")
        else:
            lines.append("无 override 文件（只用静态表 + 盘中探针）")
        return _item("calendar", "交易日历", level, lines)
    except Exception as exc:  # noqa: BLE001
        return _item("calendar", "交易日历", "fail", [f"{type(exc).__name__}: {exc}"])


# ---------------------------------------------------------------- ⑤ 进程


def check_processes(patterns: list[tuple[str, str]] | None = None) -> dict:
    """`config.PROCESS_PATTERNS` 登记的常驻进程是否在跑（pgrep -f）。"""
    pats = config.PROCESS_PATTERNS if patterns is None else patterns
    if not pats:
        return _item("process", "常驻进程", "ok", ["未登记任何进程（跳过）"])
    import subprocess

    lines: list[str] = []
    level = "ok"
    for pattern, label in pats:
        try:
            found = subprocess.run(["pgrep", "-f", pattern], capture_output=True).returncode == 0
        except FileNotFoundError:
            return _item("process", "常驻进程", "warn", ["系统无 pgrep，无法检查"])
        lines.append(f"{label or pattern}：{'在跑' if found else '不在'}")
        if not found:
            level = _worst(level, "warn")
    return _item("process", "常驻进程", level, lines)


# ---------------------------------------------------------------- ⑥ 行情源（可选）


def check_quotes(timeout: float = 3.0) -> dict:
    """只读探测行情源连通性。失败只算 warn：行情断了账本仍然可读。"""
    import urllib.request

    probes = {
        "tencent": "https://qt.gtimg.cn/q=sh000001",
        "sina": "https://hq.sinajs.cn/list=sh000001",
    }
    lines: list[str] = []
    level = "ok"
    for name, url in probes.items():
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0",
                # 新浪对无 Referer 的请求返回 403，这是它的反爬策略，不是源挂了
                "Referer": "https://finance.sina.com.cn",
            },
        )
        try:
            body = urllib.request.urlopen(req, timeout=timeout).read()
            lines.append(f"{name}：通（{len(body)}B）")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"{name}：不通（{type(exc).__name__}）")
            level = _worst(level, "warn")
    return _item("quotes", "行情源", level, lines)


# ---------------------------------------------------------------- 通用硬检（--hardening）


def check_disk_write(root: Path | str | None = None) -> dict:
    """在数据目录写探针并 `fsync` 后删除，捕获「没满但已被只读重挂载」的静默故障。"""
    base = Path(root) if root is not None else Path(config.DATA_DIR)
    tmp: Path | None = None
    try:
        base.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=str(base), prefix=".health-probe.", suffix=".tmp")
        tmp = Path(name)
        try:
            os.write(fd, b"ok")
            os.fsync(fd)
        finally:
            os.close(fd)
        tmp.unlink()
        tmp = None
        return _item("disk_write", "数据目录可写", "ok", [f"{base}：探针写 + fsync 成功"])
    except Exception as exc:  # noqa: BLE001 —— 巡检项自己不能把整轮带崩
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass
        return _item(
            "disk_write", "数据目录可写", "fail",
            [f"{base}：探针失败（{type(exc).__name__}: {exc}）"],
        )


def check_db_integrity(db_path: Path | str | None = None) -> dict:
    """只读 `PRAGMA quick_check`；库不存在沿用 warn，损坏报 fail。"""
    path = Path(db_path).expanduser() if db_path else Path(config.DATA_DIR) / "paper.db"
    if not path.is_file():
        return _item("db_integrity", "账本完整性", "warn", [f"{path} 不存在（首次运行会创建）"])
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            verdict = str(conn.execute("PRAGMA quick_check").fetchone()[0])
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return _item("db_integrity", "账本完整性", "fail", [f"无法校验：{exc}"])
    if verdict.lower() != "ok":
        return _item("db_integrity", "账本完整性", "fail", [f"quick_check={verdict}"])
    return _item("db_integrity", "账本完整性", "ok", [f"quick_check={verdict}"])


def check_clock_drift(max_skew: float = 10.0, *, fetch_fn=None) -> dict:
    """用 HTTP `Date` 响应头对照本机时钟；偏差超阈值报 warn。`fetch_fn` 可注入。"""
    try:
        if fetch_fn is None:
            import urllib.request
            from email.utils import parsedate_to_datetime

            req = urllib.request.Request("https://www.example.com", method="HEAD")
            with urllib.request.urlopen(req, timeout=3) as resp:
                server = parsedate_to_datetime(resp.headers["Date"])
        else:
            server = fetch_fn()
        if isinstance(server, str):
            from email.utils import parsedate_to_datetime

            server = parsedate_to_datetime(server)
        if isinstance(server, (int, float)):
            server = datetime.fromtimestamp(server, tz=timezone.utc)
        elif server.tzinfo is None:
            server = server.replace(tzinfo=timezone.utc)
        skew = abs((server - datetime.now(timezone.utc)).total_seconds())
        level = "warn" if skew > max_skew else "ok"
        return _item("clock", "系统时钟", level, [f"与 HTTP Date 相差 {skew:.1f}s（阈值 {max_skew:.1f}s）"])
    except Exception as exc:  # noqa: BLE001 —— 取不到时间只算 warn，不阻断巡检
        return _item("clock", "系统时钟", "warn", [f"无法获取 HTTP Date：{type(exc).__name__}: {exc}"])


# ---------------------------------------------------------------- 汇总


def run_health_check(
    *,
    db: Path | str | None = None,
    online: bool = False,
    timeout: float = 3.0,
    hardening: bool = False,
    clock_fetch_fn=None,
) -> dict:
    checks = [
        check_disk(),
        check_db(db),
        check_reconcile(db),
        check_calendar(),
        check_processes(),
    ]
    if hardening:
        checks[1:1] = [check_disk_write(), check_db_integrity(db)]
        if online:
            checks.append(check_clock_drift(fetch_fn=clock_fetch_fn))
    if online:
        checks.append(check_quotes(timeout))
    level = _worst(*(c["level"] for c in checks))
    return {"level": level, "ok": level == "ok", "items": checks}


def format_report(rep: dict) -> str:
    icon = {"ok": "✅", "warn": "⚠️ ", "fail": "❌"}
    out = [f"健康巡检  总体 {icon.get(rep['level'], '?')} {rep['level'].upper()}"]
    for it in rep["items"]:
        out.append(f"  {icon.get(it['level'], '?')} {it['title']}")
        for line in it["lines"]:
            out.append(f"      {line}")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="离线健康巡检")
    ap.add_argument("--db", default=None, help="账本路径（默认 DATA_DIR/paper.db）")
    ap.add_argument("--online", action="store_true", help="额外探测行情源（需要联网）")
    ap.add_argument("--hardening", action="store_true", help="额外执行三项通用硬检（可写探针/库完整性/时钟）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)

    rep = run_health_check(db=args.db, online=args.online, hardening=args.hardening)
    print(json.dumps(rep, ensure_ascii=False, indent=2) if args.json else format_report(rep))
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
