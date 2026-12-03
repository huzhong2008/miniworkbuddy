"""市内公共交通查表库 —— 离线、只读、不联网。

为什么要有这一层？
    travel_tools.estimate_transfer() 现在的耗时是硬编码的：
      同区 → 步行 12 分钟 / 地铁 (18 分钟, 3 元)
      跨区 → 地铁 (35 分钟, 5 元)
    spots.csv 里根本没有经纬度，只靠"区域"当距离代理，而 1766 条里
    **1112 条的"区域"都是"市区"** —— 等于全城景点互相之间都被判成同区，
    算出来的时间系统性偏乐观。

    real 数据从哪来？高德 v5 公交路径规划接口，一次算一对起终点，
    算完写进 SQLite，之后永远查本地，不再请求任何网络。

设计边界（很重要）：
  1. 本模块只读不写天量数据 —— 写库的是 scripts/build_od_matrix.py。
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

# 时段：公交车速随出发时刻剧烈变化，早高峰 8:00 和深夜 23:00 能差一倍，
# 深夜还可能直接无解。所以 OD 矩阵必须带 period 维度，不能"只算一次"。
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

-- 景点（地名）→ 坐标。unresolved 的行 lng/lat 为 NULL，表示地理编码失败，
-- 这些点不参与 OD 预计算，但留在表里以便人工复核。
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
    verified   INTEGER NOT NULL DEFAULT 0,   -- 人工确认过 = 1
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

-- OD 矩阵。status 三种：
--   ok       有方案
--   no_route 接口明确说"算不出公交方案"（偏远、无覆盖）—— 这是有效结论，必须缓存，
--            否则每次重跑都会重新请求这些必然失败的对，白白烧配额
--   error    网络/配额/参数错 —— 这类**应该重试**，与 no_route 严格区分
CREATE TABLE IF NOT EXISTS od_matrix (
    origin_id    INTEGER NOT NULL REFERENCES places(id),
    dest_id      INTEGER NOT NULL REFERENCES places(id),
    period       TEXT NOT NULL,
    status       TEXT NOT NULL,
    duration_s   INTEGER,               -- 总耗时（秒，已含候车与换乘步行）
    fare_yuan    REAL,                  -- 总票价（元，仅公共交通票款）
    walk_m       INTEGER,
    distance_m   INTEGER,
    transfer_cnt INTEGER,
    legs_json    TEXT,                  -- 换乘摘要
    alt_json     TEXT,                  -- 备选方案
    api          TEXT,
    fetched_at   TEXT,
    error_msg    TEXT,
    PRIMARY KEY (origin_id, dest_id, period)
);
CREATE INDEX IF NOT EXISTS ix_od_status ON od_matrix(period, status);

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
    con.commit()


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
        out = {
            "exists": True,
            "places": q("SELECT COUNT(*) FROM places"),
            "resolved": q("SELECT COUNT(*) FROM places WHERE lat IS NOT NULL"),
            "verified": q("SELECT COUNT(*) FROM places WHERE verified=1"),
            "od_ok": q("SELECT COUNT(*) FROM od_matrix WHERE status='ok'"),
            "od_no_route": q("SELECT COUNT(*) FROM od_matrix WHERE status='no_route'"),
            "od_error": q("SELECT COUNT(*) FROM od_matrix WHERE status='error'"),
            "fare_missing": q(
                "SELECT COUNT(*) FROM od_matrix WHERE status='ok' AND (fare_yuan IS NULL OR fare_yuan<=0)"
            ),
            "period": get_meta(con, "period", DEFAULT_PERIOD),
            "built_at": get_meta(con, "built_at", ""),
        }
        return out
    except sqlite3.Error:
        return empty
    finally:
        con.close()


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
    return None, "miss"


def lookup(
    origin: str,
    dest: str,
    city: str = "",
    period: str = DEFAULT_PERIOD,
) -> dict:
    """地名 → 真实市内公交耗时与票价。

    返回统一结构，失败也是结构而不是异常：
      {"ok": bool, "reason": str|None, duration_min, fare_yuan, ... }

    强调三样元数据，缺了它们这个数字半年后就无法解释：
      period      测的是哪个时段
      measured_at 数据是哪天取的
      approx      True 表示库里没有这一对、用反向结果近似（有向误差）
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

        sql = (
            "SELECT status,duration_s,fare_yuan,walk_m,transfer_cnt,legs_json,"
            "fetched_at,period FROM od_matrix WHERE origin_id=? AND dest_id=? AND period=?"
        )
        row = con.execute(sql, (a, b, period)).fetchone()
        approx = False
        if row is None:
            # 没算过正向 → 试试反向。公交有向，反向只是近似，必须标出来。
            row = con.execute(sql, (b, a, period)).fetchone()
            approx = True
        if row is None:
            return {"ok": False, "reason": "not_computed", "period": period}
        if row["status"] != "ok":
            return {"ok": False, "reason": row["status"], "period": period}

        minutes = (row["duration_s"] or 0) / 60.0
        return {
            "ok": True,
            "duration_min": round(minutes, 1),
            "fare_yuan": row["fare_yuan"],
            "walk_m": row["walk_m"],
            "transfers": row["transfer_cnt"],
            "legs": row["legs_json"],
            "period": row["period"],
            "measured_at": row["fetched_at"],
            "approx": approx,
            "match": {"origin": ma, "dest": mb},
        }
    except sqlite3.Error:
        return {"ok": False, "reason": "db_error"}
    finally:
        con.close()


def city_coverage(city: str, period: str = DEFAULT_PERIOD) -> dict:
    """某个城市的数据覆盖情况 —— 用于自检"这城到底跑没跑过"。"""
    if not db_exists():
        return {"exists": False, "places": 0, "pairs_ready": 0}
    try:
        con = connect(readonly=True)
    except sqlite3.Error:
        return {"exists": False, "places": 0, "pairs_ready": 0}
    try:
        n = con.execute(
            "SELECT COUNT(*) FROM places WHERE city=? AND lat IS NOT NULL", (city,)
        ).fetchone()[0]
        # 只数"这个城市内部"的对 —— 不加这两个 join 会数成全库总量
        done = con.execute(
            "SELECT COUNT(*) FROM od_matrix o "
            "JOIN places p1 ON p1.id=o.origin_id "
            "JOIN places p2 ON p2.id=o.dest_id "
            "WHERE p1.city=? AND p2.city=? AND o.period=? "
            "AND o.status IN ('ok','no_route')",
            (city, city, period),
        ).fetchone()[0]
        return {"exists": True, "places": n, "pairs_ready": done, "need": n * (n - 1)}
    except sqlite3.Error:
        return {"exists": False, "places": 0, "pairs_ready": 0}
    finally:
        con.close()


def mark_built(con: sqlite3.Connection, period: str) -> None:
    set_meta(con, "period", period)
    set_meta(con, "built_at", time.strftime("%Y-%m-%d %H:%M:%S"))
