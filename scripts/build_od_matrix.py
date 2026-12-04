# -*- coding: utf-8 -*-
"""预计算市内交通矩阵（一次性开发动作，需要联网 + 高德 Key）。

灌进 data/transit_od.db 之后，运行时查询**完全离线**，不再请求任何网络。

两种交通方式，成本差两个数量级
-----------------------------
  打车  用「距离测量」批量接口，一次 100 个起点。
        杭州 61 点 → 61 次请求；全库 1766 点 → 约 1900 次请求。
  公交  只能逐对算（公交有线路方向性），所以贵得多。

**只算单向**：约定 origin_id < dest_id，查询时正反都读这一行。
无向对 = N(N-1)/2，比有向对省一半配额。

配额现实
--------
个人认证：路径规划 5000 次/日、QPS 3、月配额 15 万次。
5000 次在 QPS 3 下 28 分钟就烧完，剩下时间只能干等 —— 所以"跑快"无意义，只能"跑少"。

实测规模（1766 个景点、52 城、单向 N(N-1)/2）：

    打车（批量）  全库约 1900 次    半个上午就跑完，随便跑
    公交（逐对）  全库约 21800 对   约 4.4 天，杭州单城 1830 对约 0.4 天

用法
----
    # 打车：便宜，建议全量跑
    python scripts/build_od_matrix.py --mode taxi --all

    # 公交：贵，建议先一个城验证
    python scripts/build_od_matrix.py --mode transit --city 杭州

    # 两种一起
    python scripts/build_od_matrix.py --mode both --city 杭州

    # 只算工作量，不请求
    python scripts/build_od_matrix.py --mode both --all --dry-run

关键设计
--------
1. **单向存储**：origin_id < dest_id。写库和查库都过 _pair_ids()，否则会双份。
2. **负缓存**：no_route 必须存。否则每次重跑都重新请求那些必然失败的偏远对。
3. **error 与 no_route 严格区分**：error 是网络/配额问题，应该重试（不写库）；
   no_route 是接口明确算不出，重试没有意义。
4. **断点续跑**：只收集库里没有的组合，中断了直接重跑同一命令。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from itertools import combinations
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools import amap_client, transit_db  # noqa: E402

SAVE_EVERY = 20
# 单次运行的请求预算上限（不是高德的配额，是我自己设的刹车）。
# 个人认证标称 5000 次/日，但实测这天的 Key 跑了 12000+ 次仍正常返回，
# 说明实际额度比标称高。所以默认给到 10000，觉得保守可以自己调 --max-calls。
# 这个刹车的作用是：跑长任务时能定期停下来看结果，而不是一口气烧完。
DAILY_SAFE_LIMIT = 10000


def city_adcode(con: sqlite3.Connection, city: str) -> str:
    """取城市的 adcode。公交接口的 city1/city2 必需。"""
    row = con.execute(
        "SELECT adcode FROM places WHERE city=? AND adcode!='' AND adcode IS NOT NULL "
        "GROUP BY adcode ORDER BY COUNT(*) DESC LIMIT 1",
        (city,),
    ).fetchone()
    return row["adcode"] if row else ""


def city_places(con: sqlite3.Connection, city: str) -> list[tuple[int, float, float]]:
    """(id, lng, lat)，只含已定位的。"""
    return [
        (r["id"], r["lng"], r["lat"])
        for r in con.execute(
            "SELECT id,lng,lat FROM places WHERE city=? AND lat IS NOT NULL ORDER BY id",
            (city,),
        )
    ]


def build_pairs(con, city: str, period: str, table: str,
                retry_errors: bool = False) -> list[tuple[int, int]]:
    """列出还没算过的**无向对**（origin_id < dest_id）。"""
    ids = [pid for pid, _, _ in city_places(con, city)]
    if len(ids) < 2:
        return []
    done_sql = (
        f"SELECT origin_id,dest_id FROM {table} WHERE period=? "
        "AND status IN ('ok','no_route')" if retry_errors
        else f"SELECT origin_id,dest_id FROM {table} WHERE period=?"
    )
    done = {(r["origin_id"], r["dest_id"]) for r in con.execute(done_sql, (period,))}
    # combinations 天然产出 i<j，正好符合单向存储约定
    return [(a, b) for a, b in combinations(ids, 2) if (a, b) not in done]


# ------------------------------------------------------------------ 打车（批量）

def run_taxi_city(con, city: str, period: str, args, budget: list[int]) -> tuple[int, int, bool]:
    """批量算打车。返回 (ok, error, 是否被配额截断)。

    策略：以每个点为终点，把所有其它点当起点，一次请求算 100 个。
    但这样会有重复（A→B 和 B→A 各算一次），而我们只要单向。
    所以：对第 k 个点，只把「下标 > k」的点当起点 —— 这样每对只算一次。
    """
    pts = city_places(con, city)
    if len(pts) < 2:
        print(f"  {city}: 已定位点不足 2 个，跳过")
        return 0, 0, False

    ids = [p[0] for p in pts]
    # 每个终点需要哪些起点：只取下标比它大的
    need: dict[int, list[int]] = {}   # 终点下标 -> 起点下标列表
    done = {(r["origin_id"], r["dest_id"]) for r in con.execute(
        "SELECT origin_id,dest_id FROM taxi_matrix WHERE period=?", (period,)
    )}
    if args.retry_errors:
        done = {(r["origin_id"], r["dest_id"]) for r in con.execute(
            "SELECT origin_id,dest_id FROM taxi_matrix WHERE period=? "
            "AND status IN ('ok','no_route')", (period,))}

    for j in range(1, len(pts)):
        origins = [i for i in range(j) if (ids[i], ids[j]) not in done]
        if origins:
            need[j] = origins

    total = sum(len(v) for v in need.values())
    print(f"  {city}: 待算 {total} 对（{len(pts)} 点，单向），"
          f"约需 {sum((len(v) + 99) // 100 for v in need.values())} 次请求")
    if args.dry_run or total == 0:
        return 0, 0, False

    limiter = amap_client.RateLimiter(qps=args.qps)
    ok = err = 0
    started = time.time()
    reqs = 0
    truncated = False
    # 计价只在灌数据时做一次，结果一并入库。查询时直接读，不再折算。
    taxed = 0

    for j, origins in need.items():
        dest_id, dlng, dlat = pts[j]
        for start in range(0, len(origins), amap_client.DISTANCE_BATCH):
            if budget[0] <= 0:
                truncated = True
                break
            batch = origins[start:start + amap_client.DISTANCE_BATCH]
            coords = [(pts[i][1], pts[i][2]) for i in batch]

            limiter.wait()
            res = amap_client.distance_batch(coords, (dlng, dlat))
            budget[0] -= 1
            reqs += 1
            now = time.strftime("%Y-%m-%d %H:%M:%S")

            for local_i, global_i in enumerate(batch):
                oid = ids[global_i]
                lo, hi = (oid, dest_id) if oid < dest_id else (dest_id, oid)
                hit = res.get(local_i)
                if hit:
                    priced = transit_db.taxi_fare(city, hit["distance_m"])
                    con.execute(
                        "INSERT OR REPLACE INTO taxi_matrix(origin_id,dest_id,period,"
                        "status,duration_s,distance_m,fare_yuan,fare_detail,fetched_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        (lo, hi, period, "ok", hit["duration_s"], hit["distance_m"],
                         priced["fare"] if priced else None,
                         priced["detail"] if priced else "",
                         now),
                    )
                    ok += 1
                    if priced and priced["fare"] > 0:
                        taxed += 1
                else:
                    # 没返回：可能是无路可达，也可能是这批里个别点失败。
                    # 记成 no_route（有效结论），不写成 error 免得反复重试。
                    con.execute(
                        "INSERT OR REPLACE INTO taxi_matrix(origin_id,dest_id,period,"
                        "status,fetched_at,error_msg) VALUES (?,?,?,?,?,?)",
                        (lo, hi, period, "no_route", now, "no result in batch"),
                    )
                    err += 1

            if reqs % 10 == 0:
                con.commit()
                speed = reqs / max(time.time() - started, 1e-9)
                print(f"    {reqs} 次请求 / {ok} 对完成  {speed:.1f} 次/秒  "
                      f"已用 {(time.time()-started)/60:.1f} 分钟")
        if truncated:
            break

    con.commit()
    print(f"  {city} 打车完成：ok {ok}，无结果 {err}，请求 {reqs} 次，"
          f"耗时 {(time.time()-started)/60:.1f} 分钟")
    if ok and not taxed:
        print(f"  !! {city} 没有收录出租车计价表，这一批只存了时长和距离、没存费用。"
              f"\n     补 data/taxi_rates.csv 后重跑即可补上费用（--mode taxi --reset）。")
    elif taxed < ok:
        print(f"  （其中 {ok - taxed} 对因缺计价表或距离为 0 没有费用）")
    return ok, err, truncated


# ------------------------------------------------------------------ 公交（逐对）

def run_transit_city(con, city: str, period: str, args, budget: list[int]) -> tuple[int, int, int, bool]:
    """逐对算公交。返回 (ok, no_route, error, 是否被配额截断)。"""
    adcode = city_adcode(con, city)
    if not adcode:
        print(f"  !! {city} 没有 adcode，跳过（地理编码可能没成功）")
        return 0, 0, 0, False

    todo = build_pairs(con, city, period, "od_matrix", args.retry_errors)
    if not todo:
        print(f"  {city}: 公交已全部完成")
        return 0, 0, 0, False

    date, hhmm = transit_db.PERIODS[period]
    print(f"  {city} (adcode {adcode}) 公交待算 {len(todo)} 对，出发时刻 {date} {hhmm}")
    if args.dry_run:
        return 0, 0, 0, False

    limiter = amap_client.RateLimiter(qps=args.qps)
    ok = no_route = err = 0
    metro = heavy = taxi_only = 0
    started = time.time()
    truncated = False
    coords: dict[int, tuple[float, float]] = {}

    def coord(pid: int) -> tuple[float, float]:
        if pid not in coords:
            r = con.execute("SELECT lng,lat FROM places WHERE id=?", (pid,)).fetchone()
            coords[pid] = (r["lng"], r["lat"])
        return coords[pid]

    for i, (a, b) in enumerate(todo, 1):
        if budget[0] <= 0:
            print(f"  {city}: 触及本次 --max-calls 上限，剩余明天再跑")
            truncated = True
            break

        limiter.wait()
        res = amap_client.transit(
            coord(a), coord(b), adcode, date, hhmm, strategy=args.strategy
        )
        budget[0] -= 1
        now = time.strftime("%Y-%m-%d %H:%M:%S")

        if res["status"] == "ok":
            con.execute(
                "INSERT OR REPLACE INTO od_matrix(origin_id,dest_id,period,status,"
                "duration_s,fare_yuan,walk_m,distance_m,transfer_cnt,metro_cnt,"
                "walk_heavy,legs_json,alt_json,api,fetched_at,error_msg) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (a, b, period, "ok", res["duration_s"], res["fare_yuan"],
                 res["walk_m"], res["distance_m"], res["transfer_cnt"],
                 res.get("metro_cnt") or 0,
                 1 if res.get("walk_heavy") else 0,
                 json.dumps(res["legs"], ensure_ascii=False), res.get("alt_json"),
                 "amap_v5", now, None),
            )
            ok += 1
            if res.get("metro_cnt"):
                metro += 1
            if res.get("walk_heavy"):
                heavy += 1
        elif res["status"] == "no_route":
            # 把原因也存下来。两种 no_route 的含义完全不同：
            #   (无 reason)          接口返回 0 个方案 → 真的没有公交
            #   taxi_only_transit    有方案但全含打车接驳 → 被我们过滤掉了
            # 不区分的话，验收时无法判断"没有公交"到底是真的还是没有纯公交。
            con.execute(
                "INSERT OR REPLACE INTO od_matrix(origin_id,dest_id,period,status,"
                "api,fetched_at,error_msg) VALUES (?,?,?,?,?,?,?)",
                (a, b, period, "no_route", "amap_v5", now,
                 res.get("reason") or ""),
            )
            if res.get("reason") == "taxi_only_transit":
                taxi_only += 1
            no_route += 1
        else:
            if res.get("retryable"):
                # 配额/网络问题：**不写库**，明天重跑还能再来
                err += 1
                if err >= 20 and ok == 0:
                    print(f"  {city}: 连续失败({res.get('error')})，可能是配额用尽，先停")
                    truncated = True
                    break
                continue
            con.execute(
                "INSERT OR REPLACE INTO od_matrix(origin_id,dest_id,period,status,"
                "api,fetched_at,error_msg) VALUES (?,?,?,?,?,?,?)",
                (a, b, period, "error", "amap_v5", now, str(res.get("error"))[:300]),
            )
            err += 1

        if i % SAVE_EVERY == 0:
            con.commit()
            speed = i / max(time.time() - started, 1e-9)
            eta = (len(todo) - i) / max(speed, 1e-9) / 60
            print(f"    {i}/{len(todo)}  ok {ok} 无方案 {no_route} 错 {err}  "
                  f"{speed:.1f} 对/秒  剩余 {eta:.0f} 分钟")

    con.commit()
    print(f"  {city} 公交完成：ok {ok}，无方案 {no_route}，错误 {err}，"
          f"耗时 {(time.time()-started)/60:.1f} 分钟")
    if ok:
        print(f"    其中含地铁 {metro} 对（{metro/ok*100:.0f}%），"
              f"步行过多不实用 {heavy} 对（{heavy/ok*100:.0f}%）")
    if no_route and taxi_only:
        print(f"    无方案 {no_route} 对中，{taxi_only} 对是「只有打车接驳、"
              f"没有纯公交」")
    return ok, no_route, err, truncated


# ------------------------------------------------------------------ 入口

def plan(args) -> int:
    """--dry-run：只算工作量，不请求。"""
    if not transit_db.db_exists():
        print("还没有数据库。先跑：python scripts/geocode_spots.py")
        return 1
    con = transit_db.connect(readonly=True)
    cities = [args.city] if args.city else [
        r["city"] for r in con.execute(
            "SELECT city, COUNT(*) c FROM places WHERE lat IS NOT NULL "
            "GROUP BY city ORDER BY c DESC")
    ]
    modes = ["taxi", "transit"] if args.mode == "both" else [args.mode]
    print(f"时段 {args.period}，模式 {args.mode}，城市 {len(cities)} 个")
    print("（单向存储：只算无向对 N(N-1)/2）\n")

    hdr = f"{'城市':<8}{'点数':>5}{'无向对':>8}"
    if "taxi" in modes:
        hdr += f"{'打车待算':>9}{'需请求':>8}"
    if "transit" in modes:
        hdr += f"{'公交待算':>9}"
    print(hdr)

    t_taxi_pairs = t_taxi_req = t_pairs = 0
    for c in cities:
        n = con.execute(
            "SELECT COUNT(*) FROM places WHERE city=? AND lat IS NOT NULL", (c,)
        ).fetchone()[0]
        pairs = n * (n - 1) // 2
        line = f"{c:<8}{n:>5}{pairs:>8}"
        if "taxi" in modes:
            done = con.execute(
                "SELECT COUNT(*) FROM taxi_matrix o JOIN places p1 ON p1.id=o.origin_id "
                "JOIN places p2 ON p2.id=o.dest_id WHERE p1.city=? AND p2.city=? AND o.period=?",
                (c, c, args.period)).fetchone()[0]
            need = max(pairs - done, 0)
            # 请求数：对第 j 个终点，只有前 j 个点需要当起点，按 100 一批。
            # 覆盖 need 对所需的批次约等于「按剩余点重算的批次」，这里按满点估算上限。
            req = sum((j + 99) // 100 for j in range(1, n + 1)) if need else 0
            t_taxi_pairs += need
            t_taxi_req += req
            line += f"{need:>9}{req:>8}"
        if "transit" in modes:
            done = con.execute(
                "SELECT COUNT(*) FROM od_matrix o JOIN places p1 ON p1.id=o.origin_id "
                "JOIN places p2 ON p2.id=o.dest_id WHERE p1.city=? AND p2.city=? AND o.period=?",
                (c, c, args.period)).fetchone()[0]
            need = max(pairs - done, 0)
            t_pairs += need
            line += f"{need:>9}"
        print(line)

    print()
    if "taxi" in modes:
        print(f"打车合计 {t_taxi_pairs} 对 —— 走批量距离接口，约 {t_taxi_req} 次请求，"
              f"约 {t_taxi_req/5000:.2f} 天配额 / {t_taxi_req/amap_client.DEFAULT_QPS/60:.0f} 分钟")
    if "transit" in modes:
        print(f"公交合计 {t_pairs} 对 —— 逐对请求，约 {t_pairs} 次，"
              f"约 {t_pairs/5000:.1f} 天配额")
    con.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="预计算市内交通矩阵")
    ap.add_argument("--mode", default="taxi", choices=["taxi", "transit", "both"],
                    help="taxi=打车（批量，便宜）transit=公交（逐对，贵）")
    ap.add_argument("--city", default="", help="只跑一个城市")
    ap.add_argument("--all", action="store_true", help="跑所有已定位的城市")
    ap.add_argument("--period", default=transit_db.DEFAULT_PERIOD,
                    choices=list(transit_db.PERIODS), help="时段")
    ap.add_argument("--max-calls", type=int, default=DAILY_SAFE_LIMIT,
                    help=f"本次最多请求多少次（默认 {DAILY_SAFE_LIMIT}，贴近每日配额）")
    ap.add_argument("--qps", type=float, default=amap_client.DEFAULT_QPS, help="限流 QPS")
    ap.add_argument("--strategy", type=int, default=0,
                    help="公交策略 0推荐 1最经济 2最少换乘 3最少步行")
    ap.add_argument("--retry-errors", action="store_true", help="重试之前 status=error 的对")
    ap.add_argument("--dry-run", action="store_true", help="只算工作量，不请求")
    ap.add_argument("--reset", action="store_true", help="清空该时段已有结果（危险）")
    a = ap.parse_args()

    if not a.city and not a.all:
        print("请指定 --city 城市名 或 --all（先用 --all --dry-run 看工作量）")
        return 2

    if a.dry_run:
        return plan(a)

    if not amap_client.have_key():
        print("!! 没有高德 Key。设置环境变量 AMAP_KEY，或写进 amap_key.txt")
        return 2

    con = transit_db.connect(readonly=False)
    transit_db.ensure_schema(con)

    if a.reset:
        tables = {"taxi": ["taxi_matrix"], "transit": ["od_matrix"],
                  "both": ["taxi_matrix", "od_matrix"]}[a.mode]
        for t in tables:
            n = con.execute(f"DELETE FROM {t} WHERE period=?", (a.period,)).rowcount
            print(f"已清空 {t} 时段 {a.period} 的 {n} 条记录")
        con.commit()

    cities = [a.city] if a.city else [
        r["city"] for r in con.execute(
            "SELECT city, COUNT(*) c FROM places WHERE lat IS NOT NULL "
            "GROUP BY city ORDER BY c DESC")
    ]

    budget = [a.max_calls]
    started = time.time()
    do_taxi = a.mode in ("taxi", "both")
    do_transit = a.mode in ("transit", "both")

    # 打车便宜，先跑；公交贵，后跑（免得公交把配额吃光，打车反而没跑）
    if do_taxi:
        print("\n########## 打车（批量接口） ##########")
        t_ok = t_err = 0
        for idx, c in enumerate(cities, 1):
            print(f"\n[{idx}/{len(cities)}] {c}")
            ok, er, cut = run_taxi_city(con, c, a.period, a, budget)
            t_ok += ok
            t_err += er
            if cut:
                print(f"\n本次已达 --max-calls {a.max_calls} 上限（不是接口限流）。")
                print("重跑同一条命令即接着跑，只会算还没算过的对。")
                break
        print(f"\n打车合计 ok {t_ok}，失败 {t_err}")

    if do_transit and budget[0] > 0:
        print("\n########## 公交（逐对接口） ##########")
        t_ok = t_nr = t_err = 0
        for idx, c in enumerate(cities, 1):
            print(f"\n[{idx}/{len(cities)}] {c}")
            ok, nr, er, cut = run_transit_city(con, c, a.period, a, budget)
            t_ok += ok
            t_nr += nr
            t_err += er
            if cut:
                print(f"\n本次已达 --max-calls {a.max_calls} 上限（不是接口限流）。")
                print("重跑同一条命令即接着跑，只会算还没算过的对。")
                break
        print(f"\n公交合计 ok {t_ok}，无方案 {t_nr}，错误 {t_err}")

    transit_db.mark_built(con, a.period)
    transit_db.set_meta(con, "api_strategy", str(a.strategy))
    con.commit()

    st = transit_db.stats()
    print(f"\n=== 库概况：景点 {st['places']}（已定位 {st['resolved']}），"
          f"公交 {st['od_ok']}，打车 {st['taxi_ok']}，"
          f"本次请求 {a.max_calls - budget[0]} 次，"
          f"耗时 {(time.time()-started)/60:.1f} 分钟")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
