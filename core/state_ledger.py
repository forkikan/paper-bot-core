"""逐交易日状态台账：一天一行 JSONL，让「当时是什么状态」可以被回看。

为什么要有它：全量快照什么都有，但太大、结构还会变，读几百天来分组统计既慢又脆。
这里只留**派生状态**，一天一行、键稳定，分组统计（`summarize`）一次读完。

三条契约（单测逐条钉住）：

  1. **同一天只占一行**：重跑 / 回补同一天是覆盖而不是追加，否则每个分组统计都会
     把那天算两遍；
  2. **分半写入互不覆盖**：`write_state` 立起整天的记录，`patch_state` 只补自己那一
     半——两个写入方先后写同一天，谁也不会把对方写掉；没有基准记录时 patch 是
     no-op 并返回 False（宁可报「没记上」，也不凭空造一条只有半边的记录）；
  3. **坏行跳过不致命**：一行 JSON 损坏不能让整本台账读不出来。

分组键（默认字段名 `key`）由写入方在写入时算好并存下来，读的时候**不重算**：
分档规则以后改了，历史记录也不能被悄悄改写，否则过去所有对比都成了谎话。
`make_key` 负责拼键，并把缺失维度（`None` / 空串）单独归到 `unknown` 一档——
缺失是独立的一组，绝不能静默混进最常见的那个桶里。

dry-run **不写**台账：dry 之后不会有真实的另一半来补，会留下一条看起来「坏了」
的记录。

`check_integrity` 是这份文件自己的对账：行数、重复日期、日期顺序、坏行，
供巡检（`ops/health_check.py`）只读调用。
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import tempfile
from typing import Callable, Iterator

import config

SCHEMA_VERSION = 1
UNKNOWN = "unknown"

__all__ = [
    "SCHEMA_VERSION",
    "UNKNOWN",
    "ledger_path",
    "make_key",
    "write_state",
    "patch_state",
    "load",
    "summarize",
    "check_integrity",
]


def ledger_path(root: Path | str | None = None) -> Path:
    """台账文件位置：`<DATA_DIR>/state/history.jsonl`。"""
    return Path(root or config.DATA_DIR) / "state" / "history.jsonl"


def make_key(*parts) -> str:
    """把若干维度拼成分组键。

    `make_key("above", "GREEN", "normal")` → ``above|GREEN|normal``；
    `make_key(None, "RED", "")` → ``unknown|RED|unknown``。
    """
    out = []
    for p in parts:
        if p is None:
            out.append(UNKNOWN)
        else:
            s = str(p).strip()
            out.append(s if s else UNKNOWN)
    return "|".join(out)


def _merge(old: dict, patch: dict) -> dict:
    """浅合并，嵌套 dict 再下一层：两个写入方各填自己的半边，互不覆盖。
    `None` 值不覆盖——「我这半边没数据」不等于「把对方的数擦掉」。"""
    out = dict(old)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        elif v is not None:
            out[k] = v
    return out


def load(path: Path | str | None = None) -> dict[str, dict]:
    """全部记录，按 trade_date 索引。文件不存在 = 空台账；坏行跳过。"""
    p = Path(path or ledger_path())
    if not p.is_file():
        return {}
    out: dict[str, dict] = {}
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        d = rec.get("trade_date")
        if d:
            out[str(d)] = rec
    return out


@contextmanager
def _file_lock(path: Path | str | None) -> Iterator[None]:
    p = Path(path or ledger_path())
    p.parent.mkdir(parents=True, exist_ok=True)
    lock_path = p.with_name(p.name + ".lock")
    with lock_path.open("a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _write(records: dict[str, dict], path: Path | str | None) -> None:
    p = Path(path or ledger_path())
    p.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(
        json.dumps(records[d], ensure_ascii=False, sort_keys=True)
        for d in sorted(records)
    )
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=f".{p.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body + "\n")
        os.replace(tmp, p)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_state(trade_date: str, record: dict, *, path: Path | str | None = None) -> dict:
    """插入或替换一整天（与已有的那天浅合并）。返回最终落盘的那条记录。"""
    if not trade_date:
        raise ValueError("state record needs trade_date")
    rec = dict(record)
    rec["v"] = SCHEMA_VERSION
    rec["trade_date"] = trade_date
    with _file_lock(path):
        records = load(path)
        prev = records.get(trade_date)
        records[trade_date] = _merge(prev, rec) if prev else rec
        _write(records, path)
        return records[trade_date]


def patch_state(trade_date: str, patch: dict, *, path: Path | str | None = None) -> bool:
    """往已有的一天里补半边。当天没有基准记录时返回 False、什么都不写。"""
    if not trade_date:
        return False
    with _file_lock(path):
        records = load(path)
        base = records.get(trade_date)
        if base is None:
            return False
        records[trade_date] = _merge(base, patch)
        _write(records, path)
        return True


def summarize(
    records: dict[str, dict] | None = None,
    *,
    key_field: str = "key",
    path: Path | str | None = None,
    count_if: dict[str, Callable[[dict], bool]] | None = None,
) -> dict[str, dict]:
    """按分组键统计天数——看某一组到底攒够了几天、能不能下结论的最便宜办法。

    每组返回 ``{days, first, last}``；`count_if` 里每个 ``名字: 判断函数`` 额外
    计一个 ``with_<名字>`` 字段（例如统计有多少天带了决策半边）。
    """
    records = load(path) if records is None else records
    out: dict[str, dict] = {}
    for d in sorted(records):
        rec = records[d]
        k = rec.get(key_field) or UNKNOWN
        slot = out.setdefault(k, {"days": 0, "first": d, "last": d})
        slot["days"] += 1
        slot["last"] = d
        for name, fn in (count_if or {}).items():
            slot[f"with_{name}"] = slot.get(f"with_{name}", 0) + (1 if fn(rec) else 0)
    return out


def check_integrity(path: Path | str | None = None) -> dict:
    """台账自检（只读）：坏行、重复日期、日期乱序、缺 trade_date 的行。

    `ok` = 以上四类都为零。文件不存在也算 ok（未启用不是故障），
    但 `exists=False` 会让调用方知道这份台账还没开始记。
    """
    p = Path(path or ledger_path())
    rep = {
        "path": str(p),
        "exists": p.is_file(),
        "ok": True,
        "lines": 0,
        "bad_lines": [],
        "duplicate_dates": [],
        "missing_dates": 0,
        "unsorted": False,
    }
    if not rep["exists"]:
        return rep
    seen: dict[str, int] = {}
    last = ""
    for no, raw in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        if not raw.strip():
            continue
        rep["lines"] += 1
        try:
            rec = json.loads(raw)
        except ValueError:
            rep["bad_lines"].append(no)
            continue
        if not isinstance(rec, dict) or not rec.get("trade_date"):
            rep["missing_dates"] += 1
            continue
        d = str(rec["trade_date"])
        if d in seen:
            rep["duplicate_dates"].append(d)
        seen[d] = no
        if d < last:
            rep["unsorted"] = True
        last = d
    rep["ok"] = not (rep["bad_lines"] or rep["duplicate_dates"] or rep["missing_dates"] or rep["unsorted"])
    return rep
