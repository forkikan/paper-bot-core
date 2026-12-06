"""可靠通知出口：退避重试 + 有界 pending 补发队列。

为什么需要它：`guard_once` / `health_check` 这类旁路脚本跑在 cron 里，通知失败时
没人会重试——告警就这样静默丢了。本模块把「失败先落盘、下次优先补发」做成可复用
原语，同时明确 *跨日不补发*：昨天没发出去的交易卡，今天再发只会误导人。

约定：

* `send_fn(text)` 返回 `{"ok": True}` / `True` 视为成功；返回假值或抛异常视为失败。
* 退避序列 `backoffs=(1.0, 2.0)` 表示最多 3 次尝试（首试 + 2 次退避重试）。
* 重试耗尽后入队；队列超过 `max_pending` 丢最旧的一条，累计丢弃数记在 `dropped`。
* 每次 `send()` / `flush_pending()` 都先补发当日 pending；状态里的日期与 `date_fn()`
  不一致时直接清空旧队列（计数保留），不补发隔日消息。
* 状态文件通过 `core.atomic_io.atomic_write_json` 落盘；本模块不读环境变量、不联网。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Callable

from core.atomic_io import atomic_write_json

__all__ = ["ReliableSender"]


def _default_date() -> str:
    return time.strftime("%Y%m%d")


class ReliableSender:
    """带退避重试与当日补发队列的通知发送器（线程安全）。"""

    def __init__(
        self,
        send_fn: Callable[[str], Any],
        state_path: Path | str,
        *,
        max_pending: int = 20,
        backoffs: tuple[float, ...] = (1.0, 2.0),
        sleep_fn: Callable[[float], Any] = time.sleep,
        date_fn: Callable[[], str] | None = None,
    ) -> None:
        cap = int(max_pending)
        if cap < 1:
            raise ValueError("max_pending must be >= 1")
        waits = tuple(float(x) for x in backoffs)
        if any(x < 0 for x in waits):
            raise ValueError("backoffs must be non-negative")
        self.send_fn = send_fn
        self.state_path = Path(state_path)
        self.max_pending = cap
        self.backoffs = waits
        self._sleep_fn = sleep_fn
        self._date_fn = date_fn or _default_date
        self._lock = threading.RLock()

    # ------------------------------------------------------------ 状态

    def _load(self) -> dict:
        today = str(self._date_fn())
        raw: dict = {}
        try:
            loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw = loaded
        except (OSError, ValueError, TypeError):
            pass  # 损坏 / 缺失都当作空队列，通知旁路不能因此挂掉
        try:
            dropped = int(raw.get("dropped") or 0)
        except (TypeError, ValueError):
            dropped = 0
        pending = raw.get("pending")
        pending = [str(x) for x in pending] if isinstance(pending, list) else []
        old_date = str(raw.get("date") or "")
        # 文件不存在 / 损坏不算跨日：本来就没有旧队列可清，不必写状态文件。
        stale = bool(old_date) and old_date != today
        return {
            "date": today,
            "pending": [] if stale else pending,
            "dropped": dropped,
            "stale": stale,
        }

    def _save(self, state: dict) -> None:
        atomic_write_json(
            self.state_path,
            {
                "date": state["date"],
                "pending": list(state["pending"]),
                "dropped": int(state["dropped"]),
            },
        )

    def _enqueue(self, state: dict, text: str) -> int:
        state["pending"].append(text)
        evicted = 0
        while len(state["pending"]) > self.max_pending:
            state["pending"].pop(0)
            state["dropped"] += 1
            evicted += 1
        return evicted

    # ------------------------------------------------------------ 发送

    @staticmethod
    def _is_ok(result: Any) -> bool:
        if isinstance(result, dict):
            return bool(result.get("ok"))
        return bool(result)

    def _deliver(self, text: str) -> tuple[bool, int]:
        attempts = 0
        for delay in (0.0,) + self.backoffs:
            if delay:
                self._sleep_fn(delay)
            attempts += 1
            try:
                result = self.send_fn(text)
            except Exception:  # noqa: BLE001 —— 发送器异常等同于一次失败
                result = None
            if self._is_ok(result):
                return True, attempts
        return False, attempts

    def _flush_locked(self, state: dict) -> dict:
        delivered = 0
        failed = 0
        remaining: list[str] = []
        for text in state["pending"]:
            ok, _ = self._deliver(text)
            if ok:
                delivered += 1
            else:
                failed += 1
                remaining.append(text)
        state["pending"] = remaining
        return {"delivered": delivered, "failed": failed, "changed": delivered > 0 or state["stale"]}

    # ------------------------------------------------------------ 对外

    def flush_pending(self) -> dict:
        """补发当日未发队列；返回 `{"ok", "delivered", "failed", "remaining"}`。"""
        with self._lock:
            state = self._load()
            out = self._flush_locked(state)
            if out["changed"]:
                self._save(state)
            return {
                "ok": out["failed"] == 0,
                "delivered": out["delivered"],
                "failed": out["failed"],
                "remaining": len(state["pending"]),
            }

    def send(self, text: str) -> dict:
        """先补发当日 pending，再发新消息；失败则入队。"""
        with self._lock:
            state = self._load()
            flushed = self._flush_locked(state)
            ok, attempts = self._deliver(text)
            if ok:
                if flushed["changed"]:
                    self._save(state)
                return {
                    "ok": True,
                    "attempts": attempts,
                    "flushed": flushed["delivered"],
                    "queued": False,
                    "pending": len(state["pending"]),
                    "evicted": 0,
                }
            evicted = self._enqueue(state, text)
            self._save(state)
            return {
                "ok": False,
                "attempts": attempts,
                "flushed": flushed["delivered"],
                "queued": True,
                "pending": len(state["pending"]),
                "evicted": evicted,
            }
