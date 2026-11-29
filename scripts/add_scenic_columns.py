# -*- coding: utf-8 -*-
"""为 spots.csv 增加两列：等级_景区、景观类型。

只加列，不改任何现有值：
  - 现有 1231 条行的新列留空（后续按 5A/4A 名录回填）
  - 列追加在末尾，不改变原有列顺序
"""
from __future__ import annotations

import csv
from pathlib import Path

SPOTS = Path(__file__).resolve().parent.parent / 'data' / 'spots.csv'
NEW_COLS = ['等级_景区', '景观类型']


def main():
    with SPOTS.open('r', encoding='utf-8-sig', newline='') as f:
        reader = csv.DictReader(f)
        fields = list(reader.fieldnames)
        rows = list(reader)

    if NEW_COLS[0] in fields:
        print('已存在新列，跳过')
        return

    new_fields = fields + NEW_COLS
    with SPOTS.open('w', encoding='utf-8-sig', newline='') as f:
        w = csv.DictWriter(f, fieldnames=new_fields, lineterminator='\n')
        w.writeheader()
        for r in rows:
            out = {k: r.get(k, '') for k in fields}
            out[NEW_COLS[0]] = ''
            out[NEW_COLS[1]] = ''
            w.writerow(out)

    print(f'已加两列: {NEW_COLS}')
    print(f'原有 {len(rows)} 条保持不变，新列留空')
    print(f'列顺序: {new_fields}')


if __name__ == '__main__':
    main()
