# -*- coding: utf-8 -*-
"""景点名 → 坐标（一次性开发动作，需要联网 + 高德 Key）。

为什么必须先做这一步
--------------------
data/spots.csv 里 **一个坐标都没有**，只有「区域」字段。而 1766 条里
1112 条的「区域」是笼统的"市区"，于是 estimate_transfer() 把全城景点
都判成"同区"，所有转移都按"步行 12 分钟"算 —— 时间系统性偏乐观。

没有坐标，公交路径规划根本无从谈起（接口第一参数就是经纬度）。

这一步的成本
------------
1766 次请求，正好一天配额（个人认证 5000 次/日）。很便宜，而且只做一次。

用法
----
    set AMAP_KEY=你的key
    python scripts/geocode_spots.py                 # 全部
    python scripts/geocode_spots.py --city 杭州      # 只做一个城市
    python scripts/geocode_spots.py --review        # 只打印需要人工复核的行
    python scripts/geocode_spots.py --set 杭州,西湖,120.13,30.24   # 手工指定坐标

设计要点
--------
1. 断点续跑：只处理 places 表里还没有坐标的行，中断了直接重跑。
2. 必须限定城市搜索 —— "人民广场""博物馆"全国几十个，不限定必然串。
3. 记下 level 字段。落到「区县」级说明坐标误差可能几公里，
   这些行必须人工复核，否则算出来的公交耗时完全失真。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools import amap_client, transit_db  # noqa: E402

SPOTS_CSV = ROOT / "data" / "spots.csv"

# 每次运行保存进度的间隔（秒），避免频繁 commit
SAVE_EVERY = 25


def load_spots(city_filter: str = "") -> list[tuple[str, str]]:
    """从 spots.csv 读 (城市, 名称)。(城市,名称) 已验证全局唯一，可直接做主键。"""
    import csv

    with SPOTS_CSV.open("r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    out = []
    for r in rows:
        city = (r.get("城市") or "").strip()
        name = (r.get("名称") or "").strip()
        if not city or not name:
            continue
        if city_filter and city != city_filter:
            continue
        out.append((city, name))
    return out


def seed_places(con: sqlite3.Connection, city_filter: str = "") -> int:
    """把景点灌进 places 表（坐标留空）。"""
    rows = load_spots(city_filter)
    con.executemany(
        "INSERT INTO places(city, name, geo_source) VALUES (?,?,?) "
        "ON CONFLICT(city, name) DO NOTHING",
        [(c, n, "unresolved") for c, n in rows],
    )
    con.commit()
    return len(rows)


def todo_rows(con: sqlite3.Connection, city_filter: str = "", retry_failed: bool = False) -> list:
    """还没坐标的行。retry_failed=True 时连之前失败的也重试。"""
    sql = "SELECT id, city, name FROM places WHERE lat IS NULL"
    args: list = []
    if city_filter:
        sql += " AND city=?"
        args.append(city_filter)
    if not retry_failed:
        # 失败的标成 unresolved_failed，默认跳过，避免每次重跑都重撞同样的墙；
        # unresolved_far 同理（同名异地，重试也是同样的结果）
        sql += " AND geo_source NOT IN ('unresolved_failed','unresolved_far')"
    sql += " ORDER BY city, id"
    return con.execute(sql, args).fetchall()


def run(city_filter: str = "", retry_failed: bool = False, limit: int = 0) -> int:
    if not amap_client.have_key():
        print("!! 没有高德 Key。请先设置环境变量 AMAP_KEY，或写进 amap_key.txt")
        print("   申请地址：https://console.amap.com/dev/key/app （类型必须选 Web服务）")
        return 2

    con = transit_db.connect(readonly=False)
    transit_db.ensure_schema(con)

    n = seed_places(con, city_filter)
    print(f"places 表已就绪（本次涉及 {n} 条）")

    todo = todo_rows(con, city_filter, retry_failed)
    if limit:
        todo = todo[:limit]
    total = len(todo)
    print(f"待解析 {total} 条")
    if not total:
        print("没有待处理的行。用 --retry-failed 可以重试之前失败的。")
        con.close()
        return 0

    limiter = amap_client.RateLimiter(qps=2.5)
    ok = fail = far = low = 0
    started = time.time()

    # 各城市中心点：用已定位景点的中位坐标。距离校验靠它判断
    # "高德返回的这个点是不是在本市" —— 同名异地（丽江的黑龙潭 vs
    # 华坪县的黑龙潭，相距 120km）只能靠距离挡住。
    import statistics

    centers: dict[str, tuple[float, float]] = {}
    for city in {r["city"] for r in todo}:
        pts = con.execute(
            "SELECT lng,lat FROM places WHERE city=? AND lat IS NOT NULL", (city,)
        ).fetchall()
        if pts:
            centers[city] = (
                statistics.median([p["lng"] for p in pts]),
                statistics.median([p["lat"] for p in pts]),
            )

    for i, row in enumerate(todo, 1):
        limiter.wait()
        city = row["city"]
        center = centers.get(city, (row["lng"], row["lat"]))
        hit = amap_client.resolve_in_city(row["name"], city, center, max_km=60.0)
        if hit is None:
            # 再试一次不带距离校验的，看是"名字不匹配"还是"距离太远"
            raw = amap_client.resolve(row["name"], city)
            if raw is not None:
                # 名字对得上但离本市太远 —— 大概率是同名异地，宁可留空
                con.execute(
                    "UPDATE places SET geo_source='unresolved_far', raw_json=? WHERE id=?",
                    (json.dumps(raw.get("raw"), ensure_ascii=False)[:4000], row["id"]),
                )
                far += 1
            else:
                con.execute(
                    "UPDATE places SET geo_source='unresolved_failed' WHERE id=?",
                    (row["id"],),
                )
                fail += 1
        else:
            con.execute(
                "UPDATE places SET lng=?, lat=?, adcode=?, geo_level=?, geo_source=?, "
                "confidence=?, raw_json=? WHERE id=?",
                (
                    hit["lng"], hit["lat"], hit["adcode"], hit["geo_level"],
                    hit["geo_source"], hit["confidence"],
                    json.dumps(hit["raw"], ensure_ascii=False)[:4000], row["id"],
                ),
            )
            ok += 1
            if hit["confidence"] < 0.6 or hit["geo_level"] in amap_client.LOW_PRECISION_LEVELS:
                low += 1

        if i % SAVE_EVERY == 0:
            con.commit()
            speed = i / max(time.time() - started, 1e-9)
            eta = (total - i) / max(speed, 1e-9) / 60
            print(f"  {i}/{total}  成功 {ok} 失败 {fail} 太远 {far} 低精度 {low}  "
                  f"{speed:.1f} 条/秒  预计剩余 {eta:.0f} 分钟")

    con.commit()
    transit_db.set_meta(con, "geocoded_at", time.strftime("%Y-%m-%d %H:%M:%S"))
    transit_db.set_meta(con, "geocode_ok", str(ok))
    transit_db.set_meta(con, "geocode_fail", str(fail))
    transit_db.set_meta(con, "geocode_far", str(far))
    con.commit()

    print(f"\n完成：成功 {ok}，失败 {fail}，距离过远被拒 {far}，其中低精度(需人工复核) {low}")
    if far:
        print(f"  「距离过远」= 名字匹配上了但坐标离本市太远，大概率是同名异地，"
              f"已留空不参与计算。用 --review 查看。")
    print(f"耗时 {(time.time()-started)/60:.1f} 分钟")
    if low:
        print("建议下一步跑：python scripts/geocode_spots.py --review")
    con.close()
    return 0


def review(limit: int = 200) -> int:
    """打印需要人工复核的行：低置信度，或坐标落在区县/乡镇级别。"""
    if not transit_db.db_exists():
        print("还没有数据库，先跑 geocode_spots.py")
        return 1
    con = transit_db.connect(readonly=True)
    low_levels = tuple(amap_client.LOW_PRECISION_LEVELS)
    ph = ",".join("?" * len(low_levels))
    rows = con.execute(
        f"SELECT city,name,lng,lat,geo_level,confidence,geo_source FROM places "
        f"WHERE lat IS NULL OR confidence IS NULL OR confidence < 0.6 "
        f"OR geo_level IN ({ph}) "
        f"ORDER BY confidence IS NULL DESC, confidence, city LIMIT ?",
        (*low_levels, limit),
    ).fetchall()
    failed = con.execute(
        "SELECT COUNT(*) FROM places WHERE geo_source='unresolved_failed'"
    ).fetchone()[0]
    far = con.execute(
        "SELECT COUNT(*) FROM places WHERE geo_source='unresolved_far'"
    ).fetchone()[0]
    total = con.execute("SELECT COUNT(*) FROM places").fetchone()[0]
    got = con.execute("SELECT COUNT(*) FROM places WHERE lat IS NOT NULL").fetchone()[0]

    print(f"总计 {total} 条，已有坐标 {got} 条，名字搜不到 {failed} 条，"
          f"同名异地被拒 {far} 条")
    print(f"需要人工复核的前 {len(rows)} 条：\n")
    print(f"{'城市':<6}{'名称':<24}{'经度':>10}{'纬度':>10}  {'等级':<8}{'置信':>5}  {'来源'}")
    for r in rows:
        lng = f"{r['lng']:.5f}" if r["lng"] is not None else "-"
        lat = f"{r['lat']:.5f}" if r["lat"] is not None else "-"
        conf = f"{r['confidence']:.2f}" if r["confidence"] is not None else "-"
        tag = r["geo_source"] or "-"
        if tag == "unresolved_far":
            tag = "unresolved_far(同名异地)"
        print(f"{r['city']:<6}{r['name'][:22]:<24}{lng:>10}{lat:>10}  "
              f"{(r['geo_level'] or '-'):<8}{conf:>5}  {tag}")
    print("\n发现坐标错的，手工覆盖：")
    print("  python scripts/geocode_spots.py --set 杭州,西湖,120.13117,30.24194")
    con.close()
    return 0


def manual_set(spec: str) -> int:
    """手工指定坐标。spec = 城市,名称,经度,纬度"""
    parts = [p.strip() for p in spec.split(",")]
    if len(parts) != 4:
        print("格式：--set 城市,名称,经度,纬度")
        return 2
    city, name, lng, lat = parts
    try:
        lng_f, lat_f = float(lng), float(lat)
    except ValueError:
        print("经纬度必须是小数字")
        return 2
    con = transit_db.connect(readonly=False)
    transit_db.ensure_schema(con)
    cur = con.execute(
        "UPDATE places SET lng=?, lat=?, geo_source='manual', geo_level='manual', "
        "confidence=1.0, verified=1 WHERE city=? AND name=?",
        (lng_f, lat_f, city, name),
    )
    if cur.rowcount == 0:
        print(f"库里没有「{city} / {name}」这一行")
        con.close()
        return 1
    con.commit()
    con.close()
    print(f"已手工设定：{city} / {name} → {lng_f}, {lat_f}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="景点名 → 坐标")
    ap.add_argument("--city", default="", help="只处理某个城市")
    ap.add_argument("--retry-failed", action="store_true", help="重试之前解析失败的")
    ap.add_argument("--limit", type=int, default=0, help="最多处理多少条（试跑用）")
    ap.add_argument("--review", action="store_true", help="只打印需人工复核的行")
    ap.add_argument("--set", dest="manual", default="", help="手工指定：城市,名称,经度,纬度")
    a = ap.parse_args()

    if a.review:
        return review()
    if a.manual:
        return manual_set(a.manual)
    return run(a.city, a.retry_failed, a.limit)


if __name__ == "__main__":
    raise SystemExit(main())
