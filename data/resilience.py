#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数据源韧性辅助：源级短失败冷却 + 整链时间片预算（纯标准库、线程安全）。

要解决的是**雪崩**，不是「加个 try/except」：

* 多源容灾链（TDX → 腾讯 → 新浪）里某一源挂起时，每一跳都要从头死等自己的
  timeout，整链没有总预算；更糟的是几秒后下一次调用仍然从同一源重新死等——
  已知挂掉的源被反复撞墙。
* 有些 HTTP 行情接口遇到反爬挑战页会退避 `time.sleep(30) × 2`，一批并发线程
  全卡在同一个挑战页上干睡一分钟，足够把分钟级的实盘窗口拖爆。

四个部件：

* `SourceCircuit` —— 进程内内存态，按源名记「冷却截止时间」。普通超时/连接失败冷却
  5 秒（短 TTL，只是快速跳过**已知此刻**挂起的源，不永久封杀）；命中限流/挑战特征
  冷却 20 秒并立刻快切下一源；成功一次即清零。
* `ChainBudget` —— 基于 `time.monotonic()` 的整链预算，按剩余时间动态分配每一跳的
  timeout（`min(source_cap, remaining)`），预算耗尽就止损返回已取结果，不再死等后续源。
* `TokenBucket` —— 取数限速：按 qps 补充令牌，突发耗尽后可阻塞等待或快速失败；
  `clock` / `sleep` 可注入，单测零真实等待。
* `FailClosedGate` —— 一轮批量取数的 Fail-Closed 判定：零样本保守熔断，失败率达标
  熔断；`enabled=False` 可一键旁路。

四者都不碰任何业务判定：策略、闸门、仓位、撮合一律不受影响。
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass

__all__ = [
    "SourceCircuit",
    "ChainBudget",
    "TokenBucket",
    "FailClosedGate",
    "FailClosedDecision",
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


@dataclass(frozen=True)
class FailClosedDecision:
    """一轮取数的 Fail-Closed 判定结果（不可变，便于日志与测试直接断言）。

    `reason` 取值：`disabled` / `no_samples` / `insufficient_samples` /
    `failure_rate` / `ok`。
    """

    tripped: bool
    failure_rate: float
    reason: str


class TokenBucket:
    """标准令牌桶（线程安全，clock / sleep 可注入）。

    * 初始满桶，允许一次突发消费；补充速率 `qps` 令牌/秒，上限 `capacity`。
    * `burst=None` 时容量取 `max(1.0, qps)`：qps<1 也能取到单个令牌；显式指定
      的 `burst` 必须 > 0。
    * `try_acquire()` 永远不等待；`acquire(blocking=True)` 只睡「缺口 / qps」秒，
      醒来在锁内重新判定，多等待者不会超发。
    * 时钟倒退不补令牌（防止注入时钟跳变凭空造出额度）。
    """

    def __init__(
        self,
        qps: float,
        burst: float | None = None,
        *,
        clock=time.monotonic,
        sleep=time.sleep,
    ) -> None:
        rate = float(qps)
        if not math.isfinite(rate) or rate <= 0:
            raise ValueError("qps must be a finite positive number")
        capacity = max(1.0, rate) if burst is None else float(burst)
        if not math.isfinite(capacity) or capacity <= 0:
            raise ValueError("burst must be a finite positive number")
        self.qps = rate
        self.capacity = capacity
        self._clock = clock
        self._sleep = sleep
        self._tokens = capacity
        self._last = float(clock())
        self._lock = threading.Lock()

    def _validate(self, tokens: float) -> None:
        want = float(tokens)
        if not math.isfinite(want) or want <= 0:
            raise ValueError("tokens must be a finite positive number")
        if want > self.capacity:
            raise ValueError("tokens exceeds bucket capacity")

    def _refill_locked(self, now: float) -> None:
        if now > self._last:
            self._tokens = min(
                self.capacity, self._tokens + (now - self._last) * self.qps
            )
            self._last = now

    def try_acquire(self, tokens: float = 1.0) -> bool:
        """非阻塞取令牌；不足立即返回 False，不调用 `sleep`。"""
        self._validate(tokens)
        with self._lock:
            self._refill_locked(float(self._clock()))
            if self._tokens >= tokens:
                self._tokens -= tokens
                return True
            return False

    def acquire(self, tokens: float = 1.0, blocking: bool = True) -> bool:
        """取令牌；`blocking=False` 等价于 `try_acquire`。"""
        self._validate(tokens)
        while True:
            with self._lock:
                self._refill_locked(float(self._clock()))
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return True
                if not blocking:
                    return False
                wait = (tokens - self._tokens) / self.qps
            # 睡在锁外：别的线程仍可取走令牌，醒来重新判定，不会超发。
            self._sleep(wait)


class FailClosedGate:
    """按一轮批量取数的成败比决定是否 Fail-Closed（纯状态，不落盘）。

    判定顺序（保守优先）：

    1. `enabled=False` → 恒不熔断（`reason=disabled`）；
    2. `ok + failed == 0` → 熔断（`no_samples`）：零行情不可做决策；
    3. 样本数 < `min_samples` → 不熔断（`insufficient_samples`），不下结论；
    4. `failed / (ok + failed) >= fail_ratio` → 熔断（`failure_rate`，含恰好等于）；
    5. 否则放行（`ok`）。

    `failure_rate` 始终按实际样本计算；零样本时记为 1.0（保守占位值）。
    """

    def __init__(
        self,
        fail_ratio: float = 0.5,
        min_samples: int = 1,
        enabled: bool = True,
    ) -> None:
        ratio = float(fail_ratio)
        if not math.isfinite(ratio) or not (0 < ratio <= 1):
            raise ValueError("fail_ratio must be in (0, 1]")
        samples = int(min_samples)
        if samples < 0:
            raise ValueError("min_samples must be >= 0")
        self.fail_ratio = ratio
        self.min_samples = samples
        self.enabled = bool(enabled)

    def evaluate(self, ok: int, failed: int) -> FailClosedDecision:
        successes = int(ok)
        failures = int(failed)
        if successes < 0 or failures < 0:
            raise ValueError("ok / failed must be >= 0")
        total = successes + failures
        rate = 1.0 if total == 0 else failures / total
        if not self.enabled:
            return FailClosedDecision(False, rate, "disabled")
        if total == 0:
            return FailClosedDecision(True, rate, "no_samples")
        if total < self.min_samples:
            return FailClosedDecision(False, rate, "insufficient_samples")
        if rate >= self.fail_ratio:
            return FailClosedDecision(True, rate, "failure_rate")
        return FailClosedDecision(False, rate, "ok")


# 进程级共享实例：不同取数模块可各自持有自己的实例（源名集合不同），
# 这里留一个默认实例给临时脚本用，避免各处 new 一个导致状态不共享。
CIRCUIT = SourceCircuit()
