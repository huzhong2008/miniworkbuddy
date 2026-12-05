# -*- coding: utf-8 -*-
"""用高德把「车站/机场 → 市区」的接驳耗时跑出来，写进 data/station_transit.csv。

为什么不用 transit_od.db
------------------------
那张表是 1766 个景点两两组合的矩阵。车站是每城一两个地标，量级完全不同，
单独一张小 CSV 更好维护、也能人工改。

成本
----
每城 1~2 个站点 × (1 次地理编码 + 1 次公交算路) ≈ 100~200 次高德请求，
是建景点库的十分之一，跑一次就够。

用法
----
    python scripts/fill_station_transit.py              # 补所有缺的
    python scripts/fill_station_transit.py --city 杭州   # 只补一个
    python scripts/fill_station_transit.py --force      # 重算已有值
    python scripts/fill_station_transit.py --dry-run    # 只看会做什么
"""
from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools import amap_client, station_transit  # noqa: E402


def city_centers() -> dict[str, tuple[float, float]]:
    """城市中心坐标（经度, 纬度），取自 cities.csv。"""
    import csv
    path = ROOT / "data" / "cities.csv"
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    return {
        (r["城市"] or "").strip(): (float(r["经度"]), float(r["纬度"]))
        for r in rows
        if (r.get("经度") or "").strip() and (r.get("纬度") or "").strip()
    }


def city_adcode(city: str) -> str:
    """城市 adcode，用于高德公交算路的 citycode 参数。

    adcode 不在 cities.csv 里，存在 transit_od.db 的 places 表（建库时由地理编码带回）。
    取该城出现次数最多的那个——同城不同区 adcode 会不同，众数就是主城区。
    注意不能用电话号码区号（杭州是 330100 而不是 0571）。
    """
    import sqlite3
    db = ROOT / "data" / "transit_od.db"
    if not db.exists():
        return ""
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        row = con.execute(
            "SELECT adcode FROM places WHERE city=? AND adcode!='' AND adcode IS NOT NULL "
            "GROUP BY adcode ORDER BY COUNT(*) DESC LIMIT 1",
            (city,),
        ).fetchone()
        return row[0] if row else ""
    except sqlite3.Error:
        return ""
    finally:
        try:
            con.close()
        except Exception:
            pass


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    ap = argparse.ArgumentParser(description="补齐站点接驳耗时")
    ap.add_argument("--city", default="", help="只处理该城市")
    ap.add_argument("--force", action="store_true", help="重算已有值")
    ap.add_argument("--dry-run", action="store_true", help="不写文件")
    args = ap.parse_args()

    if not amap_client.have_key():
        print("[FAIL] 没有高德 Key。请先配置 amap_key.txt 或环境变量 AMAP_KEY")
        return 1

    centers = city_centers()
    existing = {(r.get("城市"), r.get("类型")): r for r in station_transit.read_all()}
    rows = list(existing.values())
    today = date.today().isoformat()

    targets = station_transit.STATIONS
    if args.city:
        targets = {k: v for k, v in targets.items() if k == args.city}
        if not targets:
            print(f"没有城市「{args.city}」的站点登记表")
            return 1

    done = skipped = failed = 0
    for city, stations in targets.items():
        if city not in centers:
            print(f"  ! {city} 不在 cities.csv 里，跳过")
            continue
        center = centers[city]
        adcode = city_adcode(city)
        for name, kind in stations:
            key = (city, kind)
            if key in existing and not args.force:
                skipped += 1
                continue
            try:
                loc = amap_client.poi_search(name, city)
                if not loc:
                    print(f"  ! {city} {name}：定位失败")
                    failed += 1
                    continue
                # 用工作日 12:00 平峰口径，跟景点库的 wd_1200 保持一致
                res = amap_client.transit(
                    (loc["lng"], loc["lat"]), center, adcode,
                    period_date="2026-12-01", period_time="12:00",
                )
                if res.get("status") != "ok":
                    print(f"  ! {city} {name}：算路失败 {res.get('reason')}")
                    failed += 1
                    continue
                # amap_client.transit() 给的是 duration_s（秒），不是分钟。
                # 读错键会静默得到 0，看起来"全城车站都在市中心"，非常危险。
                seconds = res.get("duration_s") or 0
                if seconds <= 0:
                    print(f"  ! {city} {name}：返回时长 0，跳过")
                    failed += 1
                    continue
                minutes = round(seconds / 60.0)
                row = {
                    "城市": city, "站名": name, "类型": kind,
                    "到市区分钟": minutes, "来源": "高德算路（平峰）",
                    "更新日期": today,
                }
                if key in existing:
                    rows = [r for r in rows
                            if (r.get("城市"), r.get("类型")) != key]
                rows.append(row)
                existing[key] = row
                done += 1
                print(f"  + {city} {name}（{kind}）→ {minutes} 分钟")
            except Exception as exc:
                print(f"  ! {city} {name}：{type(exc).__name__}: {exc}")
                failed += 1

    print(f"\n新增 {done}｜跳过 {skipped}（已有）｜失败 {failed}")

    if args.dry_run:
        print("[dry-run] 不写文件")
        return 0
    if done:
        station_transit.write_all(rows)
        print(f"已写入 {station_transit.CSV_PATH}（{len(rows)} 条）")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
