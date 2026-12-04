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

# 高德 POI 搜索会"尽力"返回一个结果，哪怕完全不相关。实测：
#   查「银屏山森林公园」→ 返回「蜀山森林公园」
#   查「安徽东庵省级森林公园」→ 返回「蜀山森林公园」
#   查「合肥市文化馆」→ 返回「安徽博物院」
# 这类结果坐标完全错，而且不会报错。所以必须自己做相关度校验，
# 否则三个不同的山会被定位到同一个点（合肥实测就是这样，那一组
# 的公交方案 96% 步行过多）。
_NAME_STOP = set("省市县区镇乡村街道路号大院新旧老")

# 这些字在景区名里到处都是，重合了也说明不了是同一个地方。
# 反例：「银屏山森林公园」vs「蜀山森林公园」共用 山/森/林/公/园 5 个字，
# 按字算重合度能到 0.71，但这是两座完全不同的山（相距 40 公里）。
_NAME_GENERIC = set(
    "山森林公园湖河江岛寺庙塔楼阁殿堂馆院宫观园陵墓城古镇街村"
    "风景名胜区旅游景区国家省市县区镇乡村"
)


def _name_overlap(query: str, matched: str) -> float:
    """查询词与返回名的**实义词**重合度（0~1）。

    衡量的是"返回的名字是否包含了查询词里那些能区分地方的字"。
    比较的是集合，所以「银屏山森林公园」vs「银屏山」：
      q_all={银,屏,山,森,林,公,园}, m_all={银,屏,山}
      两边都有的通字={山}（森/林/公/园 只在查询词里出现，不该剔）
      q={银,屏,森,林,公,园}, m={银,屏}
      交集 2 / 分母 6 = 0.33

    分母用 q 的大小会让"名字越啰嗦分越低"，不公平。改成用
    「实义字 / 两边共同的实义字」衡量，并允许 m 是 q 的子集时给满分。
    """
    q_all = {c for c in str(query or "") if c.strip() and c not in _NAME_STOP}
    m_all = {c for c in str(matched or "") if c.strip() and c not in _NAME_STOP}
    if not q_all or not m_all:
        return 0.0

    # 先看"去通字"之后还有没有共同点
    def solid(s: set[str]) -> set[str]:
        return {c for c in s if c not in _NAME_GENERIC}

    common = q_all & m_all
    # 关键判断：返回名里的实义字有多少被查询词覆盖
    # 「银屏山」的实义字 {银,屏} 全在查询词里 → 覆盖 1.0
    m_solid = solid(m_all)
    if m_solid:
        covered = len(m_solid & q_all) / len(m_solid)
        # 同时要求覆盖的是查询词里"有区分度"的部分
        q_solid = solid(q_all)
        if q_solid:
            covered = max(covered, len(q_solid & m_all) / len(q_solid))
        return covered
    # 返回名全是通字（"博物馆""公园"），退回按字比
    return len(common) / len(q_all)


# 低于这个重合度就当没搜到。0.34 是实测调出来的：
#   「银屏山森林公园」vs「蜀山森林公园」→ 只共用"山森林公"，重合 0.43，
#   但这个结果明显是错的 —— 所以对「地名类」查询阈值要更严。
MIN_NAME_OVERLAP = 0.5


def poi_search(keyword: str, city: str, key: str = "", strict: bool = True) -> dict | None:
    """POI 搜索 2.0。"望京SOHO""国贸三期"这类 POI 名最准。

    必须限定 region —— "人民广场""博物馆"全国几十个，不限定必然串。

    strict=True 时会校验返回名与查询词的重合度，太低就当成未命中返回 None，
    交给上一层去试其它查询词或地理编码。宁可定位不到，也不要定位到错的地方 ——
    错坐标不会报错，只会让后面所有耗时数据都是错的。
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
    # POI 搜索已按相关度排序，逐条看，取第一条通过校验的
    for first in pois[:5]:
        loc = str(first.get("location") or "")
        if "," not in loc:
            continue
        name = str(first.get("name") or "")
        overlap = _name_overlap(keyword, name)
        if strict and overlap < MIN_NAME_OVERLAP:
            continue
        try:
            lng, lat = (float(x) for x in loc.split(",")[:2])
        except ValueError:
            continue
        return {
            "lng": lng,
            "lat": lat,
            "adcode": str(first.get("adcode") or ""),
            "geo_level": "POI",
            "geo_source": "amap_poi",
            "confidence": 0.8 if overlap >= 0.8 else 0.6,
            "matched_name": name,
            "overlap": round(overlap, 2),
            "raw": first,
        }
    return None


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
    """地名 → 坐标。先 POI 搜（严格校验），命中不了再地理编码，都失败返回 None。

    地理编码对景点名通常更不准（它擅长"XX路XX号"这种地址），
    而且经常给到"市""区县"级别 —— 那个坐标误差几公里，算出来的公交耗时
    完全失真。所以地理编码这条只接受比"市/区县"更细的结果。
    """
    key = key or get_key()
    try:
        hit = poi_search(name, city, key)
        if hit:
            return hit
    except AmapError:
        pass
    try:
        geo = geocode(name, city, key)
    except AmapError:
        return None
    if geo and geo.get("geo_level") in ("市", "省份", "国家"):
        # 落到市级说明只是把城市中心点给了我们，对景点毫无意义
        return None
    return geo


def resolve_in_city(name: str, city: str, city_center: tuple[float, float],
                    max_km: float = 60.0, key: str = "") -> dict | None:
    """带距离校验的定位：结果离城市中心太远就当成没找到。

    实测的坑：查「黑龙潭古建筑群」，poi_search 严格校验能过
    （名字重合度够），但返回的是云南华坪县的「黑龙潭」——
    离丽江 120 公里。同名的水库、山、寺庙在全国太常见，
    光看名字重合度挡不住，还得看它是不是在本市范围内。

    但这条校验会误伤**真的在远郊的景点**：昆明轿子雪山离市区 112km、
    青岛的一些县级市景区离市区 60km+，这些是真的。所以：
      · 名字重合度极高（>=0.9，基本是精确同名）时放宽距离限制
      · 只在"名字只是部分像"时才严格卡距离
    """
    hit = resolve(name, city, key)
    if not hit:
        return None
    d = haversine_km(hit["lng"], hit["lat"], city_center[0], city_center[1])
    # 精确同名 → 信任它，但给一个很宽的上限（直辖市/大市跨度能到 200km）
    if hit.get("overlap", 0) >= 0.9:
        return hit if d <= max_km * 3.5 else None
    return hit if d <= max_km else None


def haversine_km(lng1: float, lat1: float, lng2: float, lat2: float) -> float:
    """两点间大圆距离（公里）。"""
    import math

    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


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

    # 直线距离很近：走路比坐车快，不该推荐任何公交方案。
    # 实测上海老城隍庙→石库门 0.6km，高德只有 62 元的观光专线方案
    # （这一带没有普通公交），照存进库会给出荒谬的建议。
    straight = haversine_km(origin[0], origin[1], dest[0], dest[1])
    if straight <= WALK_INSTEAD_KM:
        return {"status": "no_route", "reason": "too_close", "straight_km": straight}

    best = _pick_best(pure)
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


# 票价明显偏高的阈值。市内公交/地铁通常几元钱，观光专线、机场大巴、
# 跨县班线能到几十上百。这些线路本身合法，但**不该在耗时几乎相同时
# 挤掉普通公交**：实测三亚蜈支洲岛→亚特兰蒂斯，选中了 138 元的观光
# 线，而同一份数据里 4 元普通公交只慢 3 分钟。
FARE_OUTLIER = 20.0
# 判定"耗时几乎相同"的容忍度：贵方案要比便宜方案快 25% 以上，
# 才值得为它多花钱。
FARE_SPEEDUP_REQUIRED = 0.75
# 为了省钱愿意多花的时间：便宜方案耗时的 1.4 倍以内都算可接受。
CHEAP_WINDOW = 1.4
# 但"多花时间省钱"这笔交易要真的划算。实测全库：放宽到 1.4 窗口能平均
# 省 2.4 元、却要多花 12 分钟 —— 对旅行者不划算。所以要求：
#   · 省下的钱 >= 5 元，且
#   · 每分钟多花的时间至少省回 0.5 元
MIN_FARE_SAVING = 5.0
MIN_SAVING_PER_MINUTE = 0.5

# 太近的距离不该推荐坐车。实测上海老城隍庙→石库门直线只 0.6 公里，
# 高德却给出两个 62 元的方案（都要坐"都市观光旅游1线"）——
# 因为这一带没有普通公交线路。走 10 分钟就到，没必要花 62 元。
WALK_INSTEAD_KM = 1.2


def _pick_best(pure: list[dict]) -> dict:
    """从纯公交方案里挑一条。不能只看耗时。

    只看 `min(duration_s)` 会选中观光专线/机场大巴，出现"40 分钟 60 元"
    这种明显不合理的推荐。但只按绝对票价阈值筛也不行 —— 有些线路全部候选
    都很贵（三亚出岛、跨县线路），绝对阈值会一个都留不下。

    所以用**相对比较**：
      1. 找出最便宜的方案（便宜档）
      2. 在"耗时不比它慢太多"的方案里取最快的
      3. 但如果某个更贵的方案能快 25% 以上，还是选快的

    「不比它慢太多」= 便宜方案耗时的 1.4 倍以内。
    这样既不会为省几块钱多坐一小时车，也不会推荐贵 30 倍的观光专线。
    """
    if len(pure) == 1:
        return pure[0]

    def dur(p):
        return p["duration_s"] or 10 ** 9

    def fare(p):
        # 没有票价的当作"未知"，不参与最便宜的比较，但不排除
        return p["fare_yuan"] if p.get("fare_yuan") is not None else None

    # 最快的方案
    fastest = min(pure, key=dur)
    # 最便宜的方案（只看有票价的）
    priced = [p for p in pure if fare(p) is not None]
    if not priced:
        return fastest
    cheapest = min(priced, key=lambda p: fare(p))

    # 如果最快的本来就是最便宜的，直接用它
    if fastest is cheapest:
        return fastest

    # 最快的比最便宜的贵：只有显著更快才值得
    if dur(fastest) <= dur(cheapest) * FARE_SPEEDUP_REQUIRED:
        return fastest

    # 否则在"不太慢"的方案里挑最便宜的
    limit = dur(cheapest) * CHEAP_WINDOW
    affordable = [p for p in priced if dur(p) <= limit]
    if not affordable:
        return cheapest
    candidate = min(affordable, key=lambda p: (fare(p), dur(p)))

    # 最后一道关：为了这个便宜方案多花的时间，得真的换回足够的钱。
    # 实测放宽到 1.4 窗口时，全库平均只省 2.4 元却要多花 12 分钟 ——
    # 那种情况不如直接给最快的方案。
    save = (fare(fastest) or 0) - (fare(candidate) or 0)
    extra_min = ((dur(candidate) - dur(fastest)) or 0) / 60.0
    if save < MIN_FARE_SAVING:
        return fastest
    if extra_min > 0 and save / extra_min < MIN_SAVING_PER_MINUTE:
        return fastest
    return candidate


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
