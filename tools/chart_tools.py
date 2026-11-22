"""图表工具：把统计结果画成柱状图。"""

from __future__ import annotations

from pathlib import Path

from .base import Tool
from .data_tools import aggregate_csv


class MakeChart(Tool):
    name = "make_chart"
    description = (
        "把 CSV 的分组统计结果画成柱状图，保存为 PNG 图片，可以放进报告里。"
        "参数与 analyze_csv 一致。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "CSV 文件相对路径"},
            "group_by": {"type": "string", "description": "分组列名，例如 月份"},
            "sum_column": {"type": "string", "description": "求和列名，例如 金额"},
            "out": {"type": "string", "description": "输出图片路径，例如 output/chart.png"},
            "title": {"type": "string", "description": "图表标题"},
        },
        "required": ["path", "group_by", "sum_column"],
    }

    def run(self, path: str, group_by: str, sum_column: str,
            out: str = "output/chart.png", title: str = "") -> str:
        try:
            import matplotlib
            matplotlib.use("Agg")  # 不弹窗，直接存文件
            import matplotlib.pyplot as plt
        except ImportError as e:
            raise RuntimeError("缺少 matplotlib，请先执行：pip install matplotlib") from e

        ordered, grand, nrows, _bad, _count = aggregate_csv(path, group_by, sum_column)

        # 中文标签不乱码
        plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "Arial Unicode MS"]
        plt.rcParams["axes.unicode_minus"] = False

        labels = [k for k, _ in ordered]
        values = [v for _, v in ordered]

        fig, ax = plt.subplots(figsize=(8, 4.5), dpi=150)
        bars = ax.bar(labels, values, color="#4C78A8")
        ax.set_title(title or f"按 {group_by} 统计 {sum_column}")
        ax.set_ylabel(sum_column)
        ax.grid(axis="y", linestyle="--", alpha=0.35)
        for bar, value in zip(bars, values):
            ax.text(bar.get_x() + bar.get_width() / 2, bar.get_height(),
                    f"{value:.0f}", ha="center", va="bottom", fontsize=9)
        fig.tight_layout()

        target = Path(out)
        target.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(target)
        plt.close(fig)
        return f"已生成图表：{out}（{len(values)} 个数据点，来源 {nrows} 行数据）"
