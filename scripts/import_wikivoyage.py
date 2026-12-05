# -*- coding: utf-8 -*-
"""从 Wikivoyage 抓取全国主要城市景点，导入 data/spots.csv。

数据源：zh.wikivoyage.org（CC BY-SA 4.0）
  - 只提取 {{see}} 模板的事实性字段：name / address / lat / long / hours / price
  - 不搬运 content= 描述文案（那是受版权保护的主体）

设计要点：
  1. MediaWiki 有速率限制，必须限速（实测瞬发会 429）
  2. 与现有 spots.csv 按「城市+名称」去重，绝不覆盖人工整理的数据
  3. 价格解析失败留空（不是 0），由下游显示「待查」
  4. 区域字段是排程硬依赖，提不出就填「市区」兜底

用法：
    python scripts/import_wikivoyage.py --dry-run    # 只看统计，不写文件
    python scripts/import_wikivoyage.py              # 实际写入
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = 'https://zh.wikivoyage.org/w/api.php'
UA = 'MiniWorkBuddy/1.0 (local travel planner; data import)'

ROOT = Path(__file__).resolve().parent.parent
SPOTS = ROOT / 'data' / 'spots.csv'
CITIES = ROOT / 'data' / 'cities.csv'
CACHE = ROOT / 'output' / 'cache' / 'wikivoyage'

# 要用 tools.spot_traits 打三维标签，必须先把仓库根目录放进 sys.path
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 目标城市（全国主要地级市 + 热门旅游城市）
TARGET_CITIES = [
    '北京', '上海', '天津', '重庆',
    '广州', '深圳', '杭州', '南京', '苏州', '武汉', '成都', '西安',
    '宁波', '青岛', '厦门', '大连', '沈阳', '长沙', '郑州', '合肥',
    '福州', '昆明', '贵阳', '南宁', '海口', '三亚', '丽江', '桂林',
    '石家庄', '太原', '济南', '南昌', '兰州', '西宁', '银川',
    '乌鲁木齐', '拉萨', '呼和浩特', '哈尔滨', '长春',
    '无锡', '常州', '扬州', '绍兴', '嘉兴', '温州', '泉州', '珠海',
    '佛山', '东莞', '中山', '惠州', '洛阳', '开封', '敦煌', '张家界',
]

# 从地址里识别区县的模式
AREA_RE = re.compile(
    r'([\u4e00-\u9fa5]{2,4}(?:区|县|市|旗))'
)

# 从名称推断标签
TAG_HINTS = [
    ('博物馆', '人文|博物馆'), ('纪念馆', '人文|博物馆'),
    ('寺', '人文|寺庙'), ('庙', '人文|寺庙'), ('宫', '人文|寺庙'), ('观', '人文|寺庙'),
    ('塔', '人文|登高'), ('阁', '人文|登高'), ('楼', '人文|登高'),
    ('公园', '自然|休闲'), ('植物园', '自然|园林'), ('动物园', '动物'),
    ('山', '自然|登山'), ('湖', '自然'), ('湿地', '自然'),
    ('古镇', '人文|街区'), ('古街', '人文|街区'), ('老街', '人文|街区'),
    ('城墙', '人文|遗址'), ('遗址', '人文|遗址'), ('陵', '人文|遗址'),
    ('广场', '休闲|地标'), ('中心', '休闲|地标'),
    ('美术馆', '艺术'), ('艺术', '艺术'),
    ('海', '自然'), ('滩', '自然'),
]


def _request(params: dict, retry: int = 4) -> dict:
    """带退避重试的 API 请求（429 时等待更久）。"""
    url = API + '?' + urllib.parse.urlencode(params)
    for i in range(retry):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': UA})
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.loads(r.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(6 * (i + 1))
                continue
            return {}
        except Exception:
            time.sleep(3)
    return {}


def fetch_wikitext(city: str) -> str:
    """取城市条目的 wikitext，带本地缓存（避免重复抓取）。"""
    CACHE.mkdir(parents=True, exist_ok=True)
    cache_file = CACHE / f'{city}.txt'
    if cache_file.exists() and cache_file.stat().st_size > 0:
        return cache_file.read_text(encoding='utf-8')

    d = _request({'action': 'parse', 'page': city, 'prop': 'wikitext', 'format': 'json'})
    if not d or 'error' in d.get('parse', {}):
        return ''
    wt = d.get('parse', {}).get('wikitext', {}).get('*', '')
    try:
        cache_file.write_text(wt, encoding='utf-8')
    except Exception:
        pass
    return wt


def clean_wiki(text: str) -> str:
    """去掉 wiki 标记，只留纯文本。"""
    if not text:
        return ''
    t = text
    t = re.sub(r'<ref[^>]*>.*?</ref>', '', t, flags=re.S)
    t = re.sub(r'<ref[^>]*/>', '', t)
    t = re.sub(r'<!--.*?-->', '', t, flags=re.S)
    t = re.sub(r'\[\[([^\]|]+)\|([^\]]+)\]\]', r'\2', t)   # [[a|b]] -> b
    t = re.sub(r'\[\[([^\]]+)\]\]', r'\1', t)              # [[a]] -> a
    t = re.sub(r"'''?", '', t)                              # 粗斜体
    t = re.sub(r'<[^>]+>', '', t)                           # 其他标签
    t = re.sub(r'\{\{[^}]*\}\}', '', t)                     # 残留模板
    return t.strip().strip('，,。.；;')


def _split_params(block: str) -> dict[str, str]:
    """把 {{see ...}} 的块内容按顶层 | 切开，返回 {字段名: 值}。

    为什么不能简单用 [^\\n]* ：Wikivoyage 的 see 模板经常把多个字段写在**同一行**，
    用行尾做边界会把 address 后面所有字段全吞进去（实测导致区域解析出「西省西安市」）。
    必须真正按 | 分割，且跳过 [[...]] 与 {{...}} 内部的分隔符。
    """
    params: dict[str, str] = {}
    depth_link = 0
    depth_tpl = 0
    cur = []
    chunks = []
    i = 0
    while i < len(block):
        two = block[i:i + 2]
        if two == '[[':
            depth_link += 1
            cur.append(two)
            i += 2
            continue
        if two == ']]':
            depth_link = max(0, depth_link - 1)
            cur.append(two)
            i += 2
            continue
        if two == '{{':
            depth_tpl += 1
            cur.append(two)
            i += 2
            continue
        if two == '}}':
            depth_tpl = max(0, depth_tpl - 1)
            cur.append(two)
            i += 2
            continue
        ch = block[i]
        if ch == '|' and depth_link == 0 and depth_tpl == 0:
            chunks.append(''.join(cur))
            cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    chunks.append(''.join(cur))

    for chunk in chunks:
        if '=' not in chunk:
            continue
        k, _, v = chunk.partition('=')
        k = k.strip().lower()
        if k:
            params[k] = v.strip()
    return params


def get_field(block: str, name: str) -> str:
    """从模板块里取某个字段（已按 | 正确切分）。"""
    return clean_wiki(_split_params(block).get(name.lower(), ''))


def parse_price(raw: str) -> str:
    """解析价格。返回 '' 表示待查，'0' 表示免费，其余为数字字符串。

    Wikivoyage 的价格写法极乱，实测过的真实情况：
      '￥120'                                     -> 120
      '旺季（3月-11月）￥150，学生￥75；淡季￥120'  -> 150（取成人全价，不能取学生价）
      '50元/人（学生30元）'                        -> 50
      '可在门口免费领票，亦可买￥50/张的门票'       -> 0（以免费为主口径）
      '免费'                                      -> 0
      ''  / '面议'                                -> ''

    关键教训：不能简单取「第一个数字」——'旺季（每年3月1日－11月30日）￥150'
    里第一个数字是月份 3，会解析成 3 元。必须先剔除括号里的时间说明，
    再优先取带 ￥/元 的数字。
    """
    if not raw:
        return ''
    t = clean_wiki(raw)
    if not t:
        return ''
    low = t.lower()

    # 明确免费（且没有出现其它金额）
    has_money = re.search(r'[￥¥]\s*\d|\d+\s*元', t)
    if any(k in low for k in ('免费', 'free', '不收费', '免票')) and not has_money:
        return '0'
    # 免费与收费并存的，按「免费为主」处理（如博物馆免费领票 + 可选特展）
    if '免费' in t and has_money and ('领票' in t or '参观券' in t):
        return '0'

    if any(k in t for k in ('面议', '咨询', '待定')) and not has_money:
        return ''

    # 第一步：剔除括号内容（月份、说明全在里面，是误判主因）
    body = re.sub(r'（[^）]*）|\([^)]*\)', '', t)
    body = re.sub(r'【[^】]*】', '', body)

    # 第二步：先剔除时间/时刻（如 12:00 PM、8:00-17:00），避免被当价格
    body = re.sub(r'\d{1,2}\s*[:：]\s*\d{2}(\s*[ap]\.?m\.?)?', ' ', body, flags=re.I)
    body = re.sub(r'\d{1,2}\s*[ap]\.?m\.?(?=\s|$)', ' ', body, flags=re.I)

    # 第三步：优先取带货币符号/单位的价格
    cands: list[float] = []
    for m in re.finditer(r'[￥¥]\s*(\d+(?:\.\d+)?)', body):
        cands.append(float(m.group(1)))
    if not cands:
        for m in re.finditer(r'(\d+(?:\.\d+)?)\s*元', body):
            cands.append(float(m.group(1)))

    if not cands:
        return ''

    # 成人全价 = 最大面额（学生票/儿童票一定更便宜）
    v = max(cands)
    if v <= 0:
        return '0'
    if v > 2000:      # 明显不是门票
        return ''
    return str(int(round(v)))


def parse_area(address: str, name: str) -> str:
    """从地址提取区县。提不出就返回「市区」（排程需要非空 key）。

    实测踩过的坑：
      「西安市雁塔区小寨东路」-> 会误取「西安市」，所以只认「XX区/XX县」
      「曲江新区」「蜈支洲岛旅游区」「千古情景区」-> 是景区名不是行政区，必须排除
    """
    BAD_WORDS = ('新区', '景区', '旅游区', '度假区', '风景区', '开发区',
                 '园区', '校区', '社区', '城区', '市区', '郊区', '山区')

    for src in (address, name):
        if not src:
            continue
        # 精确匹配：区县名前应是「市」或行首/标点，避免把「西安市雁塔区」里的西安吃进来
        for m in re.finditer(r'(?:^|[省市（(，,、])([\u4e00-\u9fa5]{2,3})(区|县)', src):
            head, suf = m.group(1), m.group(2)
            cand = head + suf
            if any(b in cand for b in BAD_WORDS):
                continue
            if suf == '区' and head in ('市', '城', '郊', '景', '新'):
                continue
            return cand
        # 兜底：裸匹配，但要剥掉误吞的前缀字
        for m in re.finditer(r'([\u4e00-\u9fa5]{2,3})(区|县)', src):
            head, suf = m.group(1), m.group(2)
            if head.startswith('市') and len(head) > 2:
                head = head[1:]
            cand = head + suf
            if cand in ('市区', '城县', '郊区'):
                continue
            if len(head) == 2 and not any(b in cand for b in BAD_WORDS):
                return cand
            if len(head) == 3 and not any(b in cand for b in BAD_WORDS):
                return cand
    return '市区'


def guess_tags(name: str) -> str:
    """从名称粗判标签，判不出留空。"""
    for kw, tag in TAG_HINTS:
        if kw in name:
            return tag
    return ''


def parse_see_blocks(wt: str) -> list[dict]:
    """解析所有 {{see ... }} 模板。"""
    # {{see 开始，到下一个 }} 结束（允许跨行）
    blocks = re.findall(r'\{\{\s*see\b(.*?)\}\}', wt, re.S | re.I)
    out = []
    for b in blocks:
        name = get_field(b, 'name')
        if not name or len(name) < 2:
            continue
        out.append({
            'name': name,
            'address': get_field(b, 'address'),
            'hours': get_field(b, 'hours'),
            'price_raw': get_field(b, 'price'),
            'lat': get_field(b, 'lat'),
            'long': get_field(b, 'long'),
        })
    return out


def build_rows(city: str, spots: list[dict]) -> list[dict]:
    """把解析结果转成"按表头命名"的行（dict 而不是定长 list）。

    为什么必须用 dict：spots.csv 的列还会继续长（已经加过 等级_景区/景观类型，
    现在又有 类别/体力/时段）。按位置拼 10 个元素的 list 再追加到 15 列的表里，
    会让整行错位——城市名跑到门票列那种，而且**不报错**，极难发现。
    改成按列名填，加列就不会再出这种事。
    """
    from tools.spot_traits import classify

    rows = []
    for s in spots:
        name = s['name']
        area = parse_area(s['address'], name)
        price = parse_price(s['price_raw'])
        conf = '参考' if price != '' else '待填'
        note = '' if price != '' else '票价待查'
        if s['hours']:
            h = s['hours'][:30]
            note = f'{note}；开放 {h}' if note else f'开放 {h}'
        row = {
            '城市': city, '名称': name, '区域': area, '门票': price,
            '建议时长': '', '置信度': conf, '标签': guess_tags(name),
            '适合季节': '全年', '需预约': '否', '备注': note,
            '等级_景区': '', '景观类型': '',
        }
        # 三维标签当场算出来填上，免得新导入的景点在排程里失去依据
        row.update(classify(row))
        rows.append(row)
    return rows


def load_existing() -> tuple[list[dict], list[str], set]:
    """读现有 spots.csv，返回 (行 dict 列表, 表头, 已有「城市|名称」集合)。

    一并返回表头，是为了后面按表头追加——不再假定列数固定。
    """
    import csv
    rows: list[dict] = []
    keys: set[str] = set()
    if not SPOTS.exists():
        return rows, [], keys
    with SPOTS.open('r', encoding='utf-8-sig', newline='') as f:
        reader = csv.DictReader(f)
        header = list(reader.fieldnames or [])
        for row in reader:
            rows.append(dict(row))
            city = (row.get('城市') or '').strip()
            name = (row.get('名称') or '').strip()
            if city or name:
                keys.add(f'{city}|{name}')
    return rows, header, keys


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true', help='只统计，不写文件')
    ap.add_argument('--cities', default='', help='只处理指定城市，逗号分隔')
    args = ap.parse_args()

    targets = [c.strip() for c in args.cities.split(',')] if args.cities else TARGET_CITIES

    existing_rows, header, existing_keys = load_existing()
    print(f'现有数据: {len(existing_rows)} 行')

    new_rows: list[dict] = []
    stats = []
    for i, city in enumerate(targets, 1):
        wt = fetch_wikitext(city)
        if not wt:
            print(f'[{i}/{len(targets)}] {city:<6} 无数据')
            stats.append((city, 0, 0))
            if not (CACHE / f'{city}.txt').exists():
                time.sleep(1.5)
            continue

        spots = parse_see_blocks(wt)
        rows = build_rows(city, spots)

        added = 0
        for r in rows:
            key = f"{r['城市']}|{r['名称']}"
            if key in existing_keys:
                continue
            existing_keys.add(key)
            new_rows.append(r)
            added += 1

        priced = sum(1 for r in rows if r['门票'] != '')
        stats.append((city, len(rows), added))
        print(f'[{i}/{len(targets)}] {city:<6} 解析 {len(rows):>3} 条 (有价 {priced:>3}) 新增 {added:>3}')

        # 限速：已缓存的城市不需要等
        if not (CACHE / f'{city}.txt').exists():
            time.sleep(1.2)

    print()
    print(f'合计新增: {len(new_rows)} 行 → 最终 {len(existing_rows) + len(new_rows)} 行')
    cities_with_data = sum(1 for c, n, a in stats if n > 0)
    print(f'有数据的城市: {cities_with_data} / {len(targets)}')

    if args.dry_run:
        print()
        print('[dry-run] 不写入文件')
        return

    if not new_rows:
        print('没有新数据，不写文件')
        return

    # 追加写入：按现有表头补全每一行，保持 BOM 与 LF。
    # 用 DictWriter 而不是 writer，这样即便将来又加了列，也不会整行错位。
    import csv
    if not header:
        from tools.spot_traits import CATEGORIES  # noqa: F401  (保证依赖已装)
        header = list(new_rows[0].keys())
    with SPOTS.open('a', encoding='utf-8-sig', newline='') as f:
        w = csv.DictWriter(f, fieldnames=header, lineterminator='\n',
                           extrasaction='ignore')
        for r in new_rows:
            w.writerow({k: r.get(k, '') for k in header})
    print(f'已写入 {SPOTS}')

    # 保存统计，供城市坐标补全使用
    out = ROOT / 'output' / 'cache' / 'import_stats.json'
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(stats, ensure_ascii=False, indent=1), encoding='utf-8')
    print(f'统计已保存: {out}')


if __name__ == '__main__':
    main()
