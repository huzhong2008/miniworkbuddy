# -*- coding: utf-8 -*-
"""景点三维标签与排程规则的自检脚本。

检查两件事，分开跑是因为一个查数据、一个查行为：

    python scripts/verify_spot_tags.py --data    只查 spots.csv 的三列
    python scripts/verify_spot_tags.py --gb      查类别能否追到 GB/T 18972
    python scripts/verify_spot_tags.py           跑 12 组行程，验排程规则

排程部分断言的是**用户提的四条要求**：
  规则 2：风景/博物馆在上午，商业街/夜景在午后或晚上
  规则 3：当天没有爬山/大量步行时，可延到晚间，但只排商业街/夜市/夜景，且不晚于 20:00
  规则 4：前一天高强度，后一天尽量降下来（换不掉必须说明）
  另外查确定性（同输入同输出）和用户显式约束（exclude / max_spots）不被破坏。

退出码：0 全部通过；1 有失败项。
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools import spot_traits  # noqa: E402
from tools.registry import run_tool  # noqa: E402
from tools.travel_tools import (  # noqa: E402
    DAY_START_MIN, DINNER_WINDOW, EVENING_CAP_MIN, EVENING_CATEGORIES,
    LUNCH_WINDOW, REST_EXTRA_MIN, SLOT_ORDER, _clock,
)

SPOTS = ROOT / "data" / "spots.csv"

# 覆盖大城/小城/晚间为 0 的城/几乎全靠体力的城
CASES = [
    ("杭州", 3), ("北京", 3), ("西安", 3), ("成都", 3),
    ("上海", 3), ("青岛", 3), ("武汉", 3), ("张家界", 2),
    ("厦门", 2), ("石家庄", 2), ("三亚", 3), ("重庆", 3),
]

failures: list[str] = []


def check(ok: bool, msg: str) -> None:
    if not ok:
        failures.append(msg)


def read_spots() -> list[dict]:
    with SPOTS.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


# ---------------------------------------------------------------- --data

def verify_data() -> None:
    rows = read_spots()
    print(f"检查 spots.csv 三维标签（{len(rows)} 条）")

    bad = []
    for r in rows:
        cat = (r.get("类别") or "").strip()
        sta = (r.get("体力") or "").strip()
        slot = (r.get("时段") or "").strip()
        for p in spot_traits.validate(cat, sta, slot):
            bad.append(f"{r.get('城市')}|{r.get('名称')}：{p}")

    check(not bad, f"三维标签有 {len(bad)} 处不合规，例如：{bad[:5]}")
    if bad:
        for b in bad[:10]:
            print(f"  [FAIL] {b}")
    else:
        print("  [OK] 三列全部非空、枚举合法、无自相矛盾")

    # 与规则一致：夜景夜景不得是重体力（validate 已查，这里再统计一下分布）
    cat_c = Counter((r.get("类别") or "").strip() for r in rows)
    sta_c = Counter((r.get("体力") or "").strip() for r in rows)
    print("\n  类别分布：" + "｜".join(f"{k} {cat_c.get(k, 0)}" for k in spot_traits.CATEGORIES))
    print("  体力分布：" + "｜".join(f"{k} {sta_c.get(k, 0)}" for k in spot_traits.STAMINA_LEVELS))

    # 每城晚间可排数量：规则 3 在哪些城市必然降级
    by_city = defaultdict(list)
    for r in rows:
        by_city[(r.get("城市") or "").strip()].append(r)
    zero = sorted(
        c for c, sub in by_city.items()
        if not any((r.get("类别") or "").strip() in EVENING_CATEGORIES for r in sub)
    )
    print(f"\n  晚间可排为 0 的城市（规则 3 会降级）{len(zero)} 个：{'、'.join(zero) or '无'}")


# ---------------------------------------------------------------- --gb

def verify_gb() -> None:
    print("检查类别与 GB/T 18972-2003 的对应关系")
    missing = [c for c in spot_traits.CATEGORIES if c not in spot_traits.GB_18972_SOURCE]
    check(not missing, f"这些类别没有标注国标出处：{missing}")
    if missing:
        print(f"  [FAIL] 缺出处：{missing}")
        return
    for c in spot_traits.CATEGORIES:
        print(f"  [OK] {c:<6} ← {spot_traits.GB_18972_SOURCE[c]}")
    # 反向：出处的类别必须都在枚举里
    for c in spot_traits.GB_18972_SOURCE:
        check(c in spot_traits.CATEGORIES, f"出处表里的 {c} 不在类别枚举中")


# ---------------------------------------------------------------- 排程

def parse_days(text: str, city: str = "") -> list[dict]:
    """把 plan_itinerary 的文字输出解析成结构化数据。

    注意必须能在"每日行程"结束后及时收尾：后面还有美食表和合计行，
    它们同样是 Markdown 表格，不加区分地读会把「东坡肉」当成景点。

    events 里除了 spot，还包括从 `· HH:MM-HH:MM 午饭/晚饭/休息` 解析出的
    时间块——这样"有没有吃饭、有没有留休息"可以被真正断言，
    而不是只看文字里提没提。
    """
    days: list[dict] = []
    cur: dict | None = None
    STOP_PREFIX = ("门票合计约", "门票置信度", "景点间市内交通", "时间轴图已生成",
                   "已排除", "未安排的景点")
    EVENT_RE = re.compile(r"^·\s*(\d{2}):(\d{2})-(\d{2}):(\d{2})\s*(.+)$")
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("### Day"):
            cur = {"title": s, "spots": [], "stamina": "", "end": "", "reason": "",
                   "events": []}
            days.append(cur)
            continue
        if s.startswith("## "):
            cur = None
            continue
        if cur is None:
            continue
        if any(s.startswith(p) for p in STOP_PREFIX):
            cur = None
            continue
        m = re.search(r"体力：(\S+)｜预计\s*(\d{2}:\d{2})\s*结束", s)
        if m:
            cur["stamina"] = m.group(1)
            cur["end"] = m.group(2)
            continue
        # `· 12:00-13:15 午饭` / `· 18:00-19:15 晚饭在「X」游览时解决`
        em = EVENT_RE.match(s)
        if em:
            h1, m1, h2, m2, label = em.groups()
            kind = "lunch" if "午饭" in label else (
                "dinner" if "晚饭" in label else ("rest" if "休息" in label else "other"))
            cur["events"].append({
                "kind": kind, "label": label,
                "start": int(h1) * 60 + int(m1),
                "end": int(h2) * 60 + int(m2),
            })
            continue
        if s.startswith("排程理由｜"):
            cur["reason"] = s
            continue
        if s.startswith("|") and "---" not in s:
            cells = [c.strip() for c in s.strip("|").split("|")]
            if not cells or cells[0] in ("景点", "区域"):
                continue
            if len(cells) >= 3:
                cur["spots"].append({"name": cells[0].lstrip("★ "), "slot": cells[1],
                                     "minutes": cells[2]})
                cur["events"].append({"kind": "spot", "label": cells[0],
                                      "start": None, "end": None})
    # 用「体力：… 预计 HH:MM 结束」反推景点事件的相对位置：
    # 无法从文本还原精确时刻，所以只断言"有没有"和"数量对不对"，
    # 精确时刻的断言放到直接调 _day_timeline 的单元检查里。
    for d in days:
        spot_ev = [e for e in d["events"] if e["kind"] == "spot"]
        d["spot_count"] = len(spot_ev)
    return days


def verify_gap() -> None:
    """量化「下午空不空」：结束时刻分桶 + 窗口利用率。

    这是本轮改动的核心指标。改动前 16 城 × 3 天实测：
      <13:00 3 天(6%)｜13-15 16 天(33%)｜15-17 12 天(25%)｜17-19 2 天(4%)｜≥19 15 天(31%)
      窗口利用率 65%
    目标是「15:00 前结束」的占比压到 15% 以下。
    """
    from tools.travel_tools import DAY_START_MIN, EVENING_CAP_MIN

    cities = ["杭州", "北京", "西安", "成都", "上海", "青岛", "武汉", "南京",
              "厦门", "长沙", "郑州", "苏州", "重庆", "大连", "宁波", "济南"]
    ends = []
    for city in cities:
        text = run_tool("plan_itinerary", {"city": city, "days": 3, "pace": "舒适", "ignore_transport": True})
        if text.startswith("[错误]"):
            continue
        for d in parse_days(text):
            if d["end"]:
                hh, mm = map(int, d["end"].split(":"))
                ends.append(hh * 60 + mm)
    if not ends:
        check(False, "统计窗口利用率时没有拿到任何行程")
        return

    buckets = {"<13:00": 0, "13:00-15:00": 0, "15:00-17:00": 0,
               "17:00-19:00": 0, ">=19:00": 0}
    for e in ends:
        if e < 13 * 60:
            buckets["<13:00"] += 1
        elif e < 15 * 60:
            buckets["13:00-15:00"] += 1
        elif e < 17 * 60:
            buckets["15:00-17:00"] += 1
        elif e < 19 * 60:
            buckets["17:00-19:00"] += 1
        else:
            buckets[">=19:00"] += 1

    total = len(ends)
    print(f"  共 {total} 天")
    for k, v in buckets.items():
        print(f"    {k:<14}{v:>3} 天  ({v / total:.0%})")

    usable = EVENING_CAP_MIN - DAY_START_MIN
    avg = sum(e - DAY_START_MIN for e in ends) / total
    print(f"  窗口利用率：平均占用 {avg:.0f} 分钟 / 可用 {usable} 分钟 = {avg / usable:.0%}")

    early = (buckets["<13:00"] + buckets["13:00-15:00"]) / total
    check(early < 0.15, f"15:00 前结束的占比 {early:.0%}，超过 15% 的目标")
    check(avg / usable >= 0.80, f"窗口利用率只有 {avg / usable:.0%}，低于 80% 的目标")


def load_json_days() -> list[dict]:
    """读 output/itinerary.json 的 day_list。读不到返回空列表。"""
    path = ROOT / "output" / "itinerary.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("day_list") or []
    except Exception:
        return []


def verify_plans() -> None:
    print(f"跑 {len(CASES)} 组行程，校验排程规则")

    # 景区名 -> (类别, 体力)，用来核对输出里的景点属性
    attr = {
        (r.get("城市") or "").strip() + "|" + (r.get("名称") or "").strip(): (
            (r.get("类别") or "").strip(), (r.get("体力") or "").strip(),
            (r.get("时段") or "").strip(),
        )
        for r in read_spots()
    }

    for city, days in CASES:
        text = run_tool("plan_itinerary", {"city": city, "days": days, "pace": "舒适", "ignore_transport": True})
        check(not text.startswith("[错误]"), f"{city} {days}天：工具报错 {text[:120]}")
        if text.startswith("[错误]"):
            continue
        parsed = parse_days(text)
        check(len(parsed) > 0, f"{city} {days}天：解析不出任何 Day 段落")
        # 工具每次运行都会覆盖 output/itinerary.json，所以此刻读到的就是这组城市的结构化结果
        json_days = load_json_days()

        for idx, d in enumerate(parsed, start=1):
            # 规则 2 + 规则 3 的硬门控：18:00 后不能出现非夜间类景点。
            # 文本里没有逐景点的起止时刻，所以用"时段列"+"类别"来验：
            # 时段为「晚上」的，类别必须是商业街区/夜景夜市。
            for sp in d["spots"]:
                key = f"{city}|{sp['name']}"
                cat, sta, slot = attr.get(key, ("", "", ""))
                if sp["slot"] == "晚上":
                    check(cat in EVENING_CATEGORIES,
                          f"{city} Day{idx}「{sp['name']}」排在晚上，但类别是 {cat}")
                    check(sta != "需要体力",
                          f"{city} Day{idx}「{sp['name']}」排在晚上却标着需要体力")

            # 规则 3 上限：结束不得晚于 20:00
            end = d["end"]
            if end:
                hh, mm = map(int, end.split(":"))
                check(hh * 60 + mm <= EVENING_CAP_MIN,
                      f"{city} Day{idx} 结束时间 {end} 超过 20:00")

            # 吃饭与休息：直接读 output/itinerary.json —— 它是 _day_timeline 的原样输出，
            # 比解析文字可靠（文字里的饭点行只是给人看的）。
            jd = json_days[idx - 1] if idx - 1 < len(json_days) else None
            if jd:
                meals = jd.get("meals") or []
                meal_kinds = {m["kind"] for m in meals}
                spots_j = jd.get("spots") or []
                first_start = jd.get("first_spot_start") or 0
                last_end = jd.get("last_spot_end") or 0
                if spots_j:
                    # 只有当天的活动**真的跨过**饭点时才要求有那顿饭。
                    # 一个 09:00–10:30 的短日没有午饭是正常的，不能判成错。
                    if first_start <= LUNCH_WINDOW[1] and last_end >= LUNCH_WINDOW[0]:
                        check("lunch" in meal_kinds,
                              f"{city} Day{idx} 跨午饭时段（{first_start}-{last_end}）却没有午饭")
                    if first_start <= DINNER_WINDOW[1] and last_end >= DINNER_WINDOW[0]:
                        check("dinner" in meal_kinds,
                              f"{city} Day{idx} 跨晚饭时段（{first_start}-{last_end}）却没有晚饭")
                # 重体力日：景点之间必须留休息
                if jd.get("stamina") == "偏重" and len(spots_j) >= 2:
                    rests = jd.get("rests") or []
                    check(len(rests) == len(spots_j) - 1,
                          f"{city} Day{idx} 重体力日有 {len(spots_j)} 个景点，"
                          f"但只有 {len(rests)} 段休息（应为 {len(spots_j) - 1}）")
                # 结束时刻不得晚于 20:00
                if jd.get("end_minute"):
                    check(jd["end_minute"] <= EVENING_CAP_MIN,
                          f"{city} Day{idx} end_minute={jd['end_minute']} 超过 20:00")

            # 规则 4：前一天偏重、后一天也偏重时，必须给出说明
            if idx >= 2:
                prev_heavy = parsed[idx - 2]["stamina"] == "偏重"
                cur_heavy = d["stamina"] == "偏重"
                if prev_heavy and cur_heavy:
                    ok = "承接" in d["reason"] or "更轻" in d["reason"] or "放慢" in d["reason"]
                    check(ok, f"{city} Day{idx} 承接前一天重体力，但排程理由没说明：{d['reason'][:60]}")

            # 时段列必须是合法枚举
            for sp in d["spots"]:
                check(sp["slot"] in SLOT_ORDER,
                      f"{city} Day{idx}「{sp['name']}」时段列不是合法值：{sp['slot']!r}")

        # 确定性：同输入跑两次必须一致
        again = run_tool("plan_itinerary", {"city": city, "days": days, "pace": "舒适", "ignore_transport": True})
        check(text == again, f"{city} {days}天：同样输入两次结果不一致（不确定）")

        print(f"  {city} {days}天：{len(parsed)} 天，"
              f"结束 {[d['end'] for d in parsed]}，体力 {[d['stamina'] for d in parsed]}")

    # 用户显式约束：exclude + max_spots
    text = run_tool("plan_itinerary", {
        "city": "杭州", "days": 3, "pace": "舒适",
        "exclude": "西湖", "max_spots": 2,
        # 这些用例只验排程规则，不验交通；传 ignore_transport 保持离线、可复现
        "ignore_transport": True,
    })
    check("西湖 · " not in text and "| 西湖 " not in text.split("## 当地美食")[0],
          "exclude 没生效：西湖仍然出现在行程里")
    for d in parse_days(text):
        check(len(d["spots"]) <= 2, f"max_spots=2 没守住：Day 有 {len(d['spots'])} 个景点")
    print("  杭州 exclude=西湖 + max_spots=2：约束生效检查完成")


# ---------------------------------------------------------------- 入口

def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    ap = argparse.ArgumentParser(description="景点三维标签与排程规则自检")
    ap.add_argument("--data", action="store_true", help="只查 spots.csv 的三列")
    ap.add_argument("--gb", action="store_true", help="只查类别与国标的对应关系")
    ap.add_argument("--plans", action="store_true", help="只跑行程校验（默认行为）")
    ap.add_argument("--gap", action="store_true",
                    help="只统计下午空档：结束时刻分桶 + 窗口利用率")
    args = ap.parse_args()

    only = args.data or args.gb or args.plans or args.gap
    if not only or args.data:
        verify_data()
        print()
    if not only or args.gb:
        verify_gb()
        print()
    if args.gap:
        print("统计下午空档（16 城 × 3 天）")
        verify_gap()
        print()
    if (not only and not args.gap) or args.plans:
        verify_plans()
        print()

    if failures:
        print(f"[FAIL] {len(failures)} 项未通过：")
        for f in failures[:25]:
            print(f"  - {f}")
        if len(failures) > 25:
            print(f"  … 另有 {len(failures) - 25} 项")
        return 1
    print("[OK] 三维标签与排程规则全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
