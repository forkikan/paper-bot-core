"""一键交付门禁：把 `AGENTS.md` §4 与 `.github/workflows/ci.yml` 的 5 项检查串起来。

为什么需要它：五项门禁写在文档里、抄在 CI 里、靠人记着在本地逐条跑。漏跑一条的代价
不是「这次少跑了个命令」，而是**本地全绿推上去被 CI 打红**，或者更糟——CI 也漏了同一条，
问题直接进 main。手抄清单的漂移是必然的，所以把它做成一条命令：

    1/5 全量单测          python3 -m unittest discover -s tests -t .
    2/5 隐私扫描          python3 -m ops.privacy_scan --strict
    3/5 文档同步          python3 -m ops.check_doc_sync
    4/5 示例回测          python3 examples/run_demo_backtest.py
    5/5 可靠性演练        python3 examples/run_reliability_demo.py

本脚本只做「按顺序跑 + 记耗时 + 汇总判定」，**不实现也不放宽任何一条检查**：
每项都是独立子进程，退出码原样作为判定依据，任一项非零即整体失败。这样本地与 CI
执行的是同一组命令，不存在「本地门禁比 CI 松」的缝隙。

用法：

    python3 -m ops.preflight                    # 跑全部 5 项
    python3 -m ops.preflight --json             # 机器可读（CI / 归档用）
    python3 -m ops.preflight --only unittest,doc_sync
    python3 -m ops.preflight --timeout 1800     # 单项超时（默认 900s）

退出码：0 = 全部通过；1 = 有门禁失败；2 = 环境或参数问题（不是仓库根、--only 写错）。
纯 Python 3.10 标准库，零第三方依赖；除各门禁自身的产物外不写任何文件。
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import subprocess
import sys
import time
from pathlib import Path

__all__ = [
    "Gate",
    "GateResult",
    "gates",
    "run_gate",
    "run_all",
    "format_summary",
    "check_environment",
]

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TIMEOUT = 900.0

PASS = "PASS"
FAIL = "FAIL"


@dataclass(frozen=True)
class Gate:
    """一条门禁：`argv` 是完整命令（不经 shell，避免引号与转义差异）。"""

    name: str
    title: str
    argv: tuple[str, ...]

    def as_dict(self) -> dict:
        return {"name": self.name, "title": self.title, "command": list(self.argv)}


@dataclass(frozen=True)
class GateResult:
    name: str
    title: str
    status: str
    seconds: float
    detail: str
    returncode: int | None = None

    @property
    def ok(self) -> bool:
        return self.status == PASS

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "title": self.title,
            "status": self.status,
            "seconds": round(self.seconds, 3),
            "returncode": self.returncode,
            "detail": self.detail,
        }


def gates() -> tuple[Gate, ...]:
    """5 项门禁。用 `sys.executable` 而不是裸 `python3`：单测与 CI 里解释器可能不同。"""
    py = sys.executable or "python3"
    return (
        Gate("unittest", "全量单测",
             (py, "-m", "unittest", "discover", "-s", "tests", "-t", ".")),
        Gate("privacy_scan", "隐私与凭据扫描",
             (py, "-m", "ops.privacy_scan", "--strict")),
        Gate("doc_sync", "文档与模块清单同步",
             (py, "-m", "ops.check_doc_sync")),
        Gate("demo_backtest", "离线回测示例",
             (py, "examples/run_demo_backtest.py")),
        Gate("reliability_demo", "可靠性故障注入演练",
             (py, "examples/run_reliability_demo.py")),
    )


def check_environment(root: Path | str | None = None) -> str:
    """确认在仓库根、且门禁要跑的东西都在。返回空串 = 环境正常。"""
    base = Path(root) if root is not None else ROOT
    required = (
        "AGENTS.md",
        "README.md",
        ".github/workflows/ci.yml",
        "tests",
        "examples/run_demo_backtest.py",
        "examples/run_reliability_demo.py",
    )
    missing = [rel for rel in required if not (base / rel).exists()]
    if missing:
        return f"{base} 不像本仓库根目录，缺少：{', '.join(missing)}"
    return ""


def _summarize(output: str, returncode: int) -> str:
    """从门禁输出里挑一句可读结论：通过优先取带结论标记的行，失败优先取 FAIL/ERROR/❌ 行。"""
    lines = [x.strip() for x in (output or "").splitlines() if x.strip()]
    if not lines:
        return f"rc={returncode}"
    if returncode == 0:
        # 示例脚本的末行常是「账本文件：…」这类收尾信息，真正结论是上一行的 ✅ / 结论。
        marked = [x for x in lines if "✅" in x or "结论" in x]
        return (marked[-1] if marked else lines[-1])[:160]
    # 失败：先给「哪条测试/哪一行报错」，再退到 ❌ 标记行，最后才退到末几行
    for prefixes in (("FAIL:", "ERROR:"), ("❌",)):
        hits = [x for x in lines if x.startswith(prefixes)][:3]
        if hits:
            return " | ".join(hits)[:300]
    return " | ".join(lines[-3:])[:300]


def run_gate(gate: Gate, root: Path | str | None = None,
             timeout: float = DEFAULT_TIMEOUT) -> GateResult:
    """跑一条门禁。超时 / 无法执行都判 FAIL——门禁跑不起来不等于通过。"""
    base = Path(root) if root is not None else ROOT
    started = time.perf_counter()
    try:
        proc = subprocess.run(
            list(gate.argv),
            cwd=str(base),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        elapsed = time.perf_counter() - started
        return GateResult(gate.name, gate.title, FAIL, elapsed,
                          f"超时 {timeout:g}s（门禁没跑完不能算通过）")
    except OSError as exc:
        elapsed = time.perf_counter() - started
        return GateResult(gate.name, gate.title, FAIL, elapsed,
                          f"无法执行：{type(exc).__name__}: {exc}")
    elapsed = time.perf_counter() - started
    output = (proc.stdout or "") + (proc.stderr or "")
    status = PASS if proc.returncode == 0 else FAIL
    return GateResult(gate.name, gate.title, status, elapsed,
                      _summarize(output, proc.returncode), proc.returncode)


def run_all(root: Path | str | None = None, *, only: list[str] | None = None,
            timeout: float = DEFAULT_TIMEOUT, runner=None) -> list[GateResult]:
    """按固定顺序跑门禁（不 fail-fast：一次看到全部红项比逐个重跑快）。"""
    selected = gates()
    if only:
        wanted = [x.strip() for x in only if x.strip()]
        known = {g.name for g in selected}
        unknown = [x for x in wanted if x not in known]
        if unknown:
            raise ValueError(f"未知门禁：{', '.join(unknown)}（可选：{', '.join(sorted(known))}）")
        selected = tuple(g for g in selected if g.name in set(wanted))
    run = runner or run_gate
    return [run(g, root, timeout) for g in selected]


def format_summary(results: list[GateResult]) -> str:
    total = sum(r.seconds for r in results)
    width = max((len(r.name) for r in results), default=0)
    lines = [f"[preflight] {len(results)} 项交付门禁（AGENTS.md §4 / ci.yml 同款）"]
    for i, r in enumerate(results, start=1):
        lines.append(
            f"  {i}/{len(results)} {r.name:<{width}}  {r.status}  {r.seconds:6.1f}s  {r.detail}"
        )
    verdict = PASS if all(r.ok for r in results) else FAIL
    lines.append(f"  合计 {total:.1f}s → PREFLIGHT {verdict}")
    if verdict == FAIL:
        bad = [r.name for r in results if not r.ok]
        lines.append(f"  失败项：{', '.join(bad)}（逐条重跑：python3 -m ops.preflight --only {bad[0]}）")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="一键交付门禁（5 项，与 CI 同款）")
    ap.add_argument("--json", action="store_true", help="输出 JSON 而不是文本摘要")
    ap.add_argument("--only", default=None, help="只跑指定门禁，逗号分隔（如 unittest,doc_sync）")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT,
                    help=f"单项超时秒数（默认 {DEFAULT_TIMEOUT:g}）")
    ap.add_argument("--root", default=None, help="仓库根目录（默认本文件所在仓库）")
    args = ap.parse_args(argv)

    root = Path(args.root) if args.root else ROOT
    problem = check_environment(root)
    if problem:
        print(f"[preflight] 环境错误：{problem}", file=sys.stderr)
        return 2
    if args.timeout <= 0:
        print("[preflight] 参数错误：--timeout 必须为正数", file=sys.stderr)
        return 2

    only = args.only.split(",") if args.only else None
    try:
        results = run_all(root, only=only, timeout=args.timeout)
    except ValueError as exc:
        print(f"[preflight] 参数错误：{exc}", file=sys.stderr)
        return 2

    ok = all(r.ok for r in results)
    if args.json:
        print(json.dumps(
            {
                "ok": ok,
                "root": str(root),
                "total_seconds": round(sum(r.seconds for r in results), 3),
                "gates": [r.as_dict() for r in results],
            },
            ensure_ascii=False,
            indent=2,
        ))
    else:
        print(format_summary(results))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
