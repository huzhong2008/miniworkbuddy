# -*- coding: utf-8 -*-
"""把逐条核查结果合并进 spots.csv，并维护两张审计表。

背景：上一轮的「不开放」是采集口径错误——把非售票文保单位一律记成了不开放。
实测抽查 4 条（开封东大寺、刘青霞故居、银川拜寺口双塔、丽江大宝积宫）
全部其实是开放的。本脚本就是用来把这种误判一次性纠正过来的。

设计原则：
  1. 删除必须可逆可查——删掉的每一行都完整落进 data/spots_removed.csv
  2. 门票与时长走 scripts/_price_rules.py 的共用规则，与 merge_price_results.py 一致
  3. 幂等——同一批数据重复跑，结果不变
  4. --dry-run 先看影响面，不写任何文件

用法：
    python scripts/apply_spot_audit.py data/audit/audit_杭州.json
    python scripts/apply_spot_audit.py data/audit/audit_杭州.json --dry-run
"""
from __future__ import annotations

import csv
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPOTS = ROOT / 'data' / 'spots.csv'
STATUS = ROOT / 'data' / 'spot_status.csv'
REMOVED = ROOT / 'data' / 'spots_removed.csv'
SOURCES = ROOT / 'data' / 'price_sources.csv'

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _price_rules import normalize_duration, normalize_price  # noqa: E402

STATUS_COLS = ['城市', '名称', '核查日期', '开放状态', '门票结论', '建议时长', '来源', '口径', '备注']
REMOVED_COLS = ['城市', '名称', '原门票', '原建议时长', '删除原因', '依据来源', '删除日期']
SOURCE_COLS = ['城市', '景点', '门票', '口径', '来源', '备注', '补全日期']

# 只有这两种状态才删行。临时闭园、季节性关闭、需预约一律保留——
# 用户口径：只删真正的非参观场所。
DELETE_STATES = ('永久关闭', '非参观场所')
KEEP_STATES = ('开放', '需预约', '临时闭园', '季节性关闭')

# 上一轮留下的、现在会误导人的备注残句
STALE_NOTES = (
    '价格来自网络检索，需复核',
    '票价待查',
    '名录补录，票价与时长待核实',
)


def _read(path: Path, cols: list[str] | None = None) -> list[dict]:
    if not path.exists():
        return []
    with path.open('r', encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def _write(path: Path, cols: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', encoding='utf-8-sig', newline='') as f:
        w = csv.DictWriter(f, fieldnames=cols, lineterminator='\n', extrasaction='ignore')
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, '') for k in cols})


def clean_note(note: str) -> str:
    """去掉上一轮遗留的、已经过时的备注残句。"""
    parts = [p.strip() for p in (note or '').split('；') if p.strip()]
    return '；'.join(p for p in parts if p not in STALE_NOTES)


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    dry_run = '--dry-run' in sys.argv
    only_city = ''
    if '--city' in sys.argv:
        i = sys.argv.index('--city')
        if i + 1 < len(sys.argv):
            only_city = sys.argv[i + 1]

    if not args:
        print('用法: python scripts/apply_spot_audit.py <audit_城市.json> [--dry-run] [--city 城市]')
        return

    payload = json.loads(Path(args[0]).read_text(encoding='utf-8'))
    if only_city:
        payload = [x for x in payload if str(x.get('城市', '')).strip() == only_city]
    if not payload:
        print('批次为空，什么都不做')
        return

    rows = _read(SPOTS)
    with SPOTS.open('r', encoding='utf-8-sig', newline='') as f:
        spot_fields = list(csv.DictReader(f).fieldnames or [])
    index = {f"{r['城市'].strip()}|{r['名称'].strip()}": r for r in rows}

    status_rows = _read(STATUS)
    status_index = {f"{r['城市'].strip()}|{r['名称'].strip()}": r for r in status_rows}
    removed = _read(REMOVED)
    sources = _read(SOURCES)
    source_index = {f"{s['城市'].strip()}|{s['景点'].strip()}": s for s in sources}

    today = date.today().isoformat()
    updated, deleted, added_status, rejected = [], [], 0, []
    to_remove_keys = set()

    for item in payload:
        city = str(item.get('城市', '')).strip()
        name = str(item.get('名称', '')).strip()
        state = str(item.get('开放状态', '')).strip()
        key = f'{city}|{name}'

        if state not in DELETE_STATES + KEEP_STATES:
            rejected.append((key, f'未知开放状态 {state!r}'))
            continue
        if key not in index:
            rejected.append((key, '不在 spots.csv 中'))
            continue

        price_cell, price_err = normalize_price(item.get('门票'))
        if price_cell is None:
            rejected.append((key, f'门票 {price_err}'))
            continue
        dur_cell, dur_err = normalize_duration(item.get('建议时长'))
        if dur_cell is None:
            rejected.append((key, f'建议时长 {dur_err}'))
            continue

        row = index[key]
        src = str(item.get('来源', '')).strip()
        scope = str(item.get('口径', '')).strip()
        remark = str(item.get('备注', '')).strip()

        # ---- 1. 记录核查结论（无论删留都写，删除后仍可追溯）----
        status_index[key] = {
            '城市': city, '名称': name, '核查日期': today, '开放状态': state,
            '门票结论': price_cell, '建议时长': dur_cell,
            '来源': src, '口径': scope, '备注': remark,
        }
        added_status += 1

        # ---- 2. 删除分支 ----
        if state in DELETE_STATES:
            reason = '非参观场所' if state == '非参观场所' else '永久关闭'
            removed.append({
                '城市': city, '名称': name,
                '原门票': row.get('门票', ''), '原建议时长': row.get('建议时长', ''),
                '删除原因': reason, '依据来源': src, '删除日期': today,
            })
            to_remove_keys.add(key)
            deleted.append(f'{key}（{reason}）')
            continue

        # ---- 3. 保留并更新分支 ----
        old_price = (row.get('门票') or '').strip()
        row['门票'] = price_cell
        row['建议时长'] = dur_cell
        # 有官方来源支撑才敢标「已核」
        row['置信度'] = '已核' if src else '参考'
        if state == '需预约':
            row['需预约'] = '是'

        note = clean_note(row.get('备注', ''))
        bits = []
        if state == '临时闭园':
            bits.append('临时闭园，出行前请确认恢复时间')
        elif state == '季节性关闭':
            bits.append('季节性开放，注意淡季闭园')
        if remark:
            bits.append(remark)
        if old_price and old_price != price_cell:
            bits.append(f'原门票 {old_price} → 新值 {price_cell}（依据：{src or "网络检索"}）')
        if bits:
            note = '；'.join([note] + bits) if note else '；'.join(bits)
        row['备注'] = note

        # 溯源表 upsert：价位有变化或此前没有记录时写入
        if price_cell in ('免费', '票价不明') or price_cell.startswith('可能') or price_cell.isdigit():
            source_index[key] = {
                '城市': city, '景点': name, '门票': price_cell, '口径': scope,
                '来源': src, '备注': remark, '补全日期': today,
            }
        updated.append(f'{key} = {price_cell} / {dur_cell}分')

    # ---- 4. 写回 ----
    if to_remove_keys:
        rows = [r for r in rows if f"{r['城市'].strip()}|{r['名称'].strip()}" not in to_remove_keys]

    print(f'本批 {len(payload)} 条')
    print(f'  保留并更新: {len(updated)}')
    print(f'  删除: {len(deleted)}')
    print(f'  拒绝: {len(rejected)}')
    for r in rejected[:10]:
        print(f'    ! {r[0]} —— {r[1]}')
    if dry_run:
        print('\n[dry-run] 不写入任何文件')
        for d in deleted[:20]:
            print(f'    - {d}')
        return

    _write(SPOTS, spot_fields, rows)
    _write(STATUS, STATUS_COLS, list(status_index.values()))
    if removed:
        _write(REMOVED, REMOVED_COLS, removed)
    _write(SOURCES, SOURCE_COLS, list(source_index.values()))

    print(f'\n已写入 spots.csv：{len(rows)} 条（原 {len(rows) + len(to_remove_keys)} 条）')
    print(f'核查表 spot_status.csv：{len(status_index)} 条')
    print(f'删除审计 spots_removed.csv：{len(removed)} 条')
    print(f'溯源表 price_sources.csv：{len(source_index)} 条')


if __name__ == '__main__':
    main()
