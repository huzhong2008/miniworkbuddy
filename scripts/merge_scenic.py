# -*- coding: utf-8 -*-
"""把 A 级景区名录（5A/4A）合并进 spots.csv。

设计要点：
  1. 名录只有 等级/名称/所属区县，门票与时长要另行补或推断
  2. 与现有景点做模糊匹配去重——名录常把多个景区合成一个名
     （如「青城山-都江堰景区」在库里已有「青城山」「都江堰」两条）
  3. 景观类型按名称关键词判定，同时命中两类则记「综合」
  4. 门票查不到标「票价不明」，沿用五态模型
"""
from __future__ import annotations

import csv
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPOTS = ROOT / 'data' / 'spots.csv'
SOURCES = ROOT / 'data' / 'ascenic_sources.csv'

SOURCE_COLS = ['城市', '景区名称', '等级', '所属区县', '名录来源', '补录日期']

NATURE_KW = ('山', '峰', '湖', '海', '湿地', '森林', '瀑布', '峡谷', '温泉', '岛', '湾',
             '滩', '江', '河', '溪', '泉', '潭', '洞', '草原', '沙漠', '冰川', '植物园',
             '动物园', '虎园', '生态', '公园', '林场', '石林', '溪谷', '园')
HUMAN_KW = ('博物馆', '纪念馆', '故居', '旧居', '古城', '古镇', '古村', '寺', '塔',
            '祠', '陵', '墓', '遗址', '书院', '宫', '庙', '观', '楼', '阁', '城墙',
            '会馆', '牌坊', '广场', '文化园', '艺术', '美术馆', '展览馆', '街', '坊',
            '戏', '剧院', '小镇', '民俗', '城', '窑')

# 强自然信号：出现即为自然，优先于「园」等弱信号
STRONG_NATURE = ('山', '湖', '海', '湿地', '森林', '瀑布', '峡谷', '温泉', '岛', '湾',
                 '滩', '江', '河', '溪', '草原', '沙漠', '冰川', '动物园', '虎园',
                 '植物园', '森林公园', '生态园', '地质公园')
# 强人文信号：出现即为人文
STRONG_HUMAN = ('博物馆', '纪念馆', '故居', '旧居', '古城', '古镇', '古村', '遗址',
                '书院', '寺', '塔', '祠', '陵', '墓', '窑', '会馆', '牌坊',
                '美术馆', '展览馆', '民俗', '城墙')

# 时长推断（分钟），按类型给默认值
DURATION_HINT = {
    '博物馆': 90, '纪念馆': 60, '故居': 60, '遗址': 90,
    '山': 240, '峰': 240, '湖': 180, '湿地': 150, '森林': 180,
    '古镇': 180, '古城': 180, '乐园': 300, '温泉': 180,
    '寺': 60, '庙': 60, '宫': 90, '园': 90, '谷': 180, '峡谷': 240,
}


def guess_type(name: str) -> str:
    """判定景观类型：自然 / 人文 / 综合。

    优先级：强自然 > 强人文 > 弱信号计数
    为什么要有强弱之分：'长沙三珍虎园' 里既有「园」（弱人文）也有「虎园」（强自然），
    简单计数会误判成人文。强信号优先能避免这类错误。
    """
    n = name
    has_strong_nature = any(k in n for k in STRONG_NATURE)
    has_strong_human = any(k in n for k in STRONG_HUMAN)

    if has_strong_nature and not has_strong_human:
        return '自然'
    if has_strong_human and not has_strong_nature:
        return '人文'
    if has_strong_nature and has_strong_human:
        return '综合'

    # 都无强信号，退回弱计数
    nature = sum(1 for k in NATURE_KW if k in n)
    human = sum(1 for k in HUMAN_KW if k in n)
    if nature and human:
        return '综合'
    if nature:
        return '自然'
    if human:
        return '人文'
    return '综合'


def guess_tags(name: str) -> str:
    """给一个粗标签，复用现有词表。"""
    tags = []
    if any(k in name for k in ('博物馆', '纪念馆', '展览馆', '美术馆')):
        tags.append('博物馆')
    if any(k in name for k in ('山', '峰', '峡谷')):
        tags.append('登山')
    if any(k in name for k in ('湖', '湿地', '森林', '瀑布', '溪', '泉', '岛', '滩', '湾')):
        tags.append('自然')
    if any(k in name for k in ('古镇', '古城', '古村', '街')):
        tags.append('街区')
    if any(k in name for k in ('寺', '庙', '观', '祠')):
        # 排除「大观园」「观景」这类词里的假信号
        if not any(k in name for k in ('大观园', '观景', '观园')):
            tags.append('寺庙')
    if any(k in name for k in ('遗址', '陵', '墓')):
        tags.append('遗址')
    if any(k in name for k in ('乐园', '欢乐谷', '海洋世界', '水世界')):
        tags.append('休闲')
    if not tags:
        tags.append('人文')
    return '|'.join(tags[:2])


def guess_duration(name: str) -> int:
    for k, v in DURATION_HINT.items():
        if k in name:
            return v
    return 120


def core_tokens(name: str) -> list[str]:
    """把景区名拆成可匹配的核心词，用于与现有条目模糊匹配。

    「青城山-都江堰景区」-> ['青城山','都江堰']
    「成都大熊猫繁育研究基地」-> ['成都大熊猫繁育研究基地','大熊猫繁育研究基地','大熊猫']
    """
    n = re.sub(r'[（(].*?[)）]', '', name)
    n = re.sub(r'(景区|旅游区|风景区|旅游度假区|文化旅游区|生态旅游区|度假村|景点)$', '', n)
    # 按 - ／ 、 拆分复合名
    parts = re.split(r'[-—－/／、]', n)
    out = [p.strip() for p in parts if len(p.strip()) >= 2]
    if n.strip() and n.strip() not in out:
        out.insert(0, n.strip())
    return out


def load_existing() -> tuple[list[dict], list[str], dict]:
    with SPOTS.open('r', encoding='utf-8-sig', newline='') as f:
        reader = csv.DictReader(f)
        fields = list(reader.fieldnames)
        rows = list(reader)
    by_city: dict[str, list[str]] = {}
    for r in rows:
        by_city.setdefault(r['城市'], []).append(r['名称'])
    return rows, fields, by_city


def matches_existing(city: str, name: str, by_city: dict) -> str | None:
    """判断该景区是否已在库中（可能被拆成多条）。返回命中的现有名称。"""
    existing = by_city.get(city, [])
    tokens = core_tokens(name)
    for tok in tokens:
        if len(tok) < 2:
            continue
        for e in existing:
            if tok == e or tok in e or e in tok:
                return e
    return None


def load_sources() -> list[dict]:
    if not SOURCES.exists():
        return []
    with SOURCES.open('r', encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else ''
    if not arg:
        print('用法: python scripts/merge_scenic.py <batch.json>')
        print('JSON 格式: [{"城市","名称","等级","区县","门票","来源"}]')
        return

    payload = json.loads(Path(arg).read_text(encoding='utf-8'))
    rows, fields, by_city = load_existing()
    sources = load_sources()
    have_src = {(s['城市'], s['景区名称']) for s in sources}

    from datetime import date
    today = date.today().isoformat()

    added, merged, skipped, notfound = [], [], [], []
    for item in payload:
        city = str(item.get('城市', '')).strip()
        name = str(item.get('名称', '')).strip()
        level = str(item.get('等级', '')).strip()
        county = str(item.get('区县', '')).strip() or '市区'
        fee = item.get('门票', '')
        src = str(item.get('来源', '')).strip()

        if not city or not name:
            continue
        if city not in by_city:
            notfound.append(f'{city}|{name}')
            continue
        if (city, name) in have_src:
            skipped.append(f'{city}|{name}')
            continue

        # 已在库中 -> 只回填等级与类型，不新增
        hit = matches_existing(city, name, by_city)
        if hit:
            for r in rows:
                if r['城市'] == city and r['名称'] == hit:
                    if not r.get('等级_景区'):
                        r['等级_景区'] = level
                    if not r.get('景观类型'):
                        r['景观类型'] = guess_type(name)
                    break
            sources.append({'城市': city, '景区名称': name, '等级': level,
                            '所属区县': county, '名录来源': src,
                            '补录日期': today})
            have_src.add((city, name))
            merged.append(f'{city}|{name} -> 已有「{hit}」')
            continue

        # 门票规范化
        if isinstance(fee, (int, float)):
            fee_text = str(int(fee)) if fee else '免费'
        else:
            fee_text = str(fee).strip() or '票价不明'

        rows.append({
            '城市': city, '名称': name, '区域': county,
            '门票': fee_text, '建议时长': str(guess_duration(name)),
            '置信度': '参考' if fee_text not in ('票价不明', '') else '待填',
            '标签': guess_tags(name), '适合季节': '全年', '需预约': '否',
            '备注': f'{level}级景区，名录补录，票价与时长待核实',
            '等级_景区': level, '景观类型': guess_type(name),
        })
        by_city.setdefault(city, []).append(name)
        sources.append({'城市': city, '景区名称': name, '等级': level,
                        '所属区县': county, '名录来源': src,
                        '补录日期': today})
        have_src.add((city, name))
        added.append(f'{city}|{name} [{level}]')

    # 写回
    if added or merged:
        with SPOTS.open('w', encoding='utf-8-sig', newline='') as f:
            w = csv.DictWriter(f, fieldnames=fields, lineterminator='\n')
            w.writeheader()
            for r in rows:
                w.writerow({k: r.get(k, '') for k in fields})
        with SOURCES.open('w', encoding='utf-8-sig', newline='') as f:
            w = csv.DictWriter(f, fieldnames=SOURCE_COLS, lineterminator='\n')
            w.writeheader()
            for s in sources:
                w.writerow({k: s.get(k, '') for k in SOURCE_COLS})

    print(f'提交 {len(payload)} 条')
    print(f'  新增: {len(added)}')
    print(f'  已存在(仅回填等级): {len(merged)}')
    print(f'  重复提交跳过: {len(skipped)}')
    print(f'  城市不在库中: {len(notfound)}')
    for a in added[:8]:
        print(f'    + {a}')
    for m in merged[:5]:
        print(f'    = {m}')
    if notfound[:3]:
        print(f'  城市缺失样例: {notfound[:3]}')

    total = len(rows)
    lv = sum(1 for r in rows if r.get('等级_景区'))
    print(f'\n累计: {total} 条，其中 {lv} 条有景区等级')


if __name__ == '__main__':
    main()
