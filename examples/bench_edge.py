#!/usr/bin/env python3
"""Offline edge-device benchmark for paper-bot-core (zero network, stdlib only).

Measures reproducible footprint and resilience numbers suitable for README tables
and low-memory ARM/OpenWrt verification:
  1. Peak Python heap (tracemalloc) and OS peak RSS (ru_maxrss)
  2. Multi-symbol daily backtest latency + SQLite DB/WAL size
  3. Reconcile replay latency
  4. Circuit-breaker skip latency (in-process SourceCircuit) & ChainBudget cap check
  5. Host resource snapshot via ops.guard.check_resources

Usage:
    python3 examples/bench_edge.py
    python3 examples/bench_edge.py --days 250 --symbols 5 --json
"""

from __future__ import annotations

import argparse
from datetime import date
import json
import platform
import resource
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.engine import run_backtest  # noqa: E402
from data.resilience import ChainBudget, SourceCircuit  # noqa: E402
from examples.ma_cross_strategy import MaCrossStrategy  # noqa: E402
from examples.run_demo_backtest import synth_bars, trading_days  # noqa: E402
from ops.guard import check_resources  # noqa: E402
from ops.reconcile import reconcile  # noqa: E402


def _rss_mb() -> float:
    raw = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    # Linux reports KB, macOS reports bytes
    if sys.platform == "darwin":
        return round(raw / (1024.0 * 1024.0), 2)
    return round(raw / 1024.0, 2)


def run_benchmark(*, days: int = 250, symbols: int = 5, seed: int = 42) -> dict:
    dates = trading_days(date(2025, 1, 2), days)
    codes = [f"60000{i}" for i in range(symbols)]
    names = {c: f"示例{i}" for i, c in enumerate(codes)}
    bars_by_code = {c: synth_bars(dates, seed=seed + i) for i, c in enumerate(codes)}
    strategy = MaCrossStrategy(codes, fast=5, slow=20)

    with tempfile.TemporaryDirectory(prefix="pbc_bench_") as tmp:
        db_path = Path(tmp) / "bench.db"

        tracemalloc.start()
        t0 = time.perf_counter()
        result = run_backtest(
            strategy,
            bars_by_code,
            db_path=db_path,
            names=names,
            slippage_bps=5.0,
        )
        bt_ms = (time.perf_counter() - t0) * 1000.0
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        t1 = time.perf_counter()
        rep = reconcile(db_path, account_id=result.account_id)
        rec_ms = (time.perf_counter() - t1) * 1000.0

        db_kb = db_path.stat().st_size / 1024.0 if db_path.exists() else 0.0
        wal_path = db_path.with_name(db_path.name + "-wal")
        wal_kb = wal_path.stat().st_size / 1024.0 if wal_path.exists() else 0.0

        res_check = check_resources(tmp)

    # Circuit-breaker skip latency (1,000 iterations)
    circuit = SourceCircuit(short=5.0, limited=20.0)
    circuit.note_failure("tdx", rate_limited=False)
    t2 = time.perf_counter()
    for _ in range(1000):
        _ = circuit.cooling("tdx")
    cb_skip_us = ((time.perf_counter() - t2) * 1_000_000.0) / 1000.0

    # ChainBudget deterministic slice cap check
    budget = ChainBudget(10.0)
    budget_slice = budget.slice(6.0)

    return {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "days": len(dates),
        "symbols": symbols,
        "fills": len(result.fills),
        "reconcile_ok": bool(rep.ok),
        "backtest_ms": round(bt_ms, 1),
        "reconcile_ms": round(rec_ms, 2),
        "peak_heap_mb": round(peak_bytes / (1024.0 * 1024.0), 2),
        "peak_rss_mb": _rss_mb(),
        "sqlite_db_kb": round(db_kb, 1),
        "sqlite_wal_kb": round(wal_kb, 1),
        "circuit_skip_us": round(cb_skip_us, 2),
        "chain_budget_first_slice_s": round(budget_slice, 2),
        "resources": res_check,
    }


def _print_markdown(m: dict) -> None:
    print(f"Environment: {m['machine']} | Python {m['python']} | {m['platform']}")
    print(f"Workload: {m['symbols']} symbols x {m['days']} trading days ({m['fills']} fills, reconcile_ok={m['reconcile_ok']})")
    print("")
    print("| 指标 | 实测值 |")
    print("| --- | --- |")
    print(f"| 进程峰值 RSS | {m['peak_rss_mb']} MB |")
    print(f"| Python 堆峰值 (`tracemalloc`) | {m['peak_heap_mb']} MB |")
    print(f"| 多标的回测耗时 | {m['backtest_ms']} ms |")
    print(f"| 只读流水重放对账耗时 | {m['reconcile_ms']} ms |")
    print(f"| SQLite DB / WAL 体积 | {m['sqlite_db_kb']} KB / {m['sqlite_wal_kb']} KB |")
    print(f"| 熔断跳过单次判定耗时 | {m['circuit_skip_us']} us |")
    res = m["resources"]
    mem_str = f"{res['mem_avail_mb']} MB" if res["mem_avail_mb"] is not None else "N/A"
    print(f"| 宿主机磁盘剩余 / MemAvailable | {res['disk_free_mb']} MB / {mem_str} (ok={res['ok']}) |")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Offline edge benchmark for paper-bot-core")
    ap.add_argument("--days", type=int, default=250)
    ap.add_argument("--symbols", type=int, default=5)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--json", dest="as_json", action="store_true")
    args = ap.parse_args(argv)

    data = run_benchmark(days=args.days, symbols=args.symbols, seed=args.seed)
    if args.as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        _print_markdown(data)
    return 0 if data["reconcile_ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
