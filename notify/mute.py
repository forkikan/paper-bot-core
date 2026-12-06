"""告警降噪状态机：按时间段静音「外围运维告警」，交易信号永不静音。

设计要点：

* 静音是**运维降噪**，不是交易闸门。`should_deliver("trade")` 是硬不变量：
  无论当前是否静音、状态文件是否被篡改，交易信号一律放行。被静音压掉的只应是
  `ops` / `health` / `guard` 这类旁路告警。
* 所有接口都接受 `now: datetime | None`，测试可以完全确定性，不依赖墙钟。
* 状态文件通过 `core.atomic_io.atomic_write_json` 落盘；损坏 / 缺文件一律退化成
  「未静音」——降噪失效最多多几条告警，静音误生效却会藏起真故障。
* 单次静音上限 12 小时：避免有人写 `48h` 后忘了自己静音过，第二天故障没人知道。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path

import config
from core.atomic_io import atomic_write_json

__all__ = [
    "MAX_SECS",
    "parse_spec",
    "set_mute",
    "is_muted",
    "remaining_text",
    "status",
    "should_deliver",
]

MAX_SECS = 12 * 3600

_CANCEL_WORDS = frozenset({"off", "0", "reset", "取消", "关闭", "恢复"})
_UNITS = {"s": 1, "m": 60, "h": 3600}
_TOKEN = re.compile(r"(\d+)\s*([smh])")
_FULL = re.compile(r"(?:\d+\s*[smh]\s*)+")


def _now(now: datetime | None) -> datetime:
    return now if now is not None else datetime.now()


def _path(state_path: Path | str | None) -> Path:
    if state_path is not None:
        return Path(state_path)
    return Path(config.DATA_DIR) / "live" / "mute_until.json"


def parse_spec(spec: str, *, now: datetime | None = None) -> datetime | None:
    """`"30m"` / `"2h"` / `"1h30m"` / `"60s"` → 截止时间；取消词或非法值 → None。

    超过 `MAX_SECS` 截断到 12 小时，而不是拒绝——宁可少静音，不可静音过头。
    """
    text = str(spec or "").strip().lower()
    if text in _CANCEL_WORDS:
        return None
    if not _FULL.fullmatch(text):
        return None
    parts = _TOKEN.findall(text)
    if not parts:
        return None
    seconds = sum(int(n) * _UNITS[unit] for n, unit in parts)
    if seconds <= 0:
        return None
    return _now(now) + timedelta(seconds=min(seconds, MAX_SECS))


def _load(state_path: Path | str | None) -> tuple[datetime | None, str]:
    try:
        raw = json.loads(_path(state_path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None, ""
    if not isinstance(raw, dict):
        return None, ""
    value = raw.get("until")
    if not isinstance(value, str) or not value:
        return None, ""
    try:
        return datetime.fromisoformat(value), str(raw.get("set_by") or "")
    except ValueError:
        return None, ""


def _active(until: datetime | None, now: datetime) -> bool:
    if until is None:
        return False
    try:
        return until > now
    except TypeError:      # 有/无时区的 naive-aware 比较，保守当作未静音
        return False


def _human(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours and minutes:
        return f"{hours}小时{minutes}分"
    if hours:
        return f"{hours}小时"
    if minutes and secs:
        return f"{minutes}分{secs}秒"
    if minutes:
        return f"{minutes}分"
    return f"{secs}秒"


def set_mute(
    spec: str,
    *,
    now: datetime | None = None,
    set_by: str = "",
    state_path: Path | str | None = None,
) -> str:
    """设置 / 取消静音，返回一句可直接给人看的确认文本。"""
    at = _now(now)
    until = parse_spec(spec, now=at)
    atomic_write_json(
        _path(state_path),
        {"until": until.isoformat(timespec="seconds") if until else None, "set_by": str(set_by)},
    )
    if until is None:
        return "已取消静音"
    return f"已静音至 {until.strftime('%Y-%m-%d %H:%M:%S')}"


def is_muted(*, now: datetime | None = None, state_path: Path | str | None = None) -> bool:
    at = _now(now)
    until, _ = _load(state_path)
    return _active(until, at)


def remaining_text(*, now: datetime | None = None, state_path: Path | str | None = None) -> str:
    at = _now(now)
    until, _ = _load(state_path)
    if not _active(until, at):
        return "未静音"
    return f"剩余 {_human((until - at).total_seconds())}"


def status(*, now: datetime | None = None, state_path: Path | str | None = None) -> str:
    at = _now(now)
    until, by = _load(state_path)
    if not _active(until, at):
        return "未静音"
    head = f"静音中（{remaining_text(now=at, state_path=state_path)}）"
    return f"{head} by {by}" if by else head


def should_deliver(
    category: str,
    *,
    now: datetime | None = None,
    state_path: Path | str | None = None,
) -> bool:
    """交易信号恒放行；其余类别在静音期内压制。"""
    if category == "trade":
        return True
    return not is_muted(now=now, state_path=state_path)
