"""当地美食工具。

数据：data/foods.csv（城市/名称/类型/人均/区域/时段/备注）
设计：与景点共用"区域"概念，所以能按当天行程所在区域推荐，而不是全城乱推。
"""

from __future__ import annotations

from .base import Tool
from .travel_tools import _food_rows, _num


class SearchFood(Tool):
    name = "search_food"
    description = (
        "查询当地美食：可按城市、所在区域、人均预算筛选，返回类型、人均价格与适合时段。"
        "排每日行程时用来给午餐/晚餐配推荐。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "city": {"type": "string", "description": "城市名，例如 杭州"},
            "area": {"type": "string", "description": "限定区域，例如 西湖区；留空表示全城"},
            "max_price": {"type": "number", "description": "人均上限（元），0 或留空表示不限"},
            "limit": {"type": "integer", "description": "最多返回条数，默认 8"},
        },
        "required": ["city"],
    }

    def run(self, city: str, area: str = "", max_price: float = 0, limit: int = 8) -> str:
        rows = _food_rows(city)
        if not rows:
            raise ValueError(f"没有城市「{city}」的美食数据。目前支持：杭州、北京、西安、成都")

        # 区域可以给多个（排程结果里某天可能横跨「大邑县、青羊区」这样的两三个区）。
        # 原来只做精确等于，遇到多区就直接报"没有符合条件的"，把整条美食链路断掉。
        wanted = [a.strip() for a in str(area or "").replace("，", "、")
                  .replace(",", "、").replace("/", "、").split("、") if a.strip()]
        cap = _num(max_price, 0)

        def ok_price(r) -> bool:
            return not (cap and r["_人均"] > cap)

        hits = [r for r in rows if ok_price(r) and (not wanted or r["_区域"] in wanted)]

        # 指定的区没有店（很常见：景区所在的区不一定有录入的美食）→ 退回全城，
        # 并在结果里说明，而不是让整个任务失败。
        fell_back = False
        if not hits and wanted:
            hits = [r for r in rows if ok_price(r)]
            fell_back = bool(hits)

        if not hits:
            raise ValueError(
                f"{city} 没有符合条件的{'『' + '、'.join(wanted) + '』' if wanted else ''}美食"
                f"（人均上限 {cap or '不限'}），请放宽条件"
            )

        hits.sort(key=lambda r: r["_人均"])
        n = max(1, min(int(limit or 8), 30))
        hits = hits[:n]

        scope = ("、".join(wanted) if wanted else "全城")
        if fell_back:
            scope += "（该区域无收录，已放宽至全城）"

        lines = [
            f"{city} 美食推荐（区域：{scope}，人均上限：{cap or '不限'}，共 {len(hits)} 条）",
            "",
            "| 美食 | 类型 | 人均 | 建议餐次 | 区域 |",
            "| --- | --- | --- | --- | --- |",
        ]
        for r in hits:
            lines.append(
                f"| {r['名称']} | {r['类型']} | {r['_人均']:.0f} 元 "
                f"| {r.get('时段', '')} | {r['_区域']} |"
            )
        lines.append("")
        lines.append("提示：人均价格是参考值，实际以门店为准。")
        return "\n".join(lines)
