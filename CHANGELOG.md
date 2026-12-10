# Changelog

本文件记录 `paper-bot-core` 的重要版本变更。版本号遵循 [Semantic Versioning](https://semver.org/)。

## [1.0.0] - 2026-12-10

首个稳定封板版本（Python 3.10+ 标准库、零第三方依赖）。

### Added
- **通用通知出口 `notify/webhook.py`**：支持 `generic` / `feishu`（飞书）/ `dingtalk`（钉钉）/ `slack` 载荷模板，`PAPER_DRY_RUN` 一等公民、4xx 不重试 / 5xx 一次重试，可通过 `make_sender()` 无缝接入 `notify.delivery.ReliableSender`。
- **标准打包配置 `pyproject.toml`**：支持 `pip install -e .`（PEP 621，零外部依赖，Python >= 3.10）。
- **核心引擎与双账本**：`core/` 10 模块（`atomic_io` / `engine` / `indicators` / `ledger` / `matcher` / `metrics` / `state_ledger` / `strategy_api` / `ticklog` / `trading_calendar`），内置 T+1 流水级解锁护栏与交易日变更冻结窗。
- **多源行情与四层容灾**：`tdx/` 5 模块 + `data/`（`quote` / `limit_pool` / `resilience`：`ChainBudget`、`SourceCircuit`、`SharedCircuit` 跨进程域名族共享熔断、`FailClosedGate`）。
- **运维、看门狗与五项交付门禁**：`ops/`（`backup_db` / `check_doc_sync` / `guard` / `health_check` / `preflight` / `privacy_scan` / `reconcile` / `rotate_logs` / `watchdog`）与 `notify/`（`delivery` / `kook` / `mute` / `webhook`），本地 `python3 -m ops.preflight` 与 GitHub Actions CI 同款五项门禁全绿。

### Fixed
- 修复 `tests/test_rollover_lock_eod.py` 中 `test_eod_does_not_change_ok_verdict` 对系统墙钟时间的隐式依赖（改传显式 `--eod-state`）。
