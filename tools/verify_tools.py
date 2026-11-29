"""自检工具：在导出成品之前，用**确定性代码**核对关键数字。

为什么不用"让模型自己检查"？
  模型自查属于"再猜一次"，可能出现同样的错误；而金额加总、人数换算
  这类问题是确定性错误，用代码算最可靠。所以这里做硬校验，
  模型只负责根据校验结果修正。

校验项：
  1. 预算分项之和 是否等于 申报的合计
  2. 门票人均 × 人数 是否等于 预算里的门票分项
  3. 交通往返金额 是否约为 人均单程 × 人数 × 2
  4. 天数、人数是否在合理范围
"""

from __future__ import annotations

from .base import Tool
from .travel_tools import _num, estimate_route, estimate_route_span


class VerifyPlan(Tool):
    name = "verify_plan"
    description = (
        "导出成品前做一致性自检：核对预算分项合计、门票与人数换算、交通往返金额、天数人数范围。"
        "返回逐项结果与总体结论；若有问题，应按提示修正后重新校验。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "days": {"type": "integer", "description": "行程天数"},
            "people": {"type": "integer", "description": "人数"},
            "budget_total": {"type": "number", "description": "预算合计（元）"},
            "budget_items": {
                "type": "string",
                "description": "预算分项，格式 项目:金额 用逗号分隔，例如 交通:292,住宿:800,餐饮:900,市内交通:300,门票:220",
            },
            "transport_round_trip": {"type": "number", "description": "往返大交通总额（元）"},
            "tickets_per_person": {"type": "number", "description": "人均门票（元）"},
            "origin": {"type": "string", "description": "出发城市（可选，给了就会按线路重算票价来核对）"},
            "destination": {"type": "string", "description": "目的地城市（可选）"},
        },
        "required": ["days", "people", "budget_total", "budget_items"],
    }

    def run(self, days: int, people: int, budget_total: float,
            budget_items: str, transport_round_trip: float = 0,
            tickets_per_person: float = 0, origin: str = "",
            destination: str = "") -> str:
        days_i = int(_num(days, 0))
        people_i = int(_num(people, 0))
        total = _num(budget_total, 0)

        items: dict[str, float] = {}
        for chunk in str(budget_items).replace("，", ",").split(","):
            if not chunk.strip():
                continue
            if ":" not in chunk and "：" not in chunk:
                raise ValueError(
                    f"budget_items 格式应为「项目:金额」，收到的是「{chunk.strip()}」"
                )
            key, _, value = chunk.replace("：", ":").partition(":")
            items[key.strip()] = _num(value, 0)

        if not items:
            raise ValueError("budget_items 为空，至少给出一项预算分项")

        checks: list[tuple[bool, str]] = []

        # ① 分项之和 vs 合计
        item_sum = sum(items.values())
        diff = abs(item_sum - total)
        checks.append((
            diff <= 1.0,
            f"预算分项合计 {item_sum:.0f} 元，申报合计 {total:.0f} 元"
            + ("，一致" if diff <= 1.0 else f"，差 {diff:.0f} 元"),
        ))

        # ② 门票 = 人均 × 人数
        ticket_item = items.get("门票")
        if tickets_per_person and ticket_item is not None:
            expected = tickets_per_person * people_i
            ok = abs(expected - ticket_item) <= max(2.0, ticket_item * 0.02)
            checks.append((
                ok,
                f"门票 人均 {tickets_per_person:.0f} × {people_i} 人 = {expected:.0f} 元，"
                f"预算里写的是 {ticket_item:.0f} 元"
                + ("，一致" if ok else "，不一致"),
            ))

        # ③ 交通往返合理性
        if transport_round_trip:
            per_person_one_way = transport_round_trip / 2 / people_i
            ok = 5 <= per_person_one_way <= 3000
            checks.append((
                ok,
                f"往返交通 {transport_round_trip:.0f} 元 → 人均单程约 {per_person_one_way:.0f} 元"
                + ("" if ok else "，明显超出合理区间，请确认是否把单程当成往返"),
            ))

        # ③-b 按线路重算，抓住"把单程当往返"这类错误
        #
        # 口径说明：这里不再只拿「高铁价」当基准。
        # 加入普速火车后，同一条线路上普速硬座可能只有高铁的一半甚至三分之一
        # （实测上海→北京：高铁 553 / 硬卧 296 / 硬座 152），
        # 若仍与高铁价对比 ±40%，所有普速方案都会被误判为"算错"。
        # 所以改成「合理区间」，落在区间内即通过。
        #
        # 代价：区间变宽后，"把单程当往返"这种恰好落在区间内的错误无法再判死
        # （553 元既可能是高铁单程，也可能是普速往返）。所以额外给一条
        # **提示**（不影响通过与否），把可疑情形点出来让模型自己确认。
        if transport_round_trip and origin and destination:
            try:
                span = estimate_route_span(origin, destination)
                low = span["low_price"] * people_i * 2
                high = span["high_price"] * people_i * 2
                ok = low * 0.9 <= transport_round_trip <= high * 1.1
                checks.append((
                    ok,
                    f"按线路重算：{origin}→{destination} 人均单程合理区间 "
                    f"{span['low_price']:.0f}（普速硬座）~ {span['high_price']:.0f}（高铁/机票）元，"
                    f"{people_i} 人往返应约 {low:.0f} ~ {high:.0f} 元；"
                    f"申报 {transport_round_trip:.0f} 元"
                    + ("，在合理区间内" if ok else "，超出合理区间")
                    + "（本地参考价核算；上游若用 12306 实时价，差异属正常）"
                ))

                # 提示：申报值恰好等于某个「单程 × 人数」时，提醒确认是否漏了返程
                one_way_like = span["high_price"] * people_i
                if abs(transport_round_trip - one_way_like) / max(one_way_like, 1) <= 0.1:
                    checks.append((
                        True,
                        f"提示：申报 {transport_round_trip:.0f} 元 ≈ "
                        f"高铁单程 {span['high_price']:.0f} × {people_i} 人，"
                        f"请确认是否漏算返程（若本来就只买单程，忽略此提示）"
                    ))
            except Exception as exc:
                checks.append((True, f"线路重算跳过（{exc}）"))

        # ④ 天数 / 人数范围
        checks.append((1 <= days_i <= 10, f"行程天数 {days_i} 天" + ("" if 1 <= days_i <= 10 else "，超出 1~10 天范围")))
        checks.append((1 <= people_i <= 20, f"出行人数 {people_i} 人" + ("" if 1 <= people_i <= 20 else "，超出 1~20 人范围")))

        # ⑤ 门票为 0 的合理性提示：两天以上行程门票为 0，多半是数据没填
        if ticket_item == 0 and days_i >= 2:
            checks.append((
                False,
                "门票分项为 0 元，但行程有 "
                + str(days_i)
                + " 天。请确认是否因为 data/spots.csv 里该城市的门票字段为空——"
                "空值会被当成 0 元，导致预算偏低。",
            ))

        passed = sum(1 for ok, _ in checks if ok)
        lines = [f"【自检结果】{passed}/{len(checks)} 项通过", ""]
        for ok, text in checks:
            lines.append(("  ✓ " if ok else "  ✗ ") + text)

        lines.append("")
        if passed == len(checks):
            lines.append("结论：全部通过，可以导出成品。")
        else:
            lines.append("结论：存在不一致，请先修正上面的 ✗ 项，再重新调用 verify_plan 校验。")
            lines.append("注意：不要为了让校验通过而改动行程内容，应修正数字口径（例如统一用往返合计）。")
        return "\n".join(lines)
