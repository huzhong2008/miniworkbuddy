# -*- coding: utf-8 -*-
"""高德 Web 服务 API 的最小客户端 —— 只用来灌离线库，不在运行时调用。

为什么单独一个文件
------------------
预计算脚本（geocode_spots.py / build_od_matrix.py）需要联网，
但运行时（tools/transit_db.py 查询层）**不需要**。把联网代码隔离在这里，
查询路径就永远不会意外触发网络请求。

关于接口选择（这是整个方案里最容易搞错的地方）
--------------------------------------------
公交路径规划必须用 **v5（路径规划 2.0）**，不能用 v3：
  v3 /v3/direction/transit/integrated  跨城、票价、指定出发时间支持都很弱
  v5 /v5/direction/transit/integrated  返回 transits[].cost.duration + transit_fee
v5 的 city1/city2 是**城市 adcode**（如北京 010、杭州 0571），
不传会直接算不出公交方案。坐标系是 GCJ-02，不能混入 WGS-84。

配额现实（个人认证）
------------------
  公交路径规划 5000 次/日，QPS 3；月配额 15 万次。
  5000 次在 QPS 3 下 28 分钟就跑完了 —— 一天的配额半小时用尽，
  剩下 23.5 小时只能干等。所以别指望"跑快"，只能想办法"少跑"。
"""

from __future__ import annotations

import json
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request

TRANSIT_API = "https://restapi.amap.com/v5/direction/transit/integrated"
DRIVING_API = "https://restapi.amap.com/v5/direction/driving"
DISTANCE_API = "https://restapi.amap.com/v3/distance"
POI_API = "https://restapi.amap.com/v5/place/text"
GEO_API = "https://restapi.amap.com/v3/geocode/geo"

# 距离测量接口一次最多 100 个起点（公交模式只有 20 个）。
# 这是整个方案里最省配额的地方：打车数据用批量接口，
# 成本比逐对请求低两个数量级。
DISTANCE_BATCH = 100

# 个人认证 QPS 上限就是 3，超了会被限流。留一点余量。
DEFAULT_QPS = 2.5

# 这些错误码表示"配额/频率问题，应该稍后重试"，不写进库
RETRYABLE_INFO = {
    "CUQPS_HAS_EXCEEDED_THE_LIMIT",
    "DAILY_QUERY_OVER_LIMIT",
    "USERKEY_PLAT_NOMATCH",
    "SERVICE_NOT_AVAILABLE",
    "UNKNOWN_ERROR",
}


def get_key() -> str:
    """从环境变量读 Key；也接受项目根目录的 amap_key.txt。

    绝不硬编码 Key（泄露会被盗刷配额）。
    """
    key = (os.getenv("AMAP_KEY") or "").strip()
    if key:
        return key
    for name in ("amap_key.txt", ".amap_key"):
        p = _root() / name
        if p.exists():
            v = p.read_text(encoding="utf-8-sig").strip()
            if v:
                return v
    return ""


def _root():
    from pathlib import Path

    return Path(__file__).resolve().parent.parent


def have_key() -> bool:
    return bool(get_key())


class AmapError(RuntimeError):
    """接口返回 status != 1。retryable 决定要不要重试。"""

    def __init__(self, info: str, payload: dict | None = None):
        super().__init__(info)
        self.info = info
        self.retryable = info in RETRYABLE_INFO
        self.payload = payload or {}


def _get(url: str, params: dict, timeout: int = 12) -> dict:
    """发一次 GET，返回解析后的 JSON。重试由调用方决定。"""
    qs = urllib.parse.urlencode(params)
    req = urllib.request.Request(
        f"{url}?{qs}", headers={"User-Agent": "miniworkbuddy/1.0"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        raise AmapError(f"BAD_JSON: {raw[:120]}") from e


def _check(payload: dict) -> dict:
    if str(payload.get("status")) != "1":
        info = str(payload.get("info") or "UNKNOWN")
        raise AmapError(info, payload)
    return payload


def _call_with_retry(url: str, params: dict, retries: int = 3, timeout: int = 12) -> dict:
    """带退避的重试。只对可重试的错误码退避，参数错就直接抛。"""
    last: Exception | None = None
    for attempt in range(retries):
        try:
            return _check(_get(url, params, timeout=timeout))
        except AmapError as e:
            last = e
            if not e.retryable:
                raise
            if attempt < retries - 1:
                time.sleep((2 ** attempt) * 1.5 + random.uniform(0, 0.5))
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = AmapError(f"NETWORK: {e}")
            if attempt < retries - 1:
                time.sleep((2 ** attempt) * 1.5 + random.uniform(0, 0.5))
    raise last if last else AmapError("UNKNOWN")


# ---------------------------------------------------------------- 地名 → 坐标

def poi_search(keyword: str, city: str, key: str = "") -> dict | None:
    """POI 搜索 2.0。"望京SOHO""国贸三期"这类 POI 名最准。

    必须限定 region —— "人民广场""博物馆"全国几十个，不限定必然串。
    """
    key = key or get_key()
    p = {
        "key": key,
        "keywords": keyword,
        "region": city,
        "citylimit": "true",
        "page_size": 5,
        "show_fields": "business",
    }
    payload = _call_with_retry(POI_API, p)
    pois = payload.get("pois") or []
    if not pois:
        return None
    # POI 搜索已按相关度排序，取第一条
    first = pois[0]
    loc = str(first.get("location") or "")
    if "," not in loc:
        return None
    lng, lat = (float(x) for x in loc.split(",")[:2])
    return {
        "lng": lng,
        "lat": lat,
        "adcode": str(first.get("adcode") or ""),
        "geo_level": "POI",
        "geo_source": "amap_poi",
        "confidence": 0.8,
        "matched_name": first.get("name"),
        "raw": first,
    }


def geocode(address: str, city: str, key: str = "") -> dict | None:
    """地理编码 v3。对"XX路XX号"这类结构化地址更准。

    返回的 level 字段很关键：落到「区县」级别意味着坐标误差可能几公里，
    公交耗时会完全失真，必须挑出来人工复核。
    """
    key = key or get_key()
    p = {"key": key, "address": address, "city": city}
    payload = _call_with_retry(GEO_API, p)
    rows = payload.get("geocodes") or []
    if not rows:
        return None
    g = rows[0]
    loc = str(g.get("location") or "")
    if "," not in loc:
        return None
    lng, lat = (float(x) for x in loc.split(",")[:2])
    level = str(g.get("level") or "")
    return {
        "lng": lng,
        "lat": lat,
        "adcode": str(g.get("adcode") or ""),
        "geo_level": level,
        "geo_source": "amap_geocode",
        "confidence": 0.9 if level == "门牌号" else 0.5,
        "matched_name": g.get("formatted_address"),
        "raw": g,
    }


# 这些精度等级意味着坐标不可信，必须人工复核
LOW_PRECISION_LEVELS = {"区县", "省份", "乡镇", "城市", "开发区", "村庄"}


def resolve(name: str, city: str, key: str = "") -> dict | None:
    """地名 → 坐标。先 POI 搜，命中不了再地理编码，都失败返回 None。"""
    key = key or get_key()
    try:
        hit = poi_search(name, city, key)
        if hit:
            return hit
    except AmapError:
        pass
    try:
        return geocode(name, city, key)
    except AmapError:
        return None


# ---------------------------------------------------------------- 公交算路

def transit(origin: tuple[float, float], dest: tuple[float, float], citycode: str,
            period_date: str, period_time: str, key: str = "",
            strategy: int = 0, nightflag: int = 1, timeout: int = 15) -> dict:
    """算一对起终点。返回统一结构，失败也是结构。

    Args:
        origin/dest: (经度, 纬度)，GCJ-02
        citycode: 城市 adcode，如 "0571"。同城时 city1 和 city2 传同一个值。
        period_date/period_time: 必须传！不传就按"当前时刻"算，
            晚上 11 点查出来的可能全是"末班车已过"，数据毫无意义。
    """
    key = key or get_key()
    p = {
        "key": key,
        "origin": f"{origin[0]},{origin[1]}",
        "destination": f"{dest[0]},{dest[1]}",
        "city1": citycode,
        "city2": citycode,
        "strategy": strategy,
        "nightflag": nightflag,
        "date": period_date,
        "time": period_time,
        "show_fields": "cost",
    }
    try:
        payload = _call_with_retry(TRANSIT_API, p, timeout=timeout)
    except AmapError as e:
        return {"status": "error", "error": e.info, "retryable": e.retryable}

    route = payload.get("route") or {}
    transits = route.get("transits") or []
    if not transits:
        # 接口成功但没方案：偏远/无公交覆盖。这是**有效结论**，要缓存。
        return {"status": "no_route"}

    packed = [_pack(t) for t in transits]
    # 高德会在公交方案里塞「打车接驳」段（起点步行不到站、或终点在景区深处
    # 时，用 taxi 补齐）。这类方案的 transit_fee 含车费，实测 604/1740 对
    # 都是这样，票价能到 27~30 元 —— 当成公交票价存进库就是错的。
    # 所以只保留纯公交方案；一条都没有才算真的没有公交方案。
    pure = [p for p in packed if not p.get("has_taxi")]
    if not pure:
        return {"status": "no_route", "reason": "taxi_only_transit"}
    best = min(pure, key=lambda x: x["duration_s"] or 10 ** 9)
    out = dict(best)
    out["status"] = "ok"
    # 步行占比过高说明这不是一个实用的公交方案（高德会给远郊组合返回
    # "公交 + 步行十几公里"的方案）。数据留着，但标出来，别让下游当成正常选择。
    walk = out.get("walk_m") or 0
    dist = out.get("distance_m") or 0
    out["walk_heavy"] = walk > WALK_HEAVY_M or (dist and walk / dist > WALK_HEAVY_RATIO)
    # 备选也只用纯公交的
    out["alt_json"] = json.dumps(
        [p for p in pure if p is not best][:2], ensure_ascii=False)
    return out


# 高德的 bus 段里其实同时装着公交和地铁 —— 地铁线路名形如
# "地铁1号线(湘湖--萧山国际机场)"。只按 seg.rail 判断会漏掉全部地铁
# （实测杭州 1740 对方案里一段地铁都没识别出来）。
#
# 但**不能用子串匹配**：公交线路名里常带"(地铁A1口)"这种站名后缀，
# 例如 "7路(城站火车站(地铁A1口)--灵隐公交总站)" 是普通公交，
# 含"地铁"两个字不代表它是地铁。必须看线路名的**开头**。
METRO_PREFIXES = ("地铁", "轨道交通", "轻轨", "磁浮", "磁悬浮", "有轨电车", "APM")

# 步行超过这个量，方案实际上不可用：高德对远郊组合会返回
# "坐几站公交 + 再步行十几公里"的方案。实测杭州这类有 102 对（5.9%）。
WALK_HEAVY_M = 3000
WALK_HEAVY_RATIO = 0.35


def _is_metro(line_name: str) -> bool:
    """线路名是否以地铁/轨交开头。只认开头，不认包含。"""
    name = str(line_name or "").strip()
    return bool(name) and name.startswith(METRO_PREFIXES)


def _pack(t: dict) -> dict:
    """把一条 transit 方案压成一行。"""
    cost = t.get("cost") or {}
    duration = int(cost.get("duration") or 0)
    fee = cost.get("transit_fee")
    legs = []
    for seg in t.get("segments") or []:
        walk = seg.get("walking") or {}
        bus = seg.get("bus") or {}
        rail = seg.get("rail") or {}
        taxib = seg.get("taxi") or {}
        line = ""
        geton = getoff = ""
        kind = ""
        if bus:
            lines = bus.get("buslines") or []
            if lines:
                line = str(lines[0].get("name") or "")
                geton = str((lines[0].get("departure_stop") or {}).get("name") or "")
                getoff = str((lines[0].get("arrival_stop") or {}).get("name") or "")
            kind = "metro" if _is_metro(line) else "bus"
        elif rail:
            kind = "metro"
            line = str(rail.get("name") or "")
            geton = str((rail.get("departure_stop") or {}).get("name") or "")
            getoff = str((rail.get("arrival_stop") or {}).get("name") or "")
        elif taxib:
            kind = "taxi"
        else:
            kind = "walk"
        legs.append(
            {
                "kind": kind,
                "line": line,
                "geton": geton,
                "getoff": getoff,
                "walk_m": int(walk.get("distance") or 0)
                if isinstance(walk, dict)
                else 0,
            }
        )

    # 换乘次数 = 乘车段数 - 1（纯步行方案记为 0）
    rides = sum(1 for s in legs if s["kind"] in ("bus", "metro"))
    transfers = max(rides - 1, 0)
    metro_rides = sum(1 for s in legs if s["kind"] == "metro")
    has_taxi = any(s["kind"] == "taxi" for s in legs)
    return {
        "duration_s": duration,
        "fare_yuan": float(fee) if fee not in (None, "", []) else None,
        "walk_m": int(t.get("walking_distance") or 0),
        "distance_m": int(t.get("distance") or 0),
        "transfer_cnt": transfers,
        "metro_cnt": metro_rides,
        "has_taxi": has_taxi,
        "legs": legs,
    }


# ---------------------------------------------------------------- 打车（批量）

def distance_batch(
    origins: list[tuple[float, float]],
    destination: tuple[float, float],
    key: str = "",
    type_: int = 1,
    timeout: int = 20,
) -> dict[int, dict]:
    """一次算「多个起点 → 单个终点」的驾车距离与耗时。

    这是官方「距离测量」接口，type=1 表示驾车导航距离（会考虑路况）。
    返回 {起点序号(从0开始): {distance_m, duration_s}}，失败的点不出现在结果里。

    为什么用这个而不是逐对调驾车路径规划：
      一次能传 100 个起点。杭州 61 个景点算全矩阵，逐对要 1830 次，
      批量只要 61 次 —— 差 30 倍。全库 1766 个点差 45 倍。
    """
    key = key or get_key()
    if not origins:
        return {}
    chunk = origins[:DISTANCE_BATCH]
    if len(origins) > DISTANCE_BATCH:
        raise ValueError(f"一次最多 {DISTANCE_BATCH} 个起点，收到 {len(origins)}")

    p = {
        "key": key,
        "origins": "|".join(f"{o[0]:.6f},{o[1]:.6f}" for o in chunk),
        "destination": f"{destination[0]:.6f},{destination[1]:.6f}",
        "type": type_,
        "output": "JSON",
    }
    try:
        payload = _call_with_retry(DISTANCE_API, p, timeout=timeout)
    except AmapError:
        return {}

    out: dict[int, dict] = {}
    for item in payload.get("results") or []:
        # origin_id 从 1 开始编号，转成 0 基
        try:
            idx = int(item.get("origin_id")) - 1
        except (TypeError, ValueError):
            continue
        if idx < 0:
            continue
        try:
            dist = int(float(item.get("distance") or 0))
            dur = int(float(item.get("duration") or 0))
        except (TypeError, ValueError):
            continue
        # 接口会给"无路可达"的点返回 distance=0 或空，这种情况跳过
        if dist <= 0:
            continue
        out[idx] = {"distance_m": dist, "duration_s": dur}
    return out


# ---------------------------------------------------------------- 限流器

class RateLimiter:
    """令牌间隔限流。QPS 是硬上限，超了直接被限流，所以宁可慢一点。"""

    def __init__(self, qps: float = DEFAULT_QPS):
        self.interval = 1.0 / max(qps, 0.1)
        self._last = 0.0

    def wait(self) -> None:
        gap = time.time() - self._last
        if gap < self.interval:
            time.sleep(self.interval - gap + random.uniform(0, 0.05))
        self._last = time.time()
