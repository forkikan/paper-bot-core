"""通用引擎层：交易日历、指标、撮合、账本、审计日志、策略接口。

模块之间是**单向依赖**，没有循环：

    trading_calendar  ─┐
    indicators        ─┤
    matcher  ← data.*  ├→  ledger  →  state_ledger
    strategy_api      ─┘        ↑
                       engine ──┘

`ledger` 只依赖 `matcher` 的 `MatchResult` 结构；`engine` 是把两边粘起来的
薄壳。改任何一层的接口前，先跑 `python3 -m unittest discover -s tests -t .`。

这里刻意**不做** `from .ledger import Ledger` 这类重导出：包内模块互相 import
时一旦有人在 `__init__` 里聚合，就会出现「import core 触发 ledger 触发 matcher
触发 config 触发 core」的隐形依赖环。用法始终写全路径 `core.ledger.Ledger`。
"""
