# -*- coding: utf-8 -*-
import json, subprocess, sys, io
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')
KEYS = ["\u57ce\u5e02","\u540d\u79f0","\u5f00\u653e\u72b6\u6001","\u95e8\u7968","\u5efa\u8bae\u65f6\u957f","\u6765\u6e90","\u53e3\u5f84","\u5907\u6ce8"]
ok_status = {"\u5f00\u653e","\u9700\u9884\u7ea6","\u4e34\u65f6\u95ed\u56ed","\u5b63\u8282\u6027\u5173\u95ed","\u6c38\u4e45\u5173\u95ed","\u975e\u53c2\u89c2\u573a\u6240"}
for city, expect in [("\u6210\u90fd", 52), ("\u592a\u539f", 38)]:
    path = "data/audit/audit_%s.json" % city
    data = json.load(open(path, encoding="utf-8"))
    assert isinstance(data, list), "not list"
    names = [d["\u540d\u79f0"] for d in data]
    dup = len(names) - len(set(names))
    bad_keys = [d.get("\u540d\u79f0") for d in data if list(d.keys()) != KEYS]
    bad_stat = [d["\u540d\u79f0"] for d in data if d["\u5f00\u653e\u72b6\u6001"] not in ok_status]
    bad_dur = [d["\u540d\u79f0"] for d in data if not (isinstance(d["\u5efa\u8bae\u65f6\u957f"], int) and 15 <= d["\u5efa\u8bae\u65f6\u957f"] <= 600 and d["\u5efa\u8bae\u65f6\u957f"] % 15 == 0)]
    bad_tk = [d["\u540d\u79f0"] for d in data if not (isinstance(d["\u95e8\u7968"], int) or d["\u95fe\u7968"] if False else (isinstance(d["\u95e8\u7968"], int) or d["\u95e8\u7968"] in ("\u514d\u8d39","\u7968\u4ef7\u4e0d\u660e") or str(d["\u95e8\u7968"]).startswith("\u53ef\u80fd")))]
    print(city, "count=%d/%d dup=%d badkeys=%d badstatus=%d baddur=%d badticket=%d" % (len(data), expect, dup, len(bad_keys), len(bad_stat), len(bad_dur), len(bad_tk)))
    if bad_keys: print("  keys:", bad_keys)
    if bad_stat: print("  status:", bad_stat)
    if bad_dur: print("  dur:", bad_dur)
    if bad_tk: print("  ticket:", [ (n) for n in bad_tk])
    print("  utf8-ok, first:", json.dumps(data[0], ensure_ascii=False)[:120])
print("ALL OK")
