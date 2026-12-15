"""通达信本地日线（vipdoc）新鲜度双锚点守卫（Fail-Closed，纯标准库）。

解决盘后任务与选股/复盘流水线中最隐蔽的数据陈旧故障：
1. **时区错位误判**：宿主机或容器为 UTC/海外时区时，盘后 15:30（Asia/Shanghai）仍拿昨日日期当期望值，导致把陈旧数据误报为 ``up-to-date``；
2. **沪深半同步**：只查上证指数（``sh000001.day``）漏掉深证成指（``sz399001.day``），出现半边已落盘、半边滞后却放行下游的情况。

本模块只读取每个锚点 ``.day`` 文件的最后 32 字节（O(1) 磁盘 IO），零网络请求、
无策略耦合；配合 ``core.trading_calendar`` 自动跨越周末与法定节假日回推期望交易日。

命令行用法::

    python3 -m tdx.freshness                          # 默认校验 config.VIPDOC_DIR
    python3 -m tdx.freshness --dir /path/to/vipdoc    # 指定目录，FRESH=0 / STALE=2
    python3 -m tdx.freshness --cutoff 1530 --json     # 机器可读 JSON 输出
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

import config
from core.trading_calendar import is_cn_trading_day
from .store import day_path, last_bar_date, symbol_key

__all__ = [
    "DEFAULT_ANCHORS",
    "DEFAULT_CUTOFF_HHMM",
    "EXIT_FRESH",
    "EXIT_STALE",
    "AnchorStatus",
    "FreshnessReport",
    "expected_trade_date",
    "check_freshness",
]

DEFAULT_ANCHORS: tuple[tuple[int, str], ...] = (
    (1, "000001"),  # 上证指数 sh000001
    (0, "399001"),  # 深证成指 sz399001
)
DEFAULT_CUTOFF_HHMM = "1530"
EXIT_FRESH = 0
EXIT_STALE = 2

try:
    from zoneinfo import ZoneInfo

    _CN_TZ = ZoneInfo("Asia/Shanghai")
except Exception:  # noqa: BLE001 —— 极简容器缺 tzdata 时退化到固定 UTC+8
    _CN_TZ = timezone(timedelta(hours=8))


def _to_cn_datetime(now: datetime | None) -> datetime:
    """将任意时刻归一化为北京时间（Asia/Shanghai）。

    naive datetime 视为已是北京时间；aware datetime 自动按时区换算到北京时间。
    """
    if now is None:
        return datetime.now(_CN_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=_CN_TZ)
    return now.astimezone(_CN_TZ)


def _norm_hhmm(cutoff_hhmm: str) -> str:
    digits = "".join(ch for ch in str(cutoff_hhmm) if ch.isdigit())
    if len(digits) != 4:
        raise ValueError(f"非法 cutoff_hhmm: {cutoff_hhmm!r}，期望 'HHMM' 或 'HH:MM'")
    hh, mm = int(digits[:2]), int(digits[2:])
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"非法 cutoff_hhmm: {cutoff_hhmm!r}，超出 00:00–23:59")
    return digits


def expected_trade_date(
    now: datetime | None = None,
    *,
    cutoff_hhmm: str = DEFAULT_CUTOFF_HHMM,
    max_lookback_days: int = 31,
) -> str:
    """按北京时间计算本地日线库应包含的最新交易日（``YYYY-MM-DD``）。

    规则：
    - 若 ``now`` 所在北京日期是交易日且当前时刻 ``>= cutoff_hhmm``（默认 15:30），
      期望最新日线必须是**今日**；
    - 否则（交易日未到收盘落盘截止点，或当日为周末/法定节假日），向前回溯至最近的
      一个 A 股交易日。
    """
    cutoff = _norm_hhmm(cutoff_hhmm)
    cn_now = _to_cn_datetime(now)
    cur = cn_now.date()
    today_trading, _ = is_cn_trading_day(cur, allow_probe=False)
    if today_trading and cn_now.strftime("%H%M") >= cutoff:
        return cur.strftime("%Y-%m-%d")

    for offset in range(1, max(1, int(max_lookback_days)) + 1):
        cand = cur - timedelta(days=offset)
        ok, _ = is_cn_trading_day(cand, allow_probe=False)
        if ok:
            return cand.strftime("%Y-%m-%d")
    raise RuntimeError(f"在 {cur} 前 {max_lookback_days} 天内未找到有效交易日")


@dataclass(frozen=True)
class AnchorStatus:
    """单个市场锚点（如 sh000001 / sz399001）的日线落盘状态。"""

    symbol: str
    path: str
    exists: bool
    last_date: str | None
    fresh: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "path": self.path,
            "exists": self.exists,
            "last_date": self.last_date,
            "fresh": self.fresh,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class FreshnessReport:
    """双锚点新鲜度校验结论。"""

    status: str  # FRESH | PARTIAL_STALE | STALE | MISSING
    expected_date: str
    cutoff_hhmm: str
    checked_at: str
    anchors: list[AnchorStatus] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == "FRESH"

    @property
    def exit_code(self) -> int:
        return EXIT_FRESH if self.ok else EXIT_STALE

    @property
    def stale_anchors(self) -> list[AnchorStatus]:
        return [item for item in self.anchors if not item.fresh]

    def badge(self) -> str:
        """单行人类可读状态徽章，可直接贴进日报或日志。"""
        parts = [f"{a.symbol}={a.last_date or 'MISSING'}" for a in self.anchors]
        return f"[TDX {self.status} expected={self.expected_date} {' '.join(parts)}]"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "exit_code": self.exit_code,
            "expected_date": self.expected_date,
            "cutoff_hhmm": self.cutoff_hhmm,
            "checked_at": self.checked_at,
            "badge": self.badge(),
            "anchors": [a.to_dict() for a in self.anchors],
        }


def check_freshness(
    vipdoc_dir: Path | str | None = None,
    *,
    now: datetime | None = None,
    cutoff_hhmm: str = DEFAULT_CUTOFF_HHMM,
    anchors: Sequence[tuple[int, str]] = DEFAULT_ANCHORS,
) -> FreshnessReport:
    """校验本地 TDX ``vipdoc`` 日线是否已同步至期望交易日（Fail-Closed）。

    - 全部锚点 ``last_date >= expected_date`` → ``FRESH``（``exit_code=0``）
    - 部分锚点新鲜、部分滞后或缺失 → ``PARTIAL_STALE``（``exit_code=2``）
    - 全部锚点缺失或不可读 → ``MISSING``（``exit_code=2``）
    - 其余滞后情形 → ``STALE``（``exit_code=2``）
    """
    if not anchors:
        raise ValueError("anchors 不能为空")

    cutoff = _norm_hhmm(cutoff_hhmm)
    cn_now = _to_cn_datetime(now)
    expected = expected_trade_date(cn_now, cutoff_hhmm=cutoff)
    root = Path(vipdoc_dir) if vipdoc_dir is not None else Path(config.VIPDOC_DIR)

    statuses: list[AnchorStatus] = []
    for market, code in anchors:
        sym = symbol_key(code, market)
        path = day_path(code, vipdoc_dir=root, market=market)
        exists = path.is_file()
        got = last_bar_date(path) if exists else None
        if not exists:
            statuses.append(
                AnchorStatus(
                    symbol=sym,
                    path=str(path),
                    exists=False,
                    last_date=None,
                    fresh=False,
                    reason="file_missing",
                )
            )
        elif got is None:
            statuses.append(
                AnchorStatus(
                    symbol=sym,
                    path=str(path),
                    exists=True,
                    last_date=None,
                    fresh=False,
                    reason="unreadable_or_empty",
                )
            )
        elif got >= expected:
            statuses.append(
                AnchorStatus(
                    symbol=sym,
                    path=str(path),
                    exists=True,
                    last_date=got,
                    fresh=True,
                    reason="up_to_date",
                )
            )
        else:
            statuses.append(
                AnchorStatus(
                    symbol=sym,
                    path=str(path),
                    exists=True,
                    last_date=got,
                    fresh=False,
                    reason=f"stale(expected={expected},got={got})",
                )
            )

    fresh_cnt = sum(1 for item in statuses if item.fresh)
    missing_cnt = sum(1 for item in statuses if item.last_date is None)
    if fresh_cnt == len(statuses):
        status = "FRESH"
    elif fresh_cnt > 0:
        status = "PARTIAL_STALE"
    elif missing_cnt == len(statuses):
        status = "MISSING"
    else:
        status = "STALE"

    return FreshnessReport(
        status=status,
        expected_date=expected,
        cutoff_hhmm=cutoff,
        checked_at=cn_now.isoformat(timespec="seconds"),
        anchors=statuses,
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="校验本地通达信 vipdoc 日线新鲜度（双锚点 Fail-Closed）")
    ap.add_argument("--dir", dest="vipdoc_dir", default=None, help="vipdoc 根目录（默认读取 config.VIPDOC_DIR）")
    ap.add_argument("--cutoff", default=DEFAULT_CUTOFF_HHMM, help="交易日收盘落盘截止时刻（北京时间 HHMM，默认 1530）")
    ap.add_argument("--json", dest="as_json", action="store_true", help="输出机器可读 JSON")
    args = ap.parse_args(argv)

    rep = check_freshness(args.vipdoc_dir, cutoff_hhmm=args.cutoff)
    if args.as_json:
        print(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(rep.badge())
    return rep.exit_code


if __name__ == "__main__":
    sys.exit(main())
