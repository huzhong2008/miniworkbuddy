"""天气工具：联网查询未来几天天气预报。

数据源：open-meteo.com（免费、无需 API key、按经纬度查询）。
我们已经有 data/cities.csv 里的城市坐标，正好用得上。

设计原则：**联网失败不中断流程**。查不到就返回一句提示，
让 Agent 继续排行程，而不是把整个任务打断——这是答辩时可以讲的"降级设计"。
"""

from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from pathlib import Path

from .base import Tool
from .travel_tools import _read_csv

# 缓存目录：联网成功时落盘，失败时回退到上次结果
CACHE_DIR = Path(__file__).resolve().parent.parent / "output" / "cache"
CACHE_TTL_SECONDS = 7 * 24 * 3600  # 缓存最多用 7 天

# WMO 天气代码 -> 中文描述
WEATHER_CODES = {
    0: "晴", 1: "少云", 2: "多云", 3: "阴",
    45: "雾", 48: "雾凇",
    51: "小毛毛雨", 53: "毛毛雨", 55: "大毛毛雨",
    61: "小雨", 63: "中雨", 65: "大雨",
    66: "冻雨", 67: "强冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒",
    80: "阵雨", 81: "强阵雨", 82: "暴雨",
    85: "阵雪", 86: "强阵雪",
    95: "雷雨", 96: "雷雨伴冰雹", 99: "强雷雨伴冰雹",
}


def _read_cache(path: Path) -> dict | None:
    """读取未过期的缓存；没有或过期返回 None。"""
    try:
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if time.time() - float(data.get("fetched_at", 0)) > CACHE_TTL_SECONDS:
            return None
        return data
    except Exception:
        return None


def _write_cache(path: Path, text: str) -> None:
    """联网成功后落盘，供断网时兜底。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"fetched_at": time.time(), "text": text}, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception:
        pass


class GetWeather(Tool):
    name = "get_weather"
    description = (
        "查询城市未来几天的天气预报（联网，按经纬度）。"
        "返回每天的最高温、最低温和降水概率，用于在行程建议里提醒带伞或防晒。"
        "网络不可用时会返回提示而不报错。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "city": {"type": "string", "description": "城市名，例如 杭州"},
            "days": {"type": "integer", "description": "查询天数，默认 3，最多 7"},
        },
        "required": ["city"],
    }

    TIMEOUT = 8

    def run(self, city: str, days: int = 3) -> str:
        cities = {r["城市"].strip(): r for r in _read_csv("cities.csv")}
        name = city.strip()
        if name not in cities:
            raise ValueError(f"没有城市「{name}」的坐标数据。目前支持：{', '.join(cities)}")

        row = cities[name]
        lat = float(row["纬度"])
        lon = float(row["经度"])
        n = max(1, min(7, int(days or 3)))

        params = {
            "latitude": lat,
            "longitude": lon,
            "daily": "weathercode,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
            "timezone": "Asia/Shanghai",
            "forecast_days": n,
        }
        url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params)

        cache_file = CACHE_DIR / f"weather_{name}.json"
        payload = None
        last_error = None

        # 最多尝试 2 次（短暂抖动时第二次往往能成）
        for attempt in range(2):
            try:
                request = urllib.request.Request(url, headers={"User-Agent": "MiniWorkBuddy/1.0"})
                with urllib.request.urlopen(request, timeout=self.TIMEOUT) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                break
            except Exception as exc:
                last_error = exc
                if attempt == 0:
                    time.sleep(1.0)

        if payload is None:
            # ① 有缓存且未过期 → 用缓存，并明确标注
            cached = _read_cache(cache_file)
            if cached:
                age_hours = (time.time() - cached["fetched_at"]) / 3600
                return (
                    f"{cached['text']}\n\n"
                    f"注意：本次联网失败（{type(last_error).__name__}），以上为 "
                    f"{age_hours:.1f} 小时前缓存的数据，出行前请再次确认。"
                )
            # ② 无缓存 → 如实说明，不中断任务
            return (
                f"天气数据获取失败（{type(last_error).__name__}），且本地无缓存。"
                f"建议出行前自行查询{name}天气。"
                f"（提示：检查网络是否可访问 api.open-meteo.com）"
            )

        daily = payload.get("daily") or {}
        dates = daily.get("time") or []
        if not dates:
            return f"天气接口没有返回{name}的数据，建议出行前自行查询。"

        codes = daily.get("weathercode") or []
        highs = daily.get("temperature_2m_max") or []
        lows = daily.get("temperature_2m_min") or []
        rains = daily.get("precipitation_probability_max") or []

        # 改成 Markdown 表格，导出到 Word 时更好看
        lines = [f"{name}未来 {len(dates)} 天天气预报（数据来源：open-meteo.com，实时联网）", ""]
        lines.append("| 日期 | 天气 | 温度 | 降水概率 |")
        lines.append("| --- | --- | --- | --- |")
        for i, date in enumerate(dates):
            code = codes[i] if i < len(codes) else None
            text = WEATHER_CODES.get(code, "未知")
            high = highs[i] if i < len(highs) else None
            low = lows[i] if i < len(lows) else None
            rain = rains[i] if i < len(rains) else None
            temp = f"{low:.0f}~{high:.0f}℃" if high is not None and low is not None else "-"
            rain_text = f"{rain}%" if rain is not None else "-"
            lines.append(f"| {date} | {text} | {temp} | {rain_text} |")
        lines.append("")

        # 给出直接可用的建议
        advice = []
        if any(r is not None and r >= 50 for r in rains):
            advice.append("有较高降水概率，建议带伞")
        if any(h is not None and h >= 30 for h in highs):
            advice.append("气温较高，注意防晒补水")
        if any(l is not None and l <= 5 for l in lows):
            advice.append("早晚较冷，建议带外套")
        if advice:
            lines.append("建议：" + "；".join(advice))
        else:
            lines.append("建议：天气平稳，按常规准备即可")

        result = "\n".join(lines)
        _write_cache(cache_file, result)
        return result
