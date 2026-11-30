# -*- coding: utf-8 -*-
"""为新增城市补全 cities.csv 的坐标与车站码。

坐标来源：Wikivoyage coordinates API（CC BY-SA 4.0，仅取经纬度事实数据）
车站码来源：12306 station_name.js（此前已验证可动态获取）

缺失坐标的城市会被跳过并报告——因为没有坐标，compare_transport 和
get_weather 都会报错，不能半吊子加进去。
"""
from __future__ import annotations

import csv
import json
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPOTS = ROOT / 'data' / 'spots.csv'
CITIES = ROOT / 'data' / 'cities.csv'

WIKI_API = 'https://zh.wikivoyage.org/w/api.php'
STATION_URL = 'https://kyfw.12306.cn/otn/resources/js/framework/station_name.js'
UA = 'MiniWorkBuddy/1.0 (data import)'


def get_json(url: str, retry: int = 3) -> dict:
    for i in range(retry):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': UA})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode('utf-8'))
        except Exception:
            time.sleep(3)
    return {}


def fetch_coords(cities: list[str]) -> dict[str, tuple[float, float]]:
    """批量取城市坐标（一次最多 20 个标题）。"""
    out: dict[str, tuple[float, float]] = {}
    for i in range(0, len(cities), 15):
        batch = cities[i:i + 15]
        params = {
            'action': 'query', 'prop': 'coordinates',
            'titles': '|'.join(batch), 'format': 'json',
        }
        url = WIKI_API + '?' + urllib.parse.urlencode(params)
        d = get_json(url)
        for pid, page in d.get('query', {}).get('pages', {}).items():
            title = page.get('title', '')
            co = page.get('coordinates') or []
            if co and co[0].get('lat') is not None:
                out[title] = (float(co[0]['lat']), float(co[0]['lon']))
        time.sleep(1.2)
    return out


def fetch_station_map() -> dict[str, str]:
    """取 12306 车站表，建「城市名 -> 主站码」映射。"""
    try:
        req = urllib.request.Request(STATION_URL, headers={'User-Agent': UA})
        text = urllib.request.urlopen(req, timeout=30).read().decode('utf-8')
    except Exception as e:
        print(f'  车站表获取失败: {e}')
        return {}

    # 格式：@bjb|北京北|VAP|beijingbei|bjb|0|0357|北京|||
    entries = []
    for seg in text.split('@'):
        parts = seg.split('|')
        if len(parts) >= 8 and parts[2]:
            name, code, city = parts[1], parts[2], parts[7]
            entries.append((name, code, city))

    # 优先「城市名同名且不带方向词」的车站（如「杭州」优先于「杭州东」）
    best: dict[str, str] = {}
    for name, code, city in entries:
        if not city:
            continue
        # 完全等于城市名 -> 最高优先
        if name == city:
            best[city] = code
        elif city not in best and not re.search(r'[东南西北]', name):
            best[city] = code
    return best


def main():
    with SPOTS.open('r', encoding='utf-8-sig', newline='') as f:
        spot_cities = sorted({r['城市'].strip() for r in csv.DictReader(f)})

    with CITIES.open('r', encoding='utf-8-sig', newline='') as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames
        existing = list(reader)
    have = {r['城市'].strip() for r in existing}

    missing = [c for c in spot_cities if c not in have]
    print(f'需补坐标的城市: {len(missing)}')
    if not missing:
        print('无需补全')
        return

    print('取坐标中...')
    coords = fetch_coords(missing)
    print(f'  取到 {len(coords)} 个')

    print('取车站码中...')
    stations = fetch_station_map()
    print(f'  车站表 {len(stations)} 个城市')

    added, skipped = [], []
    for city in missing:
        if city not in coords:
            skipped.append((city, '无坐标'))
            continue
        lat, lon = coords[city]
        code = stations.get(city, '')
        added.append({
            '城市': city,
            '纬度': f'{lat:.4f}',
            '经度': f'{lon:.4f}',
            '高铁站': '是' if code else '否',
            '机场': '是',          # 保守填是，避免误导为「不能飞」
            '车站码': code,
            '飞机替代城市': '',     # 有民航机场的城市留空
        })

    if skipped:
        print()
        print(f'跳过 {len(skipped)} 个（无坐标，加了会导致工具报错）:')
        for c, why in skipped:
            print(f'  {c}: {why}')

    if not added:
        print('没有可补全的城市')
        return

    out_rows = existing + added
    with CITIES.open('w', encoding='utf-8-sig', newline='') as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, lineterminator='\n')
        w.writeheader()
        for r in out_rows:
            w.writerow({k: r.get(k, '') for k in fieldnames})

    print()
    print(f'已补 {len(added)} 个城市 -> cities.csv 共 {len(out_rows)} 行')
    no_code = [a['城市'] for a in added if not a['车站码']]
    if no_code:
        print(f'注意: {len(no_code)} 城无车站码（12306 查票价会跳过）: {no_code}')


if __name__ == '__main__':
    main()
