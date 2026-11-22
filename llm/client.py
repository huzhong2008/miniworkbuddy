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


class LLMClient:
    def __init__(self, api_key: str | None = None, base_url: str | None = None,
                 model: str | None = None):
        self.api_key = api_key or os.getenv("LLM_API_KEY", "")
        self.base_url = base_url or os.getenv("LLM_BASE_URL", "https://api.deepseek.com")
        self.model = model or os.getenv("LLM_MODEL", "deepseek-chat")
        if not self.api_key:
            raise RuntimeError(
                "没有找到 API Key。\n"
                "  做法一：把 .env.example 复制成 .env，把 LLM_API_KEY 填上你的 key\n"
                "  做法二：先用 --mock 模式跑通流程（不需要 key）"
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
            call(1, "list_dir", {"path": "data"}),
            call(2, "analyze_csv", {
                "path": "data/sales.csv", "group_by": "月份", "sum_column": "金额",
            }),
            call(3, "make_chart", {
                "path": "data/sales.csv", "group_by": "月份", "sum_column": "金额",
                "out": "output/sales_by_month.png", "title": "各月销售额",
            }),
            call(4, "export_docx", {
                "title": "销售数据分析报告",
                "sections": (
                    "## 一、数据概览\n"
                    "统计了 data/sales.csv 中的销售记录，按月份汇总金额。\n"
                    "## 二、各月销售额\n"
                    "图表见 output/sales_by_month.png。\n"
                    "## 三、结论\n"
                    "销售额整体呈上升趋势，建议继续投放。"
                ),
                "out": "output/report.docx",
            }),
        ]
        self._index = 0

    def complete(self, messages, tools) -> Turn:
        if self._index < len(self._script):
            call = self._script[self._index]
            self._index += 1
            return Turn(content="", tool_calls=[call])
        return Turn(
            content="【Mock 模式】主循环已走完 4 次工具调用。"
                    "如果上面有工具报错，按错误提示 pip install 对应库即可。"
                    "换成真实模型：把 .env 填好，然后用 python app.py \"你的任务\"。",
            tool_calls=[],
        )
