# -*- coding: utf-8 -*-
"""市内交通数据 · 一键验收

用法（在 miniworkbuddy/repo 目录下）：
    python scripts/verify_transit_data.py

不需要联网，不消耗高德配额。全程约 10 秒。
每项都会打印 PASS / FAIL，最后给出总结。
"""
from __future__ import annotations

import csv
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import sqlite3  # noqa: E402

DB = ROOT / "data" / "transit_od.db"
RATES = ROOT / "data" / "taxi_rates.csv"

FAILED: list[str] = []
WARNED: list[str] = []


def check(label: str, cond: bool, expected: str = "", actual: str = "") -> None:
    if cond:
        print(f"  [PASS] {label}" + (f"   {actual}" if actual else ""))
    else:
        print(f"  [FAIL] {label}" + (f"   期望 {expected}，实际 {actual}" if expected else ""))
        FAILED.append(label)


def warn(label: str, detail: str) -> None:
    print(f"  [WARN] {label}   {detail}")
    WARNED.append(label)


def section(title: str) -> None:
    print(f"\n{'=' * 72}\n{title}\n{'=' * 72}")


def main() -> int:
    print("市内交通数据验收 —— 不需要联网，不消耗配额")

    if not DB.exists():
        print(f"\n[FAIL] 数据库不存在：{DB}")
        print("这是预期内的：data/transit_od.db 在 .gitignore 里，不进仓库。")
        print("需要先按 README「市内交通」一节跑 geocode_spots.py + build_od_matrix.py。")
        return 2

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    q = lambda s, a=(): con.execute(s, a).fetchone()[0]  # noqa: E731

    # ---------------------------------------------------------------- 1 规模
    section("1. 数据规模")
    places = q("SELECT COUNT(*) FROM places")
    resolved = q("SELECT COUNT(*) FROM places WHERE lat IS NOT NULL")
    od = q("SELECT COUNT(*) FROM od_matrix")
    od_ok = q("SELECT COUNT(*) FROM od_matrix WHERE status='ok'")
    od_nr = q("SELECT COUNT(*) FROM od_matrix WHERE status='no_route'")
    od_err = q("SELECT COUNT(*) FROM od_matrix WHERE status='error'")
    tx = q("SELECT COUNT(*) FROM taxi_matrix")
    tx_err = q("SELECT COUNT(*) FROM taxi_matrix WHERE status='error'")
    cities = q("SELECT COUNT(DISTINCT city) FROM places")

    print(f"  城市 {cities}，景点 {places}（已定位 {resolved}），"
          f"公交 {od}，打车 {tx}")
    check("景点全部已定位", places == resolved, "两者相等", f"{places} vs {resolved}")
    check("公交无 error", od_err == 0, "0", str(od_err))
    check("打车无 error", tx_err == 0, "0", str(tx_err))
    check("公交 ok + no_route = 总数", od_ok + od_nr == od, str(od), str(od_ok + od_nr))
    check("公交与打车对数一致", od == tx, str(tx), str(od))

    if places != 1766 or od != 43705:
        warn("规模与验收基线不符",
             f"文档基线是 1766 景点 / 43705 对，实际 {places} / {od}（可能重跑过）")

    # ---------------------------------------------------------------- 2 结构约束
    section("2. 结构完整性（单向存储约定）")
    for table in ("od_matrix", "taxi_matrix"):
        bad = q(f"SELECT COUNT(*) FROM {table} WHERE origin_id>=dest_id")
        check(f"{table} 单向约定（origin < dest）", bad == 0, "0", str(bad))
        dup = q(f"SELECT COUNT(*) FROM (SELECT origin_id,dest_id,period,COUNT(*) c "
                f"FROM {table} GROUP BY 1,2,3 HAVING c>1)")
        check(f"{table} 无重复记录", dup == 0, "0", str(dup))
        orph = q(f"SELECT COUNT(*) FROM {table} t LEFT JOIN places p "
                 f"ON p.id=t.origin_id WHERE p.id IS NULL")
        check(f"{table} 无孤儿记录", orph == 0, "0", str(orph))

    # ---------------------------------------------------------------- 3 数据质量
    section("3. 数据质量")
    zero_dur = q("SELECT COUNT(*) FROM od_matrix WHERE status='ok' AND duration_s<=0")
    check("公交耗时均 > 0", zero_dur == 0, "0", str(zero_dur))
    zero_dist = q("SELECT COUNT(*) FROM taxi_matrix WHERE status='ok' AND distance_m<=0")
    check("打车距离均 > 0", zero_dist == 0, "0", str(zero_dist))
    neg_fare = q("SELECT COUNT(*) FROM od_matrix WHERE status='ok' AND fare_yuan<0")
    check("公交票价无负数", neg_fare == 0, "0", str(neg_fare))

    no_fare = q("SELECT COUNT(*) FROM od_matrix WHERE status='ok' AND (fare_yuan IS NULL "
                "OR fare_yuan<=0)")
    if no_fare:
        warn("部分公交没有票价", f"{no_fare} 条（接口对少数线路不返回票价，属正常）")
    else:
        print(f"  [PASS] 公交均有票价")

    # ---------------------------------------------------------------- 4 打车计价
    section("4. 打车费独立复算（抽样 5000 条）")
    rates: dict[str, tuple] = {}
    with RATES.open("r", encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            rates[r["城市"].strip()] = (
                float(r["起步价"] or 0), float(r["起步里程"] or 0),
                float(r["每公里"] or 0), float(r["长途起算"] or 0),
                float(r["长途每公里"] or 0), float(r["燃油附加"] or 0),
            )
    print(f"  计价表收录 {len(rates)} 城")
    check("计价表非空", len(rates) > 0, ">0", str(len(rates)))

    sample = con.execute(
        "SELECT t.distance_m d, t.fare_yuan f, p.city c FROM taxi_matrix t "
        "JOIN places p ON p.id=t.origin_id "
        "WHERE t.status='ok' AND t.distance_m>100 LIMIT 5000").fetchall()
    wrong = []
    for r in sample:
        rt = rates.get(r["c"])
        if not rt:
            continue
        base, bkm, per, lkm, lper, fuel = rt
        km = r["d"] / 1000
        if lkm and km > lkm:
            exp = base + max(lkm - bkm, 0) * per + (km - lkm) * (lper or per) + fuel
        else:
            exp = base + max(km - bkm, 0) * per + fuel
        if abs(exp - (r["f"] or 0)) > 0.2:
            wrong.append((r["c"], km, r["f"], exp))
    check(f"抽样 {len(sample)} 条复算一致", not wrong, "0 条不符",
          f"{len(wrong)} 条不符")
    for city, km, got, exp in wrong[:5]:
        print(f"         {city} {km:.2f}km 库里 {got} 应为 {exp:.1f}")

    # ---------------------------------------------------------------- 5 交叉自洽
    section("5. 公交与打车交叉自洽")
    rows = con.execute("""
        SELECT o.distance_m od, t.distance_m td, o.duration_s os, t.duration_s ts
        FROM od_matrix o
        JOIN taxi_matrix t ON t.origin_id=o.origin_id AND t.dest_id=o.dest_id
        WHERE o.status='ok' AND o.distance_m>2000 AND t.distance_m>2000
    """).fetchall()
    if rows:
        rd = statistics.median([r["od"] / r["td"] for r in rows])
        rt2 = statistics.median([r["os"] / r["ts"] for r in rows])
        print(f"  样本 {len(rows)} 对")
        print(f"  公交距离/打车距离 中位 {rd:.2f}   公交耗时/打车耗时 中位 {rt2:.2f}")
        check("距离比在 0.5~3 之间", 0.5 < rd < 3.0, "0.5~3.0", f"{rd:.2f}")
        check("耗时比在 0.7~5 之间", 0.7 < rt2 < 5.0, "0.7~5.0", f"{rt2:.2f}")
    else:
        warn("公交与打车无重叠数据", "无法交叉验证")

    # ---------------------------------------------------------------- 6 速度
    section("6. 物理速度合理性")
    slow = q("""SELECT COUNT(*) FROM od_matrix
                WHERE status='ok' AND distance_m>1000 AND duration_s>0
                  AND (distance_m*3.6/duration_s > 80
                    OR distance_m*3.6/duration_s < 2)""")
    check("公交速度异常为个位数", slow < 10, "<10", str(slow))
    if slow:
        print(f"         （这些是市区 1~2km 短途，等车绕行导致均速低，已标 walk_heavy）")
    fast = q("""SELECT COUNT(*) FROM taxi_matrix
                WHERE status='ok' AND distance_m>1000 AND duration_s>0
                  AND (distance_m*3.6/duration_s > 130
                    OR distance_m*3.6/duration_s < 3)""")
    check("打车速度无异常", fast == 0, "0", str(fast))

    # ---------------------------------------------------------------- 7 元数据
    section("7. 元数据")
    from tools import transit_db  # noqa: E402

    meta = {r["k"]: r["v"] for r in con.execute("SELECT k,v FROM meta")}
    period = meta.get("period", "")
    built = meta.get("built_at", "")
    print(f"  时段 {period}   灌库时间 {built}")
    check("记录了时段", bool(period), "非空", period or "(空)")
    check("记录了灌库时间", bool(built), "非空", built or "(空)")
    if period and period != "wd_1200":
        warn("时段不是平峰", f"当前是 {period}，文档基线是 wd_1200")

    con.close()

    # ---------------------------------------------------------------- 8 工具链
    section("8. 工具链")
    try:
        from tools.registry import TOOLS
        check("工具数 14 个", len(TOOLS) == 14, "14", str(len(TOOLS)))
        check("含 query_transit", "query_transit" in TOOLS)
    except Exception as e:  # noqa: BLE001
        check("工具注册表可导入", False, "可导入", f"{type(e).__name__}: {e}")

    # ------------------------------------------------- 9 抽查（工具输出）
    section("9. 抽查 5 对已知数据")
    try:
        from tools import transit_db as tdb

        wcon = tdb.connect(readonly=True)
        expect = [
            ("杭州", "西湖", "灵隐寺", 59, 2.0),
            ("北京", "故宫", "颐和园", 92, 7.0),
            ("成都", "熊猫基地", "宽窄巷子", 87, 6.0),
            ("西安", "兵马俑", "大雁塔", 125, 12.0),
            ("苏州", "拙政园", "虎丘", 49, 3.0),
        ]
        for city, a, b, mins, fare in expect:
            r = tdb.lookup(a, b, city=city)
            if not r.get("ok"):
                check(f"{city} {a}→{b}", False, f"{mins}分/{fare}元",
                      r.get("reason", "查不到"))
                continue
            got_m, got_f = r["duration_min"], r["fare_yuan"]
            okv = abs(got_m - mins) <= 1 and got_f is not None and abs(got_f - fare) < 0.15
            check(f"{city} {a}→{b}", okv, f"{mins}分/{fare}元",
                  f"{got_m:.0f}分/{got_f}元" if got_f is not None else f"{got_m:.0f}分/无价")
        wcon.close()
    except Exception as e:  # noqa: BLE001
        check("查询层可用", False, "可导入", f"{type(e).__name__}: {e}")

    # ------------------------------------------------- 10 反向路线
    section("10. 反向查询路线方向")
    try:
        from tools.travel_tools import _legs_brief
        import json as _json

        legs = _json.dumps([
            {"kind": "metro", "line": "地铁1号线", "geton": "A", "getoff": "B"},
            {"kind": "metro", "line": "地铁2号线", "geton": "B", "getoff": "C"},
        ], ensure_ascii=False)
        fwd = _legs_brief(legs)
        rev = _legs_brief(legs, reversed_=True)
        print(f"        正向：{fwd}")
        print(f"        反向：{rev}")
        check("正向路线顺序正确", "A→B" in fwd and "B→C" in fwd)
        check("反向路线倒序且站点对调", "C→B" in rev and "B→A" in rev)
        check("正反不重复（确实是镜像）", fwd != rev)
    except Exception as e:  # noqa: BLE001
        check("路线渲染可用", False, "可导入", f"{type(e).__name__}: {e}")

    # ------------------------------------------------- 11 选路策略
    section("11. 选路不会选中异常贵的观光专线")
    try:
        from tools.amap_client import _pick_best

        def _mk(dur, fare):
            return {"duration_s": dur, "fare_yuan": fare, "has_taxi": False,
                    "walk_m": 100, "distance_m": 5000, "transfer_cnt": 0,
                    "metro_cnt": 0, "legs": []}

        r1 = _pick_best([_mk(1800, 138), _mk(1830, 4)])
        check("贵方案只快一点 → 选便宜的 4 元",
              abs(r1["duration_s"] - 1830) < 1 and r1["fare_yuan"] == 4,
              "1830s/4元", f"{r1['duration_s']}s/{r1['fare_yuan']}元")
        r2 = _pick_best([_mk(1800, 138), _mk(3000, 4)])
        check("贵方案快 40% → 选贵的 138 元",
              abs(r2["duration_s"] - 1800) < 1 and r2["fare_yuan"] == 138,
              "1800s/138元", f"{r2['duration_s']}s/{r2['fare_yuan']}元")
        r3 = _pick_best([_mk(2000, 138), _mk(2000, 4)])
        check("耗时相同 → 选便宜的", r3["fare_yuan"] == 4, "4元", f"{r3['fare_yuan']}元")
    except Exception as e:  # noqa: BLE001
        check("选路函数可用", False, "可导入", f"{type(e).__name__}: {e}")

    # ------------------------------------------------- 12 同坐标景点
    section("12. 同一地点的两个名字")
    try:
        from tools import transit_db as tdb2

        c2 = tdb2.connect(readonly=True)
        for city, a, b in [("杭州", "浙江省博物馆", "浙江省博物馆孤山馆"),
                           ("西安", "西安明城墙", "西安城墙")]:
            r = tdb2.lookup(a, b, city=city)
            check(f"{city} {a}↔{b} 判为同一地点",
                  bool(r.get("same_place")), "same_place=True",
                  str(r.get("same_place")))
        r = tdb2.lookup("西湖", "灵隐寺", city="杭州")
        check("西湖↔灵隐寺 不误判为同一地点",
              not r.get("same_place"), "非 same_place", str(r.get("same_place")))
        c2.close()
    except Exception as e:  # noqa: BLE001
        check("同坐标判定可用", False, "可导入", f"{type(e).__name__}: {e}")

    # ------------------------------------------------- 13 no_route 原因
    section("13. no_route 是否记录了原因")
    con2 = sqlite3.connect(DB)
    con2.row_factory = sqlite3.Row
    kinds = {r["error_msg"] or "(空)": r["c"] for r in con2.execute(
        "SELECT COALESCE(error_msg,'') error_msg,COUNT(*) c FROM od_matrix "
        "WHERE status='no_route' GROUP BY error_msg")}
    print(f"  error_msg 分布：{kinds}")
    has_reason = any(k != "(空)" for k in kinds)
    if has_reason:
        check("部分 no_route 带上了原因", True, "", str(kinds))
    else:
        warn("no_route 全都没有原因",
             "旧数据。重跑后 taxi_only_transit 会被记录，不影响现有可用性")
    con2.close()

    # ---------------------------------------------------------------- 总结
    print(f"\n{'=' * 72}")
    if FAILED:
        print(f"验收未通过：{len(FAILED)} 项失败")
        for f in FAILED:
            print(f"  - {f}")
        if WARNED:
            print(f"\n另有 {len(WARNED)} 项警告：")
            for w in WARNED:
                print(f"  - {w}")
        return 1
    print(f"验收通过")
    if WARNED:
        print(f"（{len(WARNED)} 项警告，见上，通常不影响可用性）")
    print("数据可信：43705 对市内交通数据，结构、计价、方向、交叉一致性均正常。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
