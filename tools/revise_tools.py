"""在上一版行程上做最小改动。

为什么需要它：
    plan_itinerary 是确定性算法——同样的输入永远得到同样的行程。
    所以"第二天太满了，去掉一个景点"这种要求，重新排一遍是没用的，
    必须在**上一版的结果**上做增删。

用法：
    revise_plan(run_id="20261124-154343", drop="城隍阁", max_spots=2)
"""

from __future__ import annotations

import json

from .base import Tool
from .travel_tools import OUTPUT_DIR, draw_timeline, _split_tags


class RevisePlan(Tool):
    name = "revise_plan"
    description = (
        "在上一版行程的基础上做最小改动：删除指定景点、限制每天景点数，并重算时长与门票。"
        "用于用户说「第二天太满了」「去掉城隍阁」「每天少排一个」这类修改要求。"
        "改完会返回新的每日表格，请原样写进成品。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "run_id": {
                "type": "string",
                "description": "上一版存档 id（任务描述里会给，形如 20261124-154343）",
            },
            "drop": {
                "type": "string",
                "description": "要删掉的景点名，多个用逗号分隔；不删就留空",
            },
            "max_spots": {
                "type": "integer",
                "description": "每天最多保留几个景点；不限制就填 0",
            },
        },
        "required": ["run_id"],
    }

    def run(self, run_id: str, drop: str = "", max_spots: int = 0) -> str:
        safe = "".join(ch for ch in str(run_id) if ch.isdigit() or ch == "-")
        if not safe:
            raise ValueError("run_id 不合法，应该形如 20261124-154343")
        base = OUTPUT_DIR / "history" / safe
        src = base / "itinerary.json"
        if not src.is_file():
            raise ValueError(f"找不到上一版存档：{safe}，请先完成一次完整规划")

        data = json.loads(src.read_text(encoding="utf-8"))
        city = data.get("city", "")
        days = data.get("day_list") or []
        drop_set = {x.strip() for x in _split_tags(drop) if x.strip()}
        limit = max(0, int(max_spots or 0))

        removed: list[str] = []
        trimmed: list[str] = []
        for day in days:
            spots = day.get("spots") or []
            kept = []
            for s in spots:
                if s.get("name") in drop_set and len(kept) < len(spots):
                    removed.append(f"{s.get('name')}（D{day.get('index')}）")
                    continue
                kept.append(s)
            if limit and len(kept) > limit:
                for s in kept[limit:]:
                    trimmed.append(f"{s.get('name')}（D{day.get('index')}）")
                kept = kept[:limit]
            day["spots"] = kept

        if not removed and not trimmed:
            raise ValueError(
                "没有改动：drop / max_spots 都没匹配到任何景点。"
                "请先确认要删的景点名和上一版里的一致。"
            )

        # 重算每天的时长与门票
        total_minutes = 0
        total_ticket = 0.0
        for day in days:
            spots = day.get("spots") or []
            day["minutes"] = sum(int(s.get("minutes", 0)) for s in spots)
            day["ticket"] = sum(float(s.get("price", 0)) for s in spots)
            # 删景点后结束时刻和体力负荷都会变，一起重算
            day["stamina"] = (
                "偏重" if any(s.get("stamina") == "需要体力" for s in spots)
                else ("中等" if any(s.get("stamina") == "强度适中" for s in spots) else "轻度")
            )
            total_minutes += day["minutes"]
            total_ticket += day["ticket"]
            # 删景点后结束时刻也会变，用同一套 _day_timeline 重算
            try:
                from .travel_tools import _day_timeline
                probe = [
                    {"名称": s.get("name", ""), "_minutes": int(s.get("minutes", 60)),
                     "_slot": s.get("slot", "") or "白天",
                     "_cat": s.get("cat", ""), "_stamina": s.get("stamina", "")}
                    for s in spots
                ]
                events, end_minute = _day_timeline(probe, meals=True)
                day["end_minute"] = round(end_minute)
                day["meals"] = [
                    {"kind": e["kind"], "name": e["name"], "at": e["meta"].get("at", ""),
                     "start_text": f"{int(e['start']) // 60:02d}:{int(e['start']) % 60:02d}",
                     "end_text": f"{int(e['end']) // 60:02d}:{int(e['end']) % 60:02d}"}
                    for e in events if e["kind"] in ("lunch", "dinner")
                ]
            except Exception:
                pass

        data["days"] = len(days)
        (OUTPUT_DIR / "itinerary.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )

        # 重画时间轴（用工具内部需要的键名）
        timeline_path = OUTPUT_DIR / f"{city}{len(days)}日行程时间轴.png"
        timeline_msg = ""
        try:
            chart_data = [
                [
                    {
                        "名称": s.get("name", ""),
                        "_minutes": int(s.get("minutes", 60)),
                        "_price": float(s.get("price", 0)),
                        "区域": s.get("area", ""),
                        # 三列标签要带过去，否则重画的时间轴会丢掉"晚间景点 18:00 起算"
                        "_cat": s.get("cat", ""),
                        "_stamina": s.get("stamina", "") or "强度适中",
                        "_slot": s.get("slot", "") or "白天",
                    }
                    for s in (day.get("spots") or [])
                ]
                for day in days
            ]
            timeline_msg = draw_timeline(city, chart_data, timeline_path)
        except Exception as exc:  # 画图失败不影响行程
            timeline_msg = f"（时间轴图未能重画：{type(exc).__name__}）"

        # 市内交通：同区 15 元、跨区 35 元，按相邻景点估
        intra = 0
        for day in days:
            spots = day.get("spots") or []
            for i in range(1, len(spots)):
                same_area = spots[i].get("area") and spots[i].get("area") == spots[i - 1].get("area")
                intra += 15 if same_area else 35

        lines = [f"{city} 行程修订（在存档 {safe} 基础上）", ""]
        if removed:
            lines.append("删除：" + "、".join(removed))
        if trimmed:
            lines.append("超出每日上限而移出：" + "、".join(trimmed))
        lines.append("")
        lines.append("| Day | 区域 | 景点 | 时长 | 体力 | 门票 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for day in days:
            spots = day.get("spots") or []
            names = "、".join(s.get("name", "") for s in spots) or "（空）"
            areas = "、".join(day.get("areas") or []) or "—"
            lines.append(
                f"| D{day.get('index')} | {areas} | {names} "
                f"| {day.get('minutes', 0)} 分钟 | {day.get('stamina', '—')} "
                f"| {day.get('ticket', 0):.0f} 元 |"
            )
        lines.append("")
        lines.append(f"门票合计 {total_ticket:.0f} 元/人；总游览时长 {total_minutes} 分钟；市内交通约 {intra} 元（整车）。")
        lines.append(f"时间轴已重画：output/{timeline_path.name}（在 export_docx 里用 [图片:...] 插入）")
        lines.append("")
        lines.append(
            "接下来：用 estimate_budget（tickets 传上面的人均门票、intra_city 传市内交通）重算预算，"
            "verify_plan 自检，然后 export_docx 导出。未改动的天数请与上一版保持一致。"
        )
        return "\n".join(lines)
