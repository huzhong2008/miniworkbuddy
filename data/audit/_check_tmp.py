# -*- coding: utf-8 -*-
import csv, json, sys
from pathlib import Path
ROOT = Path('.')
rows = list(csv.DictReader((ROOT/'data'/'spots.csv').open('r',encoding='utf-8-sig',newline='')))
ok = True
for city in ['西安','常州']:
    csv_names = [r['名称'].strip() for r in rows if r['城市']==city]
    p = ROOT/'data'/'audit'/('audit_%s.json'%city)
    data = json.loads(p.read_text(encoding='utf-8'))
    print(f'== {city}: csv={len(csv_names)} json={len(data)}')
    if len(csv_names)!=len(data): print('  !! 条数不符'); ok=False
    json_names=[d['名称'] for d in data]
    if json_names!=csv_names:
        ok=False
        print('  !! 序列不一致')
        for a,b in zip(csv_names,json_names):
            if a!=b: print('    csv:',a,' json:',b)
        print('  missing:', [n for n in csv_names if n not in json_names])
        print('  extra:', [n for n in json_names if n not in csv_names])
    need={'城市','名称','开放状态','门票','建议时长','来源','口径','备注'}
    allowed={'开放','需预约','临时闭园','季节性关闭','永久关闭','非参观场所'}
    for d in data:
        if set(d.keys())!=need: print('  !! 字段问题', d.get('名称'), set(d.keys())^need); ok=False
        if d['城市']!=city: print('  !! 城市错', d['名称']); ok=False
        if d['开放状态'] not in allowed: print('  !! 状态非法', d['名称'], d['开放状态']); ok=False
        t=d['门票']
        if not (isinstance(t,int) or t in ('免费','票价不明') or (isinstance(t,str) and t.startswith('可能'))):
            print('  !! 门票非法', d['名称'], t); ok=False
        m=d['建议时长']
        if not isinstance(m,int) or m<15 or m>600 or m%15!=0:
            print('  !! 时长非法', d['名称'], m); ok=False
        for f in need:
            if d[f] in (None,''):
                print('  !! 空字段', d['名称'], f); ok=False
print('校验结果:', 'PASS' if ok else 'FAIL')
sys.exit(0 if ok else 1)
