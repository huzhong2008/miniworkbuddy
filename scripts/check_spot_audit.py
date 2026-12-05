# -*- coding: utf-8 -*-
"""核查完整性自检 —— 数据落盘后必须跑这个。

它检查的是「数据不会把程序搞坏」，不检查「结论对不对」。结论对不对只能靠
抽查来源，那是人/模型的事。

用法：
    python scripts/check_spot_audit.py           # 完整检查
    python scripts/check_spot_audit.py --quiet   # 只输出结论行
"""
from __future__ import annotations

import csv
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / 'data'

sys.path.insert(0, str(Path(__file__).resolve().parent))
# 三维标签的校验规则在 tools/spot_traits.py，需要仓库根目录在路径上
sys.path.insert(0, str(ROOT))
from _price_rules import normalize_duration, normalize_price  # noqa: E402
from tools.spot_traits import validate as validate_traits  # noqa: E402

VALID_STATES = ('开放', '需预约', '临时闭园', '季节性关闭', '永久关闭', '非参观场所')


def read(name: str) -> list[dict]:
    p = DATA / name
    if not p.exists():
        return []
    with p.open('r', encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def main() -> int:
    quiet = '--quiet' in sys.argv
    spots = read('spots.csv')
    status = read('spot_status.csv')
    removed = read('spots_removed.csv')

    errors: list[str] = []
    warns: list[str] = []

    if not spots:
        print('[FAIL] spots.csv 读不出来或为空')
        return 1

    # 1. 主键唯一
    keys = [f"{r['城市'].strip()}|{r['名称'].strip()}" for r in spots]
    dup = [k for k, c in Counter(keys).items() if c > 1]
    if dup:
        errors.append(f'spots.csv 主键重复 {len(dup)} 个：{dup[:5]}')

    # 2. 门票 / 时长全部合法
    # 空值 = 还没核查到，属于进度问题；非空但不合规 = 真错误。
    # 这个区分很重要：全量核查是分批进行的，把「还没走到」当成 FAIL
    # 会让自检在过程中永远是红的，最后就没人看它了。
    bad_price, bad_dur = [], []
    blank_dur = 0
    for r in spots:
        raw_p = (r.get('门票') or '').strip()
        if raw_p:
            cell, err = normalize_price(raw_p)
            if cell is None:
                bad_price.append(f"{r['城市']}|{r['名称']}={raw_p!r} {err}")
        raw_d = (r.get('建议时长') or '').strip()
        if not raw_d:
            blank_dur += 1
            continue
        d, derr = normalize_duration(raw_d)
        if d is None:
            bad_dur.append(f"{r['城市']}|{r['名称']}={raw_d!r} {derr}")
    if bad_price:
        errors.append(f'门票非法 {len(bad_price)} 条：{bad_price[:5]}')
    if bad_dur:
        errors.append(f'建议时长非法 {len(bad_dur)} 条：{bad_dur[:5]}')
    if blank_dur:
        warns.append(f'建议时长待补 {blank_dur} 条')

    # 3. 删除表与主表不能有交集（删了又活着 = 逻辑错乱）
    live = set(keys)
    resurrected = [f"{r['城市']}|{r['名称']}" for r in removed
                   if f"{r['城市']}|{r['名称']}" in live]
    if resurrected:
        errors.append(f'已删除的景点仍在主表里 {len(resurrected)} 条：{resurrected[:5]}')

    # 4. 核查表状态枚举合法
    bad_state = [f"{r['城市']}|{r['名称']}={r['开放状态']!r}" for r in status
                 if r.get('开放状态', '').strip() not in VALID_STATES]
    if bad_state:
        errors.append(f'开放状态非法 {len(bad_state)} 条：{bad_state[:5]}')

    # 4-b. 三维标签（类别/体力/时段）必须齐全且合法
    #
    # 这三列是排程算法的输入：缺了会让「什么排上午、什么只能排晚上、
    # 前一天爬山今天该轻一点」全部失效。tag_spots.py 会全量填，
    # 所以空值只可能是人工加行时漏填 —— 那就是真错误，不算进度问题。
    from tools.spot_traits import CATEGORIES, STAMINA_LEVELS  # 已在顶部导入模块
    bad_tag: list[str] = []
    for r in spots:
        cat = (r.get('类别') or '').strip()
        sta = (r.get('体力') or '').strip()
        slot = (r.get('时段') or '').strip()
        for p in validate_traits(cat, sta, slot):
            bad_tag.append(f"{r['城市']}|{r['名称']}：{p}")
    if bad_tag:
        errors.append(
            f'三维标签有问题 {len(bad_tag)} 处：{bad_tag[:5]}（补跑 python scripts/tag_spots.py）'
        )

    # 5. 覆盖率（进度指标，不是错误）
    checked = {f"{r['城市'].strip()}|{r['名称'].strip()}" for r in status}
    missing = [k for k in keys if k not in checked]
    if missing:
        warns.append(f'尚未核查 {len(missing)}/{len(keys)} 条')

    if not quiet:
        print(f'spots.csv            {len(spots):>5} 条')
        print(f'spot_status.csv      {len(status):>5} 条（覆盖 {len(keys) - len(missing)}）')
        print(f'spots_removed.csv    {len(removed):>5} 条')
        dist = Counter((r.get('门票') or '').strip() for r in spots)
        print('门票分布：'
              + '｜'.join(f'{k or "空"} {v}' for k, v in dist.most_common(6)))
        st = Counter(r.get('开放状态', '') for r in status)
        if st:
            print('开放状态：' + '｜'.join(f'{k} {v}' for k, v in st.most_common()))
        cat = Counter((r.get('类别') or '').strip() for r in spots)
        sta = Counter((r.get('体力') or '').strip() for r in spots)
        if cat:
            print('类别：' + '｜'.join(f'{k} {v}' for k, v in cat.most_common()))
        if sta:
            print('体力：' + '｜'.join(f'{k} {v}' for k, v in sta.most_common()))
        for w in warns:
            print(f'[WARN] {w}')

    if errors:
        for e in errors:
            print(f'[FAIL] {e}')
        return 1

    print(f'[OK] {len(spots)} 条全部合规，已核查 {len(keys) - len(missing)}/{len(keys)}，'
          f'已删除 {len(removed)} 条')
    return 0


if __name__ == '__main__':
    sys.exit(main())
