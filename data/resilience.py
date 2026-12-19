#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数据源韧性辅助：源级短失败冷却 + 整链时间片预算（纯标准库、线程安全）。

要解决的是**雪崩**，不是「加个 try/except」：

* 多源容灾链（TDX → 腾讯 → 新浪）里某一源挂起时，每一跳都要从头死等自己的
  timeout，整链没有总预算；更糟的是几秒后下一次调用仍然从同一源重新死等——
  已知挂掉的源被反复撞墙。
* 有些 HTTP 行情接口遇到反爬挑战页会退避 `time.sleep(30) × 2`，一批并发线程
  全卡在同一个挑战页上干睡一分钟，足够把分钟级的实盘窗口拖爆。

五个部件：

* `SourceCircuit` —— 进程内内存态，按源名记「冷却截止时间」。普通超时/连接失败冷却
  5 秒（短 TTL，只是快速跳过**已知此刻**挂起的源，不永久封杀）；命中限流/挑战特征
  冷却 20 秒并立刻快切下一源；成功一次即清零。
* `SharedCircuit` —— **落盘**的跨进程熔断：多个入口（定时任务 / 补跑脚本 / 运维命令）
  共读一份状态，谁撞墙谁记账，别人就别再撞。按域名族聚合、单轮冷却、单日触发上限
  停调、次日指定时刻自动解除。
* `ChainBudget` —— 基于 `time.monotonic()` 的整链预算，按剩余时间动态分配每一跳的
  timeout（`min(source_cap, remaining)`），预算耗尽就止损返回已取结果，不再死等后续源。
* `TokenBucket` —— 取数限速：按 qps 补充令牌，突发耗尽后可阻塞等待或快速失败；
  `clock` / `sleep` 可注入，单测零真实等待。
* `FailClosedGate` —— 一轮批量取数的 Fail-Closed 判定：零样本保守熔断，失败率达标
  熔断；`enabled=False` 可一键旁路。

五者都不碰任何业务判定：策略、闸门、仓位、撮合一律不受影响。
"""

from __future__ import annotations

from datetime import datetime
import json
import math
from pathlib import Path
import re
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass

from core.atomic_io import atomic_write_json

__all__ = [
    "SourceCircuit",
    "SharedCircuit",
    "DomainFailover",
    "family_of",
    "ChainBudget",
    "TokenBucket",
    "FailClosedGate",
    "FailClosedDecision",
    "DataAudit",
    "SourceRateLimited",
    "is_rate_limited",
    "RATE_LIMIT_COOLDOWN",
    "SHORT_COOLDOWN",
    "SHARED_COOLDOWN",
    "SHARED_DAY_STOP_TRIPS",
    "SHARED_REOPEN_HHMM",
    "CIRCUIT",
]

# 冷却时长（秒）。短 TTL 的意义：挂起源只是「此刻」挂，几秒后该再给一次机会；
# 永久封杀会在源恢复后仍然全程绕开，反而降低可用性。
SHORT_COOLDOWN = 5.0
RATE_LIMIT_COOLDOWN = 20.0

# 跨进程共享熔断（SharedCircuit）默认参数：单轮冷却 60s、单日触发 2 次即当日停调、
# 次日 09:00 自动解除、域名族取最后两段（`a.b.example.com` → `example.com`）。
SHARED_COOLDOWN = 60.0
SHARED_DAY_STOP_TRIPS = 2
SHARED_REOPEN_HHMM = "09:00"
SHARED_FAMILY_DEPTH = 2
SHARED_STATE_NAME = "shared_circuit.json"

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
        s = float(short)
        lim = float(limited)
        if not math.isfinite(s) or s < 0:
            raise ValueError("short cooldown must be a finite non-negative number")
        if not math.isfinite(lim) or lim < 0:
            raise ValueError("limited cooldown must be a finite non-negative number")
        self.short = s
        self.limited = lim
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


def _hhmm_minutes(hhmm: str) -> int:
    """'09:00' / '0900' → 540（当日分钟数）。格式不对抛 ValueError。"""
    s = str(hhmm).strip().replace(":", "")
    if len(s) != 4 or not s.isdigit():
        raise ValueError(f"hhmm 必须是 4 位 HHMM：{hhmm!r}")
    h, m = int(s[:2]), int(s[2:])
    if h > 23 or m > 59:
        raise ValueError(f"hhmm 超出范围：{hhmm!r}")
    return h * 60 + m


def family_of(key: str, depth: int = SHARED_FAMILY_DEPTH) -> str:
    """把 URL / host / 资源键归一成「域名族」，默认取最后两段。

    `a.b.example.com` → `example.com`；`example.com` → `example.com`；
    纯 IP 与不带点的资源键（如 `tdx`）原样返回。

    目的是让「换个主机名重试」绕不开同一份熔断状态：同一出口的多个子域共享
    冷却与当日计数，而不是每个子域各记一份、各撞一次墙。
    """
    s = str(key or "").strip().lower()
    if not s:
        return ""
    if "://" in s:
        s = urllib.parse.urlparse(s).hostname or ""
    else:
        s = s.split("/", 1)[0]
        if s.count(":") == 1:          # host:port
            s = s.split(":", 1)[0]
    s = s.strip().strip(".")
    if not s:
        return ""
    if re.fullmatch(r"[0-9.]+", s) or ":" in s:      # IPv4 / IPv6 原样
        return s
    parts = [p for p in s.split(".") if p]
    if len(parts) <= depth:
        return ".".join(parts)
    return ".".join(parts[-depth:])


class SharedCircuit:
    """跨进程共享熔断：状态落盘，多个入口共读共写（纯标准库、时钟可注入）。

    与 `SourceCircuit` 的分工：

    * `SourceCircuit` 是**进程内内存态**，管「本进程这一轮别重复撞同一堵墙」，零 IO；
    * `SharedCircuit` 是**落盘共享态**，管「另一个进程刚撞过这堵墙，我这个进程也别去撞」。
      典型场景：定时任务、补跑脚本、运维命令三个入口同时取同一出口的数据——内存态
      各看各的，一个入口刚失败，另一个立刻又撞一次，出口侧看到的是成倍的无效请求。

    语义（一律保守优先）：

    * **按域名族聚合**：同一出口的多个子域共享一份状态（见 `family_of`），换子域绕不开；
    * **单轮冷却**：一次失败即冷却 `cooldown` 秒（默认 60s），期间所有进程都不再调；
    * **单日上限**：当日触发 >= `day_stop_trips` 次（默认 2）即当日停调，不再自动恢复；
    * **次日解除**：跨日后到 `reopen_hhmm`（默认 09:00）自动清零；在此之前沿用昨日状态，
      避免凌晨的定时任务在出口还没恢复时又去撞；
    * **成功即清零**：该族成功一次就删记录，立刻回到首选位。

    状态文件结构（`<DATA_DIR>/state/shared_circuit.json`）::

        {"families": {"example.com": {"date": "2026-12-09", "trips": 1,
                                      "until": 1796... , "reason": "...",
                                      "updated": "2026-12-09T18:30:00"}}}

    已知取舍：读-改-写不是事务，两个进程**同时** `record_failure` 时可能丢一次计数
    （写入本身是原子的，不会读到半截文件）。熔断偏保守是「少保护一次」，不是「多拦一次」，
    这个方向的误差可接受，故不为此引入跨进程锁。状态文件缺失 / 损坏一律按「未熔断」处理：
    宁可多试一次，也不要因为一个坏文件把取数通道整体关死。
    """

    def __init__(
        self,
        state_path: Path | str | None = None,
        *,
        cooldown: float = SHARED_COOLDOWN,
        day_stop_trips: int = SHARED_DAY_STOP_TRIPS,
        reopen_hhmm: str = SHARED_REOPEN_HHMM,
        family_depth: int = SHARED_FAMILY_DEPTH,
        clock=time.time,
    ) -> None:
        cd = float(cooldown)
        if not math.isfinite(cd) or cd <= 0:
            raise ValueError("cooldown must be a finite positive number")
        trips = int(day_stop_trips)
        if trips < 1:
            raise ValueError("day_stop_trips must be >= 1")
        depth = int(family_depth)
        if depth < 1:
            raise ValueError("family_depth must be >= 1")
        self.cooldown = cd
        self.day_stop_trips = trips
        self.reopen_hhmm = str(reopen_hhmm)
        self._reopen_min = _hhmm_minutes(self.reopen_hhmm)
        self.family_depth = depth
        self._clock = clock
        # 默认路径延迟到实例化时解析：本模块 import 时不做 IO、不读环境变量，
        # 所以 `import config`（它会读 .env）放在这里而不是文件顶部。
        if state_path is not None:
            self.path = Path(state_path)
        else:
            import config

            self.path = Path(config.DATA_DIR) / "state" / SHARED_STATE_NAME

    # -- 状态读写 ------------------------------------------------------
    def _load(self) -> dict:
        """读整份状态；缺失 / 损坏 / 结构不对一律当空（宁可多试一次）。"""
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return {}
        fams = raw.get("families") if isinstance(raw, dict) else None
        return fams if isinstance(fams, dict) else {}

    def _save(self, families: dict) -> None:
        """原子落盘。写不进去只告警不抛：熔断是辅助件，不能反拖取数主流程。"""
        try:
            atomic_write_json(self.path, {"families": families})
        except OSError as exc:
            print(f"[shared-circuit] 状态写失败 {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)

    @staticmethod
    def _blank() -> dict:
        return {"date": "", "trips": 0, "until": 0.0, "reason": "", "updated": ""}

    def _effective(self, rec, now: datetime) -> dict:
        """把原始记录折算成「此刻有效」的记录：跨日到解除时刻就清零，否则沿用昨日。"""
        out = self._blank()
        if not isinstance(rec, dict):
            return out
        out["date"] = str(rec.get("date") or "")
        try:
            out["trips"] = max(0, int(rec.get("trips") or 0))
            out["until"] = float(rec.get("until") or 0.0)
        except (TypeError, ValueError):
            return self._blank()
        out["reason"] = str(rec.get("reason") or "")
        out["updated"] = str(rec.get("updated") or "")
        if out["date"] == now.strftime("%Y-%m-%d"):
            return out
        if now.hour * 60 + now.minute >= self._reopen_min:
            return self._blank()
        return out          # 凌晨：沿用昨日状态，防出口没恢复时被反复撞

    def _now(self) -> tuple[float, datetime]:
        ts = float(self._clock())
        return ts, datetime.fromtimestamp(ts)

    # -- 对外接口 ------------------------------------------------------
    def family(self, key: str) -> str:
        return family_of(key, self.family_depth)

    def should_call(self, key: str) -> tuple[bool, str]:
        """现在能否请求该资源。返回 `(可调用, 原因)`；原因供调用方写降级日志。"""
        ts, now = self._now()
        fam = self.family(key)
        st = self._effective(self._load().get(fam), now)
        if st["trips"] >= self.day_stop_trips:
            return False, f"{fam} 当日已熔断 {st['trips']} 次，停调至次日 {self.reopen_hhmm}"
        if st["until"] > ts:
            return False, f"{fam} 熔断中，剩余 {int(st['until'] - ts)}s"
        return True, ""

    def record_failure(self, key: str, reason: str = "") -> dict:
        """记一次熔断（单轮重试全败时调一次）。同一秒内的重复失败只记一次。"""
        ts, now = self._now()
        fam = self.family(key)
        data = self._load()
        st = self._effective(data.get(fam), now)
        stamp = now.strftime("%Y-%m-%dT%H:%M:%S")
        if st["updated"] == stamp:          # 同一轮重试里的多次异常只算一次
            return st
        st["date"] = now.strftime("%Y-%m-%d")
        st["trips"] = int(st["trips"]) + 1
        st["until"] = ts + self.cooldown
        st["reason"] = str(reason or "")[:120]
        st["updated"] = stamp
        data[fam] = st
        self._save(data)
        return st

    def note_success(self, key: str) -> bool:
        """成功一次即清零该族，立刻回到首选位。返回是否真的清掉了记录。"""
        fam = self.family(key)
        data = self._load()
        if fam not in data:
            return False
        data.pop(fam, None)
        self._save(data)
        return True

    def clear(self) -> None:
        """清空全部族（运维手工解封 / 单测复位）。"""
        self._save({})

    def status(self, key: str) -> dict:
        """只读快照：族名、是否可调、原因、当日次数与解除时间。不写文件。"""
        ts, now = self._now()
        fam = self.family(key)
        st = self._effective(self._load().get(fam), now)
        ok, why = self.should_call(key)
        return {
            "family": fam,
            "callable": ok,
            "reason": why,
            "date": st["date"],
            "trips": st["trips"],
            "until": st["until"],
            "cooldown_left": max(0.0, round(st["until"] - ts, 1)),
        }

    def snapshot(self) -> dict[str, dict]:
        """全部族当前有效的 `{族: {trips, until, date, reason}}`，仅含还有效的记录。"""
        _, now = self._now()
        out = {}
        for fam, rec in self._load().items():
            st = self._effective(rec, now)
            if st["trips"] or st["until"] > now.timestamp():
                out[fam] = {
                    "trips": st["trips"],
                    "until": st["until"],
                    "date": st["date"],
                    "reason": st["reason"],
                }
        return out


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
        val = float(total)
        if not math.isfinite(val):
            raise ValueError("total budget must be finite")
        self.total = max(0.0, val)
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
        c = float(cap)
        fl = float(floor)
        if not math.isfinite(c) or not math.isfinite(fl):
            raise ValueError("cap and floor must be finite")
        if c <= 0.0:
            return 0.0
        rem = self.remaining()
        if rem <= 0.0 or rem < fl:
            return 0.0
        return min(c, rem)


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


@dataclass(frozen=True)
class DataAudit:
    """一轮批量取数的显式来源与覆盖率审计（不可变，便于落盘、推送徽章与门禁断言）。

    为什么独立建结构：防止「静默降级 + 半残数据继续出信号」。把实际命中的数据源、
    期望/成功/失败计数、覆盖率、是否降级以及 `FailClosedDecision` 绑定到同一份审计
    对象里，盘后复盘卡片、只读快照与健康巡检就能直接透传数据血缘。
    """

    trade_date: str
    primary_source: str
    actual_sources: tuple[str, ...]
    expected: int
    ok: int
    failed: int
    degraded: bool
    degrade_reason: str = ""
    fail_closed: FailClosedDecision | None = None
    elapsed_ms: float | None = None
    stale_count: int = 0

    @property
    def coverage_ratio(self) -> float:
        """覆盖率 `ok / expected`，范围 `[0.0, 1.0]`；`expected <= 0` 返回 `0.0`。"""
        if self.expected <= 0:
            return 0.0
        return min(1.0, max(0.0, self.ok / self.expected))

    @property
    def healthy(self) -> bool:
        """是否通过最低健康线：至少取到 1 条有效样本且未被 `FailClosedGate` 熔断。"""
        if self.fail_closed is not None and self.fail_closed.tripped:
            return False
        return self.ok > 0

    @classmethod
    def from_batch(
        cls,
        *,
        trade_date: str,
        primary_source: str,
        actual_sources: list[str] | tuple[str, ...],
        expected: int,
        ok: int,
        degrade_reason: str = "",
        gate: FailClosedGate | None = None,
        elapsed_ms: float | None = None,
        stale_count: int = 0,
    ) -> DataAudit:
        """从批量取数计数构造 `DataAudit`，自动去重来源、计算失败数与降级标志。"""
        exp = max(0, int(expected))
        got = max(0, int(ok))
        failed = max(0, exp - got)
        seen: list[str] = []
        for src in actual_sources:
            s = str(src).strip()
            if s and s not in seen:
                seen.append(s)
        sources_tuple = tuple(seen)
        primary = str(primary_source).strip()
        degraded = bool(degrade_reason) or (
            bool(sources_tuple) and (sources_tuple != (primary,))
        ) or (exp > 0 and got == 0)
        decision = gate.evaluate(got, failed) if gate is not None else None
        return cls(
            trade_date=str(trade_date),
            primary_source=primary,
            actual_sources=sources_tuple,
            expected=exp,
            ok=got,
            failed=failed,
            degraded=degraded,
            degrade_reason=str(degrade_reason),
            fail_closed=decision,
            elapsed_ms=None if elapsed_ms is None else round(float(elapsed_ms), 1),
            stale_count=max(0, int(stale_count)),
        )

    def to_dict(self) -> dict:
        """导出为纯 JSON 可序列化字典，供只读快照与复盘卡片直接消费。"""
        return {
            "trade_date": self.trade_date,
            "primary_source": self.primary_source,
            "actual_sources": list(self.actual_sources),
            "expected": self.expected,
            "ok": self.ok,
            "failed": self.failed,
            "coverage_ratio": round(self.coverage_ratio, 4),
            "degraded": self.degraded,
            "degrade_reason": self.degrade_reason,
            "healthy": self.healthy,
            "elapsed_ms": self.elapsed_ms,
            "stale_count": self.stale_count,
            "fail_closed": None
            if self.fail_closed is None
            else {
                "tripped": self.fail_closed.tripped,
                "failure_rate": round(self.fail_closed.failure_rate, 4),
                "reason": self.fail_closed.reason,
            },
        }

    def badge(self) -> str:
        """单行状态徽章，可直接贴进推送卡片或日志。"""
        if not self.actual_sources:
            src_part = f"{self.primary_source}(无数据)"
        elif self.actual_sources == (self.primary_source,):
            src_part = self.primary_source
        else:
            chain = "→".join(self.actual_sources)
            if self.primary_source and self.primary_source not in self.actual_sources:
                chain = f"{self.primary_source}→{chain}"
            src_part = f"{chain}(降级)"

        pct = f"{self.coverage_ratio * 100:.1f}%"
        if self.fail_closed is not None and self.fail_closed.tripped:
            verdict = f"FAIL-CLOSED({self.fail_closed.reason})"
        elif self.ok == 0:
            verdict = "EMPTY"
        elif self.degraded or self.failed > 0:
            verdict = "DEGRADED"
        else:
            verdict = "OK"
        stale_part = f" | 过期 {self.stale_count}" if self.stale_count > 0 else ""
        return f"[{self.trade_date} | {src_part} | 覆盖率 {pct} ({self.ok}/{self.expected}) | {verdict}{stale_part}]"


class DomainFailover:
    """多域名自适应故障切换器（线程安全、时间片预算切分、可选联动 SharedCircuit）。

    适用于同一上游提供主/备双域（或多镜像域名）的请求场景：
    * 维护当前首选域名；首跳失败后自动翻转首选至下一个候选域，避免后续请求反复撞死域；
    * 整次调用共享总超时 ``timeout``：首跳按 ``first_share``（默认 60%）切分，
      次跳按剩余预算切分，防止多跳串行拖穿调用窗；
    * 若传入 ``shared_circuit``，入口先查共享熔断，已停调时秒跳抛 ``RuntimeError``。
    """

    def __init__(
        self,
        domains: list[str] | tuple[str, ...],
        *,
        clock=time.monotonic,
    ) -> None:
        cleaned = tuple(dict.fromkeys(str(d).strip() for d in domains if str(d).strip()))
        if len(cleaned) < 2:
            raise ValueError("DomainFailover 至少需要 2 个非空候选域名")
        self.domains = cleaned
        self._clock = clock
        self._lock = threading.Lock()
        self._preferred_idx = 0

    def preferred(self) -> str:
        with self._lock:
            return self.domains[self._preferred_idx]

    def ordered(self) -> tuple[str, ...]:
        with self._lock:
            idx = self._preferred_idx
        return self.domains[idx:] + self.domains[:idx]

    def reset(self) -> None:
        with self._lock:
            self._preferred_idx = 0

    def _advance(self, failed_domain: str) -> str:
        with self._lock:
            if self.domains[self._preferred_idx] == failed_domain:
                self._preferred_idx = (self._preferred_idx + 1) % len(self.domains)
            return self.domains[self._preferred_idx]

    def call(
        self,
        fn,
        *,
        timeout: float = 5.0,
        first_share: float = 0.6,
        min_slice: float = 1.5,
        shared_circuit: SharedCircuit | None = None,
        circuit_key: str | None = None,
    ):
        """依次在候选域名上调用 ``fn(domain, slice_timeout)``，首个成功即返回。"""
        total = float(timeout)
        share = float(first_share)
        floor = float(min_slice)
        if not math.isfinite(total) or total <= 0:
            raise ValueError("timeout must be a finite positive number")
        if not math.isfinite(share) or not (0 < share <= 1):
            raise ValueError("first_share must be in (0, 1]")
        if not math.isfinite(floor) or floor <= 0:
            raise ValueError("min_slice must be a finite positive number")

        order = self.ordered()
        if shared_circuit is not None:
            key = circuit_key or order[0]
            ok, why = shared_circuit.should_call(key)
            if not ok:
                raise RuntimeError(f"shared_circuit open: {why}")

        deadline = float(self._clock()) + total
        last_exc: Exception | None = None
        for i, domain in enumerate(order):
            rem = deadline - float(self._clock())
            if i == 0:
                slice_tmo = min(total, max(min(total, floor), total * share))
            else:
                if rem <= 0.2:
                    slice_tmo = min(total, floor)
                else:
                    slice_tmo = min(total, max(min(total, floor), rem))
            try:
                return fn(domain, slice_tmo)
            except Exception as exc:  # noqa: BLE001 —— 失败翻面并切下一域名
                last_exc = exc
                self._advance(domain)
        assert last_exc is not None
        raise last_exc


# 进程级共享实例：不同取数模块可各自持有自己的实例（源名集合不同），
# 这里留一个默认实例给临时脚本用，避免各处 new 一个导致状态不共享。
CIRCUIT = SourceCircuit()
