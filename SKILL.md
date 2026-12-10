---
name: paper-bot-core
description: Deterministic A-share daily paper trading, dual-ledger reconciliation, and zero-dependency reliability toolkit for AI coding assistants (Claude Code / Codex / Gemini CLI).
---

# paper-bot-core Agent Skill

Use this skill when working inside or alongside `paper-bot-core` to inspect paper-trading ledgers, verify dual-ledger integrity, run delivery preflight gates, or build and backtest deterministic A-share strategies without external dependencies.

## Hard Invariants (Never Violate)

1. **No Live Broker Execution**: `paper-bot-core` is strictly a paper-trading and reliability kernel. Never wire live broker credentials, order-routing SDKs, or real-money execution into this repository.
2. **Never Mutate Historical Ledger Records**: Treat SQLite `trades` as strictly append-only. Never run ad-hoc `UPDATE`/`DELETE` statements against `trades`, `accounts`, or `positions`; always diagnose discrepancies read-only first via `ops.reconcile`.
3. **Ground Every Claim in Real CLI Output**: Never fabricate metrics, equity curves, trade counts, or health verdicts. Run the deterministic JSON CLIs below and report exact figures from stdout.

## Standard Read-Only & Offline Workflows

All commands use **Python 3.10+ standard library only** (`python3` from the repository root, zero `pip install` required).

### 1. Run Full Delivery Preflight (5/5 Gates)

Verify unit tests, strict privacy scan, README doc sync, demo backtest, and reliability fault-injection drill in one command:

```bash
python3 -m ops.preflight --json
```

### 2. Audit Ledger Health & Dual-Ledger Reconciliation

Check disk, schema, trading calendar, and replay `trades` against `accounts` / `positions` strictly read-only:

```bash
python3 -m ops.health_check --db runtime/demo.db --json
python3 -m ops.reconcile --db runtime/demo.db --account main --json
```

### 3. Pull Unified Read-Only Snapshot (or Preview Post-Close Digest)

Fetch account cash, open positions, recent trades, health check, and reconcile status in a single JSON payload (zero resident daemon):

```bash
python3 -m ops.readonly_api --db runtime/demo.db --account main --once
```

Render a deterministic post-close Markdown digest card (zero LLM calls):

```bash
python3 -m notify.digest --db runtime/demo.db --account main --preview
```

### 4. Develop & Backtest a Deterministic Strategy (No Lookahead)

1. Implement a strategy following `core/strategy_api.py` (`StrategyContext` / `Signal` / `Decision`).
2. Run offline replay with `core/engine.py` (modeled after `examples/run_demo_backtest.py`), ensuring T+1 sellable-share lock, limit-up/down matching (`core/matcher.py`), and explicit `DataAudit` coverage reporting (`data/resilience.py`).
3. Re-run `python3 -m ops.preflight --json` before committing any change.
