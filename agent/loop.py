"""★ 主循环 —— 整个 Agent 的心脏。

这也是作业"红线"要求的部分：规划 → 执行的循环必须自己实现，
不能用 LangChain / CrewAI / AutoGen 这类框架代劳。

一句话概括这个循环：
    问模型 → 模型说"我要调某个工具" → 我们真的执行 → 结果喂回给模型
         → 再问 → … → 直到模型不再要求调工具，说明它认为任务完成了
"""

from __future__ import annotations

import json
import re
from typing import Callable

from tools.registry import get_schemas, run_tool

from .prompts import SYSTEM_PROMPT

# 事件回调：把循环里发生的事抛给外面（命令行打印 / 网页实时显示都用它）
Emit = Callable[[str, dict], None]

# 模型用 <plan>步骤1 | 步骤2</plan> 输出它的执行计划
PLAN_PATTERN = re.compile(r"<plan>(.*?)</plan>", re.S | re.I)


def parse_plan(raw: str) -> list[str]:
    """把 <plan> 里的内容拆成步骤列表，去掉序号和多余符号。"""
    steps: list[str] = []
    for chunk in re.split(r"[|\n；;，,]", raw):
        text = chunk.strip().strip("-•·*　 ").strip()
        text = re.sub(r"^\d+[.、)）]\s*", "", text)
        text = re.sub(r"^[①②③④⑤⑥⑦⑧⑨⑩]\s*", "", text)
        if text:
            steps.append(text[:24])
    return steps[:8]


def _noop(kind: str, data: dict) -> None:
    pass


def parse_arguments(raw) -> dict:
    """把模型给的参数解析成 dict。

    模型可能返回：标准 JSON、被 ```json 包裹的 JSON、甚至写坏的 JSON。
    这里做容错，解析失败就返回空 dict —— 后面工具会报"参数不对"，模型因此能自我修正。
    """
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    text = str(raw).strip()
    if text.startswith("```"):
        text = text[3:]
        if text[:4].lower() == "json":
            text = text[4:]
        text = text.replace("```", "").strip()
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def build_preference_block(preferences: list[str] | None) -> str:
    """把用户偏好拼成一段系统提示，长期生效。"""
    tags = [p.strip() for p in (preferences or []) if str(p).strip()]
    if not tags:
        return ""
    return (
        "\n\n【用户长期偏好】" + "；".join(tags) + "。\n"
        "这些偏好每一轮都要遵守：选景点时避开不符合的，排餐时避开忌口，"
        "节奏偏好决定每天安排几个景点。成品里不需要专门解释偏好，自然体现即可。"
    )


def run_agent(task: str, llm, max_steps: int = 18, emit: Emit | None = None,
              history: list[dict] | None = None,
              preferences: list[str] | None = None) -> str:
    emit = emit or _noop

    # 对话历史：模型的"记忆"就是这个列表，每一步都往里面追加
    # history 用于"接着上一版改"：由调用方传入 [user(上次任务), assistant(上次方案摘要)]
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT + build_preference_block(preferences)},
    ]
    if history:
        messages.extend(history)
    messages.append({"role": "user", "content": task})
    emit("start", {"task": task})

    plan_steps: list[str] = []
    done_count = 0

    for step in range(1, max_steps + 1):
        emit("thinking", {"step": step})

        # ① 问模型：下一步干什么？
        turn = llm.complete(messages, get_schemas())
        content = turn.content or ""

        # ①-b 从回复里抽取 <plan>…</plan>：这是"显式计划"，抽完从正文里去掉
        if not plan_steps:
            match = PLAN_PATTERN.search(content)
            if match:
                plan_steps = parse_plan(match.group(1))
                if plan_steps:
                    emit("plan", {"steps": plan_steps})
                content = PLAN_PATTERN.sub("", content).strip()

        # ② 模型没要求调工具 → 它认为任务完成，退出循环
        if not turn.tool_calls:
            if plan_steps:
                emit("plan_progress", {"done": len(plan_steps), "total": len(plan_steps)})
            emit("final", {"step": step, "content": content})
            return content or "（模型没有返回内容）"

        # ③ 把模型的"工具调用请求"记进历史（符合 OpenAI 消息格式）
        messages.append({
            "role": "assistant",
            "content": content,
            "tool_calls": [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.name, "arguments": c.arguments},
                }
                for c in turn.tool_calls
            ],
        })

        # ④ 逐个执行工具，把结果作为 role=tool 的消息喂回去
        for call in turn.tool_calls:
            args = parse_arguments(call.arguments)
            emit("tool_call", {"step": step, "name": call.name, "args": args})

            result = run_tool(call.name, args)
            ok = not result.startswith("[错误]")
            emit("tool_result", {
                "step": step, "name": call.name, "ok": ok, "result": result,
            })

            # 每完成一次工具调用，就推进一次计划清单的进度
            if plan_steps:
                done_count = min(len(plan_steps), done_count + 1)
                emit("plan_progress", {"done": done_count, "total": len(plan_steps)})

            messages.append({
                "role": "tool",
                "tool_call_id": call.id,
                "content": result,
            })
        # ⑤ 回到 ①，进入下一轮

    # 兜底：防止模型无限循环
    msg = (
        f"已达到最大步数 {max_steps}，循环已停止。"
        "如果上面已经生成了成品文件，可以直接使用；"
        "如果还没导出，请把任务拆小一点重试。"
    )
    emit("final", {"step": max_steps, "content": msg})
    return msg
