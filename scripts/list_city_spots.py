# -*- coding: utf-8 -*-
"""列出某城市当前的全部景点，供核查时逐条对照。

用法：
    python scripts/list_city_spots.py 西安
    python scripts/list_city_spots.py --all      # 只列城市名与条数
"""
from __future__ import annotations

import csv
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPOTS = ROOT / 'data' / 'spots.csv'


def main() -> None:
    with SPOTS.open('r', encoding='utf-8-sig', newline='') as f:
        rows = list(csv.DictReader(f))

    if not sys.argv[1:]:
        print('用法: python scripts/list_city_spots.py <城市> | --all')
        return

    arg = sys.argv[1]
    if arg == '--all':
        c = Counter(r['城市'] for r in rows)
        for city, n in c.most_common():
            print(f'{city}\t{n}')
        print(f'合计 {len(rows)} 条 / {len(c)} 城')
        return

    picked = [r for r in rows if r['城市'] == arg]
    if not picked:
        print(f'没有城市「{arg}」')
        return
    print(f'# {arg} 共 {len(picked)} 条')
    for i, r in enumerate(picked, 1):
        name = (r.get('名称') or '').strip()
        area = (r.get('区域') or '').strip()
        price = (r.get('门票') or '').strip() or '(空)'
        mins = (r.get('建议时长') or '').strip() or '(空)'
        level = (r.get('等级_景区') or '').strip() or '-'
        print(f'{i}\t{name}\t{area}\t{price}\t{mins}\t{level}')


if __name__ == '__main__':
    main()
