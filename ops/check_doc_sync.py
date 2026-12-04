"""文档/代码索引一致性门禁：README 里列的模块，必须和磁盘上真实存在的文件对得上。

为什么需要它：文档漂移从来不是「一次写错」，而是「每次删/改文件时忘了同步」。
累积到某天，新人按 README 找 `core/foo.py`，找不到，然后开始怀疑整份文档。
靠人记得同步是不现实的，所以把它做成一个**能在 CI 和 pre-commit 里跑的检查**。

约定：README.md 中用一对注释标记圈出模块清单，中间每行一个反引号包裹的路径：

    <!-- MODULES:BEGIN -->
    - `core/ledger.py` — 双账本
    - `core/matcher.py` — 撮合
    <!-- MODULES:END -->

检查两个方向：

* README 提到但文件不存在 → **缺失**（fail，文档骗人）
* 文件存在但 README 没提 → **未登记**（warn，可豁免 `ops/` `tests/` 等）

用法：

    python3 -m ops.check_doc_sync            # 检查，退出码 0/1
    python3 -m ops.check_doc_sync --list     # 打印当前应写入 README 的清单
    python3 -m ops.check_doc_sync --fix      # 用磁盘实况重写标记区块
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

__all__ = ["collect_files", "parse_readme", "check", "rewrite_block"]

ROOT = Path(__file__).resolve().parent.parent
BEGIN = "<!-- MODULES:BEGIN -->"
END = "<!-- MODULES:END -->"
PATH_RE = re.compile(r"`([\w./-]+\.py)`")

# 这些目录里的文件必须在 README 登记；其余目录（ops/tests/notify）允许不登记
REQUIRED_DIRS = ("core", "data", "tdx")
SKIP_NAMES = {"__init__.py"}


def collect_files(root: Path = ROOT) -> list[str]:
    """仓库内所有 .py 的相对路径（跳过 __pycache__ 与 tests）。"""
    out: list[str] = []
    for p in sorted(root.rglob("*.py")):
        rel = p.relative_to(root)
        if "__pycache__" in rel.parts or rel.parts[0] == "tests":
            continue
        out.append(rel.as_posix())
    return out


def parse_readme(readme: Path = ROOT / "README.md") -> list[str]:
    """取出标记区块内声明的路径；没有标记返回空列表。"""
    if not readme.is_file():
        return []
    text = readme.read_text(encoding="utf-8")
    if BEGIN not in text or END not in text:
        return []
    block = text.split(BEGIN, 1)[1].split(END, 1)[0]
    return PATH_RE.findall(block)


def check(root: Path = ROOT) -> dict:
    """返回 {ok, missing, unlisted, declared}。"""
    actual = set(collect_files(root))
    declared = parse_readme(root / "README.md")

    missing = [p for p in declared if p not in actual]
    unlisted = []
    for p in sorted(actual):
        parts = Path(p).parts
        if len(parts) > 1 and parts[0] in REQUIRED_DIRS and Path(p).name not in SKIP_NAMES:
            if p not in declared:
                unlisted.append(p)
    return {
        "ok": not missing and not unlisted and bool(declared),
        "missing": missing,
        "unlisted": unlisted,
        "declared": declared,
        "note": "" if declared else f"README 缺少 {BEGIN} / {END} 标记区块",
    }


def rewrite_block(root: Path = ROOT) -> str:
    """按磁盘实况重写标记区块（保留区块外内容不动），返回新文本。"""
    readme = root / "README.md"
    text = readme.read_text(encoding="utf-8")
    if BEGIN not in text or END not in text:
        raise RuntimeError("README 里没有模块标记区块，先手工加上再 --fix")
    head, rest = text.split(BEGIN, 1)
    _, tail = rest.split(END, 1)
    lines = []
    for p in collect_files(root):
        parts = Path(p).parts
        if len(parts) <= 1 or parts[0] not in REQUIRED_DIRS or Path(p).name in SKIP_NAMES:
            continue
        lines.append(f"- `{p}`")
    body = "\n" + "\n".join(lines) + "\n"
    return f"{head}{BEGIN}{body}{END}{tail}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="README 模块清单 ↔ 磁盘文件 一致性检查")
    ap.add_argument("--list", action="store_true", help="打印磁盘上全部模块路径")
    ap.add_argument("--fix", action="store_true", help="用磁盘实况重写 README 标记区块")
    args = ap.parse_args(argv)

    if args.list:
        for p in collect_files():
            print(p)
        return 0

    if args.fix:
        readme = ROOT / "README.md"
        new = rewrite_block()
        if new != readme.read_text(encoding="utf-8"):
            readme.write_text(new, encoding="utf-8")
            print("README 模块区块已按磁盘实况重写")
        else:
            print("README 已是最新，未改动")
        return 0

    rep = check()
    if rep["note"]:
        print(f"⚠️  {rep['note']}")
    for p in rep["missing"]:
        print(f"❌ README 声明但文件不存在：{p}")
    for p in rep["unlisted"]:
        print(f"❌ 文件存在但 README 未登记：{p}")
    if rep["ok"]:
        print(f"✅ 文档与代码一致（{len(rep['declared'])} 个模块）")
        return 0
    print("提示：改完文件后跑 python3 -m ops.check_doc_sync --fix 同步 README")
    return 1


if __name__ == "__main__":
    sys.exit(main())
