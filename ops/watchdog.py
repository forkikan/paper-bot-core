"""进度看门狗与外部死人开关心跳。

补齐定时任务的最后两类监控盲区：

1. **进度看门狗（Progress Watchdog）**：进程存活、cron 退出码为 0、日志照常写入，
   但状态文件里的进度刻度（如 `last_cutoff`）停滞不前。只做只读比对（不修改业务状态），
   滞后超过 `max_lag` 才告警，并按日去重。
2. **外部死人开关心跳（Dead-man's-switch Heartbeat）**：整机断网、断电或 cron 停摆时，
   本机自检与告警脚本根本不会执行。任务在关键节点向外部 Healthchecks 兼容端点打点
   （`ok` / `start` / `fail`）；未配置 URL 时静默跳过，网络异常绝不反拖主流程。

用法（命令行默认只读、默认离线）：

    python3 -m ops.watchdog --state runtime/state/runner_state.json --hhmm 1030 --dry-run
    python3 -m ops.watchdog --state runtime/state/runner_state.json --json

退出码：0 = 正常或跳过；1 = 进度滞后/异常（需关注）；2 = 参数或脚本错误。
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import sys
from typing import Any, Callable, Sequence
import urllib.request

from core.atomic_io import atomic_write_text

try:
    import fcntl
except ImportError:  # pragma: no cover —— 非 POSIX 平台降级
    fcntl = None  # type: ignore[assignment]

__all__ = [
    "DEFAULT_M15_SLOTS",
    "WatchdogResult",
    "last_expected_slot",
    "is_lock_held",
    "check_progress",
    "run_watchdog",
    "ping_heartbeat",
]

# A 股标准 15 分钟收线刻度（09:45–11:30, 13:15–15:00），供默认场景复用；
# 调用方可传入任意有序刻度表（小时级、日级或自定义检查点）。
DEFAULT_M15_SLOTS: tuple[str, ...] = (
    "0945", "1000", "1015", "1030", "1045", "1100", "1115", "1130",
    "1315", "1330", "1345", "1400", "1415", "1430", "1445", "1500",
)

_HEARTBEAT_SUFFIX = {
    "ok": "",
    "start": "/start",
    "fail": "/fail",
}


@dataclass(frozen=True)
class WatchdogResult:
    """单次进度巡检结论。"""

    verdict: str          # "ok" | "skip" | "alert"
    reason: str           # 机器可读原因码
    detail: str           # 人类可读说明
    lag: int | None = None
    expected: str | None = None
    actual: str | None = None


def last_expected_slot(current: str, slots: Sequence[str] = DEFAULT_M15_SLOTS) -> str | None:
    """返回刻度表中不晚于 `current` 的最后一个刻度；早于首刻度返回 None。"""
    latest: str | None = None
    for slot in slots:
        if slot <= current:
            latest = slot
        else:
            break
    return latest


def is_lock_held(lock_path: Path | str | None) -> bool:
    """非阻塞探测互斥锁是否正被主任务持有。

    只对已存在的锁文件执行 `flock`（不使用 `O_CREAT`），避免看门狗向运行目录凭空建文件。
    """
    if lock_path is None or fcntl is None:
        return False
    path = Path(lock_path)
    try:
        fd = os.open(str(path), os.O_RDWR)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _read_state(state_path: Path) -> dict[str, Any] | None:
    """只读解析状态文件；不存在或损坏返回 None，绝不重建或覆盖。"""
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return raw if isinstance(raw, dict) else None


def check_progress(
    state_path: Path | str,
    *,
    today: str,
    expected_slot: str | None,
    slots: Sequence[str] = DEFAULT_M15_SLOTS,
    max_lag: int = 1,
    lock_path: Path | str | None = None,
    date_key: str = "date",
    slot_key: str = "last_cutoff",
) -> WatchdogResult:
    """纯只读进度判定。返回 `WatchdogResult`，不发告警、不写任何文件。"""
    if max_lag < 0:
        raise ValueError("max_lag must be >= 0")
    if expected_slot is None:
        return WatchdogResult("skip", "before_first_slot", "尚未到达首个应推进刻度")
    if is_lock_held(lock_path):
        return WatchdogResult(
            "skip",
            "in_flight",
            "主任务正在运行（锁文件被持有），本轮跳过判定",
            expected=expected_slot,
        )

    state = _read_state(Path(state_path))
    if state is None:
        return WatchdogResult(
            "alert",
            "missing_state",
            f"状态文件缺失或损坏：{state_path}",
            expected=expected_slot,
        )

    state_date = state.get(date_key)
    if state_date != today:
        return WatchdogResult(
            "alert",
            "stale_date",
            f"状态日期 {state_date!r} ≠ 今日 {today!r}（日切未发生）",
            expected=expected_slot,
        )

    actual = state.get(slot_key)
    if not actual:
        return WatchdogResult(
            "alert",
            "empty_progress",
            f"{slot_key} 为空（应推进至 {expected_slot}）",
            expected=expected_slot,
        )

    actual_str = str(actual)
    slot_list = list(slots)
    if expected_slot not in slot_list or actual_str not in slot_list:
        return WatchdogResult(
            "alert",
            "unknown_slot",
            f"无法在刻度表中定位进度（actual={actual_str!r} expected={expected_slot!r}）",
            expected=expected_slot,
            actual=actual_str,
        )

    lag = slot_list.index(expected_slot) - slot_list.index(actual_str)
    if lag > max_lag:
        return WatchdogResult(
            "alert",
            "lag_exceeded",
            f"进度滞后 {lag} 格（当前 {actual_str}，应到 {expected_slot}，阈值 >{max_lag}）",
            lag=lag,
            expected=expected_slot,
            actual=actual_str,
        )

    return WatchdogResult(
        "ok",
        "ok",
        f"进度正常（当前 {actual_str}，应到 {expected_slot}，滞后 {lag} 格）",
        lag=lag,
        expected=expected_slot,
        actual=actual_str,
    )


def _alerted_today(mark_path: Path, today: str) -> bool:
    try:
        return mark_path.read_text(encoding="utf-8").strip() == today
    except OSError:
        return False


def run_watchdog(
    state_path: Path | str,
    *,
    today: str,
    expected_slot: str | None,
    slots: Sequence[str] = DEFAULT_M15_SLOTS,
    max_lag: int = 1,
    lock_path: Path | str | None = None,
    mark_path: Path | str | None = None,
    alert_fn: Callable[[WatchdogResult], Any] | None = None,
    dry_run: bool = False,
) -> tuple[WatchdogResult, bool]:
    """执行一次进度巡检并按日去重触发告警回调。

    返回 `(result, alerted)`：`alerted` 仅在本次实际调用了 `alert_fn` 时为 True。
    当日重复命中时仍返回 `verdict="alert"`（保持退出码语义不变），但不再重复推送。
    """
    result = check_progress(
        state_path,
        today=today,
        expected_slot=expected_slot,
        slots=slots,
        max_lag=max_lag,
        lock_path=lock_path,
    )
    if result.verdict != "alert" or dry_run:
        return result, False

    mark = Path(mark_path) if mark_path is not None else None
    if mark is not None and _alerted_today(mark, today):
        return result, False

    alerted = False
    if alert_fn is not None:
        try:
            alert_fn(result)
            alerted = True
        except Exception as exc:  # noqa: BLE001 —— 告警出口失败不得覆盖巡检结论
            print(f"[watchdog] alert_fn failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)

    if mark is not None:
        try:
            atomic_write_text(mark, today + "\n")
        except OSError as exc:  # 去重标记写失败比漏报轻，记日志后继续返回 alert
            print(f"[watchdog] mark write failed: {exc}", file=sys.stderr, flush=True)

    return result, alerted


def ping_heartbeat(
    url: str | None,
    *,
    kind: str = "ok",
    timeout: float = 5.0,
    opener: Callable[..., Any] | None = None,
) -> bool:
    """向 Healthchecks 兼容的外部死人开关端点发送心跳。

    * `url` 为空时直接返回 False（离线默认行为，不联网）；
    * `kind` 支持 `"ok"` / `"start"` / `"fail"`；
    * 网络超时、DNS 失败或非 2xx 均吞错返回 False，绝不阻断主业务流程。
    """
    if kind not in _HEARTBEAT_SUFFIX:
        raise ValueError(f"unsupported heartbeat kind: {kind!r}")
    base = (url or "").strip().rstrip("/")
    if not base:
        return False
    target = base + _HEARTBEAT_SUFFIX[kind]
    open_fn = opener or urllib.request.urlopen
    req = urllib.request.Request(target, headers={"User-Agent": "paper-bot-core/watchdog"})
    try:
        with open_fn(req, timeout=float(timeout)) as resp:
            status = getattr(resp, "status", 200)
            return 200 <= int(status) < 300
    except Exception as exc:  # noqa: BLE001 —— 心跳旁路失败不得反拖主任务
        print(f"[heartbeat] ping {kind} failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return False


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="进度看门狗与外部死人开关心跳")
    p.add_argument("--state", type=Path, required=True, help="主任务状态 JSON 路径")
    p.add_argument("--lock", type=Path, default=None, help="主任务互斥锁路径（持锁时跳过）")
    p.add_argument("--mark", type=Path, default=None, help="当日告警去重标记路径")
    p.add_argument("--today", default="", help="业务日期 YYYYMMDD（默认当日）")
    p.add_argument("--hhmm", default="", help="当前时刻 HHMM（默认当前时间）")
    p.add_argument("--max-lag", type=int, default=1, help="允许滞后格数（默认 1，超过即告警）")
    p.add_argument("--dry-run", action="store_true", help="只判定，不写去重标记")
    p.add_argument("--json", action="store_true", dest="as_json", help="JSON 格式输出")
    p.add_argument("--quiet", action="store_true", help="正常或跳过时不输出")
    p.add_argument("--heartbeat-url", default="", help="可选外部心跳 URL（显式传入才联网）")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    now = datetime.now()
    today = args.today or now.strftime("%Y%m%d")
    hhmm = args.hhmm or now.strftime("%H%M")
    expected = last_expected_slot(hhmm, DEFAULT_M15_SLOTS)

    result, alerted = run_watchdog(
        args.state,
        today=today,
        expected_slot=expected,
        slots=DEFAULT_M15_SLOTS,
        max_lag=args.max_lag,
        lock_path=args.lock,
        mark_path=args.mark,
        dry_run=args.dry_run,
    )

    if args.heartbeat_url and not args.dry_run:
        hb_kind = "fail" if result.verdict == "alert" else "ok"
        ping_heartbeat(args.heartbeat_url, kind=hb_kind)

    if args.as_json:
        payload = asdict(result)
        payload["today"] = today
        payload["hhmm"] = hhmm
        payload["alerted"] = alerted
        print(json.dumps(payload, ensure_ascii=False))
    elif result.verdict == "alert" or not args.quiet:
        print(f"[watchdog] {result.verdict.upper()} ({result.reason}) {today} {hhmm}: {result.detail}")

    return 1 if result.verdict == "alert" else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException as exc:
        print(f"[watchdog] ERROR {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        sys.exit(2)
