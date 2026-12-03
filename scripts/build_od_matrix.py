# -*- coding: utf-8 -*-
"""预计算市内公交 OD 矩阵（一次性开发动作，需要联网 + 高德 Key）。

灌进 data/transit_od.db 之后，运行时查询**完全离线**，不再请求任何网络。

配额现实（先看清再决定跑多少）
-----------------------------
个人认证开发者：公交路径规划 5000 次/日，QPS 3，月配额 15 万次。
而 QPS 3 下 5000 次只要 28 分钟就烧完了 —— 当天剩下的时间只能干等。
所以"跑快"没有意义，只能"少跑"。

实测规模（spots.csv 1766 条、52 城）：

    全库 1 个时段    87,410 对   约 17.5 天配额
    全库 4 个时段   349,640 对   约 70 天配额（超月配额，需付费或分月）
    青岛单城(147点)  21,462 对   约 4.3 天
    杭州单城(61点)    3,660 对   约 0.7 天

所以默认策略是 **--city 先跑一个城** 验证，验证通过再决定要不要全量。

三种用法
--------
    # ① 先跑一个城市验证（强烈建议第一步）
    python scripts/build_od_matrix.py --city 杭州

    # ② 跑之前先看要花多少配额，不实际请求
    python scripts/build_od_matrix.py --all --dry-run

    # ③ 按配额上限跑一批，明天再跑（断点续跑，不会重复花钱）
    python scripts/build_od_matrix.py --all --max-calls 4800

    # ④ 只重试之前报错的（no_route 不重试，那是有效结论）
    python scripts/build_od_matrix.py --all --retry-errors

关键设计
--------
1. **有向对**：公交有方向（单行线、去回程站台不同、末班车方向差异），
   只算无向对再复用会引入 10~20% 误差，所以算 N×(N-1) 而不是 /2。
2. **负缓存**：no_route 必须存。否则每次重跑都重新请求那些必然失败的偏远对。
3. **error 与 no_route 严格区分**：error 是网络/配额问题，应该重试；
   no_route 是接口明确算不出，重试没有意义。
4. **断点续跑**：只收集库里没有的组合，中断了直接重跑同一命令即可。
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

SAVE_EVERY = 20
# 当日安全上限。个人认证是 5000，留 200 余量给地理编码和重试。
DAILY_SAFE_LIMIT = 4800


def city_adcode(con: sqlite3.Connection, city: str) -> str:
    """取城市的 adcode（v5 的 city1/city2 必需）。

    优先用 places 表里 POI 搜索带回来的 adcode（最准），
    退回 cities.csv 的「车站码」是无法当 adcode 用的，所以只认 adcode。
    """
    row = con.execute(
        "SELECT adcode FROM places WHERE city=? AND adcode!='' "
        "GROUP BY adcode ORDER BY COUNT(*) DESC LIMIT 1",
        (city,),
    ).fetchone()
    if row and row["adcode"]:
        return row["adcode"]
    # 退化：查同城任意一条
    row = con.execute(
        "SELECT adcode FROM places WHERE city=? AND adcode IS NOT NULL AND adcode!='' LIMIT 1",
        (city,),
    ).fetchone()
    return row["adcode"] if row else ""


def build_pairs(con: sqlite3.Connection, city: str, period: str,
                retry_errors: bool = False) -> list[tuple[int, int]]:
    """列出还没算过的有向对。"""
    ids = [
        r["id"]
        for r in con.execute(
            "SELECT id FROM places WHERE city=? AND lat IS NOT NULL ORDER BY id", (city,)
        )
    ]
    if len(ids) < 2:
        return []

    # 已有的组合（含负缓存），一次读进来，别在循环里查库
    if retry_errors:
        done = {
            (r["origin_id"], r["dest_id"])
            for r in con.execute(
                "SELECT origin_id,dest_id FROM od_matrix WHERE period=? "
                "AND status IN ('ok','no_route')",
                (period,),
            )
        }
    else:
        done = {
            (r["origin_id"], r["dest_id"])
            for r in con.execute(
                "SELECT origin_id,dest_id FROM od_matrix WHERE period=?", (period,)
            )
        }

    todo = []
    for a in ids:
        for b in ids:
            if a == b:
                continue
            if (a, b) not in done:
                todo.append((a, b))
    return todo


def plan(args) -> int:
    """--dry-run：只算工作量，不请求。"""
    if not transit_db.db_exists():
        print("还没有数据库。先跑：python scripts/geocode_spots.py")
        return 1
    con = transit_db.connect(readonly=True)
    cities = [args.city] if args.city else [
        r["city"]
        for r in con.execute(
            "SELECT city, COUNT(*) c FROM places WHERE lat IS NOT NULL "
            "GROUP BY city ORDER BY c DESC"
        )
    ]
    print(f"时段 {args.period}，城市 {len(cities)} 个\n")
    print(f"{'城市':<8}{'已定位':>7}{'有向对':>9}{'已完成':>9}{'还差':>9}{'需要天数':>10}")
    total_todo = 0
    for c in cities:
        n = con.execute(
            "SELECT COUNT(*) FROM places WHERE city=? AND lat IS NOT NULL", (c,)
        ).fetchone()[0]
        need = n * (n - 1)
        done = con.execute(
            "SELECT COUNT(*) FROM od_matrix o JOIN places p1 ON p1.id=o.origin_id "
            "JOIN places p2 ON p2.id=o.dest_id "
            "WHERE p1.city=? AND p2.city=? AND o.period=?",
            (c, c, args.period),
        ).fetchone()[0]
        todo = max(need - done, 0)
        total_todo += todo
        print(f"{c:<8}{n:>7}{need:>9}{done:>9}{todo:>9}{todo/5000:>10.1f}")
    print(f"\n合计还差 {total_todo} 对，约 {total_todo/5000:.1f} 天配额，"
          f"按 {amap_client.DEFAULT_QPS} QPS 约 {total_todo/amap_client.DEFAULT_QPS/3600:.1f} 小时")
    con.close()
    return 0


def run_city(con: sqlite3.Connection, city: str, period: str, args,
             budget: list[int]) -> tuple[int, int, int, bool]:
    """跑一个城市。返回 (ok, no_route, error, 是否被配额截断)。"""
    adcode = city_adcode(con, city)
    if not adcode:
        print(f"  !! {city} 没有 adcode，跳过（地理编码可能没成功）")
        return 0, 0, 0, False

    todo = build_pairs(con, city, period, args.retry_errors)
    if not todo:
        print(f"  {city}: 已全部完成")
        return 0, 0, 0, False

    date, hhmm = transit_db.PERIODS[period]
    print(f"  {city} (adcode {adcode}) 待算 {len(todo)} 对，出发时刻 {date} {hhmm}")
    if args.dry_run:
        return 0, 0, 0, False

    limiter = amap_client.RateLimiter(qps=args.qps)
    ok = no_route = err = 0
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
                "duration_s,fare_yuan,walk_m,distance_m,transfer_cnt,legs_json,"
                "alt_json,api,fetched_at,error_msg) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (a, b, period, "ok", res["duration_s"], res["fare_yuan"],
                 res["walk_m"], res["distance_m"], res["transfer_cnt"],
                 json.dumps(res["legs"], ensure_ascii=False), res.get("alt_json"),
                 "amap_v5", now, None),
            )
            ok += 1
        elif res["status"] == "no_route":
            # 负缓存：明确算不出，这是有效结论，必须存
            con.execute(
                "INSERT OR REPLACE INTO od_matrix(origin_id,dest_id,period,status,"
                "api,fetched_at) VALUES (?,?,?,?,?,?)",
                (a, b, period, "no_route", "amap_v5", now),
            )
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
            # 非可重试的错（参数错等）也记下来，便于排查，但用 error 状态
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
    print(f"  {city} 完成：ok {ok}，无方案 {no_route}，错误 {err}，"
          f"耗时 {(time.time()-started)/60:.1f} 分钟")
    return ok, no_route, err, truncated


def main() -> int:
    ap = argparse.ArgumentParser(description="预计算市内公交 OD 矩阵")
    ap.add_argument("--city", default="", help="只跑一个城市")
    ap.add_argument("--all", action="store_true", help="跑所有已定位的城市")
    ap.add_argument("--period", default=transit_db.DEFAULT_PERIOD,
                    choices=list(transit_db.PERIODS), help="时段")
    ap.add_argument("--max-calls", type=int, default=DAILY_SAFE_LIMIT,
                    help=f"本次最多请求多少次（默认 {DAILY_SAFE_LIMIT}，贴近每日配额）")
    ap.add_argument("--qps", type=float, default=amap_client.DEFAULT_QPS, help="限流 QPS")
    ap.add_argument("--strategy", type=int, default=0,
                    help="0推荐 1最经济 2最少换乘 3最少步行 4最快")
    ap.add_argument("--retry-errors", action="store_true", help="重试之前 status=error 的对")
    ap.add_argument("--dry-run", action="store_true", help="只算工作量，不请求")
    ap.add_argument("--reset", action="store_true", help="清空该时段的已有结果（危险）")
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
        n = con.execute("DELETE FROM od_matrix WHERE period=?", (a.period,)).rowcount
        con.commit()
        print(f"已清空时段 {a.period} 的 {n} 条记录")

    cities = [a.city] if a.city else [
        r["city"]
        for r in con.execute(
            "SELECT city, COUNT(*) c FROM places WHERE lat IS NOT NULL "
            "GROUP BY city ORDER BY c DESC"
        )
    ]

    budget = [a.max_calls]
    t_ok = t_nr = t_err = 0
    started = time.time()
    for idx, c in enumerate(cities, 1):
        print(f"\n[{idx}/{len(cities)}] {c}")
        ok, nr, er, cut = run_city(con, c, a.period, a, budget)
        t_ok += ok
        t_nr += nr
        t_err += er
        if cut:
            print("\n本次配额已用尽，明天重跑同一条命令即可接着跑（断点续跑）。")
            break

    if not a.dry_run:
        transit_db.mark_built(con, a.period)
        transit_db.set_meta(con, "api_strategy", str(a.strategy))
        con.commit()

    print(f"\n=== 合计 ok {t_ok}，无方案 {t_nr}，错误 {t_err}，"
          f"本次请求 {a.max_calls - budget[0]} 次，"
          f"耗时 {(time.time()-started)/60:.1f} 分钟")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
