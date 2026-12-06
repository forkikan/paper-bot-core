# ROADMAP —— 迭代任务清单

本清单按「先织密测试网 → 再补跨年与 CI 门禁 → 最后扩展底座能力」的顺序拆分为独立单号。
每个单号均可作为一次独立 commit 交付，严格遵守 [AGENTS.md](AGENTS.md) 规范。

## 通用执行约束（所有单号必守）

1. **先读规范与现状**：开工前先读 `AGENTS.md` 与本单涉及的源码，禁止凭记忆改代码。
2. **一单一提交**：严格限制在当前单号范围内，禁止顺手重构无关文件或做全局格式化。
3. **零第三方依赖**：全仓仅使用 Python 3.10+ 标准库，不引入私有策略、真实路径或凭据。
4. **不弱化门禁**：禁止为通过测试而修改既有测试断言；若发现源码 bug，先写失败单测再修复。
5. **冻结窗口纪律**：交易日 09:15–15:05 仅允许执行文档、测试、CI 类单号，不动撮合/账本/引擎逻辑。
6. **固定验收命令**（完成后必须全部通过并保留真实输出）：

```bash
python3 -m unittest discover -s tests -t .
python3 -m ops.privacy_scan --strict
python3 -m ops.check_doc_sync
python3 examples/run_demo_backtest.py
```

---

## 阶段一：核心模块单测补齐

### [x] T1：`core/indicators.py` 单元测试

- **新增文件**：`tests/test_indicators.py`
- **范围**：覆盖 `sma`、`ema`、`ema_series`、`ma_bundle`、`macd`、`rsi`、`boll`、`atr`、`annualized_volatility`、`max_drawdown`。
- **必测场景**：
  - 正常序列与手算基准值比对（容差合理，如 `assertAlmostEqual`）。
  - 样本不足或非法窗口（`n <= 0`、`len < n`）时返回 `None` / 空列表 / `(None, None, None)`，绝不抛异常。
  - 边界输入：全涨（`rsi == 100.0`）、全跌、价格恒定（`std == 0`、`max_drawdown == 0.0`）、含非正价格的波动率计算。
  - `ema` 末值与 `ema_series[-1]` 严格一致。
- **不做什么**：不修改 `core/indicators.py` 接口（除非单测暴露真实 bug，须先留失败用例再修）。

### [x] T2：`core/trading_calendar.py` 单元测试

- **新增文件**：`tests/test_trading_calendar.py`
- **范围**：覆盖 `is_cn_trading_day`、`is_trading_day`、`holiday_reason`、`in_change_freeze`、`skip_if_closed`。
- **必测场景**：
  - 周末判定、2025/2026 静态法定节假日与正常工作日判定。
  - 临时目录中写入 `cn_holidays.json`：验证 `holidays` 生效、`extra_open` 优先级高于周末/静态假日、损坏 JSON 安全降级不抛异常。
  - 09:33 探针逻辑（通过 `probe_fn` 注入，不发真实网络）：早于 09:33 不调探针；09:33 后探针返回当日写入开市缓存、返回过去日期写入休市缓存、探针返回 `None` 或抛异常时遵守红线返回 `(True, "uncertain(...)")` 且**不写休市缓存**。
  - `in_change_freeze` 在交易日冻结窗内外与休市日的判定结果。
- **不做什么**：测试中严禁发起真实网络请求或污染真实 `runtime/` 目录（使用 `tempfile.TemporaryDirectory` + mock）。

### [x] T3：`core/ledger.py`、`core/state_ledger.py` 与 `ops/reconcile.py` 单元测试

- **新增文件**：`tests/test_ledger_reconcile.py`
- **范围**：覆盖双账本事务闭环、状态账本读写与对账检出能力。
- **必测场景**：
  - 买入 → T+1 未解锁前不可卖 → `rollover_t1` 后可卖 → 部分卖出（校验移动加权成本与已实现盈亏）→ 全部清仓归零。
  - 多账户隔离（不同 `account_id` 互不干扰）与日净值快照 `record_daily_snapshot` / `list_snapshots`。
  - 正常流水下 `ops.reconcile.reconcile` 返回 `ok=True`；手工篡改临时库中的 `accounts.cash` 或 `positions.shares` 后，`reconcile` 精确检出差异，CLI 返回退出码 `1`。
  - `StateLedger` 的键值读写、覆盖更新与异常边界。
- **不做什么**：所有 SQLite 测试必须在临时目录建库，不触碰 `runtime/demo.db`。

### [x] T4：`tdx/store.py` 与 `tdx/adjust.py` 单元测试

- **新增文件**：`tests/test_tdx_store_adjust.py`
- **范围**：覆盖 `.day` 文件二进制落盘/增量追加与 `qfq_bars` 前复权计算。
- **必测场景**：
  - `.day` 文件写入、读取、增量去重追加、损坏/截断文件边界。
  - `qfq_bars`：纯现金分红、纯送转（如 10 送 10）、分红+配股组合的复权价与成交量缩放校验。
  - 非分红除权类别（`category != 1`）忽略、异常复权比例（`<= 0.05` 或 `>= 2.0`）跳过、空列表与不修改入参对象验证。
  - `save_xdxr` / `load_xdxr` 本地缓存读写（不连外网）。
- **不做什么**：不连接真实通达信服务器。

### [x] T5：`ops/` 工具链与 `notify/kook.py` 单元测试

- **新增文件**：`tests/test_ops_notify.py`
- **范围**：覆盖 `ops/guard.py`、`ops/health_check.py`、`ops/check_doc_sync.py`、`notify/kook.py`。
- **必测场景**：
  - `guard_once`（mock `alive` 与 `spawn`）：存活静默、掉线拉起并触发通知、超过 `daily_cap` 后仅写日志不推送、`dry_run=True` 不实际拉起。
  - `bump_counter` 跨日重置与原子写。
  - `health_check` 离线模式（`--json` 结构、库缺失为 `warn`、对账失败为 `fail`、静态日历年份过期为 `fail`）。
  - `check_doc_sync` 检出缺失文件与未登记模块。
  - `notify/kook.py` 在 `dry_run=True` 与缺凭据时安全返回、不发外网请求。

---

## 阶段二：跨年预警与开源工程基础设施

### [x] T6：交易日历跨年提前预警与覆盖示例

- **改动文件**：`ops/health_check.py`、`tests/test_ops_notify.py`、`README.md`（如有必要）
- **范围**：
  - `check_calendar()` 中当距离静态表覆盖的最后一年年底不足 30 天（例如 12 月进入跨年窗口）时，主动给出 `warn` 提示，避免等到元旦当天才 `fail`。
  - 在文档中补充 `cn_holidays.json` 最小示例格式说明，方便用户在官方次年休市公告发布后零改代码覆盖。
- **验收**：新增单测覆盖「正常年内」「跨年前 30 天内 `warn`」「已过期年份 `fail`」三种状态。

### [x] T7：消除文档漂移与单测 stdout 噪音

- **改动文件**：`README.md`、`tests/test_ticklog.py`（或相关触发 `/proc` 告警的单测）
- **范围**：
  - `README.md` 中硬编码的「65 个单测」改为不随测试增减而过期的表述（如「完整单测覆盖……」）。
  - 修复单测运行期间打印 `[paper-bot-core] ticklog skip: [Errno 1] Operation not permitted: '/proc'` 的噪音：测试不可写路径时改用临时只读路径并捕获 stdout，使 `unittest` 输出保持干净。

### [x] T8：补齐零依赖 GitHub Actions CI

- **新增文件**：`.github/workflows/ci.yml`
- **范围**：
  - 触发条件：`push`（`main`）与 `pull_request`。
  - Python 版本矩阵：`3.10`、`3.12`、`3.13`。
  - 执行步骤：四条固定验收命令（`unittest`、`privacy_scan --strict`、`check_doc_sync`、`examples/run_demo_backtest.py`）。
  - 全程零 `pip install`，仅用标准库运行。

---

## 阶段三：底座能力与示例扩展

### [x] T9：回测绩效统计与报告导出

- **改动/新增文件**：`core/indicators.py`（或新增 `core/metrics.py` 并同步 README 模块清单）、`core/engine.py`、`tests/test_metrics.py`
- **范围**：
  - 新增纯函数：年化收益（CAGR）、夏普比率（Sharpe）、卡玛比率（Calmar）、交易胜率与盈亏比（样本不足均返回 `None`）。
  - 在 `BacktestResult` 补充对应只读属性及 `to_dict()` / `export_json()`，保持现有属性和返回值完全向后兼容。

### [x] T10：多标的等权再平衡回测示例

- **新增文件**：`examples/rebalance_strategy.py`、`examples/run_multi_asset_demo.py`、`tests/test_multi_asset_demo.py`
- **范围**：
  - 构造 3–4 只合成标的（含一只中途停牌若干日），实现纯教学用途的等权定期再平衡策略（零私有策略）。
  - 端到端验证 `core/engine.py` 的「先卖后买」「停牌顺延」「单票上限」「现金底线」与「三本账对账一致」。

### [x] T11：本地合成 `.day` + 前复权回测闭环示例

- **新增文件**：`examples/run_qfq_demo.py`、`tests/test_qfq_demo.py`
- **范围**：
  - 在临时目录生成带除权跳空（如 10 送 10）的合成 `.day` 文件与对应 `XdxrEvent`，演示 `tdx.store → tdx.adjust.qfq_bars → core.engine.run_backtest` 的完整离线链路，对比不复权与前复权结果差异。
