"""景点亮点检索工具（本地知识库的小版本）。

为什么不做向量检索？
  67 条亮点、每条 30 字左右，总量不到 3000 字——关键词匹配足够，
  加向量库只会增加依赖和不确定性。规模决定方案，这是工程判断。

数据来源：data/spots_notes.csv（AI 起草 + 人工抽查）。
"""

from __future__ import annotations

from .base import Tool
from .travel_tools import _read_csv


def load_notes() -> list[dict]:
    rows = _read_csv("spots_notes.csv")
    return [r for r in rows if (r.get("名称") or "").strip()]


def notes_map() -> dict[str, str]:
    """名称 -> 亮点，供排程工具直接附加。"""
    return {r["名称"].strip(): (r.get("亮点") or "").strip() for r in load_notes()}


class SearchNotes(Tool):
    name = "search_notes"
    description = (
        "查询本地景点亮点库：按关键词（景点名 / 城市 / 关键词）检索每个景点的一句话介绍。"
        "写行程介绍、给景点配文案时调用。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "keyword": {"type": "string", "description": "关键词，如 西湖、寺庙、夜景；留空则返回该城市全部"},
            "city": {"type": "string", "description": "限定城市，例如 杭州"},
            "limit": {"type": "integer", "description": "最多返回条数，默认 8"},
        },
        "required": [],
    }

    def run(self, keyword: str = "", city: str = "", limit: int = 8) -> str:
        rows = load_notes()
        if not rows:
            raise ValueError("data/spots_notes.csv 为空或不存在")

        # 一并读入 spots.csv 的标签，便于用「夜景」「寺庙」这类词检索
        try:
            tags = {r["名称"].strip(): (r.get("标签") or "") for r in _read_csv("spots.csv")}
        except FileNotFoundError:
            tags = {}

        kw = (keyword or "").strip()
        city = (city or "").strip()

        hits = []
        for r in rows:
            if city and r["城市"].strip() != city:
                continue
            name = r["名称"].strip()
            text = name + r.get("亮点", "") + tags.get(name, "")
            if kw and kw not in text:
                continue
            hits.append(r)

        if not hits:
            scope = "、".join(filter(None, [city, kw])) or "全部"
            raise ValueError(f"亮点库里没有匹配「{scope}」的条目，换个关键词试试")

        n = max(1, min(int(limit or 8), 30))
        hits = hits[:n]

        lines = [f"匹配到 {len(hits)} 条景点亮点（关键词：{kw or '无'}，城市：{city or '不限'}）", ""]
        for r in hits:
            lines.append(f"· {r['名称']}（{r['城市']}）：{r.get('亮点', '')}")
        return "\n".join(lines)
