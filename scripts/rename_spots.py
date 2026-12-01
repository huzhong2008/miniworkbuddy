# -*- coding: utf-8 -*-
"""给「XX（新馆）/（老馆）」这类容易混淆的名称改成正式馆名。

为什么值得单独做个脚本：
  安徽博物院是「一院两馆」模式（蜀山馆周一闭馆、庐阳馆周二闭馆），
  安徽省地质博物馆的老馆即安徽古生物化石博物馆（芜湖路239号）。
  两条都是真实存在的参观点，不能合并；但「（新馆）/（老馆）」这种叫法
  会让人（和将来的去重脚本）误以为重复。

改名要同步 spot_status.csv 的主键，否则核查记录会变成孤儿。
"""
from __future__ import annotations

import csv
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPOTS = ROOT / 'data' / 'spots.csv'
STATUS = ROOT / 'data' / 'spot_status.csv'

RENAMES = [
    ('合肥', '安徽省博物馆（新馆）', '安徽博物院蜀山馆'),
    ('合肥', '安徽省博物馆（老馆）', '安徽博物院庐阳馆'),
    ('合肥', '安徽省地质博物馆（新馆）', '安徽省地质博物馆（蜀山馆）'),
    ('合肥', '安徽省地质博物馆（老馆）', '安徽省古生物化石博物馆（芜湖路馆）'),
]


def _read(p: Path) -> tuple[list[dict], list[str]]:
    with p.open('r', encoding='utf-8-sig', newline='') as f:
        rd = csv.DictReader(f)
        cols = list(rd.fieldnames or [])
        return list(rd), cols


def _write(p: Path, cols: list[str], rows: list[dict]) -> None:
    with p.open('w', encoding='utf-8-sig', newline='') as f:
        w = csv.DictWriter(f, fieldnames=cols, lineterminator='\n', extrasaction='ignore')
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, '') for k in cols})


def main() -> None:
    spots, scols = _read(SPOTS)
    status, tcols = _read(STATUS)
    done = []
    for city, old, new in RENAMES:
        hit = False
        for r in spots:
            if r['城市'].strip() == city and r['名称'].strip() == old:
                r['名称'] = new
                hit = True
        for r in status:
            if r['城市'].strip() == city and r['名称'].strip() == old:
                r['名称'] = new
        if hit:
            done.append(f'{city}：{old} → {new}')
        else:
            done.append(f'{city}：{old} → {new}（主表未命中，可能已改过）')

    if not any('已改过' not in d for d in done):
        print('没有需要改名的条目')
        return

    _write(SPOTS, scols, spots)
    _write(STATUS, tcols, status)
    for d in done:
        print('  ' + d)
    print(f'\nspots.csv {len(spots)} 条；spot_status.csv {len(status)} 条')


if __name__ == '__main__':
    main()
