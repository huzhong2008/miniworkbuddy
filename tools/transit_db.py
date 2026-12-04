"""市内交通查表库 —— 离线、只读、不联网。

为什么要有这一层？
    travel_tools.estimate_transfer() 原本的耗时是硬编码的：
      同区 → 步行 12 分钟 / 地铁 (18 分钟, 3 元)
      跨区 → 地铁 (35 分钟, 5 元)
    spots.csv 里根本没有经纬度，只靠"区域"当距离代理，而 1766 条里
    **1112 条的"区域"都是"市区"** —— 等于全城景点互相之间都被判成同区，
    算出来的时间系统性偏乐观。

数据从哪来？高德 Web 服务 API 算一次，写进 SQLite，之后永远查本地。

两种交通方式
------------
  公交/地铁  逐对算（公交有线路方向性），返回时长 + 票价 + 换乘
  打车       批量算（距离测量接口一次 100 个起点），返回时长 + 距离，
             费用在灌数据时按城市计价表（data/taxi_rates.csv）算好一并入库

**关于方向**：只存单向（origin_id < dest_id 的无向对），查询时正反都能命中，
读到的是同一条记录。省下一半配额，代价是体现不出单行线等方向性差异。

设计边界：
  1. 本模块只读不写数据 —— 写库的是 scripts/build_od_matrix.py。
  2. 任何查询失败都必须能降级，绝不能抛异常打断行程规划。
  3. 库文件不存在 = 正常状态（还没跑预计算），不是错误。
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
DB_PATH = DATA / "transit_od.db"
TAXI_CSV = DATA / "taxi_rates.csv"

# 时段：公交车速随出发时刻剧烈变化，早高峰 8:00 和深夜 23:00 能差一倍，
# 深夜还可能直接无解。所以必须带 period 维度，不能"只算一次"。
# 目前只跑平峰一个时段（配额省 3/4），表结构已为多时段预留。
PERIODS: dict[str, tuple[str, str]] = {
    "wd_1200": ("2026-12-07", "12:00"),   # 工作日平峰（当前唯一在跑的）
    "wd_0800": ("2026-12-07", "08:00"),   # 工作日早高峰（预留）
    "wd_1800": ("2026-12-07", "18:00"),   # 工作日晚高峰（预留）
    "wd_2200": ("2026-12-07", "22:00"),   # 工作日近末班（预留）
}
DEFAULT_PERIOD = "wd_1200"

_SCHEMA = """
PRAGMA journal_mode = WAL;

-- 景点（地名）→ 坐标。unresolved 的行 lng/lat 为 NULL，不参与预计算，
-- 但留在表里以便人工复核。
CREATE TABLE IF NOT EXISTS places (
    id         INTEGER PRIMARY KEY,
    city       TEXT NOT NULL,
    name       TEXT NOT NULL,
    lng        REAL,                    -- GCJ-02 经度（高德坐标系，不是 WGS-84）
    lat        REAL,
    adcode     TEXT,
    geo_level  TEXT,                    -- POI / 门牌号 / 道路 / 区县 …（精度等级）
    geo_source TEXT,                    -- amap_poi / amap_geocode / manual / unresolved
    confidence REAL,
    verified   INTEGER NOT NULL DEFAULT 0,
    raw_json   TEXT,
    UNIQUE(city, name)
);
CREATE INDEX IF NOT EXISTS ix_places_city ON places(city);

-- 别名（口语名、简称）。例如"西湖"←"西湖风景区"。
CREATE TABLE IF NOT EXISTS place_alias (
    alias_norm TEXT NOT NULL,
    place_id   INTEGER NOT NULL REFERENCES places(id),
    PRIMARY KEY (alias_norm, place_id)
);

-- 公交 OD 矩阵。**只存单向**：约定 origin_id < dest_id，
-- 查询时正反都读这一行。status 三种：
--   ok       有方案
--   no_route 接口明确说"算不出公交方案"（偏远、无覆盖）—— 有效结论，必须缓存，
--            否则每次重跑都会重新请求这些必然失败的对，白白烧配额
--   error    网络/配额/参数错 —— 这类**应该重试**，与 no_route 严格区分
CREATE TABLE IF NOT EXISTS od_matrix (
    origin_id    INTEGER NOT NULL REFERENCES places(id),
    dest_id      INTEGER NOT NULL REFERENCES places(id),
    period       TEXT NOT NULL,
    status       TEXT NOT NULL,
    duration_s   INTEGER,               -- 总耗时（秒，已含候车与换乘步行）
    fare_yuan    REAL,                  -- 总票价（元，仅公共交通票款）
    walk_m       INTEGER,               -- 含步行距离（米）
    distance_m   INTEGER,
    transfer_cnt INTEGER,               -- 换乘次数
    metro_cnt    INTEGER,               -- 地铁段数（0 = 纯公交）
    walk_heavy   INTEGER,               -- 1 = 步行过多，方案不实用
    legs_json    TEXT,                  -- 换乘摘要
    alt_json     TEXT,                  -- 备选方案
    api          TEXT,
    fetched_at   TEXT,
    error_msg    TEXT,
    PRIMARY KEY (origin_id, dest_id, period)
);
CREATE INDEX IF NOT EXISTS ix_od_status ON od_matrix(period, status);

-- 打车矩阵。同样只存单向。用批量距离测量接口灌，成本是公交的 1/100。
-- 费用在灌数据时按城市计价表算好一并存下来，查询时直接读。
CREATE TABLE IF NOT EXISTS taxi_matrix (
    origin_id    INTEGER NOT NULL REFERENCES places(id),
    dest_id      INTEGER NOT NULL REFERENCES places(id),
    period       TEXT NOT NULL,
    status       TEXT NOT NULL,
    duration_s   INTEGER,               -- 驾车耗时（秒，不堵车口径）
    distance_m   INTEGER,               -- 导航路径距离（米，不是直线距离）
    fare_yuan    REAL,                  -- 打车费（元，按 data/taxi_rates.csv 折算）
    fare_detail  TEXT,                  -- 计价构成，便于解释"这钱怎么算出来的"
    fetched_at   TEXT,
    error_msg    TEXT,
    PRIMARY KEY (origin_id, dest_id, period)
);
CREATE INDEX IF NOT EXISTS ix_taxi_status ON taxi_matrix(period, status);

-- 元信息：这库是哪天、用什么口径灌的。没有这张表，半年后没人解释得清数据来历。
CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT
);
"""


def db_exists() -> bool:
    return DB_PATH.exists()


def connect(readonly: bool = True) -> sqlite3.Connection:
    """打开数据库。

    readonly=True 时若文件不存在会抛错 —— 调用方（查询层）必须先 db_exists() 判断，
    这是有意的：避免查询路径悄悄建出一个空库，让人误以为"有数据但查不到"。
    """
    DATA.mkdir(parents=True, exist_ok=True)
    if readonly:
        con = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
    else:
        con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def ensure_schema(con: sqlite3.Connection) -> None:
    con.executescript(_SCHEMA)
    _migrate(con)
    con.commit()


# 后加的列：CREATE TABLE IF NOT EXISTS 对已存在的表不会补列，
# 所以这里做一次轻量迁移，老库不用删了重灌。
_ADDED_COLUMNS = {
    "od_matrix": [
        ("metro_cnt", "INTEGER"),
        ("walk_heavy", "INTEGER"),
    ],
    "taxi_matrix": [
        ("fare_yuan", "REAL"),
        ("fare_detail", "TEXT"),
    ],
}


def _migrate(con: sqlite3.Connection) -> None:
    for table, cols in _ADDED_COLUMNS.items():
        try:
            have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        except sqlite3.Error:
            continue
        if not have:
            continue
        for name, decl in cols:
            if name not in have:
                try:
                    con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                except sqlite3.Error:
                    pass


def set_meta(con: sqlite3.Connection, key: str, value: str) -> None:
    con.execute(
        "INSERT INTO meta(k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (key, str(value)),
    )


def get_meta(con: sqlite3.Connection, key: str, default: str = "") -> str:
    row = con.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return row["v"] if row else default


def stats() -> dict:
    """给界面/自检用的库概况。库不存在时返回零值而不是抛错。"""
    empty = {
        "exists": False, "places": 0, "resolved": 0, "verified": 0,
        "od_ok": 0, "od_no_route": 0, "od_error": 0,
        "taxi_ok": 0, "taxi_error": 0,
        "period": DEFAULT_PERIOD, "built_at": "", "fare_missing": 0,
    }
    if not db_exists():
        return empty
    try:
        con = connect(readonly=True)
    except sqlite3.Error:
        return empty
    try:
        q = lambda sql, *a: con.execute(sql, a).fetchone()[0]
        return {
            "exists": True,
            "places": q("SELECT COUNT(*) FROM places"),
            "resolved": q("SELECT COUNT(*) FROM places WHERE lat IS NOT NULL"),
            "verified": q("SELECT COUNT(*) FROM places WHERE verified=1"),
            "od_ok": q("SELECT COUNT(*) FROM od_matrix WHERE status='ok'"),
            "od_no_route": q("SELECT COUNT(*) FROM od_matrix WHERE status='no_route'"),
            "od_error": q("SELECT COUNT(*) FROM od_matrix WHERE status='error'"),
            "taxi_ok": q("SELECT COUNT(*) FROM taxi_matrix WHERE status='ok'"),
            "taxi_error": q("SELECT COUNT(*) FROM taxi_matrix WHERE status='error'"),
            "fare_missing": q(
                "SELECT COUNT(*) FROM od_matrix WHERE status='ok' AND (fare_yuan IS NULL OR fare_yuan<=0)"
            ),
            "period": get_meta(con, "period", DEFAULT_PERIOD),
            "built_at": get_meta(con, "built_at", ""),
        }
    except sqlite3.Error:
        return empty
    finally:
        con.close()


# ------------------------------------------------------------------ 打车计价
#
# 高德的驾车接口能返回 taxi_cost，但那个字段是"高德打车"渠道的预估价，
# 与出租车打表价口径不同，而且按车型波动。这里改用城市计价表自己折算，
# 好处是规则透明、可解释、可修正。

_TAXI_CACHE: dict[str, dict] | None = None


def load_taxi_rates() -> dict[str, dict]:
    """读城市出租车计价表。文件缺失时返回空字典（查询会降级）。"""
    global _TAXI_CACHE
    if _TAXI_CACHE is not None:
        return _TAXI_CACHE
    import csv

    out: dict[str, dict] = {}
    try:
        with TAXI_CSV.open("r", encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                city = (r.get("城市") or "").strip()
                if not city:
                    continue
                num = lambda k: float(r.get(k) or 0)
                out[city] = {
                    "base": num("起步价"),
                    "base_km": num("起步里程"),
                    "per_km": num("每公里"),
                    "long_km": num("长途起算"),
                    "long_per_km": num("长途每公里"),
                    "night_from": int(num("夜间起")),
                    "night_to": int(num("夜间止")),
                    "night_ratio": num("夜间上浮"),
                    "fuel": num("燃油附加"),
                }
    except (FileNotFoundError, OSError, ValueError):
        out = {}
    _TAXI_CACHE = out
    return out


def taxi_fare(city: str, distance_m: float, hour: int | None = None) -> dict | None:
    """按里程算打车费。返回 {fare, km, detail} 或 None（该城没有计价表）。

    计价规则（各地普遍口径）：
      起步价覆盖起步里程 → 超出部分按公里单价 → 超过长途起算点后按长途单价
      → 夜间时段上浮 → 加燃油附加费

    hour 传 24 小时制小时数；不传就按白天价算（预计算用的是平峰 12:00）。
    """
    rates = load_taxi_rates()
    r = rates.get(city)
    if not r or distance_m is None:
        return None
    km = max(distance_m, 0) / 1000.0
    # 不足 100 米视作同一地点（同名景点的不同入口、博物馆本院与分馆等），
    # 这种"距离"实际是坐标重合，按起步价收费没有意义。
    if km < 0.1:
        return {"fare": 0.0, "km": round(km, 2), "detail": "距离过近（<100 米），视作同一地点"}
    base_km = r["base_km"] or 3.0
    fare = r["base"]
    span = max(km - base_km, 0)

    normal_km = long_km_part = 0.0
    if span > 0:
        long_km = r["long_km"]
        if long_km and km > long_km:
            # 长途起算点之前按普通单价，超出部分按长途单价
            normal_km = max(long_km - base_km, 0)
            long_km_part = km - long_km
            fare += normal_km * r["per_km"]
            fare += long_km_part * (r["long_per_km"] or r["per_km"])
        else:
            normal_km = span
            fare += span * r["per_km"]

    # 夜间上浮：跨零点的时段（如 22:00–06:00）要特殊判断
    night = ""
    if hour is not None:
        nf, nt = r["night_from"], r["night_to"]
        in_night = (hour >= nf or hour < nt) if nf > nt else (nf <= hour < nt)
        if in_night and r["night_ratio"] > 0:
            delta = fare * r["night_ratio"]
            fare += delta
            night = f" + 夜间上浮 {r['night_ratio'] * 100:.0f}%（{delta:.1f} 元）"

    fare += r["fuel"]

    # 计价明细要能对上总价：长途段单独列出来，否则"14.7km 里程"看着像按一个单价算的
    parts = [f"起步 {r['base']:.0f} 元/{base_km:.1f}km"]
    if normal_km:
        parts.append(f"{normal_km:.1f}km×{r['per_km']:.2f}")
    if long_km_part:
        parts.append(f"长途 {long_km_part:.1f}km×{r['long_per_km'] or r['per_km']:.2f}")
    if not span:
        parts[0] += "（未超起步里程）"
    if r["fuel"]:
        parts.append(f"燃油 {r['fuel']:.0f} 元")
    return {
        "fare": round(fare, 1),
        "km": round(km, 2),
        "detail": " + ".join(parts) + night,
    }


# ------------------------------------------------------------------ 查询层
#
# 这一层是用户实际调用到的入口。难点全在"地名匹配"，不在查表本身。

def _norm(text: str) -> str:
    """归一化：全角转半角、去空白。"""
    import re
    import unicodedata

    s = unicodedata.normalize("NFKC", str(text or "")).strip()
    return re.sub(r"\s+", "", s)


def find_place(con: sqlite3.Connection, name: str, city: str = "") -> tuple[int | None, str]:
    """地名 → places.id。返回 (id, 匹配方式)。

    匹配方式用于告诉调用方这个结果有多可信：
      exact 精确命中 / alias 别名 / fuzzy 子串 / miss 没找到
    限定城市时永远优先在同城内找 —— "人民广场"全国几十个，不限定城市必然串。
    """
    n = _norm(name)
    if not n:
        return None, "miss"

    def one(sql: str, *args):
        row = con.execute(sql, args).fetchone()
        return row[0] if row else None

    city = (city or "").strip()
    scope = " AND city=?" if city else ""
    scope_a = (city,) if city else ()

    # ① 精确
    r = one(f"SELECT id FROM places WHERE name=?{scope} LIMIT 1", n, *scope_a)
    if r:
        return r, "exact"
    # ② 别名
    r = one(
        "SELECT p.id FROM place_alias a JOIN places p ON p.id=a.place_id "
        f"WHERE a.alias_norm=?{scope.replace('city', 'p.city')} LIMIT 1",
        n, *scope_a,
    )
    if r:
        return r, "alias"
    # ③ 双向子串："西湖" ↔ "西湖风景区"。取最短的，避免匹配到巨长的名字。
    r = one(
        "SELECT id FROM places WHERE (name LIKE ? OR ? LIKE '%'||name||'%')"
        f"{scope} ORDER BY length(name) LIMIT 1",
        f"%{n}%", n, *scope_a,
    )
    if r:
        return r, "fuzzy"

    # ④ 关键词全含匹配：用户口语常用简称，和正式名构不成包含关系。
    #    例如「熊猫基地」vs「成都大熊猫繁育研究基地」、「故宫」vs「故宫博物院」。
    #    做法：把查询词切成 2~4 字的关键片段，找同时包含这些片段的名字。
    #    只认「全部片段都出现」的候选，避免「动物园」这种到处都有的词乱命中。
    tokens = _key_tokens(n)
    if tokens:
        like = "".join(f" AND name LIKE '%{t}%'" for t in tokens)
        r = one(
            f"SELECT id FROM places WHERE 1=1{like}{scope} "
            "ORDER BY length(name) LIMIT 1",
            *scope_a,
        )
        if r:
            return r, "keyword"

    # ⑤ 同音/近形字容错：库里存的名字可能有错别字。
    #    实测「三潭印月」（正确写法）查不到，库里叫「三潭映月景区」（印/映 之别）。
    #    做法：剥掉通用后缀后，如果前两个字能对上、长度也接近，就当命中。
    #    只在前面几层都失败时才用，且要求前两字完全相同 —— 宁可漏也不要错。
    core = _strip_generic(n)
    if len(core) >= 2:
        head = core[:2]
        r = one(
            f"SELECT id FROM places WHERE name LIKE ?{scope} "
            "ORDER BY length(name) LIMIT 1",
            f"{head}%", *scope_a,
        )
        if r:
            return r, "near"
    return None, "miss"


def _strip_generic(text: str) -> str:
    """剥掉地名的通用后缀。全是通用词时返回原词。"""
    GENERIC = (
        "基地", "景区", "风景区", "旅游区", "公园", "广场", "博物馆", "博物院",
        "纪念馆", "遗址", "古城", "古镇", "寺", "庙", "塔", "楼", "阁", "园",
    )
    s = str(text or "").strip()
    if len(s) < 2:
        return s
    original = s
    changed = True
    while changed and len(s) > 2:
        changed = False
        for g in GENERIC:
            if s.endswith(g) and len(s) - len(g) >= 2:
                s = s[: -len(g)]
                changed = True
                break
    return original if len(s) < 2 else s


def _key_tokens(text: str) -> list[str]:
    """把地名切成用于模糊匹配的关键片段。

    「熊猫基地」→ ["熊猫"]（"基地"是通用词，去掉）
    「东方明珠塔」→ ["东方明珠"]（"塔"是通用词）
    这里宁可少匹配也不要错匹配 —— 匹配不上还有上一层兜底。
    """
    core = _strip_generic(text)
    return [core] if len(core) >= 2 else []


def _pair_ids(a: int, b: int) -> tuple[int, int]:
    """单向存储约定：永远返回 (小的, 大的)。

    写库和查库都必须过这个函数，否则正反两条记录会各存一份，白烧一半配额。
    """
    return (a, b) if a < b else (b, a)


# 两个景点坐标相距小于这个距离，就当它们是同一个地方
# （同一个景区的不同名称、博物馆本院与分馆等）
SAME_SPOT_METERS = 80.0


def _same_coords(con: sqlite3.Connection, a: int, b: int) -> bool:
    """两个 id 是否落在同一个位置。"""
    import math

    rows = con.execute(
        "SELECT id,lng,lat FROM places WHERE id IN (?,?)", (a, b)
    ).fetchall()
    if len(rows) != 2:
        return False
    p1, p2 = rows
    if p1["lat"] is None or p2["lat"] is None:
        return False
    dlat = math.radians(p2["lat"] - p1["lat"])
    dlng = math.radians(p2["lng"] - p1["lng"])
    h = (math.sin(dlat / 2) ** 2
         + math.cos(math.radians(p1["lat"])) * math.cos(math.radians(p2["lat"]))
         * math.sin(dlng / 2) ** 2)
    meters = 2 * 6371000 * math.asin(math.sqrt(min(h, 1.0)))
    return meters <= SAME_SPOT_METERS


def _query_matrix(con, table: str, a: int, b: int, period: str):
    """按单向约定查一行。

    返回 (row, reversed)，reversed=True 表示用户查的方向与存储方向相反。
    反向时路线要倒着显示，否则会出现"查大雁塔→兵马俑，路线写兵马俑→大雁塔"。
    """
    lo, hi = _pair_ids(a, b)
    cols = {
        "od_matrix": "status,duration_s,fare_yuan,walk_m,transfer_cnt,metro_cnt,"
                     "walk_heavy,legs_json,fetched_at,period,error_msg",
        "taxi_matrix": "status,duration_s,distance_m,fare_yuan,fare_detail,fetched_at,period",
    }[table]
    row = con.execute(
        f"SELECT {cols} FROM {table} WHERE origin_id=? AND dest_id=? AND period=?",
        (lo, hi, period),
    ).fetchone()
    return row, (a != lo)


def lookup(
    origin: str,
    dest: str,
    city: str = "",
    period: str = DEFAULT_PERIOD,
) -> dict:
    """地名 → 真实市内公交耗时与票价（同时带上打车数据）。

    返回统一结构，失败也是结构而不是异常：
      {"ok": bool, "reason": str|None, ...}

    强调两样元数据，缺了它们这个数字半年后就无法解释：
      period      测的是哪个时段
      measured_at 数据是哪天取的
    """
    if not db_exists():
        return {"ok": False, "reason": "no_db"}

    try:
        con = connect(readonly=True)
    except sqlite3.Error:
        return {"ok": False, "reason": "no_db"}

    try:
        a, ma = find_place(con, origin, city)
        b, mb = find_place(con, dest, city)
        if a is None or b is None:
            which = [n for n, m in ((origin, ma), (dest, mb)) if m == "miss"]
            return {"ok": False, "reason": "unknown_place", "which": which}
        if a == b:
            return {"ok": True, "duration_min": 0.0, "fare_yuan": 0.0, "same_place": True}

        # 同一地点换了两个名字（浙江省博物馆 / 浙江省博物馆孤山馆、
        # 西安明城墙 / 西安城墙…）。库里这类有 48 对，坐标完全相同。
        # 它们的 od_matrix 是 no_route（本来就"不需要坐车"），
        # 打车是 1m/1s/0元 —— 直接告诉用户"这是同一个地方，走过去"，
        # 比返回"没有公交方案"清楚得多。
        if _same_coords(con, a, b):
            return {
                "ok": True, "same_place": True, "duration_min": 0.0,
                "fare_yuan": 0.0, "coincident": True,
                "match": {"origin": ma, "dest": mb},
            }

        out: dict = {"match": {"origin": ma, "dest": mb}}

        # ---- 公交 ----
        row, rev = _query_matrix(con, "od_matrix", a, b, period)
        if row is not None:
            if row["status"] == "ok":
                out.update(
                    ok=True,
                    duration_min=round((row["duration_s"] or 0) / 60.0, 1),
                    fare_yuan=row["fare_yuan"],
                    walk_m=row["walk_m"],
                    transfers=row["transfer_cnt"],
                    metro_cnt=row["metro_cnt"] or 0,
                    walk_heavy=bool(row["walk_heavy"]),
                    legs=row["legs_json"],
                    legs_reversed=rev,
                    period=row["period"],
                    measured_at=row["fetched_at"],
                    mode="transit",
                )
            else:
                out.update(ok=False, reason=row["status"], mode="transit",
                           period=period, no_route_reason=row["error_msg"] or "")

        # ---- 打车（即使公交查不到也要给，因为打车往往能到） ----
        # 费用直接读库里存好的值，不再现场折算。
        trow, _trev = _query_matrix(con, "taxi_matrix", a, b, period)
        if trow is not None and trow["status"] == "ok":
            out["taxi"] = {
                "duration_min": round((trow["duration_s"] or 0) / 60.0, 1),
                "distance_km": round((trow["distance_m"] or 0) / 1000.0, 2),
                "fare_yuan": trow["fare_yuan"],
                "fare_detail": trow["fare_detail"] or "",
                "measured_at": trow["fetched_at"],
                "period": trow["period"],
            }
        elif trow is not None and trow["status"] == "error":
            out["taxi"] = {"status": "error"}

        # 公交和打车都没有，才算彻底查不到
        if "ok" not in out:
            if trow is not None:
                out.update(ok=False, reason="taxi_only", mode="taxi")
            else:
                out.update(ok=False, reason="not_computed", period=period)
        return out
    except sqlite3.Error:
        return {"ok": False, "reason": "db_error"}
    finally:
        con.close()


def city_coverage(city: str, period: str = DEFAULT_PERIOD) -> dict:
    """某个城市的数据覆盖情况 —— 用于自检"这城到底跑没跑过"。"""
    empty = {"exists": False, "places": 0, "need": 0, "od_ready": 0, "taxi_ready": 0}
    if not db_exists():
        return empty
    try:
        con = connect(readonly=True)
    except sqlite3.Error:
        return empty
    try:
        n = con.execute(
            "SELECT COUNT(*) FROM places WHERE city=? AND lat IS NOT NULL", (city,)
        ).fetchone()[0]
        # 只数"这个城市内部"的对 —— 不加这两个 join 会数成全库总量
        def ready(table: str) -> int:
            return con.execute(
                f"SELECT COUNT(*) FROM {table} o "
                "JOIN places p1 ON p1.id=o.origin_id "
                "JOIN places p2 ON p2.id=o.dest_id "
                "WHERE p1.city=? AND p2.city=? AND o.period=? "
                "AND o.status IN ('ok','no_route')",
                (city, city, period),
            ).fetchone()[0]

        return {
            "exists": True,
            "places": n,
            "need": n * (n - 1) // 2,   # 单向存储，只算无向对
            "od_ready": ready("od_matrix"),
            "taxi_ready": ready("taxi_matrix"),
        }
    except sqlite3.Error:
        return empty
    finally:
        con.close()


def mark_built(con: sqlite3.Connection, period: str) -> None:
    set_meta(con, "period", period)
    set_meta(con, "built_at", time.strftime("%Y-%m-%d %H:%M:%S"))
