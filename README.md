# paper-bot-core

一个**零第三方依赖**的 A 股模拟盘工程底座：交易日历、多源行情、涨跌停撮合、双账本对账、
审计日志，以及一套**能约束 AI 协同开发**的门禁。

它不是策略库，也不是交易系统。它解决的是「策略之外的所有事」——那些写起来枯燥、但
一旦出错就会让所有回测结论失真的部分。

> 定位：**在边缘设备上跑得动、在无人值守下不出静默错误、被 AI 改过之后仍然可验证。**

---

## 为什么值得一看

绝大多数「量化框架」把精力花在策略表达力上，而生产环境的真实故障是这样的：

| 真实故障 | 常见框架的反应 | 本项目的做法 |
| --- | --- | --- |
| 行情源挂起，整链每跳都死等自己的 timeout | 卡住 | `ChainBudget` 整链预算，按剩余时间分配每跳 timeout |
| 已知挂掉的源被反复撞 | 每次都重试一遍 | `SourceCircuit` 源级短冷却（5s / 限流 20s），成功即清零 |
| 跨年后假日表没更新，把春节当交易日 | 静默错 | `ops.health_check` 报「静态表未覆盖今年」 |
| 汇总表与流水对不上，净值从此偏移 | 无人发现 | `ops.reconcile` 回放流水重建现金与持仓，对不上就退出 1 |
| 进程崩了被 cron 默默拉起，**没人知道** | 无感 | `ops.guard` 拉起后推一条告警，当日限流防刷屏 |
| 盘中改了参数，上午的意图和已入账的对不上 | 难复现 | `in_change_freeze()` 交易日 09:15–15:05 拒绝变更 |
| AI 改完代码，注释里留着真实路径和 token | 上线才发现 | `ops.privacy_scan` 命中即失败，挂在单测里 |

一句话：**这些机制的价值不在于「让程序跑起来」，而在于「让错误没法安静地活着」。**

---

## 架构

```mermaid
flowchart TB
    subgraph 数据层
        TDX["tdx/<br/>通达信协议 · 增量落盘 · 复权"]
        Q["data/quote.py<br/>多源行情"]
        R["data/resilience.py<br/>超时预算 · 源级熔断"]
        LP["data/limit_pool.py<br/>涨跌停价"]
    end

    subgraph 引擎层
        CAL["core/trading_calendar.py<br/>交易日历 · 冻结窗口"]
        IND["core/indicators.py<br/>MA/EMA/MACD/RSI/ATR"]
        MET["core/metrics.py<br/>CAGR · 夏普 · 卡玛 · 胜率"]
        SA["core/strategy_api.py<br/>策略协议"]
        M["core/matcher.py<br/>涨跌停 · 滑点 · 费用"]
        L["core/ledger.py<br/>流水 + 汇总"]
        SL["core/state_ledger.py<br/>状态账本"]
        E["core/engine.py<br/>日频回测闭环"]
        TL["core/ticklog.py<br/>审计日志"]
    end

    subgraph 运维层
        HC["ops/health_check.py"]
        RC["ops/reconcile.py"]
        GD["ops/guard.py"]
        DS["ops/check_doc_sync.py"]
        PS["ops/privacy_scan.py"]
    end

    TDX --> Q
    R --> Q
    Q --> E
    CAL --> E
    MET --> E
    SA --> E
    E --> M --> L --> SL
    E --> TL
    L --> RC
    Q --> HC
    RC --> HC
    PS --> DS
```

依赖是**单向**的：数据层不知道引擎存在，撮合器不知道账本存在，策略不知道撮合器存在。
每一层都能单独 import、单独测试。

---

## 快速开始

```bash
git clone <repo> && cd paper-bot-core
python3 examples/run_demo_backtest.py     # 无需联网，无需安装任何依赖
```

输出（真实运行结果，80 个交易日、随机种子固定）：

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

跑测试与门禁：

```bash
python3 -m unittest discover -s tests -t .     # 全绿才可提交
python3 -m ops.privacy_scan --strict           # 脱敏：命中即失败
python3 -m ops.check_doc_sync                  # README 模块清单 ↔ 磁盘
python3 -m ops.health_check                    # 巡检（--online 才联网）
```

---

## 零依赖与边缘部署

全仓库只用 Python 3.10+ 标准库：`sqlite3` `urllib` `socket` `struct` `json` `threading`。
没有 `numpy` / `pandas` / `requests`。

这不是洁癖，是部署约束：目标环境是 1 GB 内存的 ARM 路由器、Alpine/musl 容器、以及
「装不上 wheel」的内网机器。

| 维度 | 本项目的取舍 |
| --- | --- |
| 依赖 | 标准库 only，`git clone` 即可运行 |
| 内存 | 无全量加载：日线按标的流式写入 SQLite，回测按代码逐只读 |
| 落盘 | WAL 模式，每笔成交一个事务——被杀最多丢「正在写的那一笔」 |
| 网络 | 所有联网路径都有 timeout 和预算，默认路径完全离线 |

已验证：在 `aarch64 + Alpine/musl + 1 GB 内存` 的设备上跑通日频同步与回测。

---

## SRE 视角的四个设计

### 1. 超时预算：整链有总预算，而不是每跳各等各的

多源容灾的朴素写法是 `for src in sources: try(src, timeout=6)`。三个源全部挂起时，
一次取价要 18 秒——分钟级的盘中窗口直接被打穿，而且下一次调用仍然从头再撞一遍。

```python
budget = ChainBudget(10.0)
for src in circuit.order(["tdx", "tencent", "sina"]):
    tmo = budget.slice(cap=6.0)          # min(cap, remaining)
    if tmo <= 0:
        break                            # 预算耗尽：先返回已取到的，不再死等
```

配套的 `SourceCircuit` 记「冷却截止时间」：普通超时冷却 5 秒，命中限流/挑战页冷却
20 秒并立刻切下一源，成功一次即清零。**短 TTL 是刻意的**——永久封杀会在源恢复后
仍然绕开它，反而降低可用性。

### 2. 双账本：流水是唯一真相，汇总是可重建的缓存

`trades` 是 append-only 的流水，永不修改；`accounts.cash` / `positions.shares` 是为
查询而维护的汇总。汇总只在 `apply_trade` 里更新，一旦某次写入异常或有人手工改库，
两者就分叉了——此后所有净值、回撤、收益都建立在错误基数上，**而且不会报错**。

所以 `ops/reconcile.py` 从 `initial_cash` 出发把流水重放一遍，与汇总逐项比：

```bash
python3 -m ops.reconcile --db runtime/paper.db            # 退出码 0/1
python3 -m ops.reconcile --db runtime/paper.db --json     # 机器可读
```

引擎另外维护一份**内存账**（`mirror`），与 SQLite 账本相互独立地从成交结果累计。
回测结束时三本账（流水回放 / 汇总 / 引擎内存）必须一致——这是 Demo 与单测都在断言的事。

### 3. 交易日历：失效是静默的

静态假日表只写到某一年。跨年后它不报错、不抛异常，只是把新年份的每一天都当作
「工作日 = 交易日」——听起来勉强能用，直到春节。所以：

* `is_trading_day(day, allow_probe=False)` 纯静态判定，不发网络；
* 盘中用 09:33 之后的行情探针自证（此时接口才会刷出「今日」的日期）；
* `ops/health_check` 额外报「静态表覆盖年份」和 override 文件年龄；进入最后覆盖年的
  12 月（距年底不足 30 天）会提前 `warn`，催你补次年公告，而不是元旦当天才 `fail`。

官方次年休市公告发布后，**零改代码**即可覆盖：在 `config.DATA_DIR`（默认 `runtime/`）放一份
`cn_holidays.json`：

```json
{
  "holidays": ["2027-01-01", "2027-02-08", "2027-02-12"],
  "extra_open": ["2027-02-07"]
}
```

* `holidays`：追加到静态表之上的休市日；
* `extra_open`：调休工作日，优先级高于周末与静态假日（上例把周六 02-07 改成交易日）；
* 日期接受 `YYYY-MM-DD` / `YYYYMMDD` 等写法；文件损坏或字段缺失时安全退化为静态表，不会抛异常。

### 4. 变更冻结窗口

```bash
python3 -m core.trading_calendar --freeze    # 退出码 3 = 冻结中
```

交易日 09:15–15:05 内不改任何影响撮合 / 账本 / 回放的代码与配置。理由不是流程洁癖：
盘中进程随时可能加载到半新半旧的代码，而回放引擎一旦参数变了，上午产出的意图就会
和已入账的对不上。**代价不对称**——多冻一会儿无害，盘中误改可能留下撤不回来的账。

---

## 插件化策略

策略只需要三个成员（继承 `Strategy` 或鸭子类型都行）：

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

三条约定，都是为了让「回测好看、实盘错位」这类问题不可能发生：

1. **策略不记自己的持仓**。要看持仓读 `ctx.account["positions"]`，那是账本的真相。
2. **策略不判断能不能成交**。涨跌停、流动性、单票 30% 上限、5% 现金底线全在
   `core.matcher` 里；被拒是常态，引擎把原因记进 `rejected`，不抛异常。
3. **策略容忍缺键**。停牌当日该代码不在 `ctx.bars` / `ctx.prices` 里。

时序上防未来函数：T 日收盘后策略看到截至 T 日的日线并产出意图，**T+1 开盘**按开盘价
加减滑点撮合。用信号那根 bar 的收盘价成交，等于「看着结果下单」，回测会系统性偏乐观。

参考实现：`examples/ma_cross_strategy.py`（40 行，含注释）。

---

## AI 协同治理

这个仓库的另一半目的是回答一个问题：**当代码主要由 AI 写时，怎么保证它还是可靠的？**

答案不是「让 AI 更小心」，而是**把不变量变成会让测试变红的断言**：

* `AGENTS.md` 定义协作规范：红线、单测门禁、Feature Flag、文档同步、回滚策略；
* `ops/privacy_scan.py` 让「注释里漏了真实路径/token」变成一次失败的测试；
* `ops/check_doc_sync.py` 让文档漂移变成一次失败的检查；
* `ops/reconcile.py` 让账本分叉在巡检里暴露；
* 完整单测覆盖撮合口径、账本事务、协议契约、交易日历、跨年预警与 Demo 端到端
  （用例数随版本增长，以 `python3 -m unittest discover -s tests -t .` 的输出为准）。

门禁的设计原则：**宁可误报，不可漏报**；误报的成本是看一眼，漏报的成本是上线后
才发现。豁免需要在行尾写明理由（`# privacy-ok: ...`），且豁免项会被单独列出、
必须被人看到。

---

## 模块清单

<!-- MODULES:BEGIN -->
- `core/atomic_io.py`
- `core/engine.py`
- `core/indicators.py`
- `core/ledger.py`
- `core/matcher.py`
- `core/metrics.py`
- `core/state_ledger.py`
- `core/strategy_api.py`
- `core/ticklog.py`
- `core/trading_calendar.py`
- `data/limit_pool.py`
- `data/quote.py`
- `data/resilience.py`
- `tdx/adjust.py`
- `tdx/client.py`
- `tdx/protocol.py`
- `tdx/store.py`
- `tdx/sync.py`
<!-- MODULES:END -->

`core/metrics.py` 的五个绩效函数（年化收益、夏普、卡玛、胜率、盈亏比）在样本不足时返回 `None`
而非 0；`BacktestResult` 以只读属性暴露它们，并可用 `to_dict()` / `export_json(path)` 导出报告。

`core/atomic_io.py` 提供 `atomic_write_bytes` / `atomic_write_text` / `atomic_write_json`：
同目录临时文件 → `fsync` → `os.replace`，任一步失败清理 `.tmp` 且保留旧文件；交易日历探针
缓存、进程守护计数与除权缓存均通过它落盘。

`notify/kook.py` 是可选的通知出口（默认 dry-run），`ops/` 是运维与门禁工具，
`examples/` 是 Demo，`tests/` 是单测。

---

## 配置

克隆后**无需任何配置**即可跑 Demo：`config.py` 自带可用默认值（数据目录指向
`runtime/`，通知默认 dry-run）。

需要定制时，优先创建 `config.local.py`（已在 `.gitignore` 里），而不是改 `config.py`：

```python
# config.local.py —— 用 Python 赋值覆盖任意键
DATA_DIR = Path("/mnt/data/paper")
MAX_SINGLE_WEIGHT = 0.25
PROCESS_PATTERNS = [("run_bot.py", "行情守护")]
```

只接受全大写常量；改 `config.py` 本身会让 `git status` 变脏，也会在升级时制造冲突。
`config.example.py` 是与 `config.py` 同内容的只读模板，方便一眼看全所有可调项。

三层定制，优先级从低到高：`config.py` 默认值 → 环境变量 / `.env` → `config.local.py`。
所有凭据只从环境变量读，仓库里不落真实值。

主要环境变量：

| 变量 | 作用 | 默认 |
| --- | --- | --- |
| `PBC_DATA_DIR` | 运行时目录（账本、行情缓存、日志） | `<repo>/runtime` |
| `PBC_DRY_RUN` | 通知与下单类动作的干跑开关 | `true` |
| `KOOK_BOT_TOKEN` / `KOOK_CHANNEL_ID` | 可选通知出口 | 空（即 dry-run） |

---

## 边界

明确不做什么，避免误用：

* **不接实盘交易接口**。撮合是模拟的，成交价由盘口 + 滑点模型推定。
* **不含任何具体策略**。Demo 的双均线只为验证接口，不构成任何收益预期。
* **不做分钟级高频**。日历、撮合、账本都按日频设计；分钟级需要另做时钟与幂等。
* **不保证历史数据准确**。行情来自公开接口，除权与停牌处理有边界情况未覆盖。

---

## License

MIT，见 [LICENSE](LICENSE)。
