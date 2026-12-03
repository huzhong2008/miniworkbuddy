"""工具注册表 —— 整个项目里"加工具"唯一要改的地方。

想加一个新工具？三步：
  1. 在 tools/ 下新建文件，写一个继承 Tool 的类
  2. 在上面 import 进来
  3. 加进 _TOOL_LIST

主循环、界面都不用动。
"""

from __future__ import annotations

import json

from .base import Tool
from .chart_tools import MakeChart
from .doc_tools import ExportDocx
from .travel_tools import (
    BudgetChart,
    CompareTransport,
    EstimateBudget,
    PlanItinerary,
    QueryTransit,
    SearchSpots,
)
from .weather_tools import GetWeather
from .verify_tools import VerifyPlan
from .notes_tools import SearchNotes
from .food_tools import SearchFood
from .prep_tools import PrepareChecklist
from .revise_tools import RevisePlan

_TOOL_LIST: list[Tool] = [
    SearchSpots(),
    CompareTransport(),
    EstimateBudget(),
    PlanItinerary(),
    RevisePlan(),
    GetWeather(),
    QueryTransit(),
    SearchNotes(),
    SearchFood(),
    PrepareChecklist(),
    BudgetChart(),
    MakeChart(),
    VerifyPlan(),
    ExportDocx(),
]

# name -> 工具实例，主循环靠它查表
TOOLS: dict[str, Tool] = {t.name: t for t in _TOOL_LIST}


# ---------------------------------------------------------------- 预存结果回放
#
# 离线演示用的钩子：装了回放表之后，命中键的工具调用**直接返回预存结果**，
# 既不联网也不真执行。没命中就照常执行 —— 降级，不报错。
#
# 为什么钩子必须写在这个函数内部：agent/loop.py 是 `from tools.registry import
# run_tool`，导入时就把函数对象绑死了。在外部给模块属性重新赋值，
# 主循环用的还是旧的那个引用，钩子根本不会被调用。
# 所以只能"函数不变、内部读模块级变量"，用 set_replay() 改那个变量。

_REPLAY: dict[str, str] | None = None


def replay_key(name: str, args: dict) -> str:
    """工具调用 -> 回放键。录制与回放必须走同一个函数，否则键对不上。"""
    try:
        body = json.dumps(args or {}, ensure_ascii=False, sort_keys=True)
    except Exception:
        body = str(args)
    return f"{name}|{body}"


def set_replay(mapping: dict[str, str] | None) -> None:
    """装上/卸下预存回放表。传 None 表示恢复正常执行。"""
    global _REPLAY
    _REPLAY = mapping


def get_replay() -> dict[str, str] | None:
    """当前回放表（录制脚本和自检用）。"""
    return _REPLAY


def get_schemas() -> list[dict]:
    """给模型看的"工具说明书"。"""
    return [t.schema() for t in _TOOL_LIST]


def run_tool(name: str, args: dict) -> str:
    """执行工具。

    关键设计：所有异常都被转成以 [错误] 开头的字符串返回，而不是抛出去。
    这样错误信息会作为工具结果喂回给模型，模型就有机会自己修正参数重试。
    """
    # ① 离线演示：命中预存表就直接给结果，不联网、不落盘
    if _REPLAY is not None:
        cached = _REPLAY.get(replay_key(name, args))
        if cached is not None:
            return cached

    tool = TOOLS.get(name)
    if tool is None:
        return f"[错误] 没有名为 {name} 的工具。可用工具：{', '.join(TOOLS)}"
    try:
        return str(tool.run(**args))
    except TypeError as e:
        return f"[错误] 参数不对：{e}。请检查参数名和类型，参考工具说明书。"
    except Exception as e:
        return f"[错误] {type(e).__name__}: {e}"
