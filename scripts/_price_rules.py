# -*- coding: utf-8 -*-
"""门票单元格规范化规则 —— merge_price_results.py / apply_spot_audit.py 共用。

为什么要抽出来：两个脚本都要把「网络上查到的价格」写成 spots.csv 能识别的
五态单元格。如果各写一份，迟早漂移成两套语义（一边允许 2001 元、一边拒绝），
数据就会在没人察觉的地方变脏。

本模块只做**纯函数**，不读写任何文件。
"""
from __future__ import annotations

# 允许直接写入门票列的四种文字状态（与 tools/travel_tools.py 的 _parse_price_cell 对齐）
VALID_KEYWORDS = ('免费', '不开放', '票价不明')

# 金额合理区间：超过 2000 元的「门票」几乎一定是把套票/住宿/包车写混了
PRICE_MIN = 0
PRICE_MAX = 2000


def normalize_price(raw) -> tuple[str | None, str]:
    """把任意输入规范成门票单元格，返回 (单元格值, 错误原因)。

    成功时错误原因为空串；失败时单元格为 None。

    支持的输入：
      - 数字 / 数字字符串：0 -> 免费，其余取整
      - 四种文字状态：免费 / 不开放 / 票价不明
      - 多价：可能30/45、可能70
    """
    if raw is None:
        return None, '空值'

    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        v = int(round(float(raw)))
        if not (PRICE_MIN <= v <= PRICE_MAX):
            return None, f'超范围 {v}'
        return ('免费' if v == 0 else str(v)), ''

    text = str(raw).strip()
    if not text:
        return None, '空值'
    if text in VALID_KEYWORDS:
        return text, ''
    # 多价：可能30/45 或 可能70（单值同样保留不确定性语义）
    if text.startswith('可能'):
        nums = text[2:]
        if nums and all(c.isdigit() or c in './' for c in nums):
            return text, ''
        return None, f'多价格式错 {text!r}'
    # 纯数字（含小数，如 8.5 元）
    try:
        v = float(text)
    except ValueError:
        return None, f'无法识别 {text!r}'
    if not (PRICE_MIN <= v <= PRICE_MAX):
        return None, f'超范围 {v}'
    if v == 0:
        return '免费', ''
    return (str(int(round(v))) if v == int(v) else str(v)), ''


def normalize_duration(raw) -> tuple[str | None, str]:
    """把建议游玩时长规范成分钟数，返回 (单元格值, 错误原因)。

    合理区间 15~600 分钟（0.25~10 小时）。超出的一律拒绝——
    「建议时长 3」多半是把小时写成了分钟，写进库里会毁掉整天的排程。
    区间字符串（如 "1-2小时"、"90-120"）不在这里处理，请调用方先换算成整数。
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None, '空值'
    try:
        v = int(round(float(str(raw).strip())))
    except ValueError:
        return None, f'无法识别 {raw!r}'
    if not (15 <= v <= 600):
        return None, f'超范围 {v}'
    return str(v), ''
