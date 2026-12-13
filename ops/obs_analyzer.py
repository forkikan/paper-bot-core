"""通用只读观测日志（JSONL）统计收割器（纯标准库、零第三方依赖）。

适用于静默记录的策略/风控/门控观测日志（每行一条 JSON 记录）：
- 按指定字段分组统计样本数、有效收益数、胜率、均值、中位数、盈亏比（Profit Factor）；
- 内置最小样本量门禁（``min_samples``），防止样本未满时过早下结论；
- 支持命令行 ``python3 -m ops.obs_analyzer --input path.jsonl --group-by status --metric ret_t3``
  直接输出 JSON 或 Markdown 体检报告。
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "BucketStats",
    "load_jsonl",
    "analyze_buckets",
    "format_markdown",
]


@dataclass(frozen=True)
class BucketStats:
    """单个分组桶的统计摘要。"""

    bucket: str
    total_rows: int
    valued_rows: int
    win_rate_pct: float | None
    mean: float | None
    median: float | None
    profit_factor: float | None
    sample_ready: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "bucket": self.bucket,
            "total_rows": self.total_rows,
            "valued_rows": self.valued_rows,
            "win_rate_pct": None if self.win_rate_pct is None else round(self.win_rate_pct, 2),
            "mean": None if self.mean is None else round(self.mean, 4),
            "median": None if self.median is None else round(self.median, 4),
            "profit_factor": None if self.profit_factor is None else round(self.profit_factor, 4),
            "sample_ready": self.sample_ready,
        }


def load_jsonl(path: Path | str, *, kind: str | None = None) -> list[dict[str, Any]]:
    """读取 JSONL 文件，跳过空行与损坏行；可选按 ``kind`` 字段过滤。"""
    p = Path(path)
    if not p.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if kind is not None and obj.get("kind") != kind:
            continue
        rows.append(obj)
    return rows


def analyze_buckets(
    rows: list[dict[str, Any]],
    *,
    group_by: str,
    metric: str,
    min_samples: int = 20,
    win_threshold: float = 0.0,
) -> list[BucketStats]:
    """按 ``group_by`` 分桶，统计 ``metric`` 数值分布并标注是否达标 ``min_samples``。"""
    grouped_total: dict[str, int] = defaultdict(int)
    grouped_vals: dict[str, list[float]] = defaultdict(list)

    for r in rows:
        key = str(r.get(group_by, "<missing>") or "<empty>")
        grouped_total[key] += 1
        val = r.get(metric)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            grouped_vals[key].append(float(val))

    out: list[BucketStats] = []
    for key in sorted(grouped_total.keys(), key=lambda k: (-grouped_total[k], k)):
        tot = grouped_total[key]
        vals = grouped_vals.get(key, [])
        n = len(vals)
        if n == 0:
            out.append(
                BucketStats(
                    bucket=key,
                    total_rows=tot,
                    valued_rows=0,
                    win_rate_pct=None,
                    mean=None,
                    median=None,
                    profit_factor=None,
                    sample_ready=False,
                )
            )
            continue
        wins = [v for v in vals if v > win_threshold]
        losses = [v for v in vals if v < win_threshold]
        pos_sum = sum(v for v in vals if v > 0)
        neg_sum = abs(sum(v for v in vals if v < 0))
        pf = (pos_sum / neg_sum) if neg_sum > 0 else (99.99 if pos_sum > 0 else 0.0)
        out.append(
            BucketStats(
                bucket=key,
                total_rows=tot,
                valued_rows=n,
                win_rate_pct=len(wins) * 100.0 / n,
                mean=sum(vals) / n,
                median=statistics.median(vals),
                profit_factor=pf,
                sample_ready=n >= min_samples,
            )
        )
    return out


def format_markdown(stats: list[BucketStats], *, title: str = "观测日志分组统计", min_samples: int = 20) -> str:
    """格式化为 Markdown 表格。"""
    lines = [
        f"### {title}（样本门槛 N≥{min_samples}）",
        "",
        "| 分组 | 总记录 | 有效样本 | 胜率 | 均值 | 中位数 | PF | 样本状态 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for s in stats:
        wr = "—" if s.win_rate_pct is None else f"{s.win_rate_pct:.1f}%"
        mn = "—" if s.mean is None else f"{s.mean:+.2f}"
        md = "—" if s.median is None else f"{s.median:+.2f}"
        pf = "—" if s.profit_factor is None else f"{s.profit_factor:.2f}"
        st = "达标" if s.sample_ready else f"样本不足(<{min_samples})"
        lines.append(f"| {s.bucket} | {s.total_rows} | {s.valued_rows} | {wr} | {mn} | {md} | {pf} | {st} |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="通用 JSONL 观测日志只读统计收割器")
    ap.add_argument("--input", required=True, help="JSONL 文件路径")
    ap.add_argument("--group-by", required=True, help="分组字段名")
    ap.add_argument("--metric", required=True, help="数值指标字段名")
    ap.add_argument("--kind", default=None, help="可选按 kind 字段过滤")
    ap.add_argument("--min-samples", type=int, default=20, help="有效样本量门槛（默认 20）")
    ap.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON")
    args = ap.parse_args(argv)

    rows = load_jsonl(args.input, kind=args.kind)
    stats = analyze_buckets(rows, group_by=args.group_by, metric=args.metric, min_samples=args.min_samples)
    if args.as_json:
        print(json.dumps([s.to_dict() for s in stats], ensure_ascii=False, indent=2))
    else:
        print(format_markdown(stats, title=f"{Path(args.input).name} · by {args.group_by}", min_samples=args.min_samples))
    return 0


if __name__ == "__main__":
    sys.exit(main())
