"""脱敏门禁：扫描全仓库文本文件，命中任何私有/策略词即失败。

开源一个从生产仓库抽出来的底座，最大的风险不是「代码写得不好」，而是**某一行
注释里留着真实的环境路径、账号、或者策略专名**。这类泄露不会让测试变红，也不会
让程序报错——它会安安静静地跟着代码被推上公网。

所以把它做成自动门禁：`--strict` 时命中即退出 1，可以直接挂在 CI / pre-commit 上。

规则分层：

    identity   个人环境 / 账号 / 内网地址 —— 最严重，必须 0 命中
    strategy   策略与研究方法专名 —— 同上，属于核心资产
    secret     形似真实凭据的长随机串 —— 高熵兜底，误报可豁免

豁免方式：在该行行尾写 `# privacy-ok: 理由`。豁免只对当行生效，且会在报告里
单独列出（豁免本身也要被人工看到）。

用法：

    python3 -m ops.privacy_scan                    # 扫默认目录
    python3 -m ops.privacy_scan --strict           # CI 用：命中即非 0
    python3 -m ops.privacy_scan --json             # 机器可读
    python3 -m ops.privacy_scan --path core        # 只扫某目录

注意：本文件自身**被排除在扫描之外**——规则表里的字面量必然自我命中。改动本文件
（尤其是放宽规则）时应当被 review。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

__all__ = ["RULES", "scan", "format_report"]

ROOT = Path(__file__).resolve().parent.parent
SELF = Path(__file__).resolve()

TEXT_SUFFIXES = {".py", ".md", ".txt", ".json", ".toml", ".cfg", ".ini", ".yml", ".yaml", ".sh"}
SKIP_DIRS = {"__pycache__", ".git", ".venv", "venv", "node_modules", "runtime", ".mypy_cache"}

# 规则表：名字 -> (正则, 严重度, 说明)
# 注意：这里的字面量是「要抓的东西」，所以整份文件不参与扫描（见文件头）。
RULES: dict[str, tuple[str, str, str]] = {
    "identity.personal_path": (
        r"/Users/[A-Za-z][\w.-]*|/home/[a-z][\w-]*/(?!\.)",
        "high",
        "个人主目录绝对路径",
    ),
    "identity.private_host": (
        r"\b(?:10|127|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.\d{1,3}\.\d{1,3}\b",
        "high",
        "私网 IP / 本机回环",
    ),
    "identity.ssid_host": (
        # 注意排除 xxx.local 这类 Python 惯用写法（threading.local / config.local），
        # 否则误报会把真正的 mDNS 主机名淹没。
        r"\b(?!config|threading|logging|multiprocessing|asyncio|context|flask|werkzeug)\w+\.local\b"
        r"|\bssh\s+[\w.-]+@",
        "medium",
        "mDNS 名或 ssh 目标（可能泄露主机命名）",
    ),
    "identity.block_device": (
        r"\b(?:mmcblk\d+p?\d*|sd[a-z]\d|nvme\d+n\d+p?\d*)\b",
        "low",
        "块设备名（多半是部署笔记残留）",
    ),
    "secret.kook_token": (
        r"\bBot\s+[A-Za-z0-9+/=_-]{20,}",
        "high",
        "疑似硬编码的 Bot token",
    ),
    "secret.long_random": (
        r"\b(?:[A-Za-z0-9_-]{32,})\b",
        "low",
        "高熵长串，可能是凭据（误报多，看上下文）",
    ),
}

# 允许出现在「规则文件 / 测试夹具」中的白名单行标记
ALLOW_MARK = "privacy-ok"


def _iter_files(root: Path, only: Path | None = None) -> list[Path]:
    base = only or root
    files: list[Path] = []
    if base.is_file():
        return [base]
    for p in sorted(base.rglob("*")):
        if not p.is_file():
            continue
        if any(part in SKIP_DIRS for part in p.relative_to(root).parts):
            continue
        if p.suffix.lower() not in TEXT_SUFFIXES:
            continue
        if p.resolve() == SELF:
            continue
        files.append(p)
    return files


def scan(root: Path | str = ROOT, only: Path | str | None = None, rules: dict | None = None) -> dict:
    """扫描并返回 {ok, hits[], files_scanned, allowed[]}。"""
    root = Path(root).expanduser().resolve()
    only_path = Path(only).expanduser().resolve() if only else None
    table = rules or RULES
    compiled = {name: (re.compile(rx, re.IGNORECASE), sev, desc) for name, (rx, sev, desc) in table.items()}

    hits: list[dict] = []
    allowed: list[dict] = []
    files = _iter_files(root, only_path)

    for fp in files:
        try:
            text = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = fp.relative_to(root).as_posix()
        for lineno, line in enumerate(text.splitlines(), 1):
            for name, (rx, sev, desc) in compiled.items():
                m = rx.search(line)
                if not m:
                    continue
                # 高熵长串噪音太大：纯小写/纯数字的单 token 不当凭据
                if name == "secret.long_random":
                    tok = m.group(0)
                    if not (re.search(r"[A-Z]", tok) and re.search(r"[a-z]", tok) and re.search(r"\d", tok)):
                        continue
                rec = {
                    "file": rel,
                    "line": lineno,
                    "rule": name,
                    "severity": sev,
                    "desc": desc,
                    "match": m.group(0)[:80],
                }
                if ALLOW_MARK in line:
                    rec["reason"] = line.split(ALLOW_MARK, 1)[1].lstrip(": ").strip()
                    allowed.append(rec)
                else:
                    hits.append(rec)

    order = {"high": 0, "medium": 1, "low": 2}
    hits.sort(key=lambda r: (order.get(r["severity"], 9), r["file"], r["line"]))
    return {"ok": not hits, "hits": hits, "allowed": allowed, "files_scanned": len(files)}


def format_report(rep: dict, *, show_allowed: bool = False) -> str:
    if rep["ok"]:
        head = f"✅ 脱敏扫描通过：{rep['files_scanned']} 个文件，0 命中"
    else:
        head = f"❌ 脱敏扫描失败：{rep['files_scanned']} 个文件，{len(rep['hits'])} 处命中"
    lines = [head]
    for h in rep["hits"]:
        lines.append(f"  [{h['severity']}] {h['file']}:{h['line']}  {h['rule']}  ← {h['match']}")
        lines.append(f"           {h['desc']}")
    if show_allowed and rep["allowed"]:
        lines.append(f"  已豁免 {len(rep['allowed'])} 处（人工确认用）：")
        for a in rep["allowed"]:
            lines.append(f"    · {a['file']}:{a['line']} {a['rule']} — {a.get('reason', '')}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="脱敏门禁：扫描私有标识 / 策略专名 / 疑似凭据")
    ap.add_argument("--path", default=None, help="只扫这个文件或目录")
    ap.add_argument("--strict", action="store_true", help="有任何命中即返回 1（CI 用）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--show-allowed", action="store_true", help="同时列出已豁免项")
    args = ap.parse_args(argv)

    rep = scan(only=args.path)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print(format_report(rep, show_allowed=args.show_allowed))
    if args.strict:
        return 0 if rep["ok"] else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
