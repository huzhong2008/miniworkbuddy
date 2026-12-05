# -*- coding: utf-8 -*-
"""给 spots.csv 打上「类别 / 体力 / 时段」三列。

为什么要这一步
--------------
排程算法要靠这三列决定「什么景点排上午、什么只能排晚上、前一天爬山了今天该轻一点」。
原来的「标签」列做不到：它是为偏好检索设计的，里面的「登山」是早期按
"名称里有没有山字"猜的，把「吴山广场」「中山广场」「山塘历史街区」
都标成了登山——直接拿它判体力会让排程把平地广场当成爬山。

所以「标签」一字不动，另加三列并行走。

规则全部来自 tools/spot_traits.py（纯函数），本脚本只负责读写 CSV。
这样运行时也能调同一个函数兜底，不会两处规则走样。

用法
----
    python scripts/tag_spots.py               # 只填空值，已有值不动（安全默认）
    python scripts/tag_spots.py --dry-run     # 看影响面，不写文件
    python scripts/tag_spots.py --city 杭州    # 只做一个城市
    python scripts/tag_spots.py --force       # 全部重算，覆盖人工改过的值
    python scripts/tag_spots.py --show 杭州    # 打印某城三列，人工复核用
"""
from __future__ import annotations

import argparse
import csv
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools.spot_traits import (  # noqa: E402
    CATEGORIES, SLOTS, STAMINA_LEVELS, classify, validate,
)

SPOTS = ROOT / "data" / "spots.csv"
NEW_COLS = ["类别", "体力", "时段"]
# 晚间可排的类别——只有这两类允许排到 18:00 之后
EVENING_CATEGORIES = {"商业街区", "夜景夜市"}


def read_spots() -> tuple[list[dict], list[str]]:
    with SPOTS.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fields = list(reader.fieldnames or [])
        rows = list(reader)
    return rows, fields


def write_spots(rows: list[dict], fields: list[str]) -> None:
    """写回。保持 BOM 与 LF，与 spots.csv 原有约定一致。"""
    with SPOTS.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, lineterminator="\n",
                           extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in fields})


def main() -> int:
    # Windows 终端默认 GBK，中文列名会直接变成乱码（和 app.py / record_demo.py 一样的处理）
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    ap = argparse.ArgumentParser(description="给 spots.csv 打三维标签")
    ap.add_argument("--dry-run", action="store_true", help="只统计，不写文件")
    ap.add_argument("--city", default="", help="只处理该城市")
    ap.add_argument("--force", action="store_true", help="覆盖已有值（默认只填空）")
    ap.add_argument("--show", default="", help="打印该城市三列后退出，不写文件")
    args = ap.parse_args()

    rows, fields = read_spots()
    if not rows:
        print("[FAIL] spots.csv 读不出来或为空")
        return 1

    # --show：人工复核用，不写文件
    if args.show:
        picked = [r for r in rows if (r.get("城市") or "").strip() == args.show]
        if not picked:
            print(f"没有城市「{args.show}」")
            return 1
        print(f"# {args.show} 共 {len(picked)} 条")
        print(f"{'景点':<22}{'类别':<10}{'体力':<8}{'时段':<6}{'时长'}")
        print("-" * 62)
        for r in picked:
            t = classify(r)
            mins = (r.get("建议时长") or "").strip() or "-"
            print(f"{r['名称']:<22}{t['类别']:<10}{t['体力']:<8}{t['时段']:<6}{mins}")
        return 0

    targets = rows
    if args.city:
        targets = [r for r in rows if (r.get("城市") or "").strip() == args.city]
        if not targets:
            print(f"没有城市「{args.city}」")
            return 1

    added_cols = [c for c in NEW_COLS if c not in fields]
    if added_cols:
        # 关键：必须真的把新列接进表头。
        # DictWriter(extrasaction="ignore") 会**静默丢弃**不在 fieldnames 里的键，
        # 只更新 rows 里的字典而不改表头，写出来的文件跟没跑过一样。
        fields = fields + added_cols
    filled, kept, bad = 0, 0, []
    for r in targets:
        t = classify(r)
        for col in NEW_COLS:
            old = (r.get(col) or "").strip()
            if old and not args.force:
                kept += 1
                continue
            r[col] = t[col]
            filled += 1

    # 全量校验：不只看刚填的，看整个表（可能有历史脏值）
    for r in rows:
        problems = validate(
            (r.get("类别") or "").strip(),
            (r.get("体力") or "").strip(),
            (r.get("时段") or "").strip(),
        )
        for p in problems:
            bad.append(f"{r.get('城市')}|{r.get('名称')}：{p}")

    # ---- 统计输出 ----
    cat_c = Counter((r.get("类别") or "").strip() for r in rows)
    sta_c = Counter((r.get("体力") or "").strip() for r in rows)
    slot_c = Counter((r.get("时段") or "").strip() for r in rows)

    print(f"处理 {len(targets)} 条（共 {len(rows)} 条）")
    if added_cols:
        print(f"新增列：{'、'.join(added_cols)}")
    print(f"  填入 {filled} 个字段，保留原值 {kept} 个")
    if args.force:
        print("  （--force：已有值也被重算覆盖）")

    print("\n类别分布：")
    for k in CATEGORIES:
        if cat_c.get(k):
            print(f"  {k:<8}{cat_c[k]:>5}")
    missing = [k for k in CATEGORIES if not cat_c.get(k)]
    if missing:
        print(f"  （无数据的类别：{'、'.join(missing)}）")

    print("\n体力分布：")
    for k in STAMINA_LEVELS:
        print(f"  {k:<8}{sta_c.get(k, 0):>5}")

    print("\n时段分布：")
    for k in SLOTS:
        print(f"  {k:<8}{slot_c.get(k, 0):>5}")

    # 每城晚间可排数量——规则 3（晚间延长）在这些城市会自然降级
    by_city: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_city[(r.get("城市") or "").strip()].append(r)
    evening = {
        c: sum(1 for r in sub if (r.get("类别") or "").strip() in EVENING_CATEGORIES)
        for c, sub in by_city.items()
    }
    zero = sorted(c for c, n in evening.items() if n == 0)
    low = sorted(evening.items(), key=lambda kv: kv[1])[:5]
    print(f"\n晚间可排（商业街区+夜景夜市）最少的城市：")
    for c, n in low:
        total = len(by_city[c])
        print(f"  {c:<6}{n:>3} / {total}")
    if zero:
        print(f"晚间可排为 0 的城市 {len(zero)} 个（这些城市不会做晚间延长）：")
        print("  " + "、".join(zero))

    if bad:
        print(f"\n[FAIL] 校验未通过 {len(bad)} 处：")
        for b in bad[:15]:
            print(f"  - {b}")
        if len(bad) > 15:
            print(f"  … 另有 {len(bad) - 15} 处")
        if not args.dry_run:
            print("（仍会写文件，请先用 --show 定位问题行）")

    if args.dry_run:
        print("\n[dry-run] 不写入文件")
        return 0

    write_spots(rows, fields)
    print(f"\n已写入 {SPOTS}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
