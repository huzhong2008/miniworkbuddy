# -*- coding: utf-8 -*-
"""把网络检索得到的门票价格合并进 spots.csv，并记录溯源。

设计原则：
  1. 绝不覆盖已有非空价格（454 条人工/维基数据优先级最高）
  2. 每条补入的价格必须记录来源，便于复核
  3. 价格必须是 0~2000 的整数，异常值拒绝写入
  4. 支持分批运行，幂等
"""
from __future__ import annotations

import csv
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPOTS = ROOT / 'data' / 'spots.csv'
SOURCES = ROOT / 'data' / 'price_sources.csv'

SOURCE_COLS = ['城市', '景点', '门票', '口径', '来源', '备注', '补全日期']


def load_spots() -> tuple[list[dict], list[str]]:
    with SPOTS.open('r', encoding='utf-8-sig', newline='') as f:
        reader = csv.DictReader(f)
        fields = reader.fieldnames
        rows = list(reader)
    return rows, fields


def load_sources() -> list[dict]:
    if not SOURCES.exists():
        return []
    with SOURCES.open('r', encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def main():
    # 输入格式：JSON 列表，每项
    # {"城市":"开封","景点":"龙亭公园","门票":45,"口径":"旺季单票","来源":"trip.com","备注":"..."}
    arg = sys.argv[1] if len(sys.argv) > 1 else ''
    if not arg:
        print('用法: python scripts/merge_price_results.py <results.json>')
        return

    payload = json.loads(Path(arg).read_text(encoding='utf-8'))
    rows, fields = load_spots()
    index = {f"{r['城市']}|{r['名称']}": r for r in rows}

    sources = load_sources()
    have_src = {f"{s['城市']}|{s['景点']}" for s in sources}

    applied, skipped_has_price, not_found, bad_value, dup = [], [], [], [], []
    today = date.today().isoformat()

    VALID_KEYWORDS = ('免费', '不开放', '票价不明')

    def normalize_price(raw) -> tuple[str | None, str]:
        """返回 (单元格值, 错误原因)。支持数字与四种文字状态。"""
        if raw is None:
            return None, '空值'
        if isinstance(raw, (int, float)):
            v = int(round(float(raw)))
            if not (0 <= v <= 2000):
                return None, f'超范围 {v}'
            return ('免费' if v == 0 else str(v)), ''

        text = str(raw).strip()
        if not text:
            return None, '空值'
        if text in VALID_KEYWORDS:
            return text, ''
        # 多价：可能30/45 或 可能70（单值保留不确定性）
        if text.startswith('可能'):
            nums = text[2:]
            if nums and all(c.isdigit() or c in './' for c in nums):
                return text, ''
            return None, f'多价格式错 {text!r}'
        # 小数（如 8.5 元）
        try:
            v = float(text)
            if not (0 <= v <= 2000):
                return None, f'超范围 {v}'
            if v == 0:
                return '免费', ''
            return (str(int(round(v))) if v == int(v) else str(v)), ''
        except ValueError:
            pass
        return None, f'无法识别 {text!r}'

    for item in payload:
        city = str(item.get('城市', '')).strip()
        name = str(item.get('景点', '')).strip()
        key = f'{city}|{name}'

        if key not in index:
            not_found.append(key)
            continue

        row = index[key]
        cell, err = normalize_price(item.get('门票'))
        if cell is None:
            bad_value.append((key, item.get('门票'), err))
            continue

        # 绝不覆盖已有价格
        if (row['门票'] or '').strip():
            skipped_has_price.append(key)
            continue

        # 已补过则跳过（幂等）
        if key in have_src:
            dup.append(key)
            continue

        row['门票'] = cell
        row['置信度'] = '参考' if cell not in VALID_KEYWORDS else '待填'
        note = (row.get('备注') or '').strip()
        tag = '价格来自网络检索，需复核'
        if '价格来自网络检索' not in note:
            row['备注'] = f'{note}；{tag}' if note else tag

        sources.append({
            '城市': city, '景点': name, '门票': cell,
            '口径': str(item.get('口径', '')).strip(),
            '来源': str(item.get('来源', '')).strip(),
            '备注': str(item.get('备注', '')).strip(),
            '补全日期': today,
        })
        have_src.add(key)
        applied.append(f'{key}={cell}')

    # 写回 spots.csv
    if applied:
        with SPOTS.open('w', encoding='utf-8-sig', newline='') as f:
            w = csv.DictWriter(f, fieldnames=fields, lineterminator='\n')
            w.writeheader()
            for r in rows:
                w.writerow({k: r.get(k, '') for k in fields})

    # 写回溯源表
    if sources:
        SOURCES.parent.mkdir(parents=True, exist_ok=True)
        with SOURCES.open('w', encoding='utf-8-sig', newline='') as f:
            w = csv.DictWriter(f, fieldnames=SOURCE_COLS, lineterminator='\n')
            w.writeheader()
            for s in sources:
                w.writerow({k: s.get(k, '') for k in SOURCE_COLS})

    # 报告
    print(f'本次提交 {len(payload)} 条')
    print(f'  成功写入: {len(applied)}')
    print(f'  已有价格跳过: {len(skipped_has_price)}')
    print(f'  找不到景点: {len(not_found)}')
    print(f'  价格非法拒绝: {len(bad_value)}')
    print(f'  重复提交跳过: {len(dup)}')
    if not_found[:5]:
        print(f'  找不到样例: {not_found[:5]}')
    if bad_value[:5]:
        print(f'  非法样例: {bad_value[:5]}')

    # 累计状态
    rows2, _ = load_spots()
    priced = sum(1 for r in rows2 if (r['门票'] or '').strip())
    print()
    print(f'累计: {priced}/{len(rows2)} 有价，仍缺 {len(rows2) - priced}')
    print(f'溯源表: {len(sources)} 条记录')


if __name__ == '__main__':
    main()
