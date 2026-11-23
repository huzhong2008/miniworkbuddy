"""出行准备清单工具。

设计思路：清单不能是死的。
  下雨 → 加伞和防水鞋
  温差大 → 加外套
  有登山/徒步类景点 → 加防滑鞋、护膝
  天数多 → 衣物按天数算
所以输入是"这次的天气描述 + 行程特征"，输出是针对本次行程的清单。
"""

from __future__ import annotations

import re

from .base import Tool
from .travel_tools import _read_csv


class PrepareChecklist(Tool):
    name = "prepare_checklist"
    description = (
        "生成「出行准备清单」（证件、衣物、电子、药品、行程相关），"
        "会根据天气描述和行程特征自动增减条目。返回 Markdown 表格，可直接放进 Word。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "city": {"type": "string", "description": "目的地城市，例如 杭州"},
            "days": {"type": "integer", "description": "行程天数"},
            "weather_note": {
                "type": "string",
                "description": "天气摘要，直接贴 get_weather 的结果要点，例如「前两天毛毛雨，10~17℃，降水概率 78%」",
            },
            "hiking": {"type": "boolean", "description": "行程里是否有登山、徒步、长时间户外（如华山、九溪）"},
            "need_reservation": {"type": "boolean", "description": "是否有需要提前预约的景点"},
        },
        "required": ["city", "days"],
    }

    def run(self, city: str, days: int, weather_note: str = "",
            hiking: bool = False, need_reservation: bool = False) -> str:
        days = max(1, int(days or 3))
        note = (weather_note or "").strip()

        # 从天气描述里提取信息
        rainy = bool(re.search(r"雨|降水概率\s*([5-9]\d|100)", note))
        snowy = "雪" in note
        hot = False
        cold = False
        temps = [int(x) for x in re.findall(r"-?\d+", note) if abs(int(x)) < 50]
        if temps:
            low, high = min(temps), max(temps)
            hot = high >= 30
            cold = low <= 8

        # 城市小气候
        humid_city = city.strip() in {"杭州", "成都", "重庆", "上海", "苏州", "武汉"}
        dry_city = city.strip() in {"西安", "北京", "郑州"}

        rows: list[tuple[str, str, str]] = []

        # 证件与钱
        rows.append(("证件", "身份证", "住宿、景点预约、乘车都要用"))
        rows.append(("证件", "学生证 / 教师证", "多数景点有半价优惠"))
        rows.append(("证件", "少量现金", "小吃摊、寺庙香火钱"))
        if need_reservation:
            rows.append(("证件", "预约截图", "把预约二维码提前存到相册，现场可能没信号"))

        # 电子
        rows.append(("电子", "手机 + 充电器", "必带"))
        rows.append(("电子", "充电宝（≤100Wh）", "坐飞机需随身携带，不能托运"))
        rows.append(("电子", "耳机", "高铁/地铁上用"))
        rows.append(("电子", "转换插头", "只住酒店一般不需要"))

        # 衣物（按天算）
        rows.append(("衣物", f"换洗上衣 {days} 件", f"按 {days} 天计，含 1 件备用"))
        rows.append(("衣物", f"内衣袜子 {days + 1} 套", "多带一套防潮"))
        if cold:
            rows.append(("衣物", "厚外套 / 羽绒服", "早晚温度低于 8℃"))
        elif hot:
            rows.append(("衣物", "透气短袖 + 防晒衣", "白天 30℃ 以上"))
        else:
            rows.append(("衣物", "薄外套", "早晚温差用"))
        if snowy:
            rows.append(("衣物", "保暖内衣、手套、帽子", "有雪"))
        rows.append(("衣物", "舒适步行鞋", "景点多为长时间走路"))

        # 天气相关
        if rainy:
            rows.append(("天气", "折叠伞", "本次行程有降雨"))
            rows.append(("天气", "防水鞋 / 备用鞋套", "雨天路滑，九溪这类步道尤其需要"))
        if hot:
            rows.append(("天气", "防晒霜 SPF50+、遮阳帽", "户外时间长"))
        if humid_city:
            rows.append(("天气", "便携雨具", f"{city}多雨，随身带一把"))
        if dry_city:
            rows.append(("天气", "润唇膏、保湿霜", f"{city}气候干燥"))

        # 行程相关
        if hiking:
            rows.append(("行程", "护膝 / 登山杖", "有登山或长距离徒步"))
            rows.append(("行程", "1L 以上水袋", "山上补水点少且贵"))
            rows.append(("行程", "能量棒 / 坚果", "补充体力"))
        rows.append(("行程", "垃圾袋 2 个", "装湿衣物或垃圾"))
        rows.append(("行程", "小背包", "白天出门只带必要物品"))

        # 药品与卫生
        rows.append(("药品", "创可贴、碘伏棉签", "磨脚或小擦伤"))
        rows.append(("药品", "肠胃药", "换水土容易不适应"))
        rows.append(("药品", "晕车药", "大巴/山路"))
        rows.append(("药品", "个人常用药", "慢性病药按天数带足"))
        rows.append(("卫生", "纸巾、湿巾", "景点公厕常不提供"))
        rows.append(("卫生", "免洗洗手液", "户外就餐前"))
        rows.append(("卫生", "口罩 2~3 个", "人多场所"))

        # 按类别合并成"标签：物品"的列表（不用表格，导出时标签会加粗）
        grouped: dict[str, list[str]] = {}
        for cat, item, _desc in rows:
            grouped.setdefault(cat, []).append(item)

        lines = [f"{city} {days} 天出行准备清单", ""]
        if note:
            lines.append(f"依据：{note}")
            lines.append("")

        for cat, items in grouped.items():
            lines.append(f"- **{cat}**：{'、'.join(items)}")

        lines.append("")
        lines.append(
            f"以上共 {len(rows)} 项。建议出发前一晚按清单逐项打勾；"
            "证件、充电宝、常用药随身放，不要放托运箱。"
        )
        return "\n".join(lines)


class CitySeasonTips(Tool):
    """可选：给出城市季节提示。数据来自 spots.csv 的「适合季节」字段。"""

    name = "city_season_tips"
    description = "根据景点适合季节，提示本次出行是否踩在最佳季节上。"
    parameters = {
        "type": "object",
        "properties": {"city": {"type": "string", "description": "城市名"}},
        "required": ["city"],
    }

    def run(self, city: str) -> str:
        rows = [r for r in _read_csv("spots.csv") if r["城市"].strip() == city.strip()]
        if not rows:
            raise ValueError(f"没有城市「{city}」的数据")
        buckets: dict[str, list[str]] = {}
        for r in rows:
            season = (r.get("适合季节") or "全年").strip()
            buckets.setdefault(season, []).append(r["名称"])
        lines = [f"{city} 景点季节分布", "", "| 适合季节 | 景点 |", "| --- | --- |"]
        for season, names in buckets.items():
            lines.append(f"| {season} | {', '.join(names[:6])}{'…' if len(names) > 6 else ''} |")
        return "\n".join(lines)
