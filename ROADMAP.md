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

---

## V2：生产验证过的非策略层 SRE 能力同步（S1–S7）

以下任务均源自边缘设备实盘演练中验证过的通用基础设施，**严格去策略化、去私有路径、仅用标准库**。
每个单号独立提交（1 单 = 1 commit），所有新增开关与环境变量统一使用 `PBC_*` 前缀。

### [x] S1：统一原子落盘原语 `core/atomic_io.py`

- **新增文件**：`core/atomic_io.py`（须同步登记到 `README.md` 模块清单）、`tests/test_atomic_io.py`
- **改造文件**：`core/trading_calendar.py`、`ops/guard.py`、`tdx/adjust.py`（将原有散落的临时文件/直写 JSON 统一迁到 `atomic_write_json`）
- **接口与契约**：
  - `atomic_write_bytes(path: Path | str, data: bytes, *, fsync: bool = True) -> Path`
  - `atomic_write_text(path: Path | str, text: str, *, encoding: str = "utf-8", fsync: bool = True) -> Path`
  - `atomic_write_json(path: Path | str, obj: Any, *, indent: int | None = None, ensure_ascii: bool = False, fsync: bool = True) -> Path`
  - 同目录 `tempfile.mkstemp` 写入 → `flush()` + `os.fsync(fd)` → `os.replace(tmp, target)`；任一步异常必须清理残留 `.tmp` 文件且绝不破坏原目标文件。
  - 纯模块约定（`AGENTS.md` §2.4）：import 时不做 IO、不读环境变量。
- **必测场景**：首次创建（含自动建父目录）、覆盖写原子性、写入中途抛错时保留旧文件且目录无残留 `.tmp`、非法 JSON 对象抛错前不污染旧文件。

### [x] S2：限速令牌桶与取数 Fail-Closed 熔断器

- **改动文件**：`data/resilience.py`、`tests/test_data_resilience.py`
- **范围**：在 `data/resilience.py` 中补充两个纯标准库容灾原语（支持注入 `clock` / `sleep` 便于零延迟确定性测试）：
  1. `TokenBucket(qps: float, burst: float | None = None, *, clock=time.monotonic, sleep=time.sleep)`：支持 `acquire(tokens=1.0, blocking=True) -> bool` 与 `try_acquire()`，线程安全，非法参数（`qps <= 0`）抛 `ValueError`。
  2. `FailClosedGate(fail_ratio: float = 0.5, min_samples: int = 1, enabled: bool = True)`：按一轮批量取数的 `(ok_count, fail_count)` 判定是否触发 Fail-Closed 熔断，提供 `evaluate(ok: int, failed: int) -> FailClosedDecision`（含 `tripped: bool`、`failure_rate: float`、`reason: str`）。当 `enabled=False` 时恒不熔断；当 `ok + failed == 0` 且 `enabled=True` 时保守触发熔断（零行情不可做决策）。
- **必测场景**：突发消耗与令牌补充速率、非阻塞失败返回 `False`、线程并发安全、失败率恰好等于/超过/低于阈值、全失败/零样本、`enabled=False` 旁路。

### [x] S3：通知退避重试与有界 pending 补发队列

- **新增/改动文件**：`notify/delivery.py`（或集成进 `notify/kook.py` 并保持原有函数向后兼容）、`tests/test_ops_notify.py`
- **范围**：
  - 提供 `ReliableSender(send_fn, state_path, *, max_pending=20, backoffs=(1.0, 2.0), sleep_fn=time.sleep, date_fn=...)`：
    - 发送时按 `backoffs`（默认 1s / 2s）退避重试，任一次成功即返回；
    - 重试耗尽后将未发消息落盘到 `state_path`（使用 S1 `atomic_write_json`），队列设上限 `max_pending`（默认 20，超限丢弃最旧并记录计数）；
    - 下次调用 `flush_pending()` / 发送新消息前优先补发当日未发队列；跨日（`date_fn()` 变化）自动清零旧日过期队列，避免隔天补发昨日交易卡误导人。
- **必测场景**：首次成功不 sleep、第 2 次重试成功、全部失败入队、队列满 20 条淘汰最旧、后续网络恢复成功补发并清空、`date_fn` 跨日自动清零过期项。

### [x] S4：告警降噪状态机 `notify/mute.py`

- **新增文件**：`notify/mute.py`、`tests/test_mute.py`
- **范围**：
  - 持久化路径默认 `config.DATA_DIR / "live" / "mute_until.json"`（支持通过参数覆写路径，测试绝不写 `runtime/`）；落盘使用 S1 `atomic_write_json`。
  - 接口（全部支持注入 `now: datetime | None = None`，彻底避免时间依赖 flaky）：
    - `parse_spec(spec: str, *, now=None) -> datetime | None`：支持 `30m`、`2h`、`1h30m`、`60s` 及取消词（`off`/`0`/`reset`/`取消`/`关闭`/`恢复`），单次静默上限 `MAX_SECS = 12 * 3600`（超限截断到 12 小时）。
    - `set_mute(spec, *, now=None, set_by="", state_path=None) -> str`
    - `is_muted(*, now=None, state_path=None) -> bool`
    - `remaining_text(*, now=None, state_path=None) -> str`
    - `status(*, now=None, state_path=None) -> str`
    - `should_deliver(category: str, *, now=None, state_path=None) -> bool`：**硬不变量**——`category == "trade"`（交易信号）无论是否静音一律返回 `True`；仅外围运维告警（如 `"ops"` / `"health"` / `"guard"`）受静音压制。
- **必测场景**：时长解析、12 小时上限截断、到期自动解除、取消词立即解除、损坏 JSON 安全退化为未静音、`should_deliver("trade")` 静音期间恒为 `True`。

### [ ] S5：WAL 安全在线热备与 copytruncate 日志轮转

- **新增文件**：`ops/backup_db.py`、`ops/rotate_logs.py`、`tests/test_ops_maintenance.py`
- **范围**：
  1. `ops/backup_db.py`：
     - 纯 Python `sqlite3.Connection.backup()` 在线热备（源库以 `mode=ro` 只读打开，不依赖 `sqlite3` CLI，适配 Alpine/BusyBox）。
     - 先备份到同目录 `.tmp`，对 `.tmp` 执行 `PRAGMA quick_check` 验证通过后才 `os.replace` 原子替换目标文件；失败时清理 `.tmp`、保留旧备份并返回非零退出码。
     - CLI：`python3 -m ops.backup_db --src ... --dest ...`（退出码 `0` 成功 / `1` 备份或校验失败 / `2` 源库不存在）。
  2. `ops/rotate_logs.py`：
     - 扫描目标目录顶层 `*.log`，超过 `max_bytes`（默认 5 MiB）的文件执行 **copytruncate**（先 `gzip` 压缩归档到 `archive/`，确认归档成功后再截断原文件以保留 inode，防止常驻进程写丢日志）；清理 `archive/` 下超过 `keep_days`（默认 30 天）的旧归档。
     - 通过原子目录锁（`.rotate.lock`）防止并发重入，退出时自动释放；支持 `--dry-run`。
- **必测场景**：WAL 模式下带未 checkpoint 数据的热备与校验、源库缺失返回 2、归档前后原文件 inode 不变且内容归零、超期旧归档清理、`--dry-run` 不修改任何文件、锁冲突直接跳过。

### [ ] S6：健康巡检补齐三项通用硬检

- **改动文件**：`ops/health_check.py`、`tests/test_ops_notify.py`
- **范围**：
  - `check_disk_write(root=None)`：在数据目录尝试创建临时探针文件并 `fsync` + 删除，专门捕获「空间未满但文件系统已被内核只读重挂载」的静默故障（失败报 `fail`）。
  - `check_db_integrity(db_path=None)`：只读打开 SQLite 执行 `PRAGMA quick_check`（非 `ok` 报 `fail`，库不存在沿用 `warn`）。
  - `check_clock_drift(max_skew=10.0, *, fetch_fn=None)`：仅在 `--online` 模式启用（默认离线跳过），通过 HTTP `Date` 响应头检测本机时钟偏差，超阈值报 `warn`（支持 `fetch_fn` 注入，单测不联网）。
- **必测场景**：只读目录/阻挡文件触发 `check_disk_write` 报 `fail`、损坏 SQLite 触发 `check_db_integrity` 报 `fail`、时钟偏移超限报 `warn` 与离线模式跳过。

### [ ] S7：收盘只读对账告警钩子与当日去重

- **改动文件**：`ops/reconcile.py`、`tests/test_ledger_reconcile.py`
- **范围**：
  - 在 `ops/reconcile.py` 新增可选告警封装 `reconcile_and_alert(db_path, account_id, *, notify=None, state_path=None, today=None) -> dict`：
    - 仅当 `not report.ok` 时触发 `notify(text)`；
    - 若传入 `state_path`，同一自然日同一账户仅推送一次（原子写去重状态，防止定时任务反复刷屏）；
    - CLI 新增 `--notify` 与 `--alert-state` 可选参数，默认行为完全向后兼容。
- **必测场景**：对账一致静默不推、首次差异推送一次、同日重复跑去重不重推、跨日后再次推送、未传 `notify` 不报错。
