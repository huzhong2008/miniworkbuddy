"""工具注册表 —— 整个项目里"加工具"唯一要改的地方。

想加一个新工具？三步：
  1. 在 tools/ 下新建文件，写一个继承 Tool 的类
  2. 在上面 import 进来
  3. 加进 _TOOL_LIST

主循环、界面都不用动。
"""

from __future__ import annotations

from .base import Tool
from .chart_tools import MakeChart
from .doc_tools import ExportDocx
from .travel_tools import (
    BudgetChart,
    CompareTransport,
    EstimateBudget,
    PlanItinerary,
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


def get_schemas() -> list[dict]:
    """给模型看的"工具说明书"。"""
    return [t.schema() for t in _TOOL_LIST]


def run_tool(name: str, args: dict) -> str:
    """执行工具。

    关键设计：所有异常都被转成以 [错误] 开头的字符串返回，而不是抛出去。
    这样错误信息会作为工具结果喂回给模型，模型就有机会自己修正参数重试。
    """
    tool = TOOLS.get(name)
    if tool is None:
        return f"[错误] 没有名为 {name} 的工具。可用工具：{', '.join(TOOLS)}"
    try:
        return str(tool.run(**args))
    except TypeError as e:
        return f"[错误] 参数不对：{e}。请检查参数名和类型，参考工具说明书。"
    except Exception as e:
        return f"[错误] {type(e).__name__}: {e}"
