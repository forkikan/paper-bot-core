# Changelog

本文件记录 `paper-bot-core` 的重要版本变更。版本号遵循 [Semantic Versioning](https://semver.org/)。

## [1.4.0] - 2026-12-17

补充多域名自适应故障切换器与只读交易复盘分析原语（继续保持 Python 3.10+ 纯标准库零依赖）。

### Added
- **多域名自适应故障切换器 `data.resilience.DomainFailover`**：线程安全维护主/备多域首选顺序，首跳失败自动翻面避免后续请求反复撞死域；整次调用共享总超时预算并按 `first_share` / 剩余时间片切分，支持可选联动 `SharedCircuit` 跨进程熔断秒跳。
- **只读交易复盘分析原语 `core/review_analytics.py`**：提供纯函数 `build_holding_spans()`（重放成交流水还原 `open` / `add` / `reduce` / `close` 四态标记与完整持仓周期）、`group_bar_marks()`（将四态买卖点按 K 线柱合并归组）以及 `build_daily_pnl_heatmap()` / `load_heatmap_from_db()`（产出 `equity` 权益变动与 `realized` 已实现盈亏双模式日度热力图与胜率汇总）。

## [1.3.0] - 2026-12-15

补充本地 TDX 日线双锚点新鲜度守卫与跨周期日线收盘口径/滚动去重原语（继续保持 Python 3.10+ 纯标准库零依赖）。

### Added
- **TDX 双锚点日线新鲜度守卫 `tdx/freshness.py`**：强制按 `Asia/Shanghai` 与 `core.trading_calendar` 计算期望交易日（交易日 `>= 15:30` 要求当日，之前或休市日自动跨周末/法定假日回推），仅读 `sh000001` 与 `sz399001` 末 32 字节（O(1) IO）拦截盘后陈旧数据与沪深半同步（`FRESH` 退出码 `0` / `PARTIAL_STALE`·`STALE`·`MISSING` 退出码 `2`），提供 CLI `--json` 与单行状态徽章 `badge()`。
- **跨周期日线收盘口径闸门与滚动去重原语 `core/signal_gate.py`**：提供纯函数 `align_daily_closes()`（盘中 `< 14:45` 拒评日线信号；尾盘/收盘窗口对同日 bar 覆盖 `live_price`、对昨日 bar 仅在有效 `live_price` 时追加合成当日收盘，缺实时价或未来日期 Fail-Closed 拒评）与 `prune_rolling_keys()`（严格按前导日期保留近 N 个自然日，正确跨越月末/年末/闰年边界）。

## [1.2.0] - 2026-12-13

补充 T+1 批次仓位原语、多 Regime 消融证伪评估器与通用 JSONL 观测日志收割器（继续保持 Python 3.10+ 纯标准库零依赖）。

### Added
- **Lot 级 T+1 分批仓位原语 `core/lots.py`**：提供 `Lot` / `LotBook` / `TwoStageEntry`，支持同一标的跨日分批买入、按批次独立锁定 T+1、FIFO 核销防穿仓与两段式建仓状态机序列化回放。
- **多 Regime 消融与降杠杆证伪评估器 `core/ablation.py` + `examples/ablation_demo.py`**：标准化评估候选变体在多行情窗口下的 Calmar / MaxDD / 收益回吐，并内置纯降杠杆对照组证伪判定与 Markdown 对比表渲染。
- **通用只读观测日志收割器 `ops/obs_analyzer.py`**：支持任意 JSONL 静默观测日志的分组统计、样本量门槛（`min_samples`）门禁、胜率/均值/中位数/PF 计算与 Markdown/JSON 输出。

## [1.1.0] - 2026-12-10

聚焦数据血缘透明、只读开放契约、确定性盘后复盘卡片与 AI Agent 协作规范（延续 Python 3.10+ 标准库零依赖）。

### Added
- **显式数据审计契约 `DataAudit`（`data/resilience.py` + `data/quote.py`）**：记录交易日、主/实际命中的数据源、期望/成功/失败计数、覆盖率、是否降级与 `FailClosedDecision`，提供 `to_dict()` 与单行状态徽章 `badge()`；新增向后兼容入口 `data.quote.fetch_quotes_with_audit()`。
- **统一只读快照与本地只读 API `ops/readonly_api.py`**：一模块两用——默认 `--once` 输出聚合只读 JSON 快照（账户现金/持仓/近期成交 + `health_check` + `reconcile`），`--serve` 启动强制本机回环（`localhost`）且仅允许 `GET` 的纯标准库 JSON 服务。
- **确定性盘后复盘卡片 `notify/digest.py`**：零 LLM 依赖的单屏 Markdown 日报生成器（汇总数据源覆盖率徽章、双账对账结论、净值/收益、当日成交、持仓与风控拦截），支持 `--db --preview` 并无缝对接 `notify.webhook`。
- **Agent Skill 规范 `SKILL.md`**：符合 Agent Skills 开放规范，指导 Claude Code / Codex / Gemini CLI 使用只读 JSON CLI 与离线回测工作流，并明确三条工程硬不变量。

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
