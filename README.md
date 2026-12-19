# paper-bot-core

零第三方依赖的 A 股日频模拟盘与边缘任务可靠性底座（Python 3.10+ 标准库 + SQLite）。

项目抽离自运行在 1 GB 内存 ARM / Alpine 边缘设备上的自用模拟盘系统，只保留策略之外的通用工程层：多源行情容错、交易日历与变更冻结、涨跌停撮合、双账本对账、原子落盘与巡检门禁。

---

## 快速开始

```bash
git clone https://github.com/forkikan/paper-bot-core.git
cd paper-bot-core
pip install -e . --no-build-isolation        # 可选：标准库零依赖，也可直接 python3 运行
python3 examples/run_demo_backtest.py        # 离线回测 + 三账一致性校验
python3 examples/run_reliability_demo.py     # 离线故障注入演练（熔断 / 补发 / 看门狗 / 对账）
```

Demo 使用固定随机种子跑 80 个交易日（`ma_cross` 示例策略），结束时自动校验三本账一致性：

```text
回测区间  2025-01-02 → 2025-05-07（80 个交易日）
策略      ma_cross  MA5/MA20   标的 600000 示例股份
初始资金  200,000.00
期末权益  202,908.28   累计收益 +1.45%   最大回撤 -4.49%
成交 3 笔   被拒 0 笔   费用 + 税 69.72   已实现盈亏 -2,687.76
...
双账对账（trades 回放 vs accounts/positions 汇总）
  现金   汇总 140,758.28   回放 140,758.28
  持仓   汇总 {'600000': 5500}   回放 {'600000': 5500}
  结论：三本账（流水回放 / 汇总 / 引擎内存）全部一致 ✅
```

---

## 架构概览

```mermaid
flowchart TB
    subgraph 数据层
        TDX["tdx/<br/>通达信协议 · 增量落盘 · 复权"]
        Q["data/quote.py<br/>多源行情"]
        R["data/resilience.py<br/>超时预算 · 熔断 · 跨进程共享熔断 · Fail-Closed"]
        LP["data/limit_pool.py<br/>涨跌停价"]
    end

    subgraph 引擎层
        CAL["core/trading_calendar.py<br/>交易日历 · 变更冻结"]
        SA["core/strategy_api.py<br/>策略协议"]
        E["core/engine.py<br/>日频回测闭环"]
        M["core/matcher.py<br/>涨跌停 · 滑点 · 费用"]
        L["core/ledger.py<br/>流水 + 汇总账本"]
        SL["core/state_ledger.py<br/>状态账本"]
        TL["core/ticklog.py<br/>审计日志"]
        AIO["core/atomic_io.py<br/>原子写盘"]
    end

    subgraph 运维与门禁
        HC["ops/health_check.py"]
        RC["ops/reconcile.py"]
        GD["ops/guard.py"]
        WD["ops/watchdog.py"]
        DS["ops/check_doc_sync.py"]
        PS["ops/privacy_scan.py"]
    end

    TDX --> Q
    R --> Q
    Q --> E
    CAL --> E
    SA --> E
    E --> M --> L --> SL
    E --> TL
    L --> RC
    Q --> HC
    RC --> HC
```

各层保持单向依赖：数据层不感知引擎，撮合器不感知账本，策略不感知撮合器，可单独 import 与测试。

---

## 核心设计取舍

### 1. 零依赖与低配边缘运行

目标运行环境为 `aarch64 + Alpine/musl + 1 GB 内存` 及无法安装二进制 wheel 的受限主机，因此放弃 `numpy` / `pandas` / `requests`，仅使用 Python 3.10+ 标准库（`sqlite3`、`urllib`、`socket`、`struct`、`json`、`threading`）。

| 维度 | 做法 |
| --- | --- |
| 内存控制 | 日线按标的流式写入 SQLite，回测按代码逐只读取，避免全量载入内存 |
| 落盘语义 | SQLite WAL 模式 + 每笔成交单事务；缓存与状态文件走 `core/atomic_io.py`（同目录临时文件 → `fsync` → `os.replace`） |
| 资源准入 | `ops/guard.py` 提供 `check_resources()`，运行前核查磁盘剩余与 Linux `MemAvailable`，守住小容量 eMMC 与 1 GB 内存边界 |
| 网络边界 | 默认路径完全离线；联网路径统一受超时预算约束 |

可复现边缘基准（`python3 examples/bench_edge.py --days 250 --symbols 5`，5 标的 × 250 交易日 / 26 笔成交 / 对账一致）：

| 指标 | ARM64 边缘真机（987 MB RAM / Python 3.10.7） |
| --- | --- |
| 进程峰值 RSS | 26.5 MB |
| Python 堆峰值（`tracemalloc`） | 0.36 MB |
| 多标的回测耗时 | 8.58 s |
| 只读流水重放对账耗时 | 6.76 ms |
| SQLite DB / WAL 体积 | 76.0 KB / 0.0 KB |
| 熔断跳过单次判定耗时 | 12.96 us |

### 2. 多源行情容错与 Fail-Closed

朴素的顺序重试（每源独立 timeout）在多源同时挂起时会把单次取价拉长到十几秒，且下次调用仍会重复撞向失效源。`data/resilience.py` 用四层机制收口：

- **`ChainBudget`**：整条调用链共享总超时预算，每跳取 `min(cap, remaining)`，预算耗尽即止损返回；
- **`SourceCircuit`**：源级短冷却（普通超时 5s、命中限流/挑战页 20s，成功即清零），故意采用短 TTL 以免上游恢复后被长期绕开；
- **`SharedCircuit`**：落盘的跨进程熔断。多个入口（定时任务 / 补跑脚本 / 运维命令）共读一份状态，谁撞墙谁记账；按域名族聚合（`a.example.com` 与 `b.example.com` 共享一份，换子域绕不开）、单轮冷却、当日触发达上限即停调、次日指定时刻自动解除；
- **`FailClosedGate`**：按单轮批量取数的 `(ok, failed)` 判定是否熔断——零样本或失败率达标时直接中止决策，防止基于残缺行情继续下单。
- **实时报价时间分离（`ts` vs `quote_ts`）**：`data/quote.py` 将本地抓取时刻（`ts`）与上游交易所报价时刻（`quote_ts`，腾讯/新浪原生携带；TDX 主源不返回时间戳，开启 `enrich_meta=True` 时零额外请求顺带补齐）拆开。连续竞价时段内若 `volume > 0` 且滞后超 `180s` 则标 `stale=True` 并计入 `DataAudit.stale_count`，不硬丢弃报价以免误伤停牌持仓估值。

```python
budget = ChainBudget(10.0)
for src in circuit.order(["tdx", "tencent", "sina"]):
    tmo = budget.slice(cap=6.0)
    if tmo <= 0:
        break

# 跨进程：别的入口刚撞过的出口，本入口直接跳过
shared = SharedCircuit()                     # 默认 <DATA_DIR>/state/shared_circuit.json
ok, why = shared.should_call("quote.example.com")
if not ok:
    return cached, why                       # why 里带族名、剩余冷却秒或停调原因
```

### 3. 双账本与只读回放对账

`trades` 为 append-only 成交流水（唯一真相源），`accounts.cash` / `positions.shares` 为查询汇总。汇总写入异常或手工改库会导致净值静默偏移，且运行期不报错。

`ops/reconcile.py` 从 `initial_cash` 只读重放全部流水并与汇总逐项核对，发现分叉即退出码 `1`：

```bash
python3 -m ops.reconcile --db runtime/paper.db          # 退出码 0 / 1
python3 -m ops.reconcile --db runtime/paper.db --json   # JSON 输出
```

报告另附一行「收盘轮已完成 / 未完成（依据 `state:cut=1500` / `clock`）」：优先看任务状态文件里收盘刻度落没落库，状态文件缺失或不是今天的才退回墙钟兜底（`eod_rollover_done`）。宁可晚判也不早判——按猜的时刻判「已完成」会让人去修一本本来正确的账。

T+1 解锁同样不靠猜：`rollover_t1(trade_date)` 按流水算可解锁量（`shares - 当日及以后买入的股数`），当日新开仓与当日加仓天然保持锁定，盘中误调也不会把 T+1 穿成 T+0；同日重复调用幂等且能自愈历史漏解锁。

回测引擎另维护独立内存账（`mirror`），结束时与流水回放、汇总表三方比对。

### 4. 交易日历防静默过期与变更冻结

静态假日表跨年后不会报错，只会静默把新年节假日判为普通工作日。处理方式：

- `is_trading_day(day, allow_probe=False)` 默认纯静态无网络；盘中 09:33 后可通过行情探针自证当日是否开市；
- `ops/health_check` 校验静态表覆盖年份，并在进入最后覆盖年的 12 月（距年底不足 30 天）提前告警；
- 次年休市公告发布后，可在 `runtime/cn_holidays.json` 放置覆盖表（支持 `holidays` 与 `extra_open` 字段），无需改代码，文件损坏时安全退化回静态表；
- 交易日 `09:15–15:05` 处于变更冻结窗（`python3 -m core.trading_calendar --freeze` 返回码 `3`），避免盘中改配置导致当日回放与已入账记录不一致。

### 5. 无人值守看门狗、外部心跳与告警降噪

定时任务常有两类静默盲区：进程活着、cron 返回 0 但业务进度不推进，以及整机断网或 cron 停摆导致本机告警发不出去。对应原语放在 `ops/` 与 `notify/`：

- **`ops/watchdog.py`**：只读比对状态文件中的进度刻度（滞后超过 `max_lag` 告警并按日去重，主任务持锁运行时自动跳过），同时提供 Healthchecks 兼容的外部死人开关心跳（`ok` / `start` / `fail`，网络失败不阻断主流程）；
- **`ops/guard.py` 的 `FileLockGuard`**：跨进程非阻塞文件锁。抢到锁先写 `{pid, start, tag}` 自述，抢不到则把「持锁者已跑多久、是否 ≥60s」追加一行 `lock_skip.jsonl`——「上一轮没跑完、cron 又拉起一轮」从此可统计，而不是只剩一句 stdout；锁文件以 `O_RDWR|O_CREAT` 打开，绝不截断持锁者自述；
- **`notify/mute.py` + `notify/delivery.py`**：外围运维告警支持限时静音，但 `trade` 类信号硬放行；通道抖动时退避重试并落盘有界 pending 队列，恢复后优先补发当日未发消息（跨日自动清空）。

可直接运行离线故障注入演练验证整条防线闭环（熔断 / 补发 / 看门狗 / 对账 / 跨进程共享熔断五个环节）：

```bash
python3 examples/run_reliability_demo.py
```

---

## 策略接口

策略实现 `name`、`universe()`、`on_day(ctx)` 即可接入引擎（参考 `examples/ma_cross_strategy.py`）：

```python
from core.strategy_api import DayContext, OrderIntent, Strategy

class MyStrategy(Strategy):
    name = "my_strategy"

    def universe(self):
        return ["600000"]

    def on_day(self, ctx: DayContext) -> list[OrderIntent]:
        if ctx.trade_date.endswith("-03-10"):
            return [OrderIntent("600000", "BUY", 100, reason="示例")]
        return []
```

接口约定：
1. **无自持状态**：持仓与现金统一从 `ctx.account` 读取，以账本为准；
2. **撮合与风控后置**：涨跌停、单票 30% 上限、5% 现金底线由 `core.matcher` 统一裁决，拒单记录进 `rejected`；
3. **防未来函数**：T 日收盘后生成意图，T+1 开盘价加减滑点撮合；停牌当日允许 `ctx.bars` 缺键。

---

## 3 步跑起你自己的模拟盘

如果你想直接基于本仓库搭建自己的无人值守模拟盘，推荐复用 [`examples/starter_paper.py`](examples/starter_paper.py)（已串好文件锁、交易日历、多源行情 + `FailClosedGate`、撮合入账、双账本对账与 Webhook 通知），**无需改动 `core/` 源码**：

1. **离线试跑闭环**：
   ```bash
   python3 examples/starter_paper.py --force
   ```
2. **替换你自己的策略**：复制 `examples/starter_paper.py` 为独立脚本，只改其中的 `decide_orders(state, quotes)`，返回 `OrderRequest` 列表即可；撮合、T+1、费用和对账全部自动生效。
3. **接入实时行情与定时任务**：配好 `.env` 中的 `PBC_WEBHOOK_URL` / `PBC_WEBHOOK_FORMAT`（支持飞书 / 钉钉 / Slack）与 `PBC_DRY_RUN=false`，在交易日尾盘挂一条 cron：
   ```cron
   50 14 * * 1-5 cd /path/to/paper-bot-core && python3 examples/starter_paper.py --online --codes 600000,510300 --notify >> runtime/starter.log 2>&1
   ```

其他进阶积木（按需选用）：`data/resilience.py`（含 `DomainFailover` 多域自适应切换）、`core/review_analytics.py`（持仓周期、四态买卖标记与双模式日度盈亏热力图）、`tdx/freshness.py`（双锚点本地日线新鲜度守卫）、`core/signal_gate.py`（尾盘日线收盘口径对齐与滚动去重）、`core/lots.py`（T+1 批次仓位）、`ops/readonly_api.py`（零依赖只读状态快照与 HTTP API）、`examples/ablation_demo.py`（多 Regime 消融评估）。

---

## 测试、巡检与门禁

```bash
python3 -m ops.preflight                    # 一条命令跑完下列 5 项门禁（分步耗时 + 汇总判定）
python3 -m unittest discover -s tests -t .   # 单元测试与端到端回测校验
python3 -m ops.privacy_scan --strict         # 敏感路径 / 凭据扫描（命中即失败）
python3 -m ops.check_doc_sync                # README 模块清单与磁盘文件一致性检查
python3 -m ops.health_check                  # 离线健康巡检（加 --online 才联网）
python3 examples/run_reliability_demo.py     # 可靠性故障注入演练（零联网）
```

`ops/preflight.py` 与 `.github/workflows/ci.yml` 执行同一组命令（单测 / 隐私扫描 / 文档同步 / 示例回测 / 可靠性演练），每项都是独立子进程、退出码原样判定，任一项非零即整体失败（`--json` 输出机器可读结果）。本地与 CI 因此没有「门禁松紧不同」的缝隙。

本仓库代码采用 AI 协同开发，架构边界、故障模型与验收标准由人工定义，协作红线与提交约束写在 [AGENTS.md](AGENTS.md)，并通过上述单测、脱敏扫描与文档同步检查强制校验。

---

## 模块清单

<!-- MODULES:BEGIN -->
- `core/ablation.py`
- `core/atomic_io.py`
- `core/engine.py`
- `core/indicators.py`
- `core/ledger.py`
- `core/lots.py`
- `core/matcher.py`
- `core/metrics.py`
- `core/review_analytics.py`
- `core/signal_gate.py`
- `core/state_ledger.py`
- `core/strategy_api.py`
- `core/ticklog.py`
- `core/trading_calendar.py`
- `data/limit_pool.py`
- `data/quote.py`
- `data/resilience.py`
- `tdx/adjust.py`
- `tdx/client.py`
- `tdx/freshness.py`
- `tdx/protocol.py`
- `tdx/store.py`
- `tdx/sync.py`
<!-- MODULES:END -->

其余目录：`ops/` 为巡检、对账、守护、门禁与统一只读快照/本地只读 API（`readonly_api.py`），`notify/`（`kook.py` / `webhook.py` / `digest.py` / `delivery.py` / `mute.py`）为可选通知出口、确定性盘后复盘卡片与降噪补发层（默认 dry-run），`SKILL.md` 为 Agent Skills 开放规范指引，`examples/` 为运行示例，`tests/` 为测试套件。

---

## 配置与边界

克隆后无需配置即可运行 Demo。定制优先级从低到高：`config.py` 默认值 → 环境变量 / `.env` → `config.local.py`（已加入 `.gitignore`，仅接受全大写常量；完整键位见 `config.example.py`）。

| 环境变量 | 作用 | 默认值 |
| --- | --- | --- |
| `PBC_DATA_DIR` | 运行时数据目录（账本、缓存、日志） | `<repo>/runtime` |
| `PBC_DRY_RUN` | 通知与执行类动作干跑开关 | `true` |
| `KOOK_BOT_TOKEN` / `KOOK_CHANNEL_ID` | 可选 KOOK 通知凭据 | 空（dry-run） |
| `PBC_WEBHOOK_URL` / `PBC_WEBHOOK_FORMAT` | 通用 Webhook 地址与格式（`generic`/`feishu`/`dingtalk`/`slack`） | 空 / `generic` |

**明确边界**：不接实盘交易接口；不包含实际盈利策略；仅面向日频场景（不做分钟级高频）；公开行情源不保证历史除权与停牌数据的绝对完整。

---

## License

MIT，见 [LICENSE](LICENSE)。
