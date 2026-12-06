"""统一原子落盘原语（纯标准库，零环境依赖）。

为什么要统一：散落在各处的 `write_text` / 固定 `.tmp` 名 + `replace`，在定时任务
并发或进程被打断时会留下半截 JSON。下游读到半截文件往往「解析失败就当没有」，
于是故障是静默的——状态悄悄回退、计数悄悄归零，没人知道。

本模块把落盘收敛成一条路径：

  1. 在**目标同目录**用 `tempfile.mkstemp` 建唯一临时文件（跨文件系统 rename 不原子）；
  2. 写入 → `flush()` → `os.fsync(fd)`（掉电也不留半截）；
  3. `os.replace(tmp, target)` 原子替换；
  4. 任一步失败都清理临时文件并向上抛错，原目标文件绝不被改写。

序列化在临时文件创建**之前**完成，所以对象不可 JSON 序列化时不会产生任何残留。
按 `AGENTS.md` §2.4，import 本模块不做 IO、不读环境变量。
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

__all__ = ["atomic_write_bytes", "atomic_write_text", "atomic_write_json"]


def atomic_write_bytes(path: Path | str, data: bytes, *, fsync: bool = True) -> Path:
    """原子写字节串，返回目标 `Path`。父目录不存在时自动创建。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            if fsync:
                os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        # 写 / fsync / replace 任一环节失败：残留临时文件必须清掉，原目标不动。
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return target


def atomic_write_text(
    path: Path | str,
    text: str,
    *,
    encoding: str = "utf-8",
    fsync: bool = True,
) -> Path:
    """原子写文本，编码错误在落盘前抛出，不产生临时文件。"""
    return atomic_write_bytes(path, text.encode(encoding), fsync=fsync)


def atomic_write_json(
    path: Path | str,
    obj: Any,
    *,
    indent: int | None = None,
    ensure_ascii: bool = False,
    fsync: bool = True,
) -> Path:
    """原子写 JSON；不可序列化的对象在落盘前抛错，旧文件保持不变。"""
    text = json.dumps(obj, indent=indent, ensure_ascii=ensure_ascii)
    return atomic_write_text(path, text, encoding="utf-8", fsync=fsync)
