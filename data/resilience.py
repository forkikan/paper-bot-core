#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数据源韧性辅助：源级短失败冷却 + 整链时间片预算（纯标准库、线程安全）。

要解决的是**雪崩**，不是「加个 try/except」：

* 多源容灾链（TDX → 腾讯 → 新浪）里某一源挂起时，每一跳都要从头死等自己的
  timeout，整链没有总预算；更糟的是几秒后下一次调用仍然从同一源重新死等——
  已知挂掉的源被反复撞墙。
* 有些 HTTP 行情接口遇到反爬挑战页会退避 `time.sleep(30) × 2`，一批并发线程
  全卡在同一个挑战页上干睡一分钟，足够把分钟级的实盘窗口拖爆。

两个部件：

* `SourceCircuit` —— 进程内内存态，按源名记「冷却截止时间」。普通超时/连接失败冷却
  5 秒（短 TTL，只是快速跳过**已知此刻**挂起的源，不永久封杀）；命中限流/挑战特征
  冷却 20 秒并立刻快切下一源；成功一次即清零。
* `ChainBudget` —— 基于 `time.monotonic()` 的整链预算，按剩余时间动态分配每一跳的
  timeout（`min(source_cap, remaining)`），预算耗尽就止损返回已取结果，不再死等后续源。

两者都不碰任何业务判定：策略、闸门、仓位、撮合一律不受影响。
"""

from __future__ import annotations

import threading
import time

__all__ = [
    "SourceCircuit",
    "ChainBudget",
    "SourceRateLimited",
    "is_rate_limited",
    "RATE_LIMIT_COOLDOWN",
    "SHORT_COOLDOWN",
    "CIRCUIT",
]

# 冷却时长（秒）。短 TTL 的意义：挂起源只是「此刻」挂，几秒后该再给一次机会；
# 永久封杀会在源恢复后仍然全程绕开，反而降低可用性。
SHORT_COOLDOWN = 5.0
RATE_LIMIT_COOLDOWN = 20.0

# 限流 / 反爬挑战特征。命中任一条即判定「不是网络慢，是被拒了」，立刻快切下一源。
# 全部小写：匹配时 body / 异常消息统一 `lower()` 后再比，避免大小写把特征漏掉
# （"<!DOCTYPE" 曾因大小写不匹配而永远命中不了）。
_RATE_LIMIT_MARKERS = (
    "-400016",          # 腾讯「请求过于频繁」
    "<!doctype",        # 挑战页 / 错误页冒充 JSON
    "window.btoa",      # 腾讯挑战页的混淆入口
    "challenged",
    "too many requests",
    "rate limit",
    "forbidden",
)
_RATE_LIMIT_STATUS = frozenset({403, 429, 456, 503})


class SourceRateLimited(RuntimeError):
    """数据源返回限流/挑战页。带上源名，便于调用方记冷却。"""

    def __init__(self, source: str, detail: str = "") -> None:
        self.source = source
        self.detail = detail
        super().__init__(f"{source} rate-limited" + (f": {detail}" if detail else ""))


def is_rate_limited(status_code: int | None = None, body: str = "", exc: BaseException | None = None) -> bool:
    """判断一次失败是否属于「限流/挑战」而非「网络慢」。

    三类证据任一条成立即可：HTTP 状态码、响应体特征、异常自身携带的信息。
    """
    if status_code is not None and int(status_code) in _RATE_LIMIT_STATUS:
        return True
    if isinstance(exc, SourceRateLimited):
        return True
    low = (body or "").lower()
    if low:
        for mk in _RATE_LIMIT_MARKERS:
            if mk in low:
                return True
    if exc is not None:
        code = getattr(exc, "code", None)
        if code is not None and int(code) in _RATE_LIMIT_STATUS:
            return True
        msg = str(exc).lower()
        for mk in _RATE_LIMIT_MARKERS:
            if mk in msg:
                return True
    return False


class SourceCircuit:
    """源级短失败冷却（线程安全，进程内内存态，不落盘）。

    语义刻意保守：
    * 冷却只影响**顺序偏好**，不硬性禁止——`order()` 会把冷却中的源排到最后；
    * 全部源都在冷却时**兜底放行**最早到期的那一个，避免全盲（宁可撞一次墙，不可完全
      不取数）。
    """

    def __init__(self, short: float = SHORT_COOLDOWN, limited: float = RATE_LIMIT_COOLDOWN,
                 clock=time.monotonic) -> None:
        self.short = float(short)
        self.limited = float(limited)
        self._clock = clock
        self._until: dict[str, float] = {}
        self._lock = threading.Lock()

    # -- 状态查询 ------------------------------------------------------
    def remaining(self, source: str) -> float:
        """该源还要冷却多少秒（<=0 表示可用）。"""
        with self._lock:
            until = self._until.get(source, 0.0)
            return max(0.0, until - self._clock())

    def cooling(self, source: str) -> bool:
        return self.remaining(source) > 0.0

    def snapshot(self) -> dict[str, float]:
        """{源: 剩余冷却秒}，只含仍在冷却的源（诊断/日志用）。"""
        with self._lock:
            now = self._clock()
            return {k: round(v - now, 2) for k, v in self._until.items() if v > now}

    # -- 状态变更 ------------------------------------------------------
    def note_failure(self, source: str, *, rate_limited: bool = False) -> float:
        """记一次失败，返回本次冷却秒数。"""
        ttl = self.limited if rate_limited else self.short
        with self._lock:
            self._until[source] = self._clock() + ttl
        return ttl

    def note_success(self, source: str) -> None:
        """成功一次即清零——源恢复后立刻回到首选位。"""
        with self._lock:
            self._until.pop(source, None)

    def clear(self) -> None:
        with self._lock:
            self._until.clear()

    # -- 排序 ----------------------------------------------------------
    def order(self, sources: list[str]) -> list[str]:
        """按「可用优先、冷却中最先到期优先」排序；全冷却时仍返回全部（兜底放行）。"""
        with self._lock:
            now = self._clock()
            items = [(self._until.get(s, 0.0), i, s) for i, s in enumerate(sources)]
        # 未冷却的 until<=now，按 (是否冷却, 到期时间, 原始顺序) 排
        items.sort(key=lambda x: (0 if x[0] <= now else 1, x[0], x[1]))
        return [s for _, _, s in items]

    def pick(self, sources: list[str]) -> str | None:
        """下一个该试的源：优先未冷却的；全冷却时返回最早到期的那个（兜底）。"""
        ordered = self.order(sources)
        return ordered[0] if ordered else None


class ChainBudget:
    """整链时间片预算。`remaining()` 随墙钟递减，`slice()` 给每一跳分配 timeout。

    用法::

        budget = ChainBudget(10.0)
        for src in circuit.order(["tdx", "tencent", "sina"]):
            tmo = budget.slice(cap=6.0)
            if tmo <= 0:
                break                      # 预算耗尽，止损返回已取到的结果
            ...
    """

    def __init__(self, total: float = 10.0, *, clock=time.monotonic) -> None:
        self.total = max(0.0, float(total))
        self._clock = clock
        self._start = clock()

    def elapsed(self) -> float:
        return self._clock() - self._start

    def remaining(self) -> float:
        return max(0.0, self.total - self.elapsed())

    def exhausted(self) -> bool:
        return self.remaining() <= 0.0

    def slice(self, cap: float, *, floor: float = 0.0) -> float:
        """本跳可用的 timeout：`min(cap, 剩余预算)`；不足 `floor` 返回 0（表示别试了）。"""
        rem = self.remaining()
        if rem <= 0.0 or rem < floor:
            return 0.0
        return min(float(cap), rem)


# 进程级共享实例：不同取数模块可各自持有自己的实例（源名集合不同），
# 这里留一个默认实例给临时脚本用，避免各处 new 一个导致状态不共享。
CIRCUIT = SourceCircuit()
