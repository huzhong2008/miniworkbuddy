# -*- coding: utf-8 -*-
"""合并景点库里的重复条目。

重复的来源很清楚：一半是维基百科导出的原名（「西湖」），一半是各地文旅局
A 级景区名录补录的规范名（「西湖风景名胜区」）。两条都在库里，排程时会
被当成两个不同景点塞进同一天，白白占掉半天。

处理原则：
  1. 只合并**经过人工核对确认是同一处**的条目，不做自动模糊匹配——
     名称包含关系会误伤大量子景点（「西湖」⊃「西湖博物馆」、「华山」⊃「翠华山」）
  2. 保留信息更全的一条：门票取有效值，时长取较大值，区域优先取具体区县
  3. 被合并掉的那条不静默丢弃，照样写进 spots_removed.csv，删除原因为「重复条目」
  4. 幂等：同一份映射重复跑，结果不变

用法：
    python scripts/merge_duplicates.py --dry-run
    python scripts/merge_duplicates.py
"""
from __future__ import annotations

import csv
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPOTS = ROOT / 'data' / 'spots.csv'
REMOVED = ROOT / 'data' / 'spots_removed.csv'
STATUS = ROOT / 'data' / 'spot_status.csv'

REMOVED_COLS = ['城市', '名称', '原门票', '原建议时长', '删除原因', '依据来源', '删除日期']

# (城市, 保留), (城市, 合并掉)
# 每一条都是逐条比对过区域/门票/时长/等级之后写下的，不是靠字符串相似度猜的。
MERGES: list[tuple[tuple[str, str], tuple[str, str]]] = [
    # —— 名录名 vs 维基名，两套命名重复 ——
    (('大连', '老虎滩'), ('大连', '老虎滩风景区')),
    (('大连', '中山公园'), ('大连', '大连中山公园')),
    (('广州', '白云山风景名胜区'), ('广州', '白云山')),
    (('广州', '陈家祠'), ('广州', '陈家祠旅游区')),
    (('扬州', '个园'), ('扬州', '-{个}-园')),
    (('扬州', '汪氏小苑'), ('扬州', '汪氏盐商住宅')),
    (('扬州', '史可法纪念馆'), ('扬州', '史可法墓祠')),
    (('昆明', '金殿公园'), ('昆明', '金殿风景名胜区')),
    (('深圳', '东部华侨城'), ('深圳', '东部华侨城旅游度假区')),
    (('深圳', '深圳华侨城旅游度假区'), ('深圳', '深圳市华侨城旅游度假区')),
    (('深圳', '深圳野生动物园'), ('深圳', '深圳市野生动物园')),
    (('深圳', '观澜湖休闲旅游区'), ('深圳', '深圳市观澜湖休闲度假区')),
    (('青岛', '大珠山风景区'), ('青岛', '大珠山风景名胜区')),
    (('青岛', '天泰温泉度假区'), ('青岛', '天泰温泉高尔夫度假区')),
    (('东莞', '松山湖风景区'), ('东莞', '东莞市松山湖景区')),
    (('东莞', '东莞可园'), ('东莞', '东莞市可园博物馆')),
    (('东莞', '广东观音山国家森林公园'), ('东莞', '东莞市观音山国家森林公园')),
    (('佛山', '西樵山景区'), ('佛山', '佛山市西樵山景区')),
    (('泉州', '开元寺'), ('泉州', '泉州开元寺')),
    (('泉州', '清源山'), ('泉州', '泉州市清源山景区')),
    (('厦门', '厦门市园林植物园'), ('厦门', '厦门园林植物园')),
    (('洛阳', '龙门石窟景区'), ('洛阳', '龍門石窟')),
    (('杭州', '西溪湿地'), ('杭州', '西溪湿地国家公园')),
    (('杭州', '九溪烟树'), ('杭州', '九溪')),
    (('杭州', '龙井村茶园'), ('杭州', '龙井村')),
    (('南京', '中山陵'), ('南京', '南京中山陵景区')),
    (('武汉', '黄鹤楼公园'), ('武汉', '黃鶴樓')),
    (('西安', '大雁塔'), ('西安', '大慈恩寺大雁塔')),
    (('西安', '小雁塔·西安博物院'), ('西安', '小雁塔')),
    (('西安', '王顺山国家森林公园'), ('西安', '西安市王顺山景区')),
    (('成都', '锦里'), ('成都', '锦里古街')),
    (('南宁', '青秀山风景区'), ('南宁', '南宁青秀山风景旅游区')),
    (('无锡', '灵山大佛'), ('无锡', '无锡灵山景区')),
    (('无锡', '央视无锡影视基地'), ('无锡', '三国水浒景区')),
    (('无锡', '荣氏梅园'), ('无锡', '无锡市梅园横山风景区')),
    (('无锡', '泰伯墓'), ('无锡', '无锡市鸿山泰伯景区')),
    (('无锡', '清名桥古运河街区'), ('无锡', '无锡市清名桥古运河景区')),
    (('无锡', '宜兴竹海'), ('无锡', '宜兴市竹海景区')),
    (('宁波', '宁波帮博物馆景区'), ('宁波', '寧波幫博物館')),
    (('三亚', '大东海旅游区'), ('三亚', '三亚大东海旅游区')),
    (('张家界', '张家界国家森林公园'), ('张家界', '张家界武陵源景区')),
    (('上海', '东方明珠广播电视塔'), ('上海', '东方明珠电视塔')),
]

# 一对多：钟楼、鼓楼合成「鼓楼·钟楼」（单买各 30，联票 50）
MERGE_MANY: list[tuple[tuple[str, str], list[tuple[str, str]]]] = [
    (('西安', '鼓楼·钟楼'), [('西安', '钟楼'), ('西安', '鼓楼')]),
]


def read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open('r', encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def write_csv(path: Path, cols: list[str], rows: list[dict]) -> None:
    with path.open('w', encoding='utf-8-sig', newline='') as f:
        w = csv.DictWriter(f, fieldnames=cols, lineterminator='\n', extrasaction='ignore')
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, '') for k in cols})


def better_area(a: str, b: str) -> str:
    """区域优先取具体区县，'市区' 这类笼统值让位。"""
    a, b = (a or '').strip(), (b or '').strip()
    vague = ('', '市区', '族自治县', '族自治区')
    if a in vague and b not in vague:
        return b
    return a or b


def merge_into(keep: dict, drop: dict) -> None:
    """把 drop 的有效信息并进 keep。"""
    # 门票：谁有有效值用谁；两个都有时信保留方（它通常来源更硬）
    kp = (keep.get('门票') or '').strip()
    dp = (drop.get('门票') or '').strip()
    if kp in ('', '票价不明') and dp not in ('', '票价不明'):
        keep['门票'] = dp

    # 时长取较大值，避免把半天景区当两小时排
    try:
        kv = int(float(keep.get('建议时长') or 0))
    except ValueError:
        kv = 0
    try:
        dv = int(float(drop.get('建议时长') or 0))
    except ValueError:
        dv = 0
    if dv > kv:
        keep['建议时长'] = str(dv)

    keep['区域'] = better_area(keep.get('区域', ''), drop.get('区域', ''))

    # 等级/类型等名录字段，谁有值用谁
    for col in ('等级_景区', '景观类型', '标签', '适合季节', '需预约'):
        if not (keep.get(col) or '').strip() and (drop.get(col) or '').strip():
            keep[col] = drop.get(col)

    note = (keep.get('备注') or '').strip()
    tag = f'已合并重复条目「{drop["名称"]}」'
    if tag not in note:
        keep['备注'] = f'{note}；{tag}' if note else tag


def main() -> None:
    dry_run = '--dry-run' in sys.argv
    rows = read_csv(SPOTS)
    index = {(r['城市'].strip(), r['名称'].strip()): r for r in rows}
    removed = read_csv(REMOVED)
    removed_keys = {(r['城市'].strip(), r['名称'].strip()) for r in removed}
    status = read_csv(STATUS)
    status_keys = {(r['城市'].strip(), r['名称'].strip()) for r in status}

    with SPOTS.open('r', encoding='utf-8-sig', newline='') as f:
        spot_fields = list(csv.DictReader(f).fieldnames or [])

    today = date.today().isoformat()
    pairs: list[tuple[tuple[str, str], tuple[str, str]]] = list(MERGES)
    for keep_key, drop_keys in MERGE_MANY:
        for dk in drop_keys:
            pairs.append((keep_key, dk))

    merged, skipped = [], []
    to_drop: set[tuple[str, str]] = set()

    for keep_key, drop_key in pairs:
        keep, drop = index.get(keep_key), index.get(drop_key)
        if keep is None or drop is None:
            # 重复跑时被合并项已经不在主表里——这是幂等的正常表现，不算错误
            if drop_key in removed_keys and drop is None:
                skipped.append(f'{drop_key[0]}|{drop_key[1]}（此前已合并）')
            else:
                skipped.append(f'{drop_key[0]}|{drop_key[1]}（{"保留项" if keep is None else "被合并项"}不存在）')
            continue
        if drop_key in to_drop:
            skipped.append(f'{drop_key[0]}|{drop_key[1]}（已在本轮被合并）')
            continue
        merge_into(keep, drop)
        to_drop.add(drop_key)
        merged.append(f'{keep_key[0]}：{drop_key[1]} → {keep_key[1]}')
        if drop_key not in removed_keys:
            removed.append({
                '城市': drop_key[0], '名称': drop_key[1],
                '原门票': drop.get('门票', ''), '原建议时长': drop.get('建议时长', ''),
                '删除原因': '重复条目',
                '依据来源': f'与「{keep_key[1]}」为同一景点，已合并保留后者',
                '删除日期': today,
            })
            removed_keys.add(drop_key)

    print(f'合并 {len(merged)} 条，跳过 {len(skipped)} 条')
    for m in merged:
        print(f'  ← {m}')
    for s in skipped:
        print(f'  ! {s}')

    if dry_run:
        print('\n[dry-run] 不写文件')
        return

    if not merged:
        print('没有需要合并的条目')
        return

    rows = [r for r in rows if (r['城市'].strip(), r['名称'].strip()) not in to_drop]
    write_csv(SPOTS, spot_fields, rows)
    write_csv(REMOVED, REMOVED_COLS, removed)

    print(f'\nspots.csv 现有 {len(rows)} 条；spots_removed.csv 共 {len(removed)} 条')


if __name__ == '__main__':
    main()
