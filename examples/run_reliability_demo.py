#!/usr/bin/env python3
"""端到端可靠性演练：故障注入串通全套运维与容错原语（零联网、可复现）。

所有临时文件落在系统临时目录，运行完自动清理，不修改仓库内任何文件。
五个演练环节覆盖核心 SRE 机制：

  1. 上游容错与 Fail-Closed：ChainBudget + SourceCircuit + FailClosedGate + 外部心跳
  2. 通知降噪与可靠投递：MuteState（ops 静音、trade 硬放行）+ ReliableSender（退避与 pending 补发）
  3. 静默卡死防护：ops.watchdog（进度滞后告警 + 当日去重）
  4. 双账对账与在线热备：Ledger + ops.backup_db（WAL 热备校验）+ ops.reconcile（篡改检出）
  5. 跨进程共享熔断：SharedCircuit（两个入口共读一份落盘状态，单轮冷却 / 单日停调 / 次日解除）

用法：
    python3 examples/run_reliability_demo.py

退出码：0 = 全部故障演练断言通过；1 = 任一环节未按预期触发保护。
"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
import sqlite3
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.atomic_io import atomic_write_json                           # noqa: E402
from core.ledger import Ledger                                         # noqa: E402
from core.matcher import OrderRequest, match_order                     # noqa: E402
from data.quote import Quote                                           # noqa: E402
from data.resilience import ChainBudget, FailClosedGate, SharedCircuit, SourceCircuit # noqa: E402
from notify import mute                                                # noqa: E402
from notify.delivery import ReliableSender                             # noqa: E402
from ops.backup_db import backup_db                                    # noqa: E402
from ops.reconcile import reconcile, reconcile_and_alert               # noqa: E402
from ops.watchdog import (                                             # noqa: E402
    DEFAULT_M15_SLOTS,
    last_expected_slot,
    ping_heartbeat,
    run_watchdog,
)


class _FakeResp:
    def __init__(self, status: int = 200) -> None:
        self.status = status

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *args) -> None:
        return None


class _EpochClock:
    """以 datetime 驱动的 epoch 时钟，让「跨日 09:00 自动解除」这类断言可复现。"""

    def __init__(self, when: datetime) -> None:
        self.t = when.timestamp()

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds

    def set(self, when: datetime) -> None:
        self.t = when.timestamp()


def _stage1_upstream_and_fail_closed(work: Path) -> str:
    """环节 1：多源熔断降级 + FailClosedGate 拒决策 + 外部心跳打点。"""
    circuit = SourceCircuit(short=5.0, limited=20.0)
    budget = ChainBudget(10.0)
    sources = ["tdx", "tencent", "sina"]

    # 模拟首源超时 → 进入短冷却，次源接管
    order_before = circuit.order(sources)
    assert order_before[0] == "tdx"
    assert budget.slice(cap=4.0) > 0
    circuit.note_failure("tdx")
    order_after = circuit.order(sources)
    assert order_after[0] == "tencent" and order_after[-1] == "tdx"

    # 模拟单轮批量取数 3/5 失败 → FailClosedGate 熔断并上报 /fail 心跳
    gate = FailClosedGate(fail_ratio=0.5, min_samples=3)
    heartbeats: list[str] = []

    def fake_opener(req, timeout=5.0):
        heartbeats.append(req.full_url)
        return _FakeResp(200)

    bad = gate.evaluate(ok=2, failed=3)
    assert bad.tripped and bad.reason == "failure_rate"
    assert ping_heartbeat("https://hc.example.invalid/ping/demo", kind="fail", opener=fake_opener)

    # 下一轮恢复 → 放行、原子落盘进度、打 ok 心跳
    good = gate.evaluate(ok=5, failed=0)
    assert not good.tripped and good.reason == "ok"
    state_path = work / "runner_state.json"
    atomic_write_json(state_path, {"date": "20260506", "last_cutoff": "1015"})
    assert ping_heartbeat("https://hc.example.invalid/ping/demo", kind="ok", opener=fake_opener)
    assert heartbeats == [
        "https://hc.example.invalid/ping/demo/fail",
        "https://hc.example.invalid/ping/demo",
    ]
    return "源级短熔断降级 + 3/5 失败触发 Fail-Closed + /fail→ok 心跳闭环"


def _stage2_mute_and_reliable_delivery(work: Path) -> str:
    """环节 2：静音期 ops 压制但 trade 硬放行 + 通道故障入队并在恢复后自动补发。"""
    now = datetime(2026, 5, 6, 10, 16, 0)
    mute_path = work / "mute_until.json"
    mute.set_mute("30m", now=now, set_by="ops-drill", state_path=mute_path)
    assert not mute.should_deliver("ops", now=now, state_path=mute_path)
    assert mute.should_deliver("trade", now=now, state_path=mute_path)

    # 模拟通道先故障（首条交易卡入 pending），随后恢复（下一条触发优先补发）
    delivered: list[str] = []
    channel_up = {"ok": False}

    def fake_send(text: str) -> dict:
        if not channel_up["ok"]:
            return {"ok": False}
        delivered.append(text)
        return {"ok": True}

    sender = ReliableSender(
        fake_send,
        work / "pending.json",
        backoffs=(0.0, 0.0),
        date_fn=lambda: "20260506",
    )
    r1 = sender.send("[TRADE] BUY 600000 1000@10.00")
    assert not r1["ok"] and r1["queued"] and r1["pending"] == 1

    channel_up["ok"] = True
    r2 = sender.send("[TRADE] BUY 600000 500@10.10")
    assert r2["ok"] and r2["flushed"] == 1 and r2["pending"] == 0
    assert len(delivered) == 2
    return "静音期 ops 压制 / trade 硬放行；通道恢复后 pending=1 自动补发清零"


def _stage3_progress_watchdog(work: Path) -> str:
    """环节 3：进度看门狗捕获静默卡死并按日去重。"""
    state_path = work / "runner_state.json"
    mark_path = work / "watchdog_alert.date"
    alerts: list[str] = []

    # 10:30 时 last_cutoff=1015（lag=1 <= 1）属于正常状态
    res_ok, alerted_ok = run_watchdog(
        state_path,
        today="20260506",
        expected_slot=last_expected_slot("1030", DEFAULT_M15_SLOTS),
        max_lag=1,
        mark_path=mark_path,
        alert_fn=lambda r: alerts.append(r.detail),
    )
    assert res_ok.verdict == "ok" and not alerted_ok

    # 注入静默卡死：时间推进到 10:45，状态仍停在 1015（lag=2 > 1）→ 首次告警
    res_stall, alerted_1 = run_watchdog(
        state_path,
        today="20260506",
        expected_slot=last_expected_slot("1045", DEFAULT_M15_SLOTS),
        max_lag=1,
        mark_path=mark_path,
        alert_fn=lambda r: alerts.append(r.detail),
    )
    assert res_stall.verdict == "alert" and res_stall.reason == "lag_exceeded" and alerted_1

    # 同日再次巡检：仍保持 alert 结论（非零退出码），但不重复推送
    res_dup, alerted_2 = run_watchdog(
        state_path,
        today="20260506",
        expected_slot=last_expected_slot("1100", DEFAULT_M15_SLOTS),
        max_lag=1,
        mark_path=mark_path,
        alert_fn=lambda r: alerts.append(r.detail),
    )
    assert res_dup.verdict == "alert" and not alerted_2 and len(alerts) == 1
    return "10:30 lag=1 正常 → 10:45 lag=2 触发告警 → 11:00 同日去重不刷屏"


def _stage4_ledger_backup_and_reconcile(work: Path) -> str:
    """环节 4：SQLite WAL 热备校验 + 模拟绕过 API 篡改汇总表并由对账捕获。"""
    db_path = work / "paper.db"
    backup_path = work / "paper.backup.db"
    ledger = Ledger(db_path=db_path, initial_cash=200_000.0, accounts=[("main", "主账户")])
    acc = ledger.load_account_state("main")
    order = OrderRequest(
        code="600000",
        side="BUY",
        shares=1000,
        strategy_tag="drill",
        rule_reason="reliability-demo",
    )
    quote = Quote(
        code="600000",
        name="示例股份",
        market=1,
        asset_type="stock",
        t_plus_0=False,
        price=10.0,
        last_close=10.0,
        open=10.0,
        high=10.1,
        low=9.9,
        volume=50_000,
        amount=50_000_000,
        bids=[9.99],
        asks=[10.00],
        bid_vols=[50_000],
        ask_vols=[50_000],
    )
    match = match_order(order, quote, acc, "2026-05-06 10:15:00")
    assert match.ok
    ledger.apply_trade("main", match, order, trade_date="2026-05-06")

    # 正常对账 + WAL 在线热备（含 PRAGMA quick_check）
    rep_ok = reconcile(db_path, "main")
    assert rep_ok.ok
    bk = backup_db(db_path, backup_path)
    assert bk["ok"] and backup_path.is_file()

    # 注入故障：绕过 Ledger API 手工改坏 accounts.cash
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("UPDATE accounts SET cash = cash - 100.0 WHERE account_id = 'main'")
        conn.commit()
    finally:
        conn.close()

    reconcile_alerts: list[str] = []
    out = reconcile_and_alert(
        db_path,
        "main",
        notify=reconcile_alerts.append,
        state_path=work / "reconcile_alert.json",
        today="2026-05-06",
    )
    assert not out["ok"] and out["diffs"] >= 1 and out["alerted"] and len(reconcile_alerts) == 1
    return "WAL 热备 + quick_check 通过；注入 cash -100 篡改后对账检出并告警"


def _stage5_shared_circuit(work: Path) -> str:
    """环节 5：跨进程共享熔断——两个入口共读一份落盘状态，一次撞墙全体停手。"""
    state_path = work / "shared_circuit.json"
    clock = _EpochClock(datetime(2026, 5, 6, 10, 15, 0))
    # 两个实例模拟两个「进程」（定时任务 / 补跑脚本），各自 new，状态只靠文件共享
    cron_runner = SharedCircuit(
        state_path, cooldown=60.0, day_stop_trips=2, reopen_hhmm="09:00", clock=clock
    )
    manual_runner = SharedCircuit(
        state_path, cooldown=60.0, day_stop_trips=2, reopen_hhmm="09:00", clock=clock
    )

    # 起始：两个入口都能调
    assert manual_runner.should_call("push.example.invalid")[0]

    # 定时任务撞墙一次 → 手工补跑入口（同族子域）立刻被同一份状态拦住
    cron_runner.record_failure("push.example.invalid", "timeout")
    blocked, why = manual_runner.should_call("quote.example.invalid")
    assert not blocked and "熔断中" in why

    # 冷却过后恢复；当日再撞一次 → 达到单日上限，当日停调（换子域也绕不开）
    clock.advance(61.0)
    assert manual_runner.should_call("quote.example.invalid")[0]
    cron_runner.record_failure("quote.example.invalid", "challenge")
    stopped, why_stop = manual_runner.should_call("push.example.invalid")
    assert not stopped and "停调" in why_stop

    # 次日 09:00 之前仍沿用昨日状态（防凌晨任务反复撞），09:00 之后自动解除
    clock.set(datetime(2026, 5, 7, 8, 0, 0))
    assert not manual_runner.should_call("push.example.invalid")[0]
    clock.set(datetime(2026, 5, 7, 9, 1, 0))
    assert manual_runner.should_call("push.example.invalid")[0]
    return "同族子域共享熔断；冷却 60s → 当日 2 次停调 → 次日 09:00 自动解除"


def main() -> int:
    stages = [
        ("1. 行情熔断与 Fail-Closed", _stage1_upstream_and_fail_closed),
        ("2. 告警降噪与可靠补发", _stage2_mute_and_reliable_delivery),
        ("3. 进度看门狗与去重", _stage3_progress_watchdog),
        ("4. WAL 热备与双账对账", _stage4_ledger_backup_and_reconcile),
        ("5. 跨进程共享熔断", _stage5_shared_circuit),
    ]
    with tempfile.TemporaryDirectory(prefix="paper-bot-core-drill-") as tmp:
        work = Path(tmp)
        print("paper-bot-core 可靠性故障注入演练（离线可复现）")
        print("-" * 64)
        for title, fn in stages:
            summary = fn(work)
            print(f"  [PASS] {title}: {summary}")
        print("-" * 64)
        print(f"全部 {len(stages)} 项可靠性防线演练通过 ✅")
    return 0


if __name__ == "__main__":
    with nullcontext():
        sys.exit(main())
