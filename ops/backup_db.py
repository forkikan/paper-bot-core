"""SQLite WAL 在线热备（纯标准库，适配 Alpine/BusyBox）。

为什么不用 `sqlite3 .backup` 命令：极简容器里没有 sqlite3 CLI；而直接 `cp` 一个
WAL 模式的库会漏掉尚未 checkpoint 的事务——备份看起来完好，恢复到一半才发现
数据缺了一段，属于最难发现的一类静默故障。

流程：源库以 `mode=ro` 只读打开 → `Connection.backup()` 在线拷到同目录 `.tmp`
→ 对 `.tmp` 跑 `PRAGMA quick_check` → 通过才 `os.replace` 原子替换目标备份。
任一步失败清理 `.tmp`、保留旧备份，返回非零退出码。
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

__all__ = ["backup_db", "main"]


def _ro_uri(path: Path) -> str:
    return f"{path.resolve().as_uri()}?mode=ro"


def _quick_check(path: Path) -> str:
    conn = sqlite3.connect(_ro_uri(path), uri=True)
    try:
        return str(conn.execute("PRAGMA quick_check").fetchone()[0])
    finally:
        conn.close()


def backup_db(src: Path | str, dest: Path | str) -> dict:
    """在线热备，返回 `{"ok", "code", "error", "dest"}`。

    退出码语义：`0` 成功 / `1` 备份或校验失败 / `2` 源库不存在。
    """
    source = Path(src)
    target = Path(dest)
    if not source.is_file():
        return {"ok": False, "code": 2, "error": f"源库不存在：{source}", "dest": str(target)}

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp"
    )
    os.close(fd)
    tmp = Path(tmp_name)
    src_conn = None
    dst_conn = None
    try:
        src_conn = sqlite3.connect(_ro_uri(source), uri=True)
        dst_conn = sqlite3.connect(str(tmp))
        src_conn.backup(dst_conn)
        # 源库为 WAL 时 backup 会带入 WAL 文件头；切回 DELETE 让热备成品自包含，
        # 避免只读打开（mode=ro）因缺 -shm 文件失败。
        dst_conn.execute("PRAGMA journal_mode=DELETE")
        dst_conn.close()
        dst_conn = None
        verdict = _quick_check(tmp)
        if verdict.lower() != "ok":
            return {
                "ok": False, "code": 1,
                "error": f"quick_check 未通过：{verdict}", "dest": str(target),
            }
        os.replace(tmp, target)
        return {"ok": True, "code": 0, "error": "", "dest": str(target)}
    except Exception as exc:  # noqa: BLE001 —— CLI 旁路模块，异常转结构化结果
        return {
            "ok": False, "code": 1,
            "error": f"{type(exc).__name__}: {exc}", "dest": str(target),
        }
    finally:
        for conn in (dst_conn, src_conn):
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
        try:
            tmp.unlink()
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="SQLite WAL 在线热备 + quick_check 校验")
    ap.add_argument("--src", required=True, help="源库路径")
    ap.add_argument("--dest", required=True, help="备份目标路径")
    args = ap.parse_args(sys.argv[1:] if argv is None else argv)
    rep = backup_db(args.src, args.dest)
    if rep["ok"]:
        print(f"备份完成：{rep['dest']}")
    else:
        print(f"备份失败：{rep['error']}", file=sys.stderr)
    return rep["code"]


if __name__ == "__main__":
    sys.exit(main())
