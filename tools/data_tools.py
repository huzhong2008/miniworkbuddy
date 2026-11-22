"""数据统计工具：只用标准库，不装 pandas 也能跑。"""

from __future__ import annotations

import csv
from collections import defaultdict
from pathlib import Path

from .base import Tool


def aggregate_csv(path: str, group_by: str, sum_column: str):
    """按 group_by 分组，对 sum_column 求和。

    返回 (按数值降序的 [(分组, 合计)], 总计, 总行数, 无法解析的行数, {分组: 条数})
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"文件不存在：{path}")

    with p.open("r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        raise ValueError(f"{path} 是空文件")

    header = list(rows[0].keys())
    for col in (group_by, sum_column):
        if col not in header:
            raise KeyError(f"没有列“{col}”。实际列名：{', '.join(header)}")

    total: dict[str, float] = defaultdict(float)
    count: dict[str, int] = defaultdict(int)
    bad = 0
    for r in rows:
        key = (r.get(group_by) or "").strip() or "(空)"
        raw = (r.get(sum_column) or "").replace(",", "").strip()
        try:
            total[key] += float(raw)
            count[key] += 1
        except (TypeError, ValueError):
            bad += 1

    if not total:
        raise ValueError(f"列“{sum_column}”里没有可求和的数字")

    ordered = sorted(total.items(), key=lambda kv: kv[1], reverse=True)
    return ordered, sum(total.values()), len(rows), bad, dict(count)


class AnalyzeCsv(Tool):
    name = "analyze_csv"
    description = (
        "对 CSV 文件做分组汇总：按某一列分组，把另一列（数值）求和，并算出各分组占比。"
        "适合快速得出“每月销售额”这类统计结果。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "CSV 文件相对路径，例如 data/sales.csv"},
            "group_by": {"type": "string", "description": "用于分组的列名，例如 月份"},
            "sum_column": {"type": "string", "description": "要求和的数值列名，例如 金额"},
        },
        "required": ["path", "group_by", "sum_column"],
    }

    def run(self, path: str, group_by: str, sum_column: str) -> str:
        ordered, grand, nrows, bad, count = aggregate_csv(path, group_by, sum_column)

        lines = [f"按「{group_by}」分组统计「{sum_column}」，共 {nrows} 行数据"]
        if bad:
            lines.append(f"（其中 {bad} 行的数值无法解析，已在求和时跳过）")
        lines.append("")
        lines.append(f"{'分组':<8}{'合计':>12}{'条数':>8}{'占比':>10}")
        lines.append("-" * 38)
        for key, value in ordered:
            share = (value / grand * 100) if grand else 0
            lines.append(f"{key:<8}{value:>12.2f}{count[key]:>8}{share:>9.1f}%")
        lines.append("-" * 38)
        lines.append(f"{'总计':<8}{grand:>12.2f}{sum(count.values()):>8}{'100.0%':>10}")
        lines.append("")
        lines.append(f"最高：{ordered[0][0]}（{ordered[0][1]:.2f}）")
        lines.append(f"最低：{ordered[-1][0]}（{ordered[-1][1]:.2f}）")
        return "\n".join(lines)
