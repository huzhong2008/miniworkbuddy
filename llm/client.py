"""大模型调用层：把"怎么跟模型通信"和"Agent 怎么想"分开。

- LLMClient：真实调用（OpenAI 兼容接口，DeepSeek / OpenAI / 通义都兼容）
- MockLLM  ：假模型（不需要网络和 API key，用来先验证主循环通不通）
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field


@dataclass
class ToolCall:
    """一次工具调用请求。"""
    id: str
    name: str
    arguments: str  # JSON 字符串，与 OpenAI 的格式保持一致


@dataclass
class Turn:
    """模型一轮回复：要么说话，要么要求调工具。"""
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)


def _clean(value: str) -> str:
    """去掉粘贴时混进来的空白与中文（比如从网页复制时带上的「复制」二字）。

    HTTP 头只允许 ASCII，混入中文会导致 UnicodeEncodeError，而且报错信息极难看懂。
    """
    return "".join(ch for ch in (value or "") if 32 < ord(ch) < 127).strip()


class LLMClient:
    def __init__(self, api_key: str | None = None, base_url: str | None = None,
                 model: str | None = None):
        raw_key = api_key or os.getenv("LLM_API_KEY", "")
        self.api_key = _clean(raw_key)
        self.base_url = _clean(base_url or os.getenv("LLM_BASE_URL", "https://api.deepseek.com"))
        self.model = _clean(model or os.getenv("LLM_MODEL", "deepseek-chat"))
        if raw_key and raw_key != self.api_key and self.api_key:
            print("提示：API Key 里混入了空格或中文，已自动去掉。建议检查 .env。")
        if not self.api_key:
            raise RuntimeError(
                "没有找到可用的 API Key。\n"
                "  做法一：界面右上角「选择大模型」里粘贴 key\n"
                "  做法二：把 .env.example 复制成 .env，填上 LLM_API_KEY\n"
                "  做法三：先用离线模拟模式跑通流程（不需要 key）\n"
                "  注意：key 只能是英文字母、数字和短横线，别把网页上的「复制」二字一起粘进来。"
            )

    def complete(self, messages, tools) -> Turn:
        # 延迟导入：即使没装 openai，--mock 模式照样能跑
        from openai import OpenAI

        client = OpenAI(api_key=self.api_key, base_url=self.base_url)
        resp = client.chat.completions.create(
            model=self.model,
            messages=messages,
            tools=tools,
            tool_choice="auto",
            temperature=0.2,
        )
        msg = resp.choices[0].message
        calls = [
            ToolCall(id=c.id, name=c.function.name, arguments=c.function.arguments or "{}")
            for c in (msg.tool_calls or [])
        ]
        return Turn(content=(msg.content or "").strip(), tool_calls=calls)


class MockLLM:
    """假模型：按写死的剧本返回工具调用序列。

    作用和价值：
      1. 没有 API key、没有网络时，也能验证主循环是不是通的
      2. 调界面时不用每次都花钱调真模型
    """

    def __init__(self):
        def call(i: int, name: str, args: dict) -> ToolCall:
            return ToolCall(f"call_{i}", name, json.dumps(args, ensure_ascii=False))

        self._script = [
            call(1, "search_spots", {
                "city": "杭州", "tags": "自然|人文", "limit": 10,
            }),
            call(2, "compare_transport", {
                "origin": "上海", "destination": "杭州", "people": 2,
            }),
            call(7, "get_weather", {
                "city": "杭州", "days": 3,
            }),
            call(3, "plan_itinerary", {
                "city": "杭州", "days": 3, "pace": "舒适", "tags": "自然|人文",
            }),
            call(10, "prepare_checklist", {
                "city": "杭州", "days": 3,
                "weather_note": "前两天毛毛雨，10~17℃，降水概率 78%；第三天阴 2~12℃",
                "hiking": True, "need_reservation": True,
            }),
            call(9, "search_food", {
                "city": "杭州", "area": "上城区", "limit": 4,
            }),
            call(4, "estimate_budget", {
                "days": 3, "people": 2, "level": "舒适",
                "transport": 292, "tickets": 110, "intra_city": 90,
            }),
            call(5, "make_budget_chart", {
                "categories": "交通,住宿,餐饮,市内交通,门票",
                "values": "292,800,900,300,220",
                "out": "output/budget.png",
                "title": "杭州3日游 · 预算构成（2人）",
            }),
            call(8, "verify_plan", {
                "days": 3, "people": 2, "budget_total": 2512,
                "budget_items": "交通:292,住宿:800,餐饮:900,市内交通:300,门票:220",
                "transport_round_trip": 292, "tickets_per_person": 110,
                "origin": "上海", "destination": "杭州",
            }),
            call(6, "export_docx", {
                "title": "杭州 3 日行程方案（上海出发 · 2 人）",
                "sections": (
                    "## 需求与假设\n"
                    "- 出发地：上海；目的地：杭州；天数：3 天；人数：2 人；偏好：自然 + 人文\n"
                    "- 未提供精确预算，按 3000 元估算。所有票价为参考估算。\n"
                    "## 交通方案\n"
                    "- 推荐高铁：门到门约 1.8 小时，人均 73 元，2 人往返约 292 元\n"
                    "## Day 1 西湖区\n"
                    "- 西湖（180 分钟，免费）→ 九溪烟树（120 分钟，免费）→ 保俶塔（45 分钟，免费）\n"
                    "## Day 2 上城区\n"
                    "- 南宋御街（60 分钟，免费）→ 胡雪岩故居（60 分钟，20 元）→ 城隍阁（60 分钟，30 元）\n"
                    "- 当地美食：午餐 片儿川（面食，人均 25 元）、晚餐 西湖醋鱼（杭帮菜，人均 80 元）\n"
                    "## Day 3 余杭区\n"
                    "- 良渚博物院（90 分钟，免费）→ 良渚古城遗址公园（150 分钟，60 元）\n"
                    "## 预算估算（2 人 · 舒适档）\n"
                    "- 交通 292 + 住宿 800 + 餐饮 900 + 市内交通 300 + 门票 220 ≈ 2512 元，人均约 1256 元\n"
                    "[图片:output/budget.png]\n"
                    "## 六、注意事项\n"
                    "- 未来 3 天杭州以阴雨为主，降水概率较高，建议带伞并穿防水鞋。\n"
                    "- 票价与预算为参考估算，实际以购票平台为准；灵隐寺等热门景点需提前预约。\n"
                    "## 七、出行准备清单\n"
                    "- **证件**：身份证、学生证 / 教师证、少量现金、预约截图\n"
                    "- **电子**：手机 + 充电器、充电宝（≤100Wh）、耳机\n"
                    "- **衣物**：换洗上衣 3 件、内衣袜子 4 套、厚外套、舒适步行鞋\n"
                    "- **天气**：折叠伞、防水鞋 / 备用鞋套、便携雨具\n"
                    "- **行程**：护膝 / 登山杖、1L 以上水袋、能量棒、小背包\n"
                    "- **药品**：创可贴、碘伏棉签、肠胃药、晕车药、个人常用药\n"
                    "- **卫生**：纸巾、湿巾、免洗洗手液、口罩 2~3 个\n"
                    "- 出发前一晚逐项打勾；证件、充电宝、常用药随身携带。"
                ),
                "out": "output/杭州3日行程-Mock.docx",
            }),
        ]
        self._index = 0

    def complete(self, messages, tools) -> Turn:
        if self._index < len(self._script):
            call = self._script[self._index]
            self._index += 1
            content = ""
            if self._index == 1:
                content = (
                    "<plan>确认城市与天数 | 筛选景点 | 比较交通方式 | "
                    "排每日行程 | 估算预算 | 导出 Word 报告</plan>"
                )
            return Turn(content=content, tool_calls=[call])
        return Turn(
            content="【Mock 模式】主循环已走完 5 次工具调用（筛景点 → 交通对比 → 排行程 → 算预算 → 导出 Word）。"
                    "这是写死的演示剧本，不消耗 API；换成真实模型后，步骤和内容由模型自己决定。",
            tool_calls=[],
        )
