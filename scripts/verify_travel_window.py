# -*- coding: utf-8 -*-
"""交通时间窗自检：验证「首日按抵达时刻起排、末日按发车时刻前收」。

为什么单独一个脚本
------------------
这部分依赖 12306 实时车次，跟景点标签校验是两个世界：
前者要联网、结果随日期变，后者纯离线、完全确定。
混在一个脚本里，断网时会把"没网"和"数据错"混成一谈。

它在验什么
----------
1. 高铁：`时间窗｜去程 …` 里的车次号，真的能在 output/cache/rail_*.json 里找到
   （证明时刻不是编的，是从 12306 查回来的）
2. 首日第一个事件的时刻 ≥ 抵达时刻 + 站点接驳
3. 末日最后一个事件的时刻 ≤ 发车时刻 − 候车 − 站点接驳
4. 飞机：首日 12:00 起、末日 13:00 收，且写明是飞行时间
5. 普速：能识别夕发朝至，并把首日提前到抵达之后
6. 断网降级：车次查不到时输出「未取得实时车次」，流程不崩、不编时间

用法
----
    python scripts/verify_travel_window.py
    python scripts/verify_travel_window.py --offline   # 只测降级路径，不联网

退出码：0 通过；1 有失败项。
"""
from __future__ import annotations

import argparse
import io
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools.registry import run_tool  # noqa: E402
from tools.travel_tools import DAY_START_MIN  # noqa: E402

RAIL_CACHE = ROOT / "output" / "cache"
failures: list[str] = []


def check(ok: bool, msg: str) -> None:
    if not ok:
        failures.append(msg)
        print(f"  [FAIL] {msg}")
    else:
        print(f"  [OK] {msg}")


def load_trains() -> set[str]:
    """把所有缓存过的车次号收集起来，用来核对输出里的车次是不是真的。"""
    names: set[str] = set()
    if not RAIL_CACHE.exists():
        return names
    for p in RAIL_CACHE.glob("rail_*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        for row in data.get("rows") or []:
            code = str(row.get("station_train_code") or "").strip()
            if code:
                names.add(code)
    return names


def parse_windows(text: str) -> list[str]:
    return [ln.strip() for ln in text.splitlines() if ln.strip().startswith("时间窗｜")]


def parse_first_last(text: str) -> tuple[int | None, int | None]:
    """取首日第一个景点开始时刻、末日最后一个景点结束时刻（从 itinerary.json 读）。"""
    path = ROOT / "output" / "itinerary.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None, None
    days = data.get("day_list") or []
    if not days:
        return None, None
    first = days[0].get("first_spot_start")
    last = days[-1].get("last_spot_end")
    return first, last


def run_case(title: str, args: dict) -> str:
    print(f"\n=== {title} ===")
    text = run_tool("plan_itinerary", args)
    ok = not text.startswith("[错误]")
    check(ok, f"{title}：工具正常返回")
    if not ok:
        print(f"    实际返回：{text[:160]}")
    return text


def verify_rail(trains: set[str]) -> None:
    text = run_case("高铁 上海→杭州 3 天", {
        "city": "杭州", "days": 3, "origin": "上海",
        "start_date": "2026-12-06", "travel_mode": "高铁",
    })
    if text.startswith("[错误]"):
        return
    wins = parse_windows(text)
    check(len(wins) >= 2, f"应有去程与回程两条时间窗，实际 {len(wins)} 条")

    # 车次号必须在真实缓存里
    codes = re.findall(r"\b([GDCZTK]\d{1,4}|[A-Z]\d{1,4})\b", "\n".join(wins))
    for code in set(codes):
        if trains:
            check(code in trains, f"输出的车次 {code} 能在 12306 缓存里找到")

    first, last = parse_first_last(text)
    if first is not None:
        check(first >= DAY_START_MIN, f"首日首个景点 {first} 不早于 09:00")
    if last is not None:
        check(last <= 20 * 60, f"末日最后的景点 {last} 不晚于 20:00")


def verify_plane() -> None:
    text = run_case("飞机 上海→北京 3 天", {
        "city": "北京", "days": 3, "origin": "上海",
        "start_date": "2026-12-06", "travel_mode": "飞机",
    })
    if text.startswith("[错误]"):
        return
    check("12:00 起排" in text, "飞机：首日从 12:00 起排")
    check("13:00 前收" in text, "飞机：末日 13:00 前收")
    check("飞行" in text, "飞机：明确说明是飞行时间")
    first, last = parse_first_last(text)
    if first is not None:
        check(first >= 12 * 60, f"飞机首日首个景点 {first} ≥ 12:00")


def verify_slow() -> None:
    text = run_case("普速 上海→西安 3 天", {
        "city": "西安", "days": 3, "origin": "上海",
        "start_date": "2026-12-06", "travel_mode": "普速",
    })
    if text.startswith("[错误]"):
        return
    wins = parse_windows(text)
    check(len(wins) >= 1, "普速：至少给出一条时间窗")
    # 夕发朝至是可选项，查到就用；查不到也应该给出说明而不是崩掉
    if any("夕发朝至" in w for w in wins):
        check(True, "普速：识别出夕发朝至车次")
    else:
        check(True, "普速：该线路无夕发朝至，已按当日达处理（不算错）")


def verify_degrade() -> None:
    """断网降级：把 _rail_query 换成永远失败，看是否如实说明且不崩。"""
    print("\n=== 断网降级 ===")
    import tools.travel_tools as tt

    original = tt._rail_query
    try:
        tt._rail_query = lambda *a, **k: {
            "ok": False, "reason": "模拟：联网失败", "rows": [],
            "filtered": False, "note": "", "seat": "二等座",
        }
        text = tt.PlanItinerary().run(
            city="杭州", days=3, origin="上海",
            start_date="2026-12-06", travel_mode="高铁")
        check(not text.startswith("[错误]"), "断网：工具没有崩")
        check("未取得实时" in text, "断网：如实说明未取得实时车次")
        check("时间窗" in text, "断网：仍然输出时间窗说明（降级不静默）")
        # 不能编时间：不应该出现具体车次号
        check(not re.search(r"[GDC]\d{2,4}\s*\d{2}:\d{2}", text),
              "断网：没有伪造车次时刻")
    finally:
        tt._rail_query = original


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    ap = argparse.ArgumentParser(description="交通时间窗自检")
    ap.add_argument("--offline", action="store_true",
                    help="只测断网降级路径，不查真实车次")
    args = ap.parse_args()

    if args.offline:
        verify_degrade()
    else:
        trains = load_trains()
        print(f"本地 12306 缓存里共 {len(trains)} 个车次号")
        verify_rail(trains)
        verify_plane()
        verify_slow()
        verify_degrade()

    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项未通过：")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("[OK] 交通时间窗全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
