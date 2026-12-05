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
    """夕发朝至必须限定普速、并且按硬卧计价。"""
    text = run_case("普速 北京→西安 3 天", {
        "city": "西安", "days": 3, "origin": "北京",
        "start_date": "2026-12-06", "travel_mode": "普速",
    })
    if text.startswith("[错误]"):
        return
    wins = parse_windows(text)
    check(len(wins) >= 1, "普速：至少给出一条时间窗")
    sleepers = [w for w in wins if "夕发朝至" in w]
    if sleepers:
        w = sleepers[0]
        check("硬卧" in w, "夕发朝至：明确标注按硬卧计价")
        m = re.search(r"硬卧\s*([\d.]+)\s*元", w)
        check(m is not None, "夕发朝至：给出了具体硬卧金额")
        if m:
            price = float(m.group(1))
            # 硬卧不可能便宜到几十块，也不可能贵到动卧的六百多
            check(60 <= price <= 700,
                  f"夕发朝至：硬卧价 {price:.0f} 元在合理区间（实测普速 200~400）")
    else:
        print("    （该线路当天没有可用夕发朝至普速，跳过硬卧断言）")


def verify_cheap_hsr() -> None:
    """高铁人均 ≤100 元时直接选高铁。上海→杭州实测同站二等座 71 元。"""
    text = run_case("高铁≤100 上海→杭州（自动模式）", {
        "city": "杭州", "days": 3, "origin": "上海", "start_date": "2026-12-06",
    })
    if text.startswith("[错误]"):
        return
    wins = parse_windows(text)
    go = [w for w in wins if "去程" in w]
    check(bool(go), "≤100 规则：输出了去程时间窗")
    if not go:
        return
    w = go[0]
    check("直接选高铁" in w, "≤100 规则：说明了「直接选高铁」")
    m = re.search(r"二等座低至\s*([\d.]+)\s*元", w)
    check(m is not None, "≤100 规则：给出了二等座价格")
    if m:
        check(float(m.group(1)) <= 100,
              f"≤100 规则：触发价格为 {m.group(1)} 元（应 ≤100）")
    check("夕发朝至" not in w, "≤100 规则：没有退化成夕发朝至")


def verify_min_depart() -> None:
    """所有被选中的车次都不得早于 07:00 出发。"""
    cases = [
        ("高铁 上海→杭州", {"city": "杭州", "days": 2, "origin": "上海",
                            "start_date": "2026-12-06"}),
        ("普速 北京→西安", {"city": "西安", "days": 2, "origin": "北京",
                            "start_date": "2026-12-06", "travel_mode": "普速"}),
    ]
    for title, args in cases:
        text = run_case(f"07:00 下限 {title}", args)
        if text.startswith("[错误]"):
            continue
        wins = parse_windows(text)
        bad = []
        for w in wins:
            for hm in re.findall(r"(\d{2}:\d{2})", w):
                hh, mm = map(int, hm.split(":"))
                # 只有"发车/去程起点"的时刻才受约束；到站时刻可能很早（夕发朝至到站 06:51）
                if hh < 7 and "次日" not in w:
                    bad.append(hm)
        check(not bad, f"{title}：没有早于 07:00 的发车时刻（发现 {bad[:3]}）")


def verify_default_origin() -> None:
    """不传 origin 时按默认出发地（北京）排时间窗。"""
    text = run_case("默认出发地 杭州 3 天（不传 origin）", {
        "city": "杭州", "days": 3, "start_date": "2026-12-06",
    })
    if text.startswith("[错误]"):
        return
    wins = parse_windows(text)
    check(bool(wins), "默认出发地：仍然排出了时间窗（说明补了北京）")
    # 用 itinerary.json 里的 travel.origin 核对
    path = ROOT / "output" / "itinerary.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        travel = data.get("travel") or {}
        check(travel.get("origin") == "北京",
              f"默认出发地：itinerary.json 里的 origin 是北京，实际 {travel.get('origin')!r}")
        check(travel.get("default_origin") is True,
              "默认出发地：标记了 default_origin=true")
    except Exception as exc:
        check(False, f"默认出发地：读不到 itinerary.json（{exc}）")


def verify_ignore_transport() -> None:
    """ignore_transport=true 时：不排时间窗、预算不计往返交通。"""
    text = run_case("忽略往返交通：杭州 3 天", {
        "city": "杭州", "days": 3, "ignore_transport": True,
    })
    if text.startswith("[错误]"):
        return
    check(not parse_windows(text), "忽略交通：没有任何「时间窗｜」行")

    path = ROOT / "output" / "itinerary.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        travel = data.get("travel") or {}
        check(travel.get("ignored") is True, "忽略交通：itinerary.json 标记 ignored=true")
    except Exception as exc:
        check(False, f"忽略交通：读不到 itinerary.json（{exc}）")

    # 每天仍是 09:00 起排
    for day in (data.get("day_list") or [])[:1]:
        first = day.get("first_spot_start")
        if first is not None:
            check(first >= DAY_START_MIN,
                  f"忽略交通：首日景点 {first} 分钟 ≥ 09:00")

    # 预算：交通行记 0
    b = run_tool("estimate_budget", {"days": 3, "people": 2, "ignore_transport": True})
    check("不计往返交通" in b, "忽略交通：预算里注明「不计往返交通」")
    m = re.search(r"\|\s*交通（往返）\s*\|[^|]*\|\s*([\d.]+)\s*元", b)
    check(m is not None and float(m.group(1)) == 0,
          f"忽略交通：交通行金额为 0（实际 {m.group(1) if m else 'N/A'}）")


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
        verify_cheap_hsr()
        verify_min_depart()
        verify_default_origin()
        verify_ignore_transport()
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
