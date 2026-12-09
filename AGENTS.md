# AGENTS.md —— 仓库协作与门禁约束

本文件约束参与本仓库开发的人与 AI Agent。凡能写成自动化检查的规则，均以脚本或单测为准。

## 0. 开工前基线检查

```bash
python3 -m unittest discover -s tests -t .    # 全量单测
python3 -m ops.privacy_scan --strict          # 隐私与凭据扫描
python3 -m ops.check_doc_sync                 # 文档与模块清单同步
python3 -m core.trading_calendar --freeze     # 是否处于变更冻结窗口
```

基线未全绿前不要叠加功能改动；先确认失败原因再动手。

## 1. 硬红线

1. **账本流水只追加**：账本库只通过 `core.ledger.Ledger` API 写入，禁止手工 `UPDATE accounts SET cash=...` 或删除 `trades` 记录。
2. **冻结窗口不改核心逻辑**：交易日 `09:15–15:05`（`config.FREEZE_WINDOW`）内仅允许改文档、测试与注释，不改撮合、账本与回放逻辑。
3. **凭据与本机路径不入库**：token、密码、真实路径一律走环境变量、`.env` 或 `config.local.py`。`ops/privacy_scan` 是兜底检查，误报须在行尾标注 `# privacy-ok: 理由`。
4. **不弱化门禁或删断言**：门禁或单测失败先修源码；若确系测试断言有误，需在 commit message 中说明原因。
5. **零第三方依赖**：全仓仅使用 Python 3.10+ 标准库，不引入第三方包。
6. **核心路径必带单测**：改动 `core.matcher`（费用/涨跌停）、`core.ledger`（事务边界）或 `core.engine`（T 日信号 / T+1 成交时序）必须先补失败测试再修改。

## 2. 变更与模块约定

### 2.1 先写复现测试，再修实现
修复 bug 时先加一条当前会红的单测，再修改实现直至全绿。

### 2.2 一次只做一件事
改动范围与 commit message 保持一致，不顺手重构无关文件或做全局格式化。

### 2.3 公开接口同步更新
修改公开函数签名时，同一提交内同步更新：所有调用方、对应单测、以及 `README.md` / docstring。

### 2.4 模块归档位置

| 内容 | 目录 | 进 `README.md` 模块清单 |
| --- | --- | --- |
| 纯函数 / 账本 / 引擎 / 日历 | `core/` | 是 |
| 多源行情与容灾 | `data/` | 是 |
| 通达信协议与复权落盘 | `tdx/` | 是 |
| 运维脚本与门禁 | `ops/` | 否 |
| 通知出口与降噪 | `notify/` | 否 |
| 示例与 Demo | `examples/` | 否 |
| 单元测试 | `tests/` | 否 |

`core/` 下的模块须可独立 import：**import 时不做 IO、不读环境变量、不联网**。

## 3. 开关与可观测性

- **Feature Flag**：影响交易判定的新逻辑默认走 `getattr(config, "ENABLE_XYZ", False)`，并在 `config.py` / `config.example.py` 说明影响面；关闭时行为与改动前一致，稳定后及时清理。
- **禁止静默吞错**：`except` 吞掉异常时必须注明原因并留下可检索日志。
- **巡检优先级**：`ops/health_check.py` 优先检查易静默损坏的项（存储可写、库完整性、对账、日历有效期），再查进程与网络。

## 4. 提交前验收与 CI

本地提交前与 GitHub Actions（`.github/workflows/ci.yml`）执行同一组五项门禁，本地全部通过后再推送：

```bash
python3 -m unittest discover -s tests -t .
python3 -m ops.privacy_scan --strict
python3 -m ops.check_doc_sync
python3 examples/run_demo_backtest.py
python3 examples/run_reliability_demo.py
```

五项可以用一条命令串起来跑（分步耗时 + 汇总判定 + 非零退出码，`--json` 供 CI/归档）：

```bash
python3 -m ops.preflight          # 退出码 0 全通过 / 1 有失败 / 2 环境或参数问题
```

`ops.preflight` 只是**按顺序起子进程**，不实现也不放宽任何一条检查：每项退出码原样作为判定依据。手工逐条跑与走封装必须等价，出现差异以逐条为准并修封装。

## 5. 回滚顺序

按代价从低到高优先选择：

1. 关闭对应 Feature Flag；
2. `git revert` 单次提交；
3. 用 `ops/reconcile.py` 确认差异范围后，从热备库恢复；
4. 涉及账本改动前先留备份，最后才考虑人工修库并立刻复核对账。

## 6. Agent 协作补充约束

1. **先读后写**：修改任何文件前先读取当前内容，不凭记忆假设签名或字段名。
2. **不确定就停下确认**：不编造未验证的 API、字段或文件路径。
3. **尊重已有边界注释**：删除解释「为什么不能那样做」的注释前先核对上下文。
4. **汇报附真实输出**：说明「已完成」时附带实际执行的命令与退出结果（单测数、扫描命中数、文档同步结果）。
