"""大模型调用层：把"怎么跟模型通信"和"Agent 怎么想"分开。

- LLMClient：真实调用（OpenAI 兼容接口，DeepSeek / OpenAI / 通义都兼容）
- MockLLM  ：假模型（不需要网络和 API key，用来先验证主循环通不通）
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field

# 默认出发地只在 tools/travel_tools.py 定义一处，这里引用它，
# 避免"提示词说北京、MockLLM 说上海"这种两套默认值的老问题。
try:  # 允许单独 import 本模块做离线检查时不炸
    from tools.travel_tools import DEFAULT_ORIGIN
except Exception:  # pragma: no cover
    DEFAULT_ORIGIN = "北京"


# ---------------------------------------------------------------- 演示任务清单
#
# 界面上那四个示例按钮，以及离线演示预跑用的，都是这一份。
#
# 为什么集中到一处：这四个句子原本在 web_app.py 里抄了两份（浅色页/深色页各一份），
# MockLLM 里还有第三份写死杭州的剧本 —— 三份不同步，
# 就是"点第二个示例，出来的还是杭州方案"这类问题的根源。
DEMO_TASKS: list[dict] = [
    {"key": "sh-hz-3d2p", "task": "上海出发，杭州3天，两个人，预算3000，喜欢自然和人文"},
    {"key": "bj-xa-4d2p", "task": "从北京去西安，4天，2个人，想看历史古迹，预算4000"},
    {"key": "cd-3d2p", "task": "成都3天，两个人，爱吃也爱看熊猫，节奏别太赶"},
    {"key": "gz-hz-2d1p", "task": "广州出发去杭州，2天，一个人，预算1500，想安静一点"},
]

DEMO_TASK_KEYS: list[str] = [d["task"] for d in DEMO_TASKS]


def demo_key_for(task: str) -> str:
    """任务文本 -> 演示 key；不是四个示例之一时返回空串。"""
    text = (task or "").strip()
    for item in DEMO_TASKS:
        if item["task"] == text:
            return item["key"]
    return ""


# ---------------------------------------------------------------- 任务解析
#
# MockLLM 需要根据用户点的是哪个示例，生成不同的工具调用序列。
# 这里用正则把「出发地/目的地/天数/人数/预算/偏好/节奏」抠出来。
# 解析不出来就用 agent/prompts.py 里同一套默认值（天数 3、人数 2、出发地 上海），
# 保证"模型没给信息时的默认行为"只有一处定义。

_NUM_CN = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

_PACE_WORDS = (
    ("悠闲", ("别太赶", "不要太赶", "轻松", "悠闲", "慢", "松快")),
    ("紧凑", ("紧凑", "赶时间", "尽量多", "多看点")),
)


def _to_int(text: str, default: int = 0) -> int:
    raw = str(text or "").strip()
    if not raw:
        return default
    if raw in _NUM_CN:
        return _NUM_CN[raw]
    try:
        return int(float(raw))
    except ValueError:
        return default


def parse_task(task: str) -> dict:
    """把一句自然语言任务拆成 MockLLM 排剧本要用的字段。"""
    text = str(task or "").strip()

    days = 0
    m = re.search(r"(\d+|[一二两三四五六七八九十])\s*天", text)
    if m:
        days = _to_int(m.group(1))
    days = days or 3

    people = 0
    m = re.search(r"(\d+|[一二两三四五六七八九十])\s*(?:个)?人", text)
    if m:
        people = _to_int(m.group(1))
    people = people or 2

    budget = 0
    m = re.search(r"预算\s*(\d+)", text)
    if m:
        budget = int(m.group(1))

    # 目的地：按"信息量最大的写法"依次尝试
    #   ① 从北京去西安      -> 出发地=北京，目的地=西安
    #   ② 上海出发，杭州3天  -> 出发地=上海，目的地=杭州
    #   ③ 上海出发去杭州     -> 出发地=上海，目的地=杭州
    #   ④ 成都3天           -> 只有目的地=成都（出发地走默认值）
    # 城市名统一按 2~4 个汉字取，单字城市（如"泸州"是两字，不用管）不会误伤。
    origin, city = "", ""
    for pattern in (
        r"从([\u4e00-\u9fa5]{2,4}?)[去往到]([\u4e00-\u9fa5]{2,4})",
        r"([\u4e00-\u9fa5]{2,4}?)出发[，,\s]*(?:去|到)?([\u4e00-\u9fa5]{2,4})",
    ):
        m = re.search(pattern, text)
        if m:
            origin, city = m.group(1), m.group(2)
            break
    if not city:
        # 没有出发地、只有目的地：取「N天」前面的那个城市名
        m = re.search(r"([\u4e00-\u9fa5]{2,4}?)\s*(\d+|[一二两三四五六七八九十])\s*天", text)
        if m:
            city = m.group(1)
            origin = ""
    if not city:
        city = "杭州"
    # 默认出发地与 tools/travel_tools.py 的 DEFAULT_ORIGIN 保持一致（北京）。
    # 不要在这里写死字符串，否则改一处漏一处。
    origin = (origin or DEFAULT_ORIGIN).strip()
    city = city.strip()

    # 偏好标签
    tags: list[str] = []
    if re.search(r"自然|山|湖|海|风景|熊猫", text):
        tags.append("自然")
    if re.search(r"人文|历史|古迹|文化|博物馆|寺庙", text):
        tags.append("人文")
    if re.search(r"吃|美食|爱吃", text):
        tags.append("美食")
    tag_text = "|".join(tags) if tags else "自然|人文"

    pace = "舒适"
    for name, words in _PACE_WORDS:
        if any(w in text for w in words):
            pace = name
            break

    return {
        "task": text, "origin": origin, "city": city, "days": days,
        "people": people, "budget": budget, "tags": tag_text, "pace": pace,
    }


# ---------------------------------------------------------------- 结果解析
#
# 剧本不能把预算数字写死 —— 四个示例城市和天数都不同，写死就必然对不上。
# 这些函数从**前一步工具的真实返回文本**里把数字抠出来，
# 录制与回放走的是同一份文本，所以两边算出的参数完全一致（回放键才对得上）。


def _last_tool_text(messages: list[dict], name: str) -> str:
    """从对话历史里取某个工具最近一次的返回文本。

    注意：agent/loop.py 回填工具结果时只写了 tool_call_id，**没有写 name**
    （这是标准 OpenAI 格式）。所以不能直接按 msg["name"] 找，
    必须先从 assistant 消息的 tool_calls 里建 id -> 工具名 的映射。
    """
    id_to_name: dict[str, str] = {}
    for msg in messages or []:
        if msg.get("role") != "assistant":
            continue
        for call in msg.get("tool_calls") or []:
            func = call.get("function") or {}
            cid = call.get("id")
            if cid and func.get("name"):
                id_to_name[cid] = func["name"]

    for msg in reversed(messages or []):
        if msg.get("role") != "tool":
            continue
        tool_name = msg.get("name") or id_to_name.get(msg.get("tool_call_id") or "", "")
        if tool_name == name:
            return str(msg.get("content") or "")
    return ""


def _pick(text: str, pattern: str, default=0):
    m = re.search(pattern, text or "")
    if not m:
        return default
    raw = m.group(1)
    try:
        return float(raw)
    except ValueError:
        return default


def parse_transport_roundtrip(text: str) -> float:
    """compare_transport 的输出末尾有「…往返共 2052 元」。"""
    return _pick(text, r"往返共\s*([\d.]+)\s*元", 0)


def transport_headline(text: str) -> str:
    """取推荐那一行，放进成品文档。"""
    m = re.search(r"^推荐：.+$", text or "", re.M)
    return m.group(0) if m else "（交通对比未返回推荐方案）"


def parse_tickets_per_person(text: str) -> float:
    """plan_itinerary 输出「门票合计约 60 元／人」。"""
    return _pick(text, r"门票合计约\s*([\d.]+)\s*元", 0)


def parse_intra_city(text: str) -> float:
    """plan_itinerary 输出「景点间市内交通（按打车估算，整车）：约 90 元」。"""
    return _pick(text, r"市内交通[（(]按打车估算，整车[)）]：约\s*([\d.]+)\s*元", 0)


def parse_first_area(text: str) -> str:
    """取第一天所在的区域，用来就近推荐美食。"""
    m = re.search(r"^###\s*Day1｜(.+)$", text or "", re.M)
    if m:
        return m.group(1).split("·")[0].strip()
    m = re.search(r"^\|\s*(?:Day1|Day 1)\s+(\S+?)\s*\|", text or "", re.M)
    return m.group(1).strip() if m else ""


def parse_budget_items(text: str) -> tuple[list[tuple[str, float]], float]:
    """从 estimate_budget 的 Markdown 表格里取分项与合计。

    返回 ([(项目名, 金额), ...], 合计)。
    """
    items: list[tuple[str, float]] = []
    total = 0.0
    for line in (text or "").splitlines():
        row = line.strip()
        if not row.startswith("|"):
            continue
        cells = [c.strip() for c in row.strip("|").split("|")]
        if len(cells) < 3:
            continue
        name = cells[0].replace("*", "").strip()
        if not name or name in ("项目", "人均") or set(name) <= {"-", ":", " "}:
            continue
        m = re.search(r"([\d.]+)\s*元", cells[2].replace("*", ""))
        if not m:
            continue
        value = float(m.group(1))
        if name == "合计":
            total = value
        else:
            items.append((name, value))
    return items, total


def parse_weather_note(text: str, days: int) -> str:
    """把天气表格压成一句给 prepare_checklist 用的摘要。"""
    picks: list[str] = []
    for line in (text or "").splitlines():
        row = line.strip()
        if not row.startswith("|"):
            continue
        cells = [c.strip() for c in row.strip("|").split("|")]
        if len(cells) < 4 or cells[0] in ("日期",) or set(cells[0]) <= {"-", ":", " "}:
            continue
        picks.append(f"{cells[1]} {cells[2]} 降水概率 {cells[3]}")
        if len(picks) >= min(days, 3):
            break
    return "；".join(picks)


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
    """假模型：按任务生成剧本，逐步返回工具调用序列。

    作用和价值：
      1. 没有 API key 时也能验证主循环是不是通的
      2. 调界面时不用每次都花钱调真模型

    与旧版的区别：旧版只有一套写死的杭州剧本，点任何示例都跑杭州。
    现在按 task 解析出城市/天数/人数，剧本随之变化；
    预算等数字**不写死**，而是从前一步工具的真实返回里解析
    （estimate_budget 的参数不能凭空编，否则 verify_plan 会判不自洽）。
    """

    # 剧本顺序：城市/天数固定的先做，需要上一步结果的放后面
    STEPS = (
        "search_spots", "compare_transport", "get_weather", "plan_itinerary",
        "search_food", "prepare_checklist", "estimate_budget",
        "make_budget_chart", "verify_plan", "export_docx",
    )

    def __init__(self, task: str = ""):
        self.profile = parse_task(task or DEMO_TASKS[0]["task"])
        self._index = 0
        self._pending: list[ToolCall] = []
        self._done: list[str] = []

    # ---------------------------------------------------------------- 工具参数
    def _args_for(self, name: str, messages: list[dict]) -> dict | None:
        """生成某个工具的参数。返回 None 表示跳过这一步。"""
        p = self.profile
        city, days, people = p["city"], p["days"], p["people"]

        if name == "search_spots":
            return {"city": city, "tags": p["tags"], "limit": 10}

        if name == "compare_transport":
            return {"origin": p["origin"], "destination": city, "people": people}

        if name == "get_weather":
            return {"city": city, "days": days}

        if name == "plan_itinerary":
            # origin 必须传：这是演示任务里明确写了的出发地（如"广州出发去杭州"）。
            # 不传会退到工具的默认出发地（北京），排出来的时间窗跟任务对不上。
            # start_date 故意不传：它默认取"明天"，每天都会变，
            # 传进去会让回放键天天变、离线演示永远命中不了。
            return {"city": city, "days": days, "pace": p["pace"],
                    "tags": p["tags"], "origin": p["origin"]}

        if name == "search_food":
            itinerary = _last_tool_text(messages, "plan_itinerary")
            area = parse_first_area(itinerary)
            return {"city": city, "area": area, "limit": 4}

        if name == "prepare_checklist":
            weather = _last_tool_text(messages, "get_weather")
            return {
                "city": city, "days": days,
                "weather_note": parse_weather_note(weather, days),
                "hiking": True, "need_reservation": True,
            }

        if name == "estimate_budget":
            transport_text = _last_tool_text(messages, "compare_transport")
            itinerary = _last_tool_text(messages, "plan_itinerary")
            return {
                "days": days, "people": people, "level": "舒适",
                "transport": parse_transport_roundtrip(transport_text),
                "tickets": parse_tickets_per_person(itinerary),
                "intra_city": parse_intra_city(itinerary),
            }

        if name == "make_budget_chart":
            budget_text = _last_tool_text(messages, "estimate_budget")
            items, _total = parse_budget_items(budget_text)
            if not items:
                return None
            return {
                "categories": ",".join(n for n, _ in items),
                "values": ",".join(f"{v:.0f}" for _, v in items),
                "out": "output/budget.png",
                "title": f"{city}{days}日游 · 预算构成（{people}人）",
            }

        if name == "verify_plan":
            budget_text = _last_tool_text(messages, "estimate_budget")
            items, total = parse_budget_items(budget_text)
            if not items:
                return None
            itinerary = _last_tool_text(messages, "plan_itinerary")
            transport_text = _last_tool_text(messages, "compare_transport")
            return {
                "days": days, "people": people, "budget_total": total,
                "budget_items": ",".join(f"{n}:{v:.0f}" for n, v in items),
                "transport_round_trip": parse_transport_roundtrip(transport_text),
                "tickets_per_person": parse_tickets_per_person(itinerary),
                "origin": p["origin"], "destination": city,
            }

        if name == "export_docx":
            return self._doc_args(messages)

        return {}

    # ---------------------------------------------------------------- 成品文档
    def _doc_args(self, messages: list[dict]) -> dict:
        """用前面各工具的真实返回拼出 Word 正文。"""
        p = self.profile
        city, days, people = p["city"], p["days"], p["people"]

        transport_text = _last_tool_text(messages, "compare_transport")
        itinerary = _last_tool_text(messages, "plan_itinerary")
        budget_text = _last_tool_text(messages, "estimate_budget")
        checklist = _last_tool_text(messages, "prepare_checklist")

        items, total = parse_budget_items(budget_text)
        budget_line = " + ".join(f"{n} {v:.0f}" for n, v in items)
        per_person = f"{total / people:.0f}" if people else "—"

        lines: list[str] = []

        # ① 演示说明放最前：这份文档是预存结果，必须让人第一眼看到
        lines.append("## 演示说明")
        lines.append(
            "- 本方案为**离线演示预存结果**，不是本次实时生成；"
            "票价与天气定格于录制时刻，实际出行请以购票平台与景区公布为准。"
        )
        lines.append("")

        lines.append("## 需求与假设")
        lines.append(f"- 出发地：{p['origin']}；目的地：{city}；天数：{days} 天；人数：{people} 人")
        lines.append(f"- 偏好：{p['tags'].replace('|', ' + ')}；节奏：{p['pace']}")
        if p["budget"]:
            lines.append(f"- 预算参考：{p['budget']} 元")
        lines.append(f"- 原始需求：{p['task']}")
        lines.append("")

        lines.append("## 交通方案")
        lines.append(f"- {transport_headline(transport_text)}")
        lines.append("")

        # ② 每日行程：直接把 plan_itinerary 的 Day 段落搬过来
        for chunk in re.split(r"^###\s*", itinerary, flags=re.M)[1:]:
            head, _, body = chunk.partition("\n")
            lines.append(f"## {head.strip()}")
            for row in body.splitlines():
                row = row.strip()
                if not row or row.startswith("排程理由") or set(row) <= {"-", "|", ":", " "}:
                    continue
                if row.startswith("|"):
                    cells = [c.strip() for c in row.strip("|").split("|")]
                    if cells and cells[0] in ("景点",):
                        continue
                    if len(cells) >= 3:
                        spot, mins, price = cells[0], cells[1], cells[2]
                        lines.append(f"- {spot}（{mins}，{price}）")
                else:
                    lines.append(f"- {row}")
            lines.append("")

        if items:
            lines.append(f"## 预算估算（{people} 人 · 舒适档）")
            for name, value in items:
                lines.append(f"- {name}：{value:.0f} 元")
            lines.append(f"- 合计：{total:.0f} 元，人均约 {per_person} 元")
            lines.append("[图片:output/budget.png]")
            lines.append("")

        if checklist:
            lines.append("## 出行准备清单")
            for row in checklist.splitlines():
                row = row.strip()
                if row.startswith("- "):
                    lines.append(row)
            lines.append("")

        return {
            "title": f"{city} {days} 日行程方案（{p['origin']}出发 · {people} 人）",
            "sections": "\n".join(lines),
            "out": f"output/{city}{days}日行程-演示.docx",
        }

    # ---------------------------------------------------------------- 对话
    def complete(self, messages, tools) -> Turn:
        # 上一轮排队但还没发出的调用先发完（每轮只发一个，像真模型那样逐步来）
        if self._pending:
            call = self._pending.pop(0)
            self._done.append(call.name)
            return Turn(content="", tool_calls=[call])

        while self._index < len(self.STEPS):
            name = self.STEPS[self._index]
            self._index += 1
            args = self._args_for(name, messages)
            if args is None:      # 前置数据没解析出来，跳过这一步
                continue
            call = ToolCall(f"call_{self._index}", name,
                            json.dumps(args, ensure_ascii=False))
            self._done.append(name)
            content = ""
            if self._index == 1:
                content = (
                    "<plan>确认需求与天数 | 筛景点 | 比较交通方式 | 查天气 | "
                    "排每日行程 | 配当地美食 | 估预算 | 导出 Word</plan>"
                )
            return Turn(content=content, tool_calls=[call])

        p = self.profile
        return Turn(
            content=(
                f"【离线演示】已按预存结果生成《{p['city']} {p['days']} 日行程方案》。"
                f"本次展示的是**预存演示结果**，不是实时生成；"
                f"票价与天气为录制时刻的数据，实际出行请以购票平台为准。"
                f"（共调用 {len(self._done)} 个工具）"
            ),
            tool_calls=[],
        )
