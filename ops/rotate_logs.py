"""copytruncate 日志轮转（纯标准库）。

为什么不直接 rename：常驻进程拿着打开的 fd 继续往旧文件写，rename 之后新日志会
无声地消失在已 unlink 的 inode 里。copytruncate 先在**同目录**写 gzip 临时文件、
确认成功后 `os.replace` 归档，再原地 `truncate(0)`——inode 不变，进程无感。

目录锁 `.rotate.lock` 用 `mkdir()` 的原子性防并发重入，退出时 `rmdir()` 释放；
锁冲突直接跳过（宁可少轮转一次，不可两个进程同时截同一个文件）。
"""

from __future__ import annotations

import argparse
import gzip
import os
import shutil
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator

__all__ = ["rotate_logs", "main"]

LOCK_NAME = ".rotate.lock"


@contextmanager
def _lock(root: Path, dry_run: bool) -> Iterator[bool]:
    if dry_run:
        yield True                     # dry-run 不创建任何文件，包括锁
        return
    lock = root / LOCK_NAME
    try:
        lock.mkdir()
    except FileExistsError:
        yield False
        return
    try:
        yield True
    finally:
        try:
            lock.rmdir()
        except OSError:                # noqa: BLE001 —— 锁目录被外部动过，不阻断主流程
            pass


def rotate_logs(
    root: Path | str,
    *,
    max_bytes: int = 5 * 1024 * 1024,
    keep_days: int = 30,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict:
    """扫描顶层 `*.log`，超限的 copytruncate 归档并清理旧归档。"""
    base = Path(root)
    at = now if now is not None else datetime.now()
    stamp = at.strftime("%Y%m%d%H%M%S")
    with _lock(base, dry_run) as acquired:
        if not acquired:
            return {"skipped": True, "rotated": 0, "removed": 0}

        rotated = 0
        removed = 0
        archive = base / "archive"
        for path in sorted(base.glob("*.log")):
            if not path.is_file() or path.stat().st_size <= max_bytes:
                continue
            rotated += 1
            if dry_run:
                continue
            archive.mkdir(parents=True, exist_ok=True)
            final = archive / f"{path.name}.{stamp}.gz"
            suffix = 1
            while final.exists():
                final = archive / f"{path.name}.{stamp}-{suffix}.gz"
                suffix += 1
            fd, tmp_name = tempfile.mkstemp(
                dir=str(archive), prefix=".rotate.", suffix=".tmp"
            )
            os.close(fd)
            try:
                with path.open("rb") as src, gzip.open(tmp_name, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                os.replace(tmp_name, final)
            finally:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
            # 归档已落盘，才原地截断：保留 inode，常驻进程继续写同一个文件。
            with path.open("r+b") as fh:
                fh.truncate(0)

        if not dry_run and archive.is_dir():
            cutoff = at.timestamp() - max(0, int(keep_days)) * 86400
            for old in archive.glob("*.gz"):
                try:
                    if old.stat().st_mtime < cutoff:
                        old.unlink()
                        removed += 1
                except OSError:            # noqa: BLE001 —— 单个坏归档不阻断整轮
                    pass
        return {"skipped": False, "rotated": rotated, "removed": removed}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="copytruncate 日志轮转（保留 inode）")
    ap.add_argument("--root", required=True, help="日志所在目录")
    ap.add_argument("--max-bytes", type=int, default=5 * 1024 * 1024)
    ap.add_argument("--keep-days", type=int, default=30)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(sys.argv[1:] if argv is None else argv)
    rep = rotate_logs(
        args.root,
        max_bytes=args.max_bytes,
        keep_days=args.keep_days,
        dry_run=args.dry_run,
    )
    print(f"轮转 {rep['rotated']} 个，清理 {rep['removed']} 个，跳过={rep['skipped']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
