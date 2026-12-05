"""旅游规划工具集。

四个核心工具：
  search_spots       按城市/标签/预算筛景点        （读文件）
  compare_transport   出发地→目的地 多方式对比      （算数据）
  estimate_budget     汇总交通/住宿/餐饮/门票       （算数据）
  plan_itinerary      把景点分配到每一天            （核心算法）

所有工具的异常都会被 tools/registry.py 转成 "[错误] ..." 字符串回填给模型，
所以这里只管抛出清晰的异常信息即可。
"""

from __future__ import annotations

import csv
import json
import math
import re
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date as _date, datetime, timedelta
from functools import lru_cache
from pathlib import Path

from . import spot_traits
from .base import Tool

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
OUTPUT_DIR = ROOT / "output"

# ---------------------------------------------------------------- 排程时间常量
#
# 这些值决定了"一天几点开始、几点收工、什么时候算晚上"。
# 单独抽出来是因为**三处地方**都要用同一套口径：
#   plan_itinerary 的文字输出、晚间延长的门控、draw_timeline 画图。
# 以前只有画图里写死了一个 09:00，文字部分完全不提结束时间，
# 图和文字对不上也没人发现。
DAY_START_MIN = 9 * 60          # 每天 09:00 出发
EVENING_START_MIN = 18 * 60     # 18:00 之后算晚间（实测夜场普遍 18:00 起）
EVENING_CAP_MIN = 20 * 60       # 晚间最晚收在 20:00
# 18:00 之后只允许这两类景点——逛街和看夜景，不能是爬山或博物馆
EVENING_CATEGORIES = frozenset(spot_traits.EVENING_CATEGORIES)
SLOT_ORDER = spot_traits.SLOTS    # 上午 → 白天 → 午后 → 晚上

# ---- 吃饭 ----
#
# 早饭不占时间轴：用户默认 09:00 前自行解决，这条只写在输出里提示一句。
# 午饭/晚饭要真的占时间，否则"约 5 小时"里其实没算吃饭，
# 用户照着走会发现在外面多花了一个多小时。
#
# 窗口做成软约束：只在游标**恰好落进**窗口时插一顿，不做"必须 12:00 吃饭"的硬断言。
# 用户明确说过"吃饭时间可以灵活调整，不必十分严格"。
LUNCH_WINDOW = (11 * 60 + 30, 14 * 60)      # 11:30–14:00
DINNER_WINDOW = (17 * 60 + 30, 19 * 60 + 30)  # 17:30–19:30
MEAL_MINUTES = 75                            # 1~1.5 小时，取中值
BREAKFAST_NOTE = "早饭 09:00 前自行解决"

# 在某些地点吃饭时，不另插饭点，而是原地延长该景点的游览时长。
# 用户要求：晚饭时若正在景区/夜市/商业街，明确标注"在此解决"。
DINE_IN_CATEGORIES = frozenset({"商业街区", "夜景夜市"})

# ---- 下午补位 ----
#
# 实测 16 城 × 3 天，39% 的日子 15:00 前就结束了，窗口只用了 65%。
# 根因是每天景点数被硬卡在 3 个，下午再空也不加。
FILL_UNTIL_MIN = 17 * 60 + 30   # 结束早于 17:30 就继续补景点
FILL_EXTRA_SPOTS = 2            # 未显式限制时，比 PACE 默认值最多多排几个

# ---- 重体力日 ----
#
# 当天有「需要体力」的景点时，每次景点间转移后多留休息。
REST_EXTRA_MIN = 30

# ---- 交通时间窗 ----
STATION_TRANSFER_CSV = DATA / "station_transit.csv"
STATION_TRANSFER_DEFAULT = {"高铁": 45, "飞机": 60}   # 站点接驳兜底（分钟）
AIRPORT_BLOCK_OUT = (0, 12 * 60)        # 飞机：首日上午留空 00:00–12:00
AIRPORT_BLOCK_BACK = (13 * 60, 24 * 60)  # 飞机：末日 13:00 后留空

# 用户没填出发地时的默认值。
# 改这里一处即可，提示词、MockLLM、文档都要跟着对齐。
DEFAULT_ORIGIN = "北京"

# 铁路出发下限。用户要求「乘坐铁路旅行时火车出发时间不要早于早 7 点」——
# 实测上海→杭州有 20 趟 07:00 前发车（最早 04:08），不滤掉会排出"凌晨赶车"的行程。
MIN_RAIL_DEPART_MIN = 7 * 60

# 高铁人均单程 ≤ 此值就直接选高铁：便宜到这个程度，
# 没必要再为了省几十块去比价、或者去睡一晚火车。
CHEAP_HSR_MAX = 100


def _dump_json(name: str, payload: dict) -> None:
    """把结构化结果写进 output/，供界面侧栏读取（失败不影响主流程）。"""
    try:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        (OUTPUT_DIR / name).write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
    except Exception:
        pass


# ---------------------------------------------------------------- 通用工具函数

def _read_csv(name: str) -> list[dict]:
    path = DATA / name
    if not path.exists():
        raise FileNotFoundError(f"找不到数据文件 data/{name}")
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def _num(value, default: float = 0.0) -> float:
    # 模型可能传数字也可能传字符串，统一先转成 float
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value or "").strip().replace(",", "")
    if not text or text in ("?", "-", "待填"):
        return default
    try:
        return float(text)
    except ValueError:
        # 支持 "60-80" 这种区间，取中位数
        if "-" in text:
            left, _, right = text.partition("-")
            try:
                return (float(left) + float(right)) / 2
            except ValueError:
                return default
        return default


# ---------------------------------------------------------------- 门票状态解析
#
# 「门票」这一列现在可以表达五种状态，含义完全不同，不能混为一谈：
#
#   "0"            免费            -> 确定不用花钱
#   "30"           明确票价        -> 确定价格
#   "不开放"        不对外开放      -> 压根不是景点（私宅/机关/未开放文保单位）
#   "票价不明"      查不到/无公开价  -> 需要用户自己核实
#   "可能30/45"     多个来源说法不一 -> 给出候选，让用户自己判断
#   空字符串        未调研          -> 待补
#
# 为什么要分这么细：把「不开放」当景点排进行程是错的，
# 把「票价不明」当 0 元会让预算偏低，把「多价」硬选一个会掩盖不确定性。

PRICE_FREE = "免费"
PRICE_CLOSED = "不开放"
PRICE_UNKNOWN = "票价不明"
PRICE_AMBIGUOUS_PREFIX = "可能"


def _parse_price_cell(raw: str) -> dict:
    """解析门票单元格，返回结构化状态。

    返回：
      {"kind": "free"|"priced"|"closed"|"unknown"|"ambiguous"|"empty",
       "value": float|None,      # 可用于预算计算的金额（only priced/free）
       "text": str}              # 给人看的显示文本
    """
    text = str(raw or "").strip()

    if not text:
        return {"kind": "empty", "value": None, "text": "待查"}

    if text in (PRICE_FREE, "免费", "0元", "免票"):
        return {"kind": "free", "value": 0.0, "text": "免费"}

    if text in (PRICE_CLOSED, "不对外开放", "未开放", "已关闭"):
        return {"kind": "closed", "value": None, "text": "不开放"}

    if "不明" in text or "待查" in text or "未知" in text:
        return {"kind": "unknown", "value": None, "text": "票价不明"}

    # 多价：「可能30/45」或「可能70」或裸「30/45」
    if text.startswith(PRICE_AMBIGUOUS_PREFIX) or "/" in text:
        nums = re.findall(r"\d+(?:\.\d+)?", text)
        if nums:
            return {"kind": "ambiguous", "value": None,
                    "text": "可能" + "/".join(nums[:3])}
        return {"kind": "unknown", "value": None, "text": "票价不明"}

    # 纯数字（含小数，如 8.5）
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        v = float(text)
        if v == 0:
            return {"kind": "free", "value": 0.0, "text": "免费"}
        return {"kind": "priced", "value": v, "text": f"{v:g}元"}

    # 兜底：能抽出数字就当有价
    m = re.search(r"\d+(?:\.\d+)?", text)
    if m:
        v = float(m.group())
        return {"kind": "priced", "value": v, "text": f"{v:.0f}元"}

    return {"kind": "unknown", "value": None, "text": "票价不明"}


def haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """两点间直线距离（公里）。"""
    radius = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlambda / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


def _split_tags(text: str) -> list[str]:
    if not text:
        return []
    return [t.strip() for t in str(text).replace("|", ",").replace("、", ",").split(",") if t.strip()]


@lru_cache(maxsize=4096)
def _real_transfer_cached(city: str, name_a: str, name_b: str) -> tuple:
    """查离线交通库（带缓存）。返回可哈希的元组，查不到返回空元组。

    单独抽出来是为了能用 lru_cache —— 同一天行程里同一对景点会被反复问到
    （画图、算预算、渲染表格各来一次），没必要查三遍。
    """
    try:
        from . import transit_db

        res = transit_db.lookup(name_a, name_b, city=city)
    except Exception:
        # 库坏了、依赖缺失……都不该让行程规划挂掉
        return ()
    if not res:
        return ()

    taxi = res.get("taxi") or {}
    transit_ok = bool(res.get("ok"))
    taxi_ok = bool(taxi and taxi.get("duration_min") is not None)
    if not transit_ok and not taxi_ok:
        return ()

    return (
        res.get("period") or "",
        res.get("measured_at") or "",
        transit_ok,
        res.get("duration_min") or 0.0,
        res.get("fare_yuan"),
        res.get("transfers"),
        res.get("walk_m"),
        taxi.get("duration_min"),
        taxi.get("distance_km"),
        taxi.get("fare_yuan"),
        taxi.get("fare_detail") or "",
        taxi.get("measured_at") or "",
    )


def _real_transfer(a: dict, b: dict) -> dict | None:
    """两个景点之间的真实公交与打车数据。查不到返回 None（由调用方降级）。"""
    city = (a.get("城市") or b.get("城市") or "").strip()
    name_a = (a.get("名称") or "").strip()
    name_b = (b.get("名称") or "").strip()
    if not city or not name_a or not name_b:
        return None
    data = _real_transfer_cached(city, name_a, name_b)
    if not data:
        return None
    (period, measured_at, transit_ok, minutes, fare, transfers, walk_m,
     t_min, t_km, t_fare, t_detail, t_at) = data

    out: dict = {"period": period, "measured_at": measured_at}
    if transit_ok:
        out["transit"] = {
            "minutes": float(minutes),
            "fare": fare,
            "transfers": transfers,
            "measured_at": measured_at,
            "walk_m": walk_m,
        }
    if t_min is not None:
        out["taxi"] = {
            "minutes": float(t_min),
            "km": t_km,
            "fare": t_fare,
            "measured_at": t_at,
            "detail": t_detail,
        }
    return out if out.get("transit") or out.get("taxi") else None


def _legs_brief(legs_json, max_legs: int = 4, reversed_: bool = False) -> str:
    """把 legs 的 JSON 变成人能读的一句换乘说明。

    存进库的 legs_json 形如
      [{"kind":"metro","line":"地铁1号线(...)","geton":"龙翔桥","getoff":"武林广场"}]
    直接把它抛给用户就是一堆 JSON —— 实测很难看，所以在这里转成
      「地铁1号线 龙翔桥→武林广场 → 地铁3号线 武林广场→西溪湿地南」
    步行段不单列（总步行距离已经在外面报过了）。

    reversed_=True 时把顺序和上下车站都倒过来。单向存储下查反方向会读到
    同一条记录，不倒过来就会出现"查大雁塔→兵马俑，路线写兵马俑→大雁塔"。
    """
    if not legs_json:
        return ""
    try:
        legs = json.loads(legs_json) if isinstance(legs_json, str) else legs_json
    except (ValueError, TypeError):
        return ""
    if not isinstance(legs, list):
        return ""

    rides = []
    for leg in legs:
        if not isinstance(leg, dict):
            continue
        kind = leg.get("kind")
        if kind not in ("bus", "metro", "rail"):
            continue
        line = str(leg.get("line") or "").strip()
        got = str(leg.get("geton") or "").strip()
        off = str(leg.get("getoff") or "").strip()
        if reversed_:
            got, off = off, got
        rides.append((kind, line, got, off))
    if reversed_:
        rides.reverse()

    parts = []
    for kind, line, got, off in rides:
        # 线路名常带括号补充说明，例如 "地铁1号线(湘湖--萧山国际机场)"，显示时截掉
        short = line.split("(")[0].split("（")[0].strip() or line
        # 高德有时把地铁线路名写成公交线路名（"7路(...地铁A1口...)"），
        # kind 已由线路名判定过，这里补一个明确的方式标识，别让人当成公交。
        # 已经是"地铁X号线""轨道交通X号线"的不要重复加前缀。
        if kind in ("metro", "rail") and not short.startswith(
            ("地铁", "轨道交通", "轻轨", "磁浮", "有轨电车", "APM")
        ):
            short = f"地铁·{short}"
        if got and off:
            parts.append(f"{short} {got}→{off}")
        elif short:
            parts.append(short)
        if len(parts) >= max_legs:
            break
    return " → ".join(parts)


def taxi_of(t: dict, default_min: int, default_cost: int) -> tuple[int, int]:
    """安全取打车 (分钟, 元)。

    真实数据可能只有时长没有费用（该城没配计价表），也可能整条缺失。
    这里统一兜底，避免调用方到处写 None 判断，也避免 None 参与算术。
    """
    pair = t.get("taxi") or ()
    minutes = pair[0] if len(pair) > 0 else None
    cost = pair[1] if len(pair) > 1 else None
    return (
        int(minutes) if minutes not in (None, "") else default_min,
        int(cost) if cost not in (None, "") else default_cost,
    )


def estimate_transfer(a: dict, b: dict) -> dict:
    """估算两个景点之间的交通方式、耗时与费用。

    优先查 data/transit_od.db 里的**真实数据**（高德算一次、离线查表）：
      公交/地铁 → 真实时长、票价、换乘次数
      打车      → 真实行驶距离与耗时，费用按城市计价表折算
    查不到才退回按「区域」判断的启发式估算。

    为什么以前是启发式：spots.csv 原本没有经纬度，只能用"是否同区"当距离代理。
    但这个代理很糟 —— 1766 条里 1112 条的「区域」都是笼统的"市区"，
    等于全城景点互相之间都被判成"同区"，转移时间系统性偏乐观。

    返回结构保持稳定（walk / metro / taxi 三档都在），额外字段：
      source  "real" 真实数据 / "heuristic" 估算
      real    真实明细，估算时为 None
    """
    real = _real_transfer(a, b)
    same_area = a["区域"].strip() == b["区域"].strip()

    if real:
        tr = real.get("transit") or {}
        tx = real.get("taxi") or {}
        note_bits = []
        if tr:
            note_bits.append(f"公交约 {tr['minutes']:.0f} 分钟")
            if tr.get("fare") is not None:
                note_bits.append(f"{tr['fare']:.1f} 元")
            note_bits.append(f"换乘 {tr['transfers']} 次" if tr.get("transfers") else "直达")
        if tx.get("fare") is not None:
            note_bits.append(f"打车约 {tx['minutes']:.0f} 分钟 {tx['fare']:.0f} 元")
        elif tx:
            note_bits.append(f"打车约 {tx['minutes']:.0f} 分钟（{tx.get('km') or 0:.1f} 公里）")

        walked = 12 if same_area and (not tr or tr["minutes"] <= 20) else None
        metro_min = round(tr["minutes"]) if tr else None
        metro_fare = tr.get("fare") if tr else None
        taxi_min = round(tx["minutes"]) if tx else None
        taxi_fee = round(tx["fare"]) if tx.get("fare") is not None else None

        return {
            "same_area": same_area,
            "walk": walked,
            "metro": (metro_min, metro_fare if metro_fare is not None else 0),
            "taxi": (taxi_min, taxi_fee),
            "note": "，".join(note_bits) if note_bits else "有真实数据",
            "source": "real",
            "real": real,
        }

    # 降级：启发式估算（库里没有这一对，或库还没建）
    if same_area:
        return {
            "same_area": True,
            "walk": 12,
            "metro": (18, 3),
            "taxi": (10, 15),
            "note": "同区，步行可达或短途打车",
            "source": "heuristic",
            "real": None,
        }
    return {
        "same_area": False,
        "walk": None,
        "metro": (35, 5),
        "taxi": (25, 35),
        "note": "跨区，建议地铁或打车",
        "source": "heuristic",
        "real": None,
    }


def _food_rows(city: str) -> list[dict]:
    """读取某城市的美食数据（可选文件，缺失时返回空列表）。"""
    try:
        rows = _read_csv("foods.csv")
    except FileNotFoundError:
        return []
    result = []
    for r in rows:
        if r["城市"].strip() != city.strip():
            continue
        r["_人均"] = _num(r.get("人均"), 0)
        r["_区域"] = (r.get("区域") or "").strip()
        result.append(r)
    return result


def _notes_map() -> dict[str, str]:
    """景点名称 -> 一句话亮点（来自 data/spots_notes.csv，可选文件）。"""
    try:
        rows = _read_csv("spots_notes.csv")
    except FileNotFoundError:
        return {}
    return {r["名称"].strip(): (r.get("亮点") or "").strip() for r in rows if r.get("名称")}


def estimate_route(origin: str, destination: str) -> dict:
    """估算两城之间的里程与高铁参考价（供自检工具复核用）。

    返回 {"km": 实际里程估算, "price": 高铁人均单程, "minutes": 高铁时长}
    """
    cities = {r["城市"].strip(): r for r in _read_csv("cities.csv")}
    rates = {r["方式"].strip(): r for r in _read_csv("transport_rates.csv")}
    routes = _read_csv("routes.csv")

    for name in (origin, destination):
        if name.strip() not in cities:
            raise ValueError(f"没有城市「{name}」的坐标数据")

    o, d = cities[origin.strip()], cities[destination.strip()]
    straight = haversine(float(o["纬度"]), float(o["经度"]), float(d["纬度"]), float(d["经度"]))
    km = straight * 1.2

    row = rates.get("高铁G")
    g_rate = _num(row["单价元每公里"]) if row else 0.45
    g_fixed = _num(row["固定费"]) if row else 0.0
    price = round((g_rate * km + g_fixed) / 5) * 5
    minutes = km / 200 * 60

    for r in routes:
        if (r["出发"].strip() == origin.strip()
                and r["到达"].strip() == destination.strip()
                and r["方式"].strip() == "高铁"):
            price = _num(r["参考价"], price)
            minutes = _num(r["参考时长"], minutes)
            break

    return {"km": km, "price": price, "minutes": minutes}


def estimate_route_span(origin: str, destination: str) -> dict:
    """估算两城之间的「人均单程合理区间」，供自检工具复核用。

    为什么要区间而不是单值：加入普速火车后，同一线路的票价跨度很大
    （实测上海→北京：高铁 553、普速硬卧 296、硬座 152）。
    只拿高铁价当基准会把合法的普速方案判成"算错"。

    下限 = 普通列车（硬座）里程价
    上限 = 高铁估算价与飞机估算价取大者
    返回 {"km", "low_price", "high_price", "price"(高铁参考), "minutes"}
    """
    cities = {r["城市"].strip(): r for r in _read_csv("cities.csv")}
    rates = {r["方式"].strip(): r for r in _read_csv("transport_rates.csv")}

    for name in (origin, destination):
        if name.strip() not in cities:
            raise ValueError(f"没有城市「{name}」的坐标数据")

    o, d = cities[origin.strip()], cities[destination.strip()]
    straight = haversine(float(o["纬度"]), float(o["经度"]), float(d["纬度"]), float(d["经度"]))
    km = straight * 1.2

    def unit(name: str) -> tuple[float, float]:
        row = rates.get(name)
        if not row:
            return 0.0, 0.0
        return _num(row["单价元每公里"]), _num(row["固定费"])

    hs_rate, hs_fixed = unit("高铁G")
    slow_rate, slow_fixed = unit("普通列车")
    plane_rate, plane_fixed = unit("飞机")

    high_speed = round((hs_rate * km + hs_fixed) / 5) * 5
    slow = round((slow_rate * km + slow_fixed) / 5) * 5
    plane = round((plane_rate * km + plane_fixed) / 10) * 10

    base = estimate_route(origin, destination)   # 复用其中的 routes.csv 校准

    # 下限要放宽：线性「里程 × 单价」会高估真实的硬座票价
    # （实测上海→杭州硬座 23.5 元，模型按 0.15 元/km 算出 30 元；
    #   上海→北京硬座 152.5 元，模型算出 190 元）。
    # verify_plan 的目的是抓「把单程当往返」这类 2 倍级错误，
    # 不是做精确核算，所以宁可给宽一点的区间，避免把所有普速方案都判成算错。
    low_price = min(slow * 0.6, base["price"] * 0.25)

    return {
        "km": km,
        "low_price": low_price,
        "high_price": max(base["price"], plane),
        "price": base["price"],
        "minutes": base["minutes"],
    }


# ---------------------------------------------------------------- 12306 实时票价
#
# 设计原则与 weather_tools 一致：联网失败绝不中断流程。
# 查不到就用 estimate_route() 的估算兜底，并在输出里说明为什么用了估算。
#
# 数据来源：12306 公开查询接口（无需登录、无需 API key）
#   接口返回「分」，如 ze_price="00870" 表示二等座 87 元，所以要除以 10。
#   预售期 14 天，超出范围接口返回空数组。

RAIL_API = "https://kyfw.12306.cn/otn/leftTicketPrice/queryAllPublicPrice"

# 「执行票价」接口：按 train_no 查单趟车，返回的是**实际支付价**（含折扣），
# 而上面的 queryAllPublicPrice 返回的是**公布票价**（折扣前的上限价）。
# 两者差别很大，见 _apply_exec_price() 的说明。
RAIL_EXEC_API = "https://kyfw.12306.cn/otn/leftTicketPrice/query"

RAIL_TIMEOUT = 8
RAIL_PRESALE_DAYS = 14

# 座席中文名 -> 接口字段名
SEAT_FIELDS = {
    "商务座": "swz_price",
    "一等座": "zy_price",
    "二等座": "ze_price",
    "软卧": "rw_price",
    "硬卧": "yw_price",
    "硬座": "yz_price",
}

RAIL_CACHE_DIR = OUTPUT_DIR / "cache"
RAIL_CACHE_TTL = 6 * 3600  # 票价 6 小时内不重复查

# 接口重试：实测 12306 会间歇性返回空数组（同一条查询连续三次里有一次全是 0 趟），
# 这不是"该线路没车"，而是接口抖动。不重试会把有车误判成无车。
RAIL_RETRY = 3
RAIL_RETRY_SLEEP = 0.6

# 站对之间的查询间隔。上海(4站) × 北京(8站) = 32 次请求，
# 太快会被 12306 限流，这里留一点时间。
RAIL_STATION_SLEEP = 0.1

# 站对遍历的上限：防止展开时组合爆炸
RAIL_MAX_STATION_PAIRS = 60

# 城市码结果少于这个数就展开站遍历（偏远线路容易被漏光）
RAIL_EXPAND_BELOW = 5

# 城市 -> 城内主要车站。目的：城市码查不到的车站，用站码补查。
#
# 为什么需要：12306 的「城市」划分比行政区更细。
# 实测（2026-12-01 全量扫描 53 城）36 城有漏查，共漏 1460 趟车次：
#   苏州城市码 SZH 只覆盖 苏州/苏州北/苏州园区/苏州新区/太仓/常熟/张家港/盛泽 等 10 站，
#   不含昆山（昆山南单独查有 142 趟）——昆山虽属苏州，但站码不在 SZH 里。
#   北京 65 站里 35 站不在 BJP 结果中（北京西、清河、北京北、大兴机场…）。
#
# 选取原则（按用户要求）：
#   · 大城市只收枢纽站与主要站，忽略小站（上海忽略上海西、练塘、安亭等）
#   · 小城市收齐主要站（张家界收 张家界站 + 张家界西站）
#   · 只收「实测量有车次漏失」的站，避免无谓请求
#
# 数据来源：上表由 _tools/scan_station_gaps.py 实测生成，见 gaps 字段。
STATION_CODES: dict[str, list[tuple[str, str]]] = {
    "三亚": [("三亚", "SEQ")],
    "上海": [("上海", "SHH"), ("上海虹桥", "AOH"), ("上海南", "SNH"), ("上海松江", "IMH")],
    "东莞": [("东莞", "RTQ"), ("东莞南", "DNA")],
    "中山": [("中山", "ZSQ"), ("中山北", "ZGQ")],
    "丽江": [("丽江", "LHM")],
    "乌鲁木齐": [("乌鲁木齐", "WAR"), ("乌鲁木齐南", "WMR")],
    "佛山": [("佛山", "FSQ"), ("佛山西", "FOQ")],
    "兰州": [("兰州", "LZJ"), ("兰州西", "LAJ")],
    "北京": [("北京", "BJP"), ("北京南", "VNP"), ("北京西", "BXP"), ("北京丰台", "FTP"), ("北京北", "VAP"), ("北京朝阳", "IFP"), ("北京大兴", "IPP"), ("清河", "QIP")],
    "南京": [("南京", "NJH"), ("南京南", "NKH")],
    "南宁": [("南宁", "NNZ"), ("南宁东", "NFZ")],
    "南昌": [("南昌", "NCG"), ("南昌西", "NXG")],
    "厦门": [("厦门", "XMS"), ("厦门北", "XKS")],
    "合肥": [("合肥", "HFH"), ("合肥南", "ENH")],
    "呼和浩特": [("呼和浩特", "HHC"), ("呼和浩特东", "NDC")],
    "哈尔滨": [("哈尔滨", "HBB"), ("哈尔滨西", "VAB"), ("哈尔滨东", "VBB")],
    "嘉兴": [("嘉兴", "JXH"), ("嘉兴南", "EPH")],
    "大连": [("大连", "DLT"), ("大连北", "DFT")],
    "天津": [("天津", "TJP"), ("天津西", "TXP"), ("天津南", "TIP")],
    "太原": [("太原", "TYV"), ("太原南", "TNV")],
    "宁波": [("宁波", "NGH")],
    "常州": [("常州", "CZH"), ("常州北", "ESH")],
    "广州": [("广州", "GZQ"), ("广州南", "IZQ"), ("广州东", "GGQ"), ("广州北", "GBQ"), ("广州白云", "GBA")],
    "开封": [("开封", "KFF"), ("开封北", "KBF")],
    "张家界": [("张家界", "DIQ"), ("张家界西", "JXA")],
    "徐州": [("徐州", "XCH"), ("徐州东", "UUH")],
    "惠州": [("惠州", "HCQ"), ("惠州南", "KNA")],
    "成都": [("成都", "CDW"), ("成都东", "ICW"), ("成都南", "CNW"), ("成都西", "CMW")],
    "扬州": [("扬州", "YLH"), ("扬州东", "YDU")],
    "拉萨": [("拉萨", "LSO")],
    "敦煌": [("敦煌", "DHJ")],
    "无锡": [("无锡", "WXH"), ("无锡东", "WGH")],
    "昆明": [("昆明", "KMM"), ("昆明南", "KOM")],
    "杭州": [("杭州", "HZH"), ("杭州东", "HGH"), ("杭州西", "HVU"), ("杭州南", "XHH")],
    "桂林": [("桂林", "GLZ"), ("桂林北", "GBZ"), ("桂林西", "GEZ")],
    "武汉": [("武汉", "WHN"), ("汉口", "HKN"), ("武昌", "WCN"), ("武汉东", "LFN")],
    "沈阳": [("沈阳", "SYT"), ("沈阳北", "SBT"), ("沈阳南", "SOT")],
    "泉州": [("泉州", "QYS"), ("泉州东", "QRS")],
    "洛阳": [("洛阳", "LYF"), ("洛阳龙门", "LLF")],
    "济南": [("济南", "JNK"), ("济南西", "JGK"), ("济南东", "MDK")],
    "海口": [("海口", "VUQ"), ("海口东", "HMQ")],
    "深圳": [("深圳", "SZQ"), ("深圳北", "IOQ")],
    "温州": [("温州", "RZH"), ("温州南", "VRH")],
    "石家庄": [("石家庄", "SJP"), ("石家庄北", "VVP")],
    "福州": [("福州", "FZS"), ("福州南", "FYS")],
    "绍兴": [("绍兴", "SOH"), ("绍兴北", "SLH"), ("绍兴东", "SSH")],
    "苏州": [("苏州", "SZH"), ("苏州北", "OHH")],
    "西宁": [("西宁", "XNO")],
    "西安": [("西安", "XAY"), ("西安北", "EAY")],
    "郑州": [("郑州", "ZZF"), ("郑州东", "ZAF")],
    "重庆": [("重庆", "CQW"), ("重庆北", "CUW"), ("重庆西", "CXW")],
    "银川": [("银川", "YIJ")],
    "长春": [("长春", "CCT"), ("长春西", "CRT")],
    "长沙": [("长沙", "CSQ"), ("长沙南", "CWQ"), ("长沙西", "RXQ")],
    "青岛": [("青岛", "QDK"), ("青岛北", "QHK"), ("青岛西", "QUK")],
}

def _rail_station_code(city: str) -> str:
    """城市名 -> 12306 车站码。查 cities.csv 的「车站码」列。"""
    name = str(city or "").strip()
    for r in _read_csv("cities.csv"):
        if r["城市"].strip() == name:
            code = (r.get("车站码") or "").strip()
            if not code:
                raise ValueError(f"城市「{name}」缺少车站码，请补 data/cities.csv")
            return code
    cities = [r["城市"].strip() for r in _read_csv("cities.csv")]
    raise ValueError(f"没有城市「{name}」的车站数据。目前支持：{', '.join(cities)}")


def city_stations(city: str) -> list[tuple[str, str]]:
    """城市 -> 城内要遍历的 [(站名, 站码)]。

    没在 STATION_CODES 里登记的城市，退回 cities.csv 的城市码（单站）。
    """
    name = str(city or "").strip()
    registered = STATION_CODES.get(name)
    if registered:
        return list(registered)
    try:
        return [(_rail_station_code(name), _rail_station_code(name))]
    except ValueError:
        return []


def _rail_fetch_retry(origin_code: str, dest_code: str, train_date: str) -> list[dict]:
    """带重试的查询。

    为什么必须重试：实测 12306 会间歇性返回空数组 ——
    同一条 南京->上海 连查三次，第 2 次返回 0 趟（实际有 330 趟）。
    不重试就会把「有车」误判成「无车」，进而错误地给人安排中转。
    """
    last_exc = None
    for attempt in range(RAIL_RETRY):
        try:
            rows = _rail_fetch(origin_code, dest_code, train_date)
            if rows:
                return rows
            # 空结果也要重试：可能是接口抖动，不是真的没车
            if attempt < RAIL_RETRY - 1:
                time.sleep(RAIL_RETRY_SLEEP * (attempt + 1))
        except Exception as exc:
            last_exc = exc
            if attempt < RAIL_RETRY - 1:
                time.sleep(RAIL_RETRY_SLEEP * (attempt + 1))
    if last_exc is not None:
        raise last_exc
    return []


def _rail_fetch_stations(origin: str, destination: str, train_date: str) -> tuple[list[dict], list[str], list[str]]:
    """查两城之间的车次：城市码打底，不足才展开站遍历。

    为什么要分两层：
      12306 的城市码本身已覆盖城内主要站（苏州 SZH 就含
      太仓/常熟/张家港/苏州园区/苏州新区），所以先用城市码查一次，
      绝大多数线路一次就够，不用发几十个请求。
      实测城市码漏的是远郊/县级站（如北京西、北京北、杭州南等），
      只有城市码结果异常少时才需要补查。

    判定「不足」的三条（任一成立就展开）：
      1. 城市码返回 0 趟（可能真的无直达，也可能漏）
      2. 结果少于 RAIL_EXPAND_BELOW 趟（偏远线路容易被漏光）
      3. 两城站表里存在「城市码不覆盖」的站

    返回 (合并后的车次, 实际查到车的出发站名, 到达站名)
    """
    o_code = _rail_station_code(origin)
    d_code = _rail_station_code(destination)

    # ① 城市码打底
    try:
        base_rows = _rail_fetch_retry(o_code, d_code, train_date)
    except Exception:
        base_rows = []

    covered_o = set(r.get("from_station_name") for r in base_rows if r.get("from_station_name"))
    covered_d = set(r.get("to_station_name") for r in base_rows if r.get("to_station_name"))

    merged: dict[tuple, dict] = {}
    for r in base_rows:
        key = (r.get("train_no"), r.get("start_time"))
        merged[key] = r

    # ② 判断是否需要展开
    o_stations = city_stations(origin)
    d_stations = city_stations(destination)

    # 站表里城市码不覆盖的站（这些才是真正需要补的）
    extra_o = [(n, c) for n, c in o_stations if n != origin and n not in covered_o]
    extra_d = [(n, c) for n, c in d_stations if n != destination and n not in covered_d]

    need_expand = (
        not base_rows
        or len(base_rows) < RAIL_EXPAND_BELOW
        or bool(extra_o) or bool(extra_d)
    )

    used_o = sorted(covered_o)
    used_d = sorted(covered_d)

    if not need_expand:
        return list(merged.values()), used_o, used_d

    # ③ 展开：只补查「城市码不覆盖」的站，不重复查已覆盖的
    # 出发侧补查：extra_o × (城市码到达 + extra_d)
    # 到达侧补查：(城市码出发 + extra_o) × extra_d
    pairs: list[tuple[str, str, str, str]] = []
    dest_codes = [(d_code, destination)] + [(c, n) for n, c in extra_d]
    for oname, ocode in extra_o:
        for dcode, dname in dest_codes:
            pairs.append((oname, ocode, dname, dcode))

    src_codes = [(o_code, origin)] + [(c, n) for n, c in extra_o]
    for dname, dcode in extra_d:
        for ocode, oname in src_codes:
            if ocode == o_code:
                continue   # 城市码 × 额外到达站已在上面覆盖过一部分，这里只补新的
            pairs.append((oname, ocode, dname, dcode))

    # 去重 + 限量
    seen_pairs = set()
    unique_pairs = []
    for p in pairs:
        if p[0] == p[2]:
            continue
        k = (p[1], p[3])
        if k in seen_pairs:
            continue
        seen_pairs.add(k)
        unique_pairs.append(p)
    unique_pairs = unique_pairs[:RAIL_MAX_STATION_PAIRS]

    for oname, ocode, dname, dcode in unique_pairs:
        try:
            rows = _rail_fetch_retry(ocode, dcode, train_date)
        except Exception:
            continue
        if rows:
            if oname not in used_o:
                used_o.append(oname)
            if dname not in used_d:
                used_d.append(dname)
        for r in rows:
            key = (r.get("train_no"), r.get("start_time"))
            if key not in merged:
                merged[key] = r
        time.sleep(RAIL_STATION_SLEEP)

    return list(merged.values()), sorted(used_o), sorted(used_d)


def _rail_cache_path(origin_code: str, dest_code: str, train_date: str) -> Path:
    return RAIL_CACHE_DIR / f"rail_{origin_code}_{dest_code}_{train_date}.json"


def _rail_read_cache(path: Path) -> dict | None:
    try:
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if time.time() - float(data.get("fetched_at", 0)) > RAIL_CACHE_TTL:
            return None
        return data
    except Exception:
        return None


def _rail_write_cache(path: Path, rows: list[dict],
                      stations: dict | None = None) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # 不缓存 _exec_prices：那是「执行票价」，会随折扣实时变化，
        # 缓存 6 小时再拿出来用就成了过期价。每次查询现场补（见 _enrich_exec_price）。
        cleaned = [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows]
        payload = {"fetched_at": time.time(), "rows": cleaned}
        if stations:
            payload["stations"] = stations
        path.write_text(json.dumps(payload, ensure_ascii=False),
                        encoding="utf-8")
    except Exception:
        pass


def _rail_fetch(origin_code: str, dest_code: str, train_date: str) -> list[dict]:
    """请求 12306，返回原始车次列表（未加工）。失败抛异常，由调用方降级。"""
    params = urllib.parse.urlencode({
        "leftTicketDTO.train_date": train_date,
        "leftTicketDTO.from_station": origin_code,
        "leftTicketDTO.to_station": dest_code,
        "purpose_codes": "ADULT",
    })
    request = urllib.request.Request(
        f"{RAIL_API}?{params}",
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            "Referer": "https://kyfw.12306.cn/otn/leftTicket/init",
        },
    )
    with urllib.request.urlopen(request, timeout=RAIL_TIMEOUT) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    if not payload.get("status") or "data" not in payload:
        raise RuntimeError("12306 返回状态异常")
    return [item["queryLeftNewDTO"] for item in (payload.get("data") or [])]


def _parse_seat_prices(row: dict) -> dict[str, float]:
    """把一行车次的所有座席价转成 {中文名: 元}，缺失的座席不出现。

    优先用「执行票价」（row["_exec_prices"]，实际支付价，含折扣）；
    没有时退回接口原始字段（那是**公布票价**，是折扣前的上限价，会偏高）。
    见 _enrich_exec_price() 的说明。
    """
    exec_prices = row.get("_exec_prices")
    source = exec_prices if isinstance(exec_prices, dict) and exec_prices else row

    prices: dict[str, float] = {}
    for seat_name, field in SEAT_FIELDS.items():
        if source is exec_prices:
            value = exec_prices.get(seat_name) or 0
            if value > 0:
                prices[seat_name] = float(value)
            continue
        raw = str(row.get(field) or "").strip()
        if not raw or not raw.isdigit():
            continue
        value = int(raw) / 10.0   # 接口单位是「角」的十倍写法，除以 10 得元
        if value > 0:
            prices[seat_name] = value
    return prices


def _lishi_to_minutes(lishi) -> float | None:
    """把 12306 的历时字符串 "01:42" 转成分钟数。格式不对返回 None。"""
    text = str(lishi or "").strip()
    if ":" not in text:
        return None
    try:
        hours, _, minutes = text.partition(":")
        return int(hours) * 60 + int(minutes)
    except ValueError:
        return None


def _fetch_exec_prices(train_no: str, origin_code: str, dest_code: str,
                       train_date: str) -> dict[str, float]:
    """查单趟车的**执行票价**（实际支付价，含折扣）。失败返回 {}。

    为什么需要这个函数 —— 这是本项目最隐蔽的一个 bug：
      queryAllPublicPrice（我们原来用的）返回的是「公布票价」，
      那是折扣前的基准价、也是执行票价的上限；
      12306 页面上给用户看的是「执行票价」，会在此基础上打折。

      实测 2026-12-02 上海虹桥→北京南 二等座：
        公布票价 795 元（G2），执行票价 598 元（7.5 折）
        公布票价 729 元（G2590），执行票价 563 元
      也就是说原来报 795 元，比用户实际要付的 598 元高 33%。

      用户拿 12306 页面来比对时必然对不上，所以必须取执行票价。
    """
    params = urllib.parse.urlencode({
        "leftTicketDTO.train_no": train_no,
        "leftTicketDTO.train_date": train_date,
        "leftTicketDTO.from_station": origin_code,
        "leftTicketDTO.to_station": dest_code,
    })
    request = urllib.request.Request(
        f"{RAIL_EXEC_API}?{params}",
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            "Referer": "https://kyfw.12306.cn/otn/leftTicket/init",
        },
    )
    with urllib.request.urlopen(request, timeout=RAIL_TIMEOUT) as resp:
        payload = json.loads(resp.read().decode("utf-8-sig"))

    data = payload.get("data") or []
    if not data:
        return {}
    row = data[0].get("queryLeftNewDTO") or data[0]

    prices: dict[str, float] = {}
    for seat_name, field in SEAT_FIELDS.items():
        raw = str(row.get(field) or "").strip()
        if raw.isdigit() and int(raw) > 0:
            prices[seat_name] = int(raw) / 10.0
    return prices


# 逐趟补查执行票价的趟数上限。
# 每趟一次请求（约 130 ms），补全部车次太慢；而我们要的是「最便宜」和「最快」，
# 所以只补最可能被选中的那几趟。其余车次保留公布票价，并在说明里标注。
RAIL_EXEC_LOOKUP_MAX = 6


def _enrich_exec_price(rows: list[dict], origin_code: str, dest_code: str,
                       train_date: str, seat: str) -> int:
    """给候选车次补上执行票价（写进 row["_exec_prices"]）。返回补了几趟。

    补哪几趟：下游 _pick_rail_price 会同时报「最便宜」和「最省时」两趟，
    所以这两类都要补准，否则会出现「最低 563 元、最省时 795 元」这种
    一个执行价、一个公布价的混搭（实测就踩到了）。
    """
    if not rows:
        return 0

    field = SEAT_FIELDS.get(seat, "ze_price")

    def pub(row) -> float:
        raw = str(row.get(field) or "").strip()
        return int(raw) / 10.0 if raw.isdigit() else 10 ** 9

    def lishi(row) -> str:
        return str(row.get("lishi") or "99:99")

    ordered = sorted(rows, key=pub)[:RAIL_EXEC_LOOKUP_MAX]
    # 再补最快的几趟（可能不在最便宜那批里）
    ordered += sorted(rows, key=lishi)[:RAIL_EXEC_LOOKUP_MAX // 2]

    filled = 0
    seen: set[str] = set()
    for row in ordered:
        train_no = str(row.get("train_no") or "").strip()
        if not train_no or train_no in seen:
            continue
        seen.add(train_no)
        try:
            prices = _fetch_exec_prices(train_no, origin_code, dest_code, train_date)
        except Exception:
            continue
        if prices:
            row["_exec_prices"] = prices
            filled += 1
    return filled


def _filter_departed(rows: list[dict], train_date: str) -> tuple[list[dict], bool]:
    """查询日期是今天时，丢掉已经发车的车次。

    为什么需要：晚上查当天，上午的车早开走了，不滤掉会给出误导性的低价。
    留 30 分钟余量给「赶到车站」。
    返回 (过滤后车次, 是否发生了过滤)。
    """
    if train_date != _date.today().isoformat():
        return rows, False
    cutoff = (datetime.now() + timedelta(minutes=30)).strftime("%H:%M")
    kept = [r for r in rows if str(r.get("start_time") or "99:99") >= cutoff]
    return kept, len(kept) != len(rows)


def default_train_date() -> str:
    """默认查询日期 = 查询时的第二天。

    为什么不取当天：一天推进中当天车次会被陆续发走，晚上查询可能只剩个位数
    车次（实测上海→杭州 21 点后仅剩 11 个 G 字头），票价参考价值失真。
    取次日则始终能看到完整班次。
    """
    return (_date.today() + timedelta(days=1)).isoformat()


# ---------------------------------------------------------------- 普速列车
#
# 车型判定必须用 train_class_name，不能看车次首字母。
# 国铁调整过前缀，实测（上海→北京 55 趟 / 上海→杭州 356 趟）：
#   N -> 快速      V -> 快速 + 普快      Z -> 快速      Y -> 快速
#   C -> 高速 25 + 动车 18  ← 同一前缀跨两种车型
#   G -> 高速 990 + 动车 2  ← G 字头里也有动车
#   D -> 动车
# 所以按首字母分类一定会错，接口给了 train_class_name 就直接用它。
SLOW_CLASSES = ("普快", "快速", "特快")

# 睡眠窗口：这段时间在车上度过，就应该睡卧铺而不是硬座
NIGHT_START_MINUTE = 22 * 60      # 22:00
NIGHT_END_MINUTE = 6 * 60         # 次日 06:00
# 与睡眠窗口重叠达到这个时长才算「过夜车」
OVERNIGHT_MIN_MINUTES = 180       # 3 小时

MINUTES_PER_DAY = 24 * 60


def _minutes_of(hhmm) -> int | None:
    """把 "12:15" 转成从 0 点起的分钟数。格式不对返回 None。"""
    text = str(hhmm or "").strip()
    if ":" not in text:
        return None
    try:
        hh, _, mm = text.partition(":")
        return int(hh) * 60 + int(mm)
    except ValueError:
        return None


def _depart_ok(row: dict) -> bool:
    """这趟车是否在 07:00 之后出发（用户要求不早于早 7 点）。

    出发时间缺失时**放行**：宁可保留一趟可疑车次，
    也别因为一个空字段把整条线路的车全滤掉。
    """
    start = _minutes_of(row.get("start_time"))
    return True if start is None else start >= MIN_RAIL_DEPART_MIN


def _filter_by_depart(rows: list[dict]) -> tuple[list[dict], bool]:
    """按 07:00 出发下限过滤。返回 (结果, 是否全被滤光)。

    全部滤光时**原样返回**：真实情况是这条线路只有凌晨车，
    与其返回空表让下游以为"没车"，不如保留并让调用方加一句提示。
    """
    kept = [r for r in rows if _depart_ok(r)]
    if not kept:
        return rows, True
    return kept, False


def _berth_price(row: dict) -> float | None:
    """硬卧报价（元/人）。没有报价返回 None。

    夕发朝至一律按硬卧计价——用户明确要求。
    硬卧是普速过夜车的标准座席，比硬座贵但能躺下；
    用硬座价报过夜车会严重低估真实花费。
    """
    return _parse_seat_prices(row).get("硬卧")


def _night_overlap_minutes(start_hhmm, duration_min) -> int:
    """这一趟车在 22:00–次日 06:00 的睡眠窗口里待了多久（分钟）。

    为什么不用 day_difference（是否跨天）判断过夜：
      广州→武汉 Z138 08:05-19:45 历时 11 小时 40 分但 day_difference=0，
      是白天车，坐硬座完全正常；反过来 23:50 发的两小时车跨天了却不算过夜。
    按「夜间重叠时长」判断才符合真实体感。
    """
    start = _minutes_of(start_hhmm)
    if start is None or not duration_min:
        return 0
    end = start + int(duration_min)

    total = 0
    # 逐个夜晚累加重叠区间；起止各多算一天以覆盖跨夜情况
    first_night = start // MINUTES_PER_DAY
    last_night = end // MINUTES_PER_DAY + 1
    for day in range(first_night - 1, last_night + 1):
        night_begin = day * MINUTES_PER_DAY + NIGHT_START_MINUTE
        night_finish = (day + 1) * MINUTES_PER_DAY + NIGHT_END_MINUTE
        lo = max(start, night_begin)
        hi = min(end, night_finish)
        if hi > lo:
            total += hi - lo
    return total


def _is_overnight(row: dict) -> tuple[bool, int]:
    """判断一趟车是否要在车上过夜。返回 (是否过夜, 夜间重叠分钟)。"""
    start = row.get("start_time")
    duration = _lishi_to_minutes(row.get("lishi"))
    if duration is None:
        # 历时缺失时退回 day_difference 兜底，总比不判好
        return str(row.get("day_difference") or "0").strip() not in ("", "0"), 0
    overlap = _night_overlap_minutes(start, duration)
    return overlap >= OVERNIGHT_MIN_MINUTES, overlap


def _pick_slow_train(rows: list[dict]) -> dict:
    """从普速车次里挑一个代表车次。

    规则（对应需求「短途选硬座没关系，要在车上过夜的优先硬卧、不考虑硬座」）：
      · 过夜车 -> 只能用硬卧计价，**不拿硬座价当代表**
      · 非过夜车 -> 用硬座计价
      · 然后在「有效价」里取最便宜的那个

    注意：这条规则说的是「过夜时坐什么」，不是「优先选过夜车」。
    实测广州→武汉既有白天车（硬座 136 元）也有过夜车（硬卧 248 元），
    如果一律优先过夜车，就会把一个 136 元的白天方案藏起来误导用户。
    所以这里按有效价排序，便宜的胜出；过夜车只在它自己需要时用硬卧计价。

    返回：
      ok        是否挑到
      row       车次原始行
      price     人均单价
      seat      实际采用的座席（硬卧 / 硬座）
      overnight 是否过夜
      night_min 夜间重叠分钟
      count     可用车次数
      cheapest_overnight / cheapest_daytime  两侧最优，供说明里补充
      reason    ok=False 时的原因
    """
    slow = [r for r in rows if str(r.get("train_class_name") or "").strip() in SLOW_CLASSES]
    result = {"ok": False, "row": None, "price": 0.0, "seat": "",
              "overnight": False, "night_min": 0, "count": len(slow), "reason": "",
              "cheapest_overnight": None, "cheapest_daytime": None,
              "early_filtered": False}

    if not slow:
        result["reason"] = "该线路没有普速车次"
        return result

    # 07:00 出发下限：凌晨发车的普速不参与比价（用户明说不坐早于 7 点的车）
    slow, all_early = _filter_by_depart(slow)
    result["early_filtered"] = all_early
    # 过滤后要同步 count，否则说明里「共 N 趟普速可选」会多算
    result["count"] = len(slow)
    if all_early:
        result["reason"] = f"该线路的 {len(slow)} 趟普速车全部在 07:00 前发车"

    # 给每趟车算「有效价」：过夜必须用硬卧，白天用硬座
    candidates = []
    for r in slow:
        prices = _parse_seat_prices(r)
        is_night, night_min = _is_overnight(r)
        if is_night:
            seat, price = "硬卧", prices.get("硬卧")
            # 过夜车没有硬卧报价时不参与比价（不能拿硬座顶硬卧）
            if price is None:
                continue
        else:
            seat, price = "硬座", prices.get("硬座")
            if price is None:
                # 白天车没有硬座报价时退用硬卧
                seat, price = "硬卧", prices.get("硬卧")
                if price is None:
                    continue
        candidates.append({"row": r, "seat": seat, "price": price,
                           "overnight": is_night, "night_min": night_min})

    if not candidates:
        # 没有任何可用报价：如实报告，不用假数据顶上
        prices_any = any(_parse_seat_prices(r).get("硬座") or _parse_seat_prices(r).get("硬卧")
                         for r in slow)
        result["reason"] = (
            f"有 {len(slow)} 趟普速车，但都没有可用的硬座/硬卧报价"
            if not prices_any else
            f"有 {len(slow)} 趟普速车，但过夜车只有硬座价、白天车没有硬座价，无法给出合理方案"
        )
        return result

    best = min(candidates, key=lambda x: x["price"])

    # 两侧最优，供说明里补充对比（让用户知道还有别的选择）
    nights = [c for c in candidates if c["overnight"]]
    days = [c for c in candidates if not c["overnight"]]
    if nights:
        n = min(nights, key=lambda x: x["price"])
        result["cheapest_overnight"] = {
            "code": n["row"].get("station_train_code"),
            "price": n["price"], "seat": n["seat"],
            "start": n["row"].get("start_time"), "lishi": n["row"].get("lishi"),
        }
    if days:
        d = min(days, key=lambda x: x["price"])
        result["cheapest_daytime"] = {
            "code": d["row"].get("station_train_code"),
            "price": d["price"], "seat": d["seat"],
            "start": d["row"].get("start_time"), "lishi": d["row"].get("lishi"),
        }

    result.update(ok=True, row=best["row"], price=best["price"], seat=best["seat"],
                  overnight=best["overnight"], night_min=best["night_min"])
    return result


def _slow_summary(pick: dict, people: int) -> list[str]:
    """把挑出的普速车次整理成给人看的几行（Markdown）。"""
    if not pick.get("ok"):
        return []

    row = pick["row"]
    lines: list[str] = [""]
    overnight = pick["overnight"]
    night_h = pick["night_min"] / 60

    if overnight:
        lines.append(
            f"普速过夜车：{row.get('station_train_code')} "
            f"{row.get('from_station_name')}→{row.get('to_station_name')} "
            f"{row.get('start_time')} 发车，历时 {row.get('lishi')}，"
            f"夜间在车上约 {night_h:.1f} 小时 → **优先硬卧**，{pick['price']:.0f} 元/人"
        )
    else:
        lines.append(
            f"普速日间车：{row.get('station_train_code')} "
            f"{row.get('from_station_name')}→{row.get('to_station_name')} "
            f"{row.get('start_time')} 发车，历时 {row.get('lishi')}，"
            f"不过夜 → 硬座即可，{pick['price']:.0f} 元/人"
        )

    prices = _parse_seat_prices(row)
    detail = "，".join(f"{k} {v:.0f} 元" for k, v in
                       sorted(prices.items(), key=lambda kv: kv[1]))
    if detail:
        lines.append(f"该车次座席报价：{detail}")

    # 另一类车（白天/过夜）的最优价，避免用户以为只有一种选择
    other_key = "cheapest_daytime" if overnight else "cheapest_overnight"
    other = pick.get(other_key)
    if other:
        label = "白天车" if overnight else "过夜车"
        lines.append(
            f"另有{label}可选：{other['code']} {other['start']} 发车，"
            f"历时 {other['lishi']}，{other['seat']} {other['price']:.0f} 元/人"
        )

    if pick.get("reason"):
        lines.append(f"提示：{pick['reason']}")
    if pick.get("early_filtered"):
        lines.append(
            f"提示：该线路的普速车全部在 {MIN_RAIL_DEPART_MIN // 60:02d}:00 前发车，"
            f"已保留并如实标注（实际出行请自行确认）"
        )
    lines.append(
        f"共 {pick['count']} 趟普速可选；过夜车一律按硬卧报价，不算硬座"
    )
    return lines


def _rail_query(
    origin: str, destination: str, train_date: str, seat: str, people: int
) -> dict:
    """查一条线路的实时票价。

    返回 dict：
      ok        —— 是否拿到实时数据
      reason    —— ok=False 时的降级原因（给用户看的）
      rows      —— 原始车次列表（ok=True 时有值）
      filtered  —— 是否按已发车过滤过
      note      —— 附加说明（如预售期、缓存）
    """
    seat = str(seat or "二等座").strip()
    if seat not in SEAT_FIELDS:
        seat = "二等座"

    result = {"ok": False, "reason": "", "rows": [], "filtered": False,
              "note": "", "seat": seat}

    # ① 日期校验
    try:
        want = datetime.strptime(str(train_date).strip(), "%Y-%m-%d").date()
    except ValueError:
        result["reason"] = f"日期格式应为 YYYY-MM-DD，收到的是「{train_date}」，已改用估算"
        return result

    today = _date.today()
    if want < today:
        result["reason"] = f"日期 {want} 已过去，已改用估算"
        return result
    if (want - today).days > RAIL_PRESALE_DAYS:
        result["reason"] = (
            f"12306 预售期只有 {RAIL_PRESALE_DAYS} 天，{want} 还查不到票价，已改用估算"
        )
        return result

    # ② 车站码
    try:
        origin_code = _rail_station_code(origin)
        dest_code = _rail_station_code(destination)
    except ValueError:
        raise   # 城市不存在属于参数错误，应该让模型看到并修正

    # ③ 缓存（键用城市码，值是「遍历所有站对后合并去重」的结果）
    cache = _rail_cache_path(origin_code, dest_code, want.isoformat())
    cached = _rail_read_cache(cache)
    if cached:
        rows = cached.get("rows") or []
        # 注意：缓存里可能是空列表（上次查到 0 车次）。那种情况不能标 ok=True，
        # 否则下游会把「无直达」当成「有数据」，中转方案也永远触发不到。
        if rows:
            result.update(ok=True, rows=rows, note="使用 6 小时内缓存",
                          stations=cached.get("stations") or {})
        else:
            result["reason"] = f"12306 查询 {want} 没有返回车次，已改用估算"
            return result
    else:
        try:
            rows, used_o, used_d = _rail_fetch_stations(
                origin, destination, want.isoformat())
        except Exception as exc:
            result["reason"] = (
                f"联网查询 12306 失败（{type(exc).__name__}），已改用估算；"
                f"若本机需要代理才能上网，请检查代理设置"
            )
            return result
        stations_info = {"origin": used_o, "dest": used_d}
        _rail_write_cache(cache, rows, stations_info)
        result["stations"] = stations_info

    if not rows:
        result["reason"] = f"12306 查询 {want} 没有返回车次，已改用估算"
        return result

    # ④ 当天查询要过滤已发车
    rows, filtered = _filter_departed(rows, want.isoformat())
    result["filtered"] = filtered
    if not rows:
        result["reason"] = (
            f"{want} 的车次今天已全部发车，建议查询明天或更晚的日期；当前改用估算"
        )
        return result

    # ⑤ 补执行票价（实际支付价）。
    # queryAllPublicPrice 给的是「公布票价」= 折扣前上限，直接报会明显偏高，
    # 用户拿 12306 页面一比就对不上。这里按座席补查最可能被选中的几趟。
    # 补查失败不影响流程，只是那几趟仍用公布票价（说明里会标注）。
    exec_filled = _enrich_exec_price(rows, origin_code, dest_code, want.isoformat(), seat)
    result["exec_filled"] = exec_filled

    result.update(ok=True, rows=rows)
    return result


def _pick_rail_price(rows: list[dict], seat: str) -> dict:
    """在车次里挑出用于「高铁」这一行的价格。

    为什么要分车次类型：同一条线上 C/D 字头（动车）和 G 字头（高铁）差价很大。
    实测上海→杭州：C/D 最低 44-45 元，G 最低 61 元。若不分类型直接取全局最低，
    会把动车价贴到「高铁」这一行上，口径就错了。
    所以优先只取 G 字头；这条线路没有 G 才退而取全部（并标注类型）。
    """
    priced: list[dict] = []
    for r in rows:
        p = _parse_seat_prices(r).get(seat)
        if p:
            priced.append({"price": p, "row": r,
                           "type": str(r.get("station_train_code") or "")[:1]})

    if not priced:
        return {"ok": False}

    # 07:00 出发下限：不拿凌晨的车报"最低价"，否则用户点开 12306 会发现买不到
    kept = [x for x in priced if _depart_ok(x["row"])]
    early_filtered = not kept
    if kept:
        priced = kept

    g_only = [x for x in priced if x["type"] == "G"]
    chosen = g_only if g_only else priced
    cheapest = min(chosen, key=lambda x: x["price"])
    fastest = min(chosen, key=lambda x: str(x["row"].get("lishi") or "99:99"))

    types = sorted({x["type"] for x in priced})
    return {
        "ok": True,
        "price": cheapest["price"],
        "row": cheapest["row"],
        "fastest": fastest["row"],
        "fastest_price": fastest["price"],
        "count": len(chosen),
        "limited_to_g": bool(g_only),
        "all_min": min(x["price"] for x in priced),
        "types": types,
        "cheapest_type": cheapest["type"],
        "early_filtered": early_filtered,
    }


def _rail_summary(info: dict, origin: str, destination: str,
                  train_date: str, people: int) -> list[str]:
    """把实时车次整理成给人看的几行文字（Markdown）。"""
    rows = info["rows"]
    seat = info["seat"]
    pick = _pick_rail_price(rows, seat)

    lines: list[str] = []
    lines.append(f"12306 实时票价（{train_date}，{seat}）")

    if not pick.get("ok"):
        if not rows:
            lines.append(
                f"注意：{train_date} 该线路没有直达车次（已改用里程估算）。"
                f"两地之间可能需要中转，请自行到 12306 确认。"
            )
        else:
            lines.append(
                f"注意：{train_date} 有 {len(rows)} 个车次，但没有 {seat} 的报价，"
                f"可能该线路没有此座席，建议换一个 seat 值"
            )
        return lines

    # 按车次类型分组（G/D/Z/C/T/K...）
    by_type: dict[str, int] = defaultdict(int)
    for r in rows:
        if _parse_seat_prices(r).get(seat):
            code = str(r.get("station_train_code") or "")
            by_type[code[:1] or "?"] += 1
    type_text = "、".join(f"{k} {v} 趟" for k, v in sorted(by_type.items()))

    row = pick["row"]
    lines.append("")
    lines.append(f"当日可选车次（{type_text}）")
    if pick["limited_to_g"]:
        lines.append(
            f"高铁（G 字头）共 {pick['count']} 趟，最低 {pick['price']:.0f} 元"
        )
    else:
        lines.append(
            f"该线路没有 G 字头，取全部 {pick['count']} 趟，最低 {pick['price']:.0f} 元"
        )
    lines.append(
        f"最便宜：{row.get('station_train_code')} "
        f"{row.get('from_station_name')}→{row.get('to_station_name')} "
        f"{row.get('start_time')}发车，历时 {row.get('lishi')}，{pick['price']:.0f} 元"
    )
    fast = pick["fastest"]
    lines.append(
        f"最省时：{fast.get('station_train_code')} 历时 {fast.get('lishi')}，"
        f"{pick['fastest_price']:.0f} 元"
    )

    # 价格口径：补贴执行票价后要说清楚，避免用户以为是"公布价"
    filled = info.get("exec_filled") or 0
    if filled:
        lines.append(
            f"价格口径：已取 12306 **执行票价**（实际支付价，含当次折扣，"
            f"共核对 {filled} 趟）；其余车次为公布票价（折扣前上限），"
            f"实际购票会更低。"
        )
    # 动车更便宜时，如实说明，让用户知道还有更省的选择
    if pick["limited_to_g"] and pick["all_min"] < pick["price"]:
        lines.append(
            f"补充：若接受动车（C/D 字头），最低可到 {pick['all_min']:.0f} 元"
        )
    if info.get("filtered"):
        lines.append("提示：查询的是今天，已剔除当前时刻之后 30 分钟内会发车的车次")
    if pick.get("early_filtered"):
        lines.append(
            f"提示：该线路的车次全部在 {MIN_RAIL_DEPART_MIN // 60:02d}:00 前发车，"
            f"已保留并如实标注（实际出行请自行确认）"
        )
    if info.get("note"):
        lines.append(f"提示：{info['note']}")
    return lines


def _clock(minutes: float) -> str:
    """把「从 0 点起的分钟数」格式化成 HH:MM。"""
    total = int(round(minutes))
    return f"{total // 60:02d}:{total % 60:02d}"


def _station_minutes(city: str, kind: str) -> tuple[int, str]:
    """车站/机场 ↔ 市区的接驳分钟数。返回 (分钟, 来源)。

    数据优先用 data/station_transit.csv（scripts/fill_station_transit.py 生成的
    高德算路结果）；没有就用默认值，并如实标注"默认估算"，
    免得输出的时间窗让人误以为是实测。
    """
    try:
        from . import station_transit

        return station_transit.lookup(city, kind)
    except Exception:
        return STATION_TRANSFER_DEFAULT.get(kind, 45), "默认估算"


def _hhmm_to_min(text) -> int | None:
    """"07:10" -> 430。解析不出来返回 None。"""
    raw = str(text or "").strip()
    if ":" not in raw:
        return None
    try:
        hh, mm = raw.split(":")[:2]
        h, m = int(hh), int(mm)
    except (TypeError, ValueError):
        return None
    if not (0 <= h <= 24 and 0 <= m < 60):
        return None
    return h * 60 + m


def _slot_sort_key(spot: dict) -> tuple:
    """当日排序键：时段优先，同时段内最费时的排最前。

    为什么同时段内按时长降序：客流实测显示开园后半小时最松、
    10:00-14:00 最挤、闭馆前两小时回落。把最费时、最怕排队的放前面，
    等于让人流高峰落在已经进场的时段里。
    末位用名称兜底，保证同样输入永远得到同样的顺序。
    """
    slot = spot.get("_slot") or "白天"
    rank = SLOT_ORDER.index(slot) if slot in SLOT_ORDER else SLOT_ORDER.index("白天")
    # 同一时段内：需要体力的排最前（趁人少、体力足），其余按最费时的优先。
    # 客流实测是"开园后半小时最松、10:00-14:00 最挤"，所以最费时的一开始就该进场。
    heavy_first = 0 if spot.get("_stamina") == "需要体力" else 1
    return (rank, heavy_first, -(spot.get("_minutes") or 0), spot.get("名称") or "")


def _rail_legs(origin: str, city: str, start_date: str) -> dict:
    """查去程车次，给排程算「首日几点能开始」。

    只认 day_difference == "0" 的车次（当日出发当日抵达）——用户明确要求
    「要求当日出发当日抵达」。夕发朝至的普速另走 _slow_overnight()。

    额外返回 price：符合 07:00 下限的当日达车次里，二等座最低价。
    上层据此判断"高铁是不是便宜到不用再比价了"。
    """
    out: dict = {"ok": False, "reason": "", "out_first_arrive": None,
                 "out_desc": "", "price": None, "early_filtered": False}
    try:
        datetime.strptime(start_date, "%Y-%m-%d")
    except ValueError:
        out["reason"] = f"日期格式应为 YYYY-MM-DD，收到「{start_date}」"
        return out

    go = _rail_query(origin, city, start_date, "二等座", 1)
    if not go.get("ok"):
        out["reason"] = go.get("reason") or "去程车次查询失败"
        return out
    same_day = [r for r in (go.get("rows") or [])
                if str(r.get("day_difference") or "0").strip() == "0"
                and _hhmm_to_min(r.get("arrive_time")) is not None]
    if not same_day:
        out["reason"] = f"{start_date} 没有当日达的车次"
        return out

    # 07:00 下限：凌晨发车的方案不排进行程
    same_day, all_early = _filter_by_depart(same_day)
    out["early_filtered"] = all_early
    if all_early:
        # 全部在 07:00 前：不能拿凌晨车排窗口，直接降级（首日按 09:00 起）
        out["reason"] = f"{start_date} 的当日达车次全部在 07:00 前发车，未排时间窗"
        return out

    first = min(same_day, key=lambda r: _hhmm_to_min(r.get("arrive_time")))
    out["out_first_arrive"] = _hhmm_to_min(first.get("arrive_time"))
    out["out_desc"] = (f"{first.get('station_train_code')} "
                       f"{first.get('start_time')}→{first.get('arrive_time')}")

    # 二等座最低价，但**只统计与选中车次同一对车站**的班次。
    # 为什么不能全局取最低：上海→杭州的合并结果里混着「上海松江→杭州东」
    # 的动车（44 元，折扣后甚至 27 元），而市区乘客实际走的是「上海虹桥→杭州东」
    # （61 元起）。拿郊县小站的价当"上海→杭州 27 元"会严重误导，
    # 而且会让「≤100 元选高铁」这条规则建立在一个假基准上。
    same_pair = [
        r for r in same_day
        if str(r.get("from_station_name") or "") == str(first.get("from_station_name") or "")
        and str(r.get("to_station_name") or "") == str(first.get("to_station_name") or "")
    ]
    prices = [p for p in (_parse_seat_prices(r).get("二等座") for r in same_pair) if p]
    out["price"] = min(prices) if prices else None
    out["price_station"] = (f"{first.get('from_station_name')}→"
                            f"{first.get('to_station_name')}")
    out["ok"] = True
    return out


def _rail_back(origin: str, city: str, back_date: str) -> dict:
    """回程：当日达的车次里，发车最晚的那趟（决定末日最晚几点得收）。"""
    out: dict = {"ok": False, "reason": "", "out_last_depart": None,
                 "back_desc": "", "early_filtered": False}
    try:
        datetime.strptime(back_date, "%Y-%m-%d")
    except ValueError:
        out["reason"] = f"日期格式应为 YYYY-MM-DD，收到「{back_date}」"
        return out
    back = _rail_query(city, origin, back_date, "二等座", 1)
    if not back.get("ok"):
        out["reason"] = back.get("reason") or "回程车次查询失败"
        return out
    same_day = [r for r in (back.get("rows") or [])
                if str(r.get("day_difference") or "0").strip() == "0"
                and _hhmm_to_min(r.get("start_time")) is not None]
    if not same_day:
        out["reason"] = f"{back_date} 没有当日达的回程车次"
        return out
    same_day, all_early = _filter_by_depart(same_day)
    out["early_filtered"] = all_early
    if all_early:
        # 全部在 07:00 前：不能拿凌晨车排窗口，直接降级（上层会按默认时刻排）
        out["reason"] = f"{back_date} 的当日达回程车次全部在 07:00 前发车，未排时间窗"
        return out
    last = max(same_day, key=lambda r: _hhmm_to_min(r.get("start_time")))
    out["out_last_depart"] = _hhmm_to_min(last.get("start_time"))
    out["back_desc"] = (f"{last.get('station_train_code')} "
                        f"{last.get('start_time')}→{last.get('arrive_time')}")
    out["ok"] = True
    return out


def _slow_overnight(origin: str, city: str, start_date: str) -> dict:
    """找「前一晚上车、第二天早上到」的夕发朝至车次。

    用户明确要求：**普速**可以考虑前一天晚上上车、第二天到达。
    命中后首日从抵达时刻开始算，等于白捡一个白天。

    两条硬约束（都是实测踩过的坑）：
      1. **只认普速**（普快/快速/特快）。实测北京→西安的 D39 18:30→06:24
         是动车动卧，硬卧 648 元；同一条线的 Z179 硬卧只要 272.5 元。
         不过滤车型就会把 648 元的动卧当成"普速夕发朝至"报出去。
      2. **必须能按硬卧计价**。用户要求夕发朝至一律按硬卧，
         没有硬卧报价的车次就没法给出正确的价格，直接跳过。
    """
    out: dict = {"ok": False, "reason": "", "arrive_min": None, "desc": "",
                 "price": None, "seat": "硬卧", "code": "", "depart": ""}
    try:
        prev = (datetime.strptime(start_date, "%Y-%m-%d")
                - timedelta(days=1)).strftime("%Y-%m-%d")
    except ValueError:
        out["reason"] = f"日期格式应为 YYYY-MM-DD，收到「{start_date}」"
        return out
    res = _rail_query(origin, city, prev, "二等座", 1)
    if not res.get("ok"):
        out["reason"] = res.get("reason") or "普速车次查询失败"
        return out

    best = None
    seen_slow = 0
    for r in (res.get("rows") or []):
        if str(r.get("train_class_name") or "").strip() not in SLOW_CLASSES:
            continue
        if str(r.get("day_difference") or "0").strip() != "1":
            continue
        arrive = _hhmm_to_min(r.get("arrive_time"))
        depart = _hhmm_to_min(r.get("start_time"))
        if arrive is None or depart is None:
            continue
        # 夕发：晚上 18:00 后上车；朝至：次日 05:00–11:00 到
        if not (depart >= 18 * 60 and 5 * 60 <= arrive <= 11 * 60):
            continue
        if not _depart_ok(r):
            continue
        seen_slow += 1
        price = _berth_price(r)
        if price is None:
            # 没有硬卧报价：无法按硬卧计价，跳过这趟
            continue
        # 取最早到的；同到达时刻取便宜的，保证结果稳定
        key = (arrive, price)
        if best is None or key < best[0]:
            best = (key, r, price)

    if best:
        (arrive, price), row, price = best
        code = row.get("station_train_code") or ""
        out.update(
            ok=True, arrive_min=arrive, price=price, code=code,
            depart=str(row.get("start_time") or ""),
            price_detail=f"硬卧 {price:.0f} 元/人",
            desc=f"{code} {row.get('start_time')}→次日{row.get('arrive_time')}",
        )
    elif seen_slow:
        out["reason"] = f"该线路有 {seen_slow} 趟夕发朝至普速车，但都没有硬卧报价"
    else:
        out["reason"] = "该线路没有普速夕发朝至车次"
    return out


def _travel_window(origin: str, city: str, days: int, start_date: str,
                   travel_mode: str) -> dict:
    """算出首日/末日的时间窗，给排程直接用的两个边界 + 说明文字。

    返回 first_start_min / last_end_min / kind / lines / notes / ok。
    """
    mode = str(travel_mode or "").strip()
    res: dict = {
        "first_start_min": DAY_START_MIN,
        "last_end_min": EVENING_CAP_MIN,
        "kind": mode or "无",
        "lines": [],
        "notes": [],
        "ok": False,
        "degraded": False,
    }
    if not origin or not start_date:
        return res

    try:
        back_date = (datetime.strptime(start_date, "%Y-%m-%d")
                     + timedelta(days=max(0, days - 1))).strftime("%Y-%m-%d")
    except ValueError:
        res["notes"].append(f"出发日期「{start_date}」格式不对，未安排交通时间窗")
        res["degraded"] = True
        return res

    # ---- 飞机：按用户要求直接空出首日上午、末日下午 ----
    if mode == "飞机":
        res["first_start_min"] = AIRPORT_BLOCK_OUT[1]
        res["last_end_min"] = AIRPORT_BLOCK_BACK[0]
        res["ok"] = True
        res["lines"].append(
            f"时间窗｜去程航班 {start_date} 上午，第一天 {_clock(res['first_start_min'])} "
            "起排（上午为飞行与机场往返时间）"
        )
        res["lines"].append(
            f"时间窗｜回程航班 {back_date} 下午，最后一天 {_clock(res['last_end_min'])} "
            "前收（下午为飞行与机场往返时间）"
        )
        return res

    go = _rail_legs(origin, city, start_date)
    back = _rail_back(origin, city, back_date)
    station_fwd, src_fwd = _station_minutes(city, "高铁")
    station_back, src_back = _station_minutes(origin, "高铁")

    # 高铁便宜到 100 元以内就直接坐高铁：这个价位没必要为了省几十块
    # 去比价、更没必要去睡一晚火车。自动/普速模式都先走这条判断。
    # 用户**显式**指定 travel_mode="普速" 时仍尊重用户的选择。
    cheap_hsr = bool(
        mode in ("", "自动")
        and go.get("ok")
        and go.get("price") is not None
        and go["price"] <= CHEAP_HSR_MAX
    )

    # 普速优先找夕发朝至：能白捡一个白天
    if not cheap_hsr and mode in ("普速", "", "自动"):
        slow = _slow_overnight(origin, city, start_date)
        if slow.get("ok"):
            arrive = slow["arrive_min"] + station_fwd + 15
            res["first_start_min"] = max(DAY_START_MIN, min(arrive, 14 * 60))
            res["ok"] = True
            res["kind"] = "普速（夕发朝至）"
            res["lines"].append(
                f"时间窗｜去程夕发朝至 {slow['desc']}，"
                f"按**硬卧 {slow['price']:.0f} 元/人**计价，次日 "
                f"{_clock(slow['arrive_min'])} 到站，加站到市区 {station_fwd} 分钟"
                f"（{src_fwd}），{_clock(res['first_start_min'])} 起排"
            )
            res["notes"].append("前一晚在车上过夜，等于多出第一天的白天")
        elif mode == "普速":
            res["notes"].append(slow.get("reason") or "未找到夕发朝至普速车次")

    if go.get("ok") and (mode == "高铁" or not res["ok"]):
        arrive = go["out_first_arrive"] + station_fwd + 15
        # 抵达太早（9 点前）就按 09:00 起，不必刻意晚起；太晚则封顶 15:00
        res["first_start_min"] = max(DAY_START_MIN, min(arrive, 15 * 60))
        res["ok"] = True
        res["kind"] = "高铁"
        price_txt = (
            f"，二等座低至 {go['price']:.0f} 元/人"
            f"（{go.get('price_station') or '同站'}，≤{CHEAP_HSR_MAX} 元，直接选高铁）"
            if cheap_hsr else ""
        )
        res["lines"].append(
            f"时间窗｜去程 {go['out_desc']}{price_txt}，加站到市区 {station_fwd} 分钟"
            f"（{src_fwd}），{_clock(res['first_start_min'])} 起排"
        )
        if cheap_hsr:
            res["notes"].append(
                f"高铁二等座最低 {go['price']:.0f} 元（≤{CHEAP_HSR_MAX} 元），"
                f"按规则直接选高铁，不再比较其他方式"
            )
    elif not res["ok"]:
        reason = go.get("reason") or "未取得去程车次"
        res["lines"].append(
            f"时间窗｜未取得实时去程车次（{reason}），第一天按 09:00 起排"
        )
        res["degraded"] = True

    if back.get("ok"):
        # 末日：必须预留「到站 + 候车」才能收工
        leave_market = back["out_last_depart"] - 60 - station_back
        res["last_end_min"] = max(8 * 60, min(leave_market, EVENING_CAP_MIN))
        res["ok"] = True
        res["lines"].append(
            f"时间窗｜回程 {back['back_desc']}，提前 60 分钟候车 + "
            f"{station_back} 分钟到站（{src_back}），"
            f"最后一天 {_clock(res['last_end_min'])} 前收"
        )
        if leave_market < 13 * 60:
            res["notes"].append(
                f"末日 {_clock(res['last_end_min'])} 就得收工，当天排不下多少景点，"
                f"建议改订更晚的回程车次或延长一天"
            )
    else:
        reason = back.get("reason") or "未取得回程车次"
        res["lines"].append(
            f"时间窗｜未取得实时回程车次（{reason}），最后一天按 20:00 收"
        )
        res["degraded"] = True

    return res


def _day_timeline(day: list[dict], *, start_min: int = DAY_START_MIN,
                  end_limit_min: int = EVENING_CAP_MIN,
                  rest_extra_min: int = 0,
                  meals: bool = True,
                  dinner_spot_name: str = "",
                  fixed_start: bool = False) -> tuple[list[dict], float]:
    """把一天排成「事件时间轴」——**唯一的时刻来源**。

    返回 (events, end_minute)。每项：
      {"kind": "spot|lunch|dinner|rest|transfer|block",
       "name": 显示名, "start": 分钟, "end": 分钟, "spot": 景点(可选), "meta": {}}

    为什么必须只有这一份计算：文字输出、晚间门控、时间轴图、itinerary.json
    四处都要知道"几点到几点"。以前每处各算各的，图上写 18:40、文字说"约 5 小时"，
    对不上也没人发现。现在全部走这里。

    参数：
      start_min       当天最早可开始游览的时刻（有交通时间窗时由抵达时刻决定）
      fixed_start     为 True 时，第一个景点严格从 start_min 开始（不早于它）；
                      用于"飞机上午占满、12:00 才落地"这种硬窗口
      end_limit_min   当天最晚收工时刻
      rest_extra_min  每次景点间转移后追加的休息分钟（重体力日 = REST_EXTRA_MIN）
      meals           是否插入午饭/晚饭
      dinner_spot_name 指定某景点"晚饭在此解决"（不另插 dinner 事件）
    """
    events: list[dict] = []
    cursor = float(start_min)

    def _in_window(lo: int, hi: int) -> bool:
        return lo <= cursor <= hi

    def _add_lunch() -> None:
        nonlocal cursor
        if not meals or not _in_window(*LUNCH_WINDOW):
            return
        if any(e["kind"] == "lunch" for e in events):
            return
        events.append({"kind": "lunch", "name": "午饭", "start": cursor,
                       "end": cursor + MEAL_MINUTES, "meta": {}})
        cursor += MEAL_MINUTES

    def _add_dinner(here: str = "") -> None:
        nonlocal cursor
        if not meals or not _in_window(*DINNER_WINDOW):
            return
        if any(e["kind"] == "dinner" for e in events):
            return
        label = f"晚饭（在{here}解决）" if here else "晚饭"
        events.append({"kind": "dinner", "name": label, "start": cursor,
                       "end": cursor + MEAL_MINUTES, "meta": {"at": here}})
        cursor += MEAL_MINUTES

    for idx, spot in enumerate(day):
        name = spot.get("名称") or ""
        duration = float(spot.get("_minutes") or 90)
        is_evening = spot.get("_slot") == "晚上" or spot.get("_evening")

        if idx == 0:
            # 第一个景点：从 start_min 开始。晚间景点仍不早于 18:00。
            if is_evening:
                cursor = max(cursor, float(EVENING_START_MIN))
        else:
            prev = day[idx - 1]
            transfer = taxi_of(estimate_transfer(prev, spot), 20, 30)[0]
            if is_evening:
                # 晚间景点不接在下午后面——它是晚饭后去的，从 18:00 起算
                cursor = max(cursor + transfer, float(EVENING_START_MIN))
            else:
                _add_lunch()          # 转移之前先吃，别把饭点拖到景点里
                cursor += transfer
                events.append({"kind": "transfer", "name": f"{prev.get('名称')}→{name}",
                               "start": cursor - transfer, "end": cursor, "meta": {}})
                if rest_extra_min:
                    events.append({"kind": "rest", "name": f"休息 {rest_extra_min}′",
                                   "start": cursor, "end": cursor + rest_extra_min,
                                   "meta": {"since": prev.get("名称")}})
                    cursor += rest_extra_min

        # 白天景点之前也检查一次饭点（第一站、或长途转移后正好到饭点）
        if not is_evening:
            _add_lunch()

        # 单个超长景点（鼓浪屿 480 分钟、方特 480 分钟）会把午饭整个吞掉：
        # 只在"景点之前"检查是不够的 —— 09:00 进去、17:00 出来，
        # 进去时没到饭点，出来时已过窗口，中间那一顿就丢了。
        # 所以在景点**内部**跨过窗口时也要补一顿，把它挤进游览时长里。
        if meals and not is_evening and not any(e["kind"] == "lunch" for e in events):
            if cursor < LUNCH_WINDOW[0] and cursor + duration >= LUNCH_WINDOW[1]:
                lunch_at = float(LUNCH_WINDOW[0])
                events.append({"kind": "lunch", "name": "午饭", "start": lunch_at,
                               "end": lunch_at + MEAL_MINUTES,
                               "meta": {"inside": name}})
                duration += MEAL_MINUTES

        # 晚饭的处理分两种，这是用户明确要求的区分：
        #   ① 正巧在商业街/夜市里 → **不另插晚饭**，改成把该景点的游览时长延长，
        #      并标注"晚饭在此解决"
        #   ② 不在这些地方 → 正常插一顿晚饭
        #
        # 注意晚间景点也要判：18:00 开始的那一站恰好就是晚饭时间，
        # 若它正是商业街/夜市，更应该标"在此解决"，而不是跳过晚饭。
        dine_ok = bool(meals and not any(e["kind"] == "dinner" for e in events))
        if dine_ok:
            dinnerish = _in_window(*DINNER_WINDOW) or (
                is_evening and cursor >= DINNER_WINDOW[0]
            )
            dine_here = bool(
                dinnerish
                and (name == dinner_spot_name or spot.get("_cat") in DINE_IN_CATEGORIES)
            )
        else:
            dine_here = False

        if dine_here:
            # 把饭的时长并进景点：游览时长 + 一顿饭
            duration += MEAL_MINUTES
            events.append({"kind": "dinner", "name": f"晚饭（在{name}解决）",
                           "start": cursor, "end": cursor + MEAL_MINUTES,
                           "meta": {"at": name, "embedded": True}})
        elif meals and not is_evening:
            _add_dinner()

        events.append({"kind": "spot", "name": name, "start": cursor,
                       "end": cursor + duration, "spot": spot,
                       "meta": {"dine_in": dine_here}})
        cursor += duration

        # 景点跨越了饭点也要补上晚饭。
        # 只在前置检查里判不够：一个 16:15–18:15 的景点，进去时还没到 17:30，
        # 出来时已经 18:15 了 —— 这时候该在结尾补一顿，否则一天就这么"没有晚饭"地结束了。
        if meals and not is_evening and not any(e["kind"] == "dinner" for e in events):
            if DINNER_WINDOW[0] <= cursor <= DINNER_WINDOW[1]:
                _add_dinner()

        # 景点把整个晚饭窗口吞掉时（骊山 16:35–19:35），一样要补：
        # 在窗口起点插一顿，并把游览时长顺延，否则这一天会"没有晚饭"地结束。
        if meals and not any(e["kind"] == "dinner" for e in events):
            spot_start = cursor - duration
            if spot_start < DINNER_WINDOW[0] and cursor >= DINNER_WINDOW[1]:
                at = float(DINNER_WINDOW[0])
                if is_evening and spot.get("_cat") in DINE_IN_CATEGORIES:
                    # 就在这个夜间景点里吃，标记"在此解决"
                    events.append({"kind": "dinner", "name": f"晚饭（在{name}解决）",
                                   "start": at, "end": at + MEAL_MINUTES,
                                   "meta": {"at": name, "embedded": True}})
                else:
                    events.append({"kind": "dinner", "name": "晚饭",
                                   "start": at, "end": at + MEAL_MINUTES,
                                   "meta": {"inside": name}})
                duration += MEAL_MINUTES
                # 更新刚写进去的 spot 事件的结束时刻
                for e in events:
                    if e["kind"] == "spot" and e["spot"] is spot:
                        e["end"] = e["start"] + duration
                cursor += MEAL_MINUTES

    return events, cursor


def draw_timeline(city: str, itinerary: list[list[dict]], out: Path) -> str:
    """把每日行程画成时间轴（甘特图风格），保存为 PNG。"""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError as e:
        raise RuntimeError("缺少 matplotlib，请先执行：pip install matplotlib") from e

    plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "Arial Unicode MS"]
    plt.rcParams["axes.unicode_minus"] = False

    start_minute = DAY_START_MIN
    colors = ["#2563eb", "#7c3aed", "#0ea5e9", "#22c55e", "#f59e0b", "#ef4444"]
    # 非景点事件的配色：要能一眼区分"在玩"和"在吃饭/休息"
    kind_color = {"lunch": "#fde68a", "dinner": "#fbbf24", "rest": "#bbf7d0"}

    days_with_items = [d for d in itinerary if d]
    if not days_with_items:
        raise ValueError("没有可画的行程")

    fig, ax = plt.subplots(figsize=(9.4, 0.95 * len(itinerary) + 2.0), dpi=150)
    max_end = start_minute

    for di, day in enumerate(itinerary):
        y = len(itinerary) - 1 - di          # Day1 画在最上方
        # 时刻完全来自 _day_timeline，跟文字输出同一份数据
        rest = REST_EXTRA_MIN if any(
            s.get("_stamina") == "需要体力" for s in day) else 0
        events, end_minute = _day_timeline(day, rest_extra_min=rest, meals=True)
        si = 0
        for e in events:
            if e["kind"] == "transfer":
                continue          # 转移不画条，它体现在空隙里
            span = e["end"] - e["start"]
            if span <= 0:
                continue
            if e["kind"] == "spot":
                color = colors[si % len(colors)]
                si += 1
                ax.barh(y, span, left=e["start"], height=0.52, color=color,
                        edgecolor="white", linewidth=1.2)
                if span >= 75:
                    ax.text(e["start"] + span / 2, y, e["name"], ha="center",
                            va="center", color="white", fontsize=9, fontweight="bold")
                else:
                    ax.text(e["start"] + span / 2, y + 0.30, e["name"], ha="center",
                            va="bottom", color="#334155", fontsize=8)
            else:
                # 午饭/晚饭/休息：用浅色细条画在下方，不与景点抢视觉
                ax.barh(y - 0.34, span, left=e["start"], height=0.20,
                        color=kind_color.get(e["kind"], "#e2e8f0"),
                        edgecolor="#94a3b8", linewidth=0.6)
                label = {"lunch": "午饭", "dinner": "晚饭", "rest": "休息"}.get(
                    e["kind"], "")
                if span >= 45 and label:
                    ax.text(e["start"] + span / 2, y - 0.34, label, ha="center",
                            va="center", color="#475569", fontsize=7)
        max_end = max(max_end, end_minute)
        if day:
            ax.text(end_minute + 4, y, f"结束 {_clock(end_minute)}", va="center",
                    fontsize=8, color="#64748b")

    ax.set_yticks([len(itinerary) - 1 - i for i in range(len(itinerary))])
    ax.set_yticklabels([f"Day {i + 1}" for i in range(len(itinerary))], fontsize=10)
    ax.set_ylim(-0.6, len(itinerary) - 0.4)

    ticks = list(range(start_minute, int(max_end) + 60, 120))
    ax.set_xticks(ticks)
    ax.set_xticklabels([_clock(t) for t in ticks], fontsize=9)
    ax.set_xlim(start_minute - 20, max_end + 55)
    ax.grid(axis="x", linestyle="--", alpha=0.35)
    ax.set_axisbelow(True)
    for spine in ("top", "right"):
        ax.spines[spine].set_visible(False)
    ax.set_title(f"{city} · 行程时间轴（每天 09:00 出发）", fontsize=13, pad=12)

    fig.tight_layout()
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, bbox_inches="tight")
    plt.close(fig)
    return f"时间轴覆盖 {len(days_with_items)} 天行程"


# ---------------------------------------------------------------- search_spots

class SearchSpots(Tool):
    name = "search_spots"
    description = (
        "按城市筛选景点，可选按偏好标签（如 自然、人文、美食）和门票上限过滤。"
        "返回景点清单，含门票、建议时长、所在区域。这是规划行程的第一步。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "city": {"type": "string", "description": "城市名，例如 杭州、西安、成都、北京"},
            "tags": {"type": "string", "description": "偏好标签，多个用 | 分隔，例如 自然|人文；留空表示不限"},
            "max_price": {"type": "number", "description": "门票上限（元），0 或留空表示不限"},
            "limit": {"type": "integer", "description": "最多返回多少个景点，默认 12"},
        },
        "required": ["city"],
    }

    def run(self, city: str, tags: str = "", max_price: float = 0, limit: int = 12) -> str:
        rows = _read_csv("spots.csv")
        city = city.strip()
        matched = [r for r in rows if r["城市"].strip() == city]
        if not matched:
            cities = sorted({r["城市"].strip() for r in rows})
            raise ValueError(f"没有城市「{city}」的景点数据。目前支持：{', '.join(cities)}")

        wanted = _split_tags(tags)
        cap = _num(max_price, 0)
        picked = []
        skipped_closed = 0
        for r in matched:
            info = _parse_price_cell(r["门票"])
            # 不开放的景点直接排除——它是私宅/机关/未开放文保单位，
            # 排进行程会让用户白跑一趟。
            if info["kind"] == "closed":
                skipped_closed += 1
                continue
            price = info["value"]
            if cap and price is not None and price > cap:
                continue
            r["_tags"] = _split_tags(r["标签"])
            r["_price"] = price
            r["_price_info"] = info
            r["_minutes"] = int(_num(r["建议时长"], 90))
            # 只有明确免费(0)才给免费加分
            r["_score"] = sum(2 for t in wanted if t in r["_tags"]) + (1 if price == 0 else 0)
            picked.append(r)

        if not picked:
            extra = f"（另有 {skipped_closed} 个景点不对外开放，已排除）" if skipped_closed else ""
            raise ValueError(
                f"{city} 没有符合条件（标签={tags or '不限'}，门票≤{cap or '不限'}）的景点{extra}，请放宽条件"
            )

        picked.sort(key=lambda r: (-r["_score"], r["_price"] if r["_price"] is not None else 10**9, r["名称"]))
        picked = picked[: max(1, int(limit))]

        head = f"{city} 共筛出 {len(picked)} 个景点（标签：{tags or '不限'}，门票上限：{cap or '不限'}）"
        if skipped_closed:
            head += f"\n已排除 {skipped_closed} 个不对外开放的地点（私宅/机关/未开放文保单位）"
        lines = [head, ""]
        lines.append(f"{'景点':<18}{'区域':<10}{'门票':>10}{'时长':>7}  标签")
        lines.append("-" * 66)
        for r in picked:
            price_text = r["_price_info"]["text"]
            lines.append(
                f"{r['名称']:<18}{r['区域']:<10}{price_text:>10}{r['_minutes']:>6}分  {'|'.join(r['_tags'])}"
            )
        known = [r["_price"] for r in picked if r["_price"] is not None]
        unknown_n = sum(1 for r in picked if r["_price_info"]["kind"] == "unknown")
        ambig_n = sum(1 for r in picked if r["_price_info"]["kind"] == "ambiguous")
        empty_n = sum(1 for r in picked if r["_price_info"]["kind"] == "empty")
        total_ticket = sum(known)
        lines.append("-" * 62)
        parts = []
        if unknown_n:
            parts.append(f"{unknown_n} 个票价不明")
        if ambig_n:
            parts.append(f"{ambig_n} 个多来源报价不一（见「可能X/Y」）")
        if empty_n:
            parts.append(f"{empty_n} 个尚未调研")
        tail = f"（另有 {'、'.join(parts)}，均未计入合计，请自行核实）" if parts else ""
        lines.append(
            f"以上景点门票合计 {total_ticket:.0f} 元／人，"
            f"总游览时长 {sum(r['_minutes'] for r in picked)} 分钟{tail}"
        )
        conf = {"已核": 0, "参考": 0, "待填": 0}
        for r in picked:
            conf[r.get("置信度") or "参考"] = conf.get(r.get("置信度") or "参考", 0) + 1
        lines.append(
            f"门票置信度：已核 {conf['已核']}｜参考 {conf['参考']}｜待填 {conf['待填']}"
            "（待填含「票价不明」与「多价待定」，需自行核实；参考为估算值，实际以景区公布为准）"
        )
        return "\n".join(lines)


# ---------------------------------------------------------------- 中转方案
#
# 52 城两两 2652 条线路里，实测有 775 条没有直达车（29.2%）。
# data/transit_hubs.csv 已经为这 775 条逐个安排好中转站（0 条无解），
# 规则来自用户指定：丽江经昆明、敦煌/乌鲁木齐/拉萨经兰州或西安、
# 三亚/海口经广州（广西云南先试柳州桂林）、大连经沈阳、
# 张家界经长沙、中山/佛山经广州；多种走法取「硬座票价和」最低。
#
# 这里只负责查表 + 算门到门，不在运行时重新比价（那样每条线路要查十几次 12306）。

TRANSIT_CSV = "transit_hubs.csv"

# 换乘等待：同城同站换乘留 45 分钟，跨站/不确定留 90 分钟。
# 取值理由：普速车一晚几小时很正常，留太紧赶不上。
TRANSIT_SAME_STATION_MIN = 45
TRANSIT_CROSS_STATION_MIN = 90


def _load_transit_map() -> dict[str, dict]:
    """读中转表：{(出发,到达): {...}}。表不存在就返回空（功能自动降级）。"""
    table: dict[str, dict] = {}
    try:
        rows = _read_csv(TRANSIT_CSV)
    except Exception:
        return table
    for r in rows:
        a = (r.get("出发") or "").strip()
        b = (r.get("到达") or "").strip()
        if not a or not b:
            continue
        table[f"{a}|{b}"] = {
            "hub": (r.get("中转") or "").strip(),
            "path": (r.get("路径") or "").strip(),
            "price": _num(r.get("硬座和"), None),
            "seats": (r.get("各程座席") or "").strip(),
            "prices": (r.get("各程票价") or "").strip(),
            "legs": _num(r.get("中转段数"), 1),
            "note": (r.get("说明") or "").strip(),
        }
    return table


def lookup_transit(origin: str, destination: str) -> dict | None:
    """查这两城之间的中转方案。没有就返回 None。"""
    table = _load_transit_map()
    return table.get(f"{str(origin).strip()}|{str(destination).strip()}")


def _transit_legs(plan: dict) -> list[str]:
    """把 路径 拆成城市列表，如 '三亚→广州→中山' -> ['三亚','广州','中山']。"""
    path = plan.get("path") or ""
    if "→" in path:
        return [x.strip() for x in path.split("→") if x.strip()]
    hub = plan.get("hub") or ""
    return []


def _leg_km(cities: dict[str, dict], a: str, b: str) -> float | None:
    """两城之间的估算里程（直线 × 绕行系数）。缺坐标返回 None。"""
    ca, cb = cities.get(a), cities.get(b)
    if not ca or not cb:
        return None
    try:
        straight = haversine(float(ca["纬度"]), float(ca["经度"]),
                             float(cb["纬度"]), float(cb["经度"]))
    except (KeyError, TypeError, ValueError):
        return None
    return straight * 1.2


def transit_minutes(cities: dict[str, dict], legs: list[str],
                    n_hops: int) -> float | None:
    """中转方案的总乘车时长（分钟）。

    按「每段各自里程 / 速度」累加，比用总里程折算准：
    乌鲁木齐→徐州→宁波 总里程 4065 km，但两段速度不同
    （长途普速偏慢、华东段高铁快），分开算更接近实际。

    换乘等待：1 次中转留 45 分钟，2 次各留 45 分钟。
    """
    if len(legs) < 2:
        return None
    total = 0.0
    for i in range(len(legs) - 1):
        km = _leg_km(cities, legs[i], legs[i + 1])
        if km is None:
            return None
        # 长距离段按普速平均 95km/h，短途按 130km/h（含高铁段）
        speed = 95 if km > 800 else 130
        total += km / speed * 60
    total += TRANSIT_SAME_STATION_MIN * max(n_hops, 1)
    return total


def _live_transit_price(legs: list[str], train_date: str) -> dict:
    """实时重算中转各段的票价（用户要求：不用表里的快照价）。

    对每一段 A->B：
      · 先按站对遍历查实时车次（复用 _rail_fetch_stations）
      · 每段按「硬座 > 硬卧 > 任意座席」取最低价，与中转表口径一致
      · 拿不到价时该段记 None

    返回 {"prices": [...], "seats": [...], "price": 合计或 None, "complete": bool}
    """
    prices, seats = [], []
    for i in range(len(legs) - 1):
        a, b = legs[i], legs[i + 1]
        try:
            rows, _, _ = _rail_fetch_stations(a, b, train_date)
        except Exception:
            rows = []

        if not rows:
            prices.append(None)
            seats.append("")
            continue

        # 取该段最低价：硬座优先，其次硬卧，最后任意座席
        hard = [p["硬座"] for r in rows
                if (p := _parse_seat_prices(r)).get("硬座")]
        sleeper = [p["硬卧"] for r in rows
                   if (p := _parse_seat_prices(r)).get("硬卧")]
        any_seat = []
        for r in rows:
            p = _parse_seat_prices(r)
            for name, val in p.items():
                any_seat.append((val, name))

        if hard:
            prices.append(min(hard))
            seats.append("硬座")
        elif sleeper:
            prices.append(min(sleeper))
            seats.append("硬卧")
        elif any_seat:
            any_seat.sort()
            prices.append(any_seat[0][0])
            seats.append(any_seat[0][1])
        else:
            prices.append(None)
            seats.append("")

    complete = all(p is not None for p in prices)
    return {
        "prices": prices,
        "seats": seats,
        "price": sum(prices) if complete else None,
        "complete": complete,
    }


def transit_summary(plan: dict, origin: str, destination: str, people: int) -> list[str]:
    """把中转方案整理成给人看的几行（Markdown）。

    超过一段中转（三段车）时，按用户要求追加「不推荐火车出行」。
    """
    legs = _transit_legs(plan)
    if len(legs) < 3:
        return []

    lines: list[str] = []
    price = plan.get("price")
    seats = plan.get("seats") or ""
    prices = plan.get("prices") or ""
    n_hops = len(legs) - 2

    lines.append("")
    lines.append(f"**该线路没有直达车**，需经 {plan['hub']} 中转：")
    lines.append(f"  {' → '.join(legs)}")

    if prices:
        seat_text = "、".join(
            f"{p} 元（{s}）" for p, s in zip(prices.split("+"), seats.split("+"))
        )
        lines.append(f"  各程票价：{seat_text}")
    if price is not None:
        lines.append(f"  合计约 {price:.0f} 元/人，{people} 人单程约 {price * people:.0f} 元")

    if n_hops >= 2:
        lines.append(
            f"  **⚠ 需要 {n_hops} 次中转（共 {len(legs) - 1} 段车），"
            f"耗时长且换乘风险高 —— 不推荐火车出行，建议优先考虑飞机。**"
        )
    else:
        lines.append(
            f"  换乘时间请自行预留（同站建议 {TRANSIT_SAME_STATION_MIN} 分钟以上，"
            f"跨站建议 {TRANSIT_CROSS_STATION_MIN} 分钟以上）"
        )

    if plan.get("note"):
        lines.append(f"  说明：{plan['note']}")
    return lines


# ---------------------------------------------------------------- compare_transport

class CompareTransport(Tool):
    name = "compare_transport"
    description = (
        "比较从出发城市到目的地城市的多种交通方式（高铁/普速火车/飞机/自驾），"
        "给出票价、里程、门到门耗时和推荐。"
        "高铁与普速火车票价优先查 12306 实时数据（需给 start_date，默认查明天），"
        "其中普速火车过夜车按硬卧计价、短途按硬座计价；"
        "查不到时自动回退为估算；飞机/自驾为参考估算，非实时。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "origin": {"type": "string", "description": "出发城市，例如 上海"},
            "destination": {"type": "string", "description": "目的地城市，例如 杭州"},
            "people": {"type": "integer", "description": "出行人数，默认 2"},
            "start_date": {
                "type": "string",
                "description": (
                    "出发日期 YYYY-MM-DD。不填默认查明天（12306 预售期 14 天，"
                    "超期会自动回退为估算）"
                ),
            },
            "seat": {
                "type": "string",
                "description": (
                    "只影响**高铁**那一路的座席：二等座（默认）/ 一等座 / 商务座。"
                    "普速火车的座席由工具按是否过夜自动决定（过夜=硬卧、短途=硬座），"
                    "这里传硬卧/硬座不会改变普速那一路。"
                ),
            },
        },
        "required": ["origin", "destination"],
    }

    def run(self, origin: str, destination: str, people: int = 2,
            start_date: str = "", seat: str = "二等座") -> str:
        cities = {r["城市"].strip(): r for r in _read_csv("cities.csv")}
        rates = {r["方式"].strip(): r for r in _read_csv("transport_rates.csv")}
        routes = _read_csv("routes.csv")

        for name in (origin, destination):
            if name.strip() not in cities:
                raise ValueError(
                    f"没有城市「{name}」的坐标数据。目前支持：{', '.join(cities)}"
                )
        o, d = cities[origin.strip()], cities[destination.strip()]
        straight = haversine(float(o["纬度"]), float(o["经度"]), float(d["纬度"]), float(d["经度"]))
        km = straight * 1.2  # 绕行系数

        people = max(1, int(_num(people, 2)))

        # 出发日期：不填就查明天。晚上查当天会因车次已发走而严重失真。
        used_default_date = not str(start_date or "").strip()
        train_date = default_train_date() if used_default_date else str(start_date).strip()

        # 高铁实时票价（失败不影响流程，只是回退估算）
        rail = _rail_query(origin, destination, train_date, seat, people)

        def rate(mode: str) -> tuple[float, float]:
            row = rates.get(mode)
            if not row:
                return 0.0, 0.0
            return _num(row["单价元每公里"]), _num(row["固定费"])

        # 校准：如果 routes.csv 里有这条线路的真实参考价，优先采用
        calibrated = {}
        for r in routes:
            if r["出发"].strip() == origin.strip() and r["到达"].strip() == destination.strip():
                calibrated[r["方式"].strip()] = (_num(r["参考价"]), _num(r["参考时长"]))

        options = []

        # 高铁：优先用 12306 实时价，拿不到才回退估算
        g_rate, g_fixed = rate("高铁G")
        g_price, g_minutes = calibrated.get("高铁", (round((g_rate * km + g_fixed) / 5) * 5, km / 200 * 60))
        g_source = "估算"
        g_note = "市区到市区，准点"
        if rail["ok"]:
            pick = _pick_rail_price(rail["rows"], rail["seat"])
            if pick.get("ok"):
                g_price = pick["price"]
                g_minutes = (
                    _lishi_to_minutes(pick["fastest"].get("lishi")) or g_minutes
                )
                g_source = "12306 实时"
                kind = "G 字头" if pick["limited_to_g"] else "全部车次"
                g_note = (
                    f"该座席当日最低价（{rail['seat']}，{kind} {pick['count']} 趟）"
                )

        # ── 无直达车时改用中转方案 ────────────────────────────────
        transit = None
        if not rail["ok"] and "没有返回车次" in (rail.get("reason") or ""):
            transit = lookup_transit(origin, destination)
            if transit:
                t_legs = _transit_legs(transit)
                n_hops = max(1, len(t_legs) - 2)
                # 实时重算两段票价（用户要求，不用表里的快照价）
                live = _live_transit_price(t_legs, train_date)
                t_price = live["price"] if live["complete"] else transit.get("price")
                if live["complete"]:
                    transit = dict(transit)
                    transit["price"] = t_price
                    transit["prices"] = "+".join(
                        f"{p:.0f}" for p in live["prices"])
                    transit["seats"] = "+".join(live["seats"])
                    transit["note"] = (transit.get("note") or "") + \
                        "；两段票价已按本次查询日期实时重算"
                # 总耗时按每段各自里程算；坐标缺失时退回总里程折算
                t_minutes = transit_minutes(cities, t_legs, n_hops)
                if t_minutes is None:
                    t_minutes = km / 110 * 60 + TRANSIT_SAME_STATION_MIN * n_hops
                if t_price is not None:
                    g_price = t_price
                g_minutes = t_minutes
                g_source = "中转方案（实时）" if live["complete"] else "中转方案"
                g_note = f"无直达，经 {transit['hub']} 中转（{n_hops} 次换乘）"
                transit["_live"] = live

        options.append({
            "方式": "高铁",
            "时长": g_minutes,
            "门到门": g_minutes + 60,      # 家→站 30 + 提前 30 + 站→酒店 0（并入 60）
            "人均": g_price,
            "总价": g_price * people,
            "说明": g_note,
            "来源": g_source,
        })

        # 普速火车：过夜车按硬卧、短途按硬座（数据同样来自上面那次 12306 查询）
        slow_pick = _pick_slow_train(rail["rows"]) if rail["ok"] else {"ok": False, "reason": ""}
        if slow_pick.get("ok"):
            s_row = slow_pick["row"]
            s_minutes = _lishi_to_minutes(s_row.get("lishi")) or km / 90 * 60
            if slow_pick["overnight"]:
                s_note = (
                    f"过夜车（夜间约 {slow_pick['night_min'] / 60:.1f} 小时），"
                    f"按硬卧计价；硬座 {_parse_seat_prices(s_row).get('硬座', 0):.0f} 元但不建议"
                    if _parse_seat_prices(s_row).get("硬座") else
                    f"过夜车（夜间约 {slow_pick['night_min'] / 60:.1f} 小时），按硬卧计价"
                )
            else:
                s_note = (
                    f"不跨夜，硬座即可；历时 {s_row.get('lishi')}，比高铁慢但便宜"
                )
            options.append({
                "方式": "普速火车",
                "时长": s_minutes,
                "门到门": s_minutes + 60,     # 与高铁同口径
                "人均": slow_pick["price"],
                "总价": slow_pick["price"] * people,
                "说明": s_note,
                "来源": "12306 实时",
                "_slow": slow_pick,           # 供明细段渲染，不进表格
            })
        else:
            # 该线路没有普速车 / 查询失败：用里程估算兜底，来源如实标注
            s_rate, s_fixed = rate("普通列车")
            s_price = round((s_rate * km + s_fixed) / 5) * 5
            reason = slow_pick.get("reason") or "未取得 12306 数据"
            s_note = f"{reason}；以下为里程估算"
            s_source = "估算"
            s_minutes = km / 90 * 60
            if transit:
                t_price = transit.get("price")
                if t_price is not None:
                    s_price = t_price
                live = transit.get("_live") or {}
                s_source = "中转方案（实时）" if live.get("complete") else "中转方案"
                s_note = f"无直达，经 {transit['hub']} 中转（同高铁行的中转方案）"
                t_legs = _transit_legs(transit)
                t_n_hops = max(1, len(t_legs) - 2)
                priced_min = transit_minutes(cities, t_legs, t_n_hops)
                if priced_min is not None:
                    s_minutes = priced_min
            options.append({
                "方式": "普速火车",
                "时长": s_minutes,
                "门到门": s_minutes + 60,
                "人均": s_price,
                "总价": s_price * people,
                "说明": s_note,
                "来源": s_source,
                "_slow": None,
            })

        # 飞机：维持估算，明确标注非实时
        #
        # 有些城市本身没有民航机场（如苏州），cities.csv 的「飞机替代城市」
        # 列会指向实际要用的机场所在城市（苏州 -> 无锡硕放）。
        # 用户选择：飞机方案完全按替代城市算（飞行里程、时长、票价都用它），
        # 不去改坐标——苏州到别处的直线距离本身是对的，改坐标会污染天气查询。
        plane_city = str(o.get("飞机替代城市") or "").strip()
        plane_note = "机场远，安检与候机时间长；参考估算，非实时"
        plane_km = km
        if plane_city and plane_city in cities:
            alt = cities[plane_city]
            plane_km = haversine(
                float(alt["纬度"]), float(alt["经度"]),
                float(d["纬度"]), float(d["经度"]),
            ) * 1.2
            plane_note = (
                f"{origin}无机场，按{plane_city}硕放机场出发计算"
                f"（飞行里程 {plane_km:.0f} km）；参考估算，非实时"
            )

        a_rate, a_fixed = rate("飞机")
        if "飞机" in calibrated:
            a_price, a_minutes = calibrated["飞机"]
        else:
            a_price = round((a_rate * plane_km + a_fixed) / 10) * 10
            a_minutes = 90 + plane_km / 12
        options.append({
            "方式": "飞机",
            "时长": a_minutes,
            "门到门": a_minutes + 150,     # 家→机场 60 + 提前 90
            "人均": a_price,
            "总价": a_price * people,
            "说明": plane_note,
            "来源": "估算",
        })

        # 自驾
        fuel_rate, _ = rate("自驾油费")
        toll_rate, _ = rate("自驾过路费")
        car_total = (fuel_rate + toll_rate) * km
        options.append({
            "方式": "自驾",
            "时长": km / 80 * 60,
            "门到门": km / 80 * 60,
            "人均": car_total / people,
            "总价": car_total,
            "说明": "灵活，但疲劳、停车难（按整车油费+过路费计）",
            "来源": "估算",
        })

        lines = [f"{origin} → {destination}（{people} 人）"]
        if used_default_date:
            lines.append(
                f"查询日期：{train_date}（未指定出发日期，默认查明天——"
                f"查当天会因车次陆续发车而失真）"
            )
        else:
            lines.append(f"查询日期：{train_date}")
        lines.append("")
        lines.append(f"直线距离 {straight:.0f} km，按绕行系数估算实际里程约 {km:.0f} km")
        if calibrated:
            lines.append(f"该线路有 {len(calibrated)} 种方式的真实参考价，已用于校准")

        # 实时票价明细（成功时多给几行，失败时说明原因）
        if rail["ok"]:
            lines.append("")
            lines.extend(_rail_summary(rail, origin, destination, train_date, people))
        else:
            lines.append("")
            lines.append(f"高铁票价：{rail['reason']}")

        # 中转方案明细（无直达时才有）—— 三段车要明确提示不推荐火车
        if transit:
            lines.extend(transit_summary(transit, origin, destination, people))

        # 普速明细：过夜/硬卧的判定依据要让人看得见
        slow_op = next((o for o in options if o["方式"] == "普速火车"), None)
        if slow_op and slow_op.get("_slow"):
            lines.append("")
            lines.extend(_slow_summary(slow_op["_slow"], people))

        lines.append("")
        lines.append("| 方式 | 门到门 | 人均单程 | 往返合计 | 数据来源 | 说明 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for op in options:
            hours = op["门到门"] / 60
            lines.append(
                f"| {op['方式']} | 约 {hours:.1f} 小时 | {op['人均']:.0f} 元 "
                f"| {op['总价'] * 2:.0f} 元 | {op['来源']} | {op['说明']} |"
            )
        lines.append("")
        lines.append("注：「往返合计」= 人均单程 × 人数 × 2；调用 estimate_budget 时 transport 参数请传往返合计。")
        lines.append(
            "注：普速火车过夜车一律按**硬卧**计价，不用硬座；"
            "短途不跨夜才用硬座。票价只表示价格，不代表有票，购票前请自行确认余票。"
        )
        lines.append(
            f"注：所有车次均为 **{MIN_RAIL_DEPART_MIN // 60:02d}:00 之后出发**"
            f"（凌晨车已过滤，按用户要求不排早于 7 点的车）。"
        )

        # 推荐逻辑：按方式名取，避免 options 下标随增删错位
        def by_mode(name: str):
            return next((o for o in options if o["方式"] == name), None)

        high_speed, slow_rail = by_mode("高铁"), by_mode("普速火车")
        plane, drive = by_mode("飞机"), by_mode("自驾")

        # 只在「轨道类」里比：人少看总成本，人多且中等距离考虑自驾
        rail_pool = [o for o in (high_speed, slow_rail) if o]
        best = min(rail_pool, key=lambda o: o["总价"] + o["门到门"] * 1.5) if rail_pool else options[0]
        # 高铁人均单程 ≤ 100 元：直接选高铁，不再比价、也不考虑自驾。
        # 便宜到这个程度，省下的钱不值得让人多花几小时或去开长途。
        cheap_hsr = bool(high_speed and high_speed["人均"] <= CHEAP_HSR_MAX)
        if cheap_hsr:
            best = high_speed
        elif people >= 3 and km < 600 and drive:
            best = drive
        # 极长途且普速明显不划算时，飞机更合理
        if not cheap_hsr and km > 1200 and plane and plane["总价"] < best["总价"]:
            best = plane

        lines.append("")
        lines.append(
            f"推荐：{best['方式']}（门到门约 {best['门到门'] / 60:.1f} 小时，"
            f"{people} 人单程 {best['总价']:.0f} 元，往返共 {best['总价'] * 2:.0f} 元）"
        )
        if cheap_hsr:
            lines.append(
                f"（高铁二等座人均 {high_speed['人均']:.0f} 元，"
                f"未超过 {CHEAP_HSR_MAX} 元，按规则直接选高铁）"
            )

        # 口径说明要按「每一行实际的数据来源」来写，不能只看 rail 查询是否成功：
        # 有些线路能查到车次，但高铁没有二等座报价 / 没有普速车次，
        # 那几行其实是估算。笼统写「都是实时」会误导。
        real_modes = [o["方式"] for o in options if o["来源"] == "12306 实时"]
        transit_live = [o["方式"] for o in options
                        if o["来源"] == "中转方案（实时）"]
        transit_snap = [o["方式"] for o in options if o["来源"] == "中转方案"]
        est_modes = [o["方式"] for o in options
                     if o["来源"] not in ("12306 实时", "中转方案", "中转方案（实时）")]
        marker = "**中转方案（实时）**"
        if real_modes or transit_live or transit_snap:
            parts = []
            if real_modes:
                parts.append(f"{'/'.join(real_modes)} 为 12306 实时查询（{train_date}"
                             + (f"，高铁取 {rail['seat']}" if rail.get("seat") else "")
                             + "）")
            if transit_live:
                parts.append(
                    f"{'/'.join(transit_live)} 为{marker}"
                    f"（经 {transit['hub']}，各段票价按 {train_date} 实时重算）"
                )
            if transit_snap:
                parts.append(
                    f"{'/'.join(transit_snap)} 为**中转方案**"
                    f"（经 {transit['hub']}，价格来自实测中转表）"
                )
            if est_modes:
                parts.append(f"{'/'.join(est_modes)} 为估算值，非实时")
            lines.append("票价口径：" + "；".join(parts) + "，实际以购票平台为准。")
        else:
            reason = rail.get("reason") or "未取得 12306 数据"
            lines.append(
                f"票价口径：本次全部为参考估算（{reason}），"
                f"里程×单价计算，部分线路用真实参考价校准，实际以购票平台为准。"
            )
        return "\n".join(lines)


# ---------------------------------------------------------------- estimate_budget

class EstimateBudget(Tool):
    name = "estimate_budget"
    description = (
        "估算旅行预算：交通、住宿、餐饮、市内交通、门票。"
        "档次可选 经济 / 舒适 / 高档。返回分项金额、人均与总计。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "days": {"type": "integer", "description": "旅行天数，例如 3"},
            "people": {"type": "integer", "description": "人数，默认 2"},
            "level": {"type": "string", "description": "档次：经济 / 舒适 / 高档，默认 舒适"},
            "transport": {"type": "number", "description": "往返大交通总额（元），不填按 500/人 计"},
            "tickets": {"type": "number", "description": "门票总额（元／人），不填按 150/人 计"},
            "intra_city": {
                "type": "number",
                "description": "市内交通总额（元，整车）。传 plan_itinerary 返回的「景点间市内交通」，不填则按档次固定值估算",
            },
            "ignore_transport": {
                "type": "boolean",
                "description": (
                    "用户明确说不考虑往返交通时传 true。"
                    "此时「交通（往返）」一栏记 0 元，不计入预算"
                ),
            },
        },
        "required": ["days"],
    }

    LEVELS = {
        "经济": {"hotel": 200, "meal": 100, "local": 30},
        "舒适": {"hotel": 400, "meal": 150, "local": 50},
        "高档": {"hotel": 750, "meal": 250, "local": 100},
    }

    def run(self, days: int, people: int = 2, level: str = "舒适",
            transport: float = 0, tickets: float = 0, intra_city: float = 0,
            ignore_transport: bool = False) -> str:
        days = max(1, int(_num(days, 3)))
        people = max(1, int(_num(people, 2)))
        plan = self.LEVELS.get(str(level).strip(), self.LEVELS["舒适"])
        nights = max(1, days - 1)
        rooms = math.ceil(people / 2)

        hotel = plan["hotel"] * rooms * nights
        meal = plan["meal"] * people * days
        given_intra = _num(intra_city, 0)
        local = given_intra if given_intra > 0 else plan["local"] * people * days
        ticket_total = _num(tickets, 150) * people
        # transport 传的是"往返总额"；没传就按 500 元/人·单程 估算往返。
        # 用户明确说不考虑往返交通时记 0 —— 仍保留这一行，
        # 因为 web_app / parse_budget_items 都按固定列结构读表格。
        given_transport = _num(transport, 0)
        if ignore_transport:
            transport_total, transport_basis = 0.0, "按用户要求不计往返交通"
        else:
            transport_total = given_transport if given_transport > 0 else 500 * people * 2
            transport_basis = f"{people} 人往返"

        rows = [
            ("交通（往返）", transport_basis, transport_total),
            ("住宿", f"{rooms} 间 × {nights} 晚，{plan['hotel']} 元/间", hotel),
            ("餐饮", f"{plan['meal']} 元/人/天", meal),
            ("市内交通", "按行程景点间打车" if given_intra > 0 else f"{plan['local']} 元/人/天", local),
            ("门票", f"{_num(tickets, 150):.0f} 元/人 × {people} 人", ticket_total),
        ]
        total = sum(v for _, _, v in rows)

        lines = [
            f"{days} 天 {people} 人 · {level}档预算估算",
            "",
            "| 项目 | 计算口径 | 金额 | 占比 |",
            "| --- | --- | --- | --- |",
        ]
        for name, basis, value in rows:
            share = (value / total * 100) if total else 0
            lines.append(f"| {name} | {basis} | {value:.0f} 元 | {share:.0f}% |")
        lines.append(f"| **合计** | {days} 天 {people} 人 | **{total:.0f} 元** | 100% |")
        lines.append(f"| 人均 | — | {total / people:.0f} 元 | — |")
        lines.append("")
        intra_text = (
            f"市内交通按行程实际估算 {local:.0f} 元（整车）"
            if given_intra > 0
            else f"市内交通 {plan['local']} 元/人/天"
        )
        lines.append(
            f"说明：住宿按 {rooms} 间×{nights} 晚、{plan['hotel']} 元/间估算；"
            f"餐饮 {plan['meal']} 元/人/天；{intra_text}。"
        )
        lines.append("以上为估算值，实际以预订价格为准。")
        _dump_json("budget.json", {
            "days": days, "people": people, "level": level,
            "items": [{"name": n, "basis": b, "amount": round(v)} for n, b, v in rows],
            "total": round(total),
            "per_person": round(total / people),
        })
        return "\n".join(lines)


# ---------------------------------------------------------------- plan_itinerary

def _resolve_must(city: str, name: str, spots: list[dict], foods: list[dict]) -> dict:
    """把用户指定的地点解析成可排程的条目。

    优先级：景点库 → 美食库 → 自定义（区域未知，位置需用户自行确认）。
    """
    for r in spots:
        if name in r["名称"] or r["名称"] in name:
            item = dict(r)
            item["_must"] = True
            return item
    for f in foods:
        if name in f["名称"] or f["名称"] in name:
            return {
                "城市": city, "名称": f["名称"], "区域": f.get("_区域", ""),
                "门票": "0", "建议时长": "60", "置信度": "已核", "标签": "美食",
                "适合季节": "全年", "需预约": "否",
                "备注": f"你指定的店铺（人均约 {f.get('_人均', 0):.0f} 元）",
                "_price": 0.0, "_minutes": 60, "_tags": ["美食"], "_score": 0, "_must": True,
            }
    return {
        "城市": city, "名称": name, "区域": "", "门票": "0", "建议时长": "60",
        "置信度": "待填", "标签": "指定", "适合季节": "全年", "需预约": "否",
        "备注": "你自定义的地点，位置与开放时间请自行确认",
        "_price": 0.0, "_minutes": 60, "_tags": ["指定"], "_score": 0, "_must": True,
    }


class PlanItinerary(Tool):
    name = "plan_itinerary"
    description = (
        "把一个城市的景点分配到每一天，返回每日行程。"
        "算法：先按区域聚类，再在每日时长和景点数约束下贪心填充，同一天的景点尽量同区域。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "city": {"type": "string", "description": "城市名"},
            "days": {"type": "integer", "description": "天数"},
            "pace": {"type": "string", "description": "节奏：紧凑 / 悠闲，默认 舒适"},
            "tags": {"type": "string", "description": "偏好标签，多个用 | 分隔，可不填"},
            "must_visit": {
                "type": "string",
                "description": (
                    "用户点名要求去的具体地点（店铺名或景点名），多个用逗号分隔。"
                    "只填用户明确说要去的地方，不要自己编。"
                ),
            },
            "exclude": {
                "type": "string",
                "description": "用户明确说不要去的景点，多个用逗号分隔（例如「第二天太满了，去掉城隍阁」）",
            },
            "max_spots": {
                "type": "integer",
                "description": "每天最多安排几个景点。用户要求「每天少排一个」「别太满」时传 2 或 1；不填按节奏默认值",
            },
            "origin": {
                "type": "string",
                "description": (
                    "出发城市。留空时按默认出发地（北京）排时间窗；"
                    "首日按抵达时刻起排、末日按发车时刻前收"
                ),
            },
            "start_date": {
                "type": "string",
                "description": "出发日期 YYYY-MM-DD，配合 origin 使用；留空则默认明天",
            },
            "travel_mode": {
                "type": "string",
                "description": (
                    "去程交通方式：飞机 / 高铁 / 普速。留空表示自动"
                    "（高铁二等座≤100 元时直接选高铁，否则先找夕发朝至普速）。"
                    "用户说「坐飞机去」就填飞机，说「坐高铁」就填高铁"
                ),
            },
            "ignore_transport": {
                "type": "boolean",
                "description": (
                    "用户明确说「不考虑出发地/往返交通」时传 true。"
                    "此时不排时间窗，每天固定 09:00 出发"
                ),
            },
        },
        "required": ["city", "days"],
    }

    PACE = {
        "紧凑": {"max_minutes": 480, "max_spots": 3},
        "舒适": {"max_minutes": 360, "max_spots": 3},
        "悠闲": {"max_minutes": 240, "max_spots": 2},
    }

    def run(self, city: str, days: int, pace: str = "舒适", tags: str = "",
            must_visit: str = "", exclude: str = "", max_spots: int = 0,
            origin: str = "", start_date: str = "",
            travel_mode: str = "", ignore_transport: bool = False) -> str:
        days = max(1, int(_num(days, 3)))
        rule = dict(self.PACE.get(str(pace).strip(), self.PACE["舒适"]))
        # 用户是否**显式**限制过每天景点数。这决定了下午补位和晚间能不能多排：
        #   用户说了「别排那么多」→ 严格控制，绝不超过
        #   只是节奏默认值     → 允许补到 FILL_EXTRA_SPOTS 个（否则下午空着没人管）
        user_max_spots = bool(max_spots) and int(max_spots) > 0
        if user_max_spots:
            rule["max_spots"] = max(1, int(max_spots))
        # 晚间延长允许的景点数上限
        evening_room = rule["max_spots"] if user_max_spots else rule["max_spots"] + 1
        # 下午补位的景点数上限（比晚间再宽一点：补位不限品类）
        fill_room = rule["max_spots"] if user_max_spots else rule["max_spots"] + FILL_EXTRA_SPOTS
        wanted = _split_tags(tags)
        banned = {x.strip() for x in _split_tags(exclude) if x.strip()}

        # 交通时间窗。三种情形：
        #   ① 用户明确说不管往返交通 → 不算窗口，每天 09:00–20:00
        #   ② 用户给了出发地        → 按他说的算
        #   ③ 没说出发地            → 按默认出发地（北京）算
        # 没填出发地就完全不排窗口，会让"默认北京"这条规则失效，
        # 所以这里用 DEFAULT_ORIGIN 兜底，而不是保留空白。
        if ignore_transport:
            effective_origin = ""
        else:
            effective_origin = origin.strip() or DEFAULT_ORIGIN
            # 出发地就是目的地（例如默认北京、目的地也是北京）→ 不存在城际交通
            if effective_origin == city.strip():
                effective_origin = ""

        win = _travel_window(effective_origin, city.strip(), days,
                             (str(start_date).strip() or default_train_date()),
                             travel_mode.strip())
        first_start = win["first_start_min"] if effective_origin else DAY_START_MIN
        last_end = win["last_end_min"] if effective_origin else EVENING_CAP_MIN
        if ignore_transport:
            win["lines"] = []
            win["notes"].append("按用户要求不考虑出发地与往返交通，每天 09:00 起排")

        rows = [r for r in _read_csv("spots.csv") if r["城市"].strip() == city.strip()]
        if not rows:
            cities = sorted({r["城市"].strip() for r in _read_csv("spots.csv")})
            raise ValueError(f"没有城市「{city}」的数据。目前支持：{', '.join(cities)}")

        pool = []
        excluded_closed = 0
        for r in rows:
            if r["名称"].strip() in banned:
                continue
            info = _parse_price_cell(r["门票"])
            # 不对外开放的地点不进候选池——排进行程等于让用户白跑
            if info["kind"] == "closed":
                excluded_closed += 1
                continue
            r["_tags"] = _split_tags(r["标签"])
            r["_price"] = info["value"]
            r["_price_info"] = info
            r["_minutes"] = int(_num(r["建议时长"], 90))
            # 三维标签：优先用 spots.csv 里打好的列；还没打标的（比如人工新加的行）
            # 用 spot_traits 现算兜底，避免排程因为缺列直接失去依据
            traits = spot_traits.classify(r)
            r["_cat"] = (r.get("类别") or "").strip() or traits["类别"]
            r["_stamina"] = (r.get("体力") or "").strip() or traits["体力"]
            r["_slot"] = (r.get("时段") or "").strip() or traits["时段"]
            r["_score"] = sum(2 for t in wanted if t in r["_tags"]) + (1 if r["_price"] == 0 else 0)
            pool.append(r)

        if not pool:
            raise ValueError(
                f"没有城市「{city}」可安排的景点"
                + (f"（{excluded_closed} 个地点不对外开放）" if excluded_closed else "")
            )

        # 按区域分桶，桶内按评分从高到低
        by_area: dict[str, list[dict]] = defaultdict(list)
        for r in pool:
            by_area[r["区域"].strip()].append(r)
        for bucket in by_area.values():
            bucket.sort(key=lambda r: (-r["_score"], r["_price"] if r["_price"] is not None else 10**9))

        # 区域按"可游览总时长"降序
        area_order = sorted(by_area, key=lambda a: -sum(x["_minutes"] for x in by_area[a]))

        itinerary: list[list[dict]] = [[] for _ in range(days)]
        used: set[str] = set()

        # 给每一天指定一个"主区域"：区域够多就一天一区，不够就轮流
        day_area: list[str] = []
        if len(area_order) >= days:
            day_area = area_order[:days]
        else:
            day_area = [area_order[i % len(area_order)] for i in range(days)]

        def _day_bounds(i: int) -> tuple[int, int]:
            """第 i 天的可用边界（含交通时间窗）。"""
            start = first_start if i == 0 else DAY_START_MIN
            end = last_end if i == days - 1 else EVENING_CAP_MIN
            return start, end

        def _day_end(i: int) -> float:
            """第 i 天按时间轴算出的实际结束时刻。"""
            start, _ = _day_bounds(i)
            return _day_timeline(itinerary[i], start_min=start, meals=True)[1]

        def take(area: str, i: int) -> bool:
            """从 area 里取一个还没用过、且放得下的景点放进第 i 天。

            容量判断改成**按时间轴实际结束时刻**，不再累加景点时长。
            以前的 `sum(_minutes) <= 360` 不含转移和吃饭，
            所以"6 小时档"实际只占 3–4 小时，下午就空出来了。
            """
            day = itinerary[i]
            if len(day) >= rule["max_spots"]:
                return False
            start, end_limit = _day_bounds(i)
            for spot in by_area.get(area, []):
                if spot["名称"] in used:
                    continue
                probe = sorted(day + [spot], key=_slot_sort_key)
                _, end_minute = _day_timeline(
                    probe, start_min=start, rest_extra_min=_rest_extra(probe), meals=True)
                if end_minute > end_limit:
                    continue
                day.append(spot)
                used.add(spot["名称"])
                return True
            return False

        def _rest_extra(spots: list[dict]) -> int:
            """重体力日要给景点间留休息。"""
            return REST_EXTRA_MIN if any(
                s.get("_stamina") == "需要体力" for s in spots) else 0


        # 第一轮：每天装满自己的主区域（这样不同天去不同片区，减少来回奔波）
        for i in range(days):
            while take(day_area[i], i):
                pass

        # 第二轮：每天不足 2 个景点时，从剩余景点最多的区域借，保证每天有内容
        for i in range(days):
            while len(itinerary[i]) < min(2, rule["max_spots"]):
                remaining = {
                    area: [s for s in bucket if s["名称"] not in used]
                    for area, bucket in by_area.items()
                }
                remaining = {a: v for a, v in remaining.items() if v}
                if not remaining:
                    break
                richest = max(remaining, key=lambda a: len(remaining[a]))
                if not take(richest, i):
                    break

        notes = _notes_map()
        foods = _food_rows(city)
        # 晚间的说明/体力衔接说明会被写进每天的「排程理由」，先攒起来
        day_notes: dict[int, list[str]] = defaultdict(list)

        def _sort_day(i: int) -> None:
            """按时段排序（规则 2）。"""
            itinerary[i].sort(key=_slot_sort_key)

        def _is_heavy_day(i: int) -> bool:
            return any(s.get("_stamina") == "需要体力" for s in itinerary[i])

        def _is_light_spot(spot: dict) -> bool:
            return spot.get("_stamina") != "需要体力"

        # ---------------- pass 1：先按时段排一遍 ----------------
        for i in range(days):
            _sort_day(i)

        # ---------------- pass 2：体力平衡（规则 4） ----------------
        #
        # 前一天爬山/长时间步行，后一天尽量安排轻松的。做法是"同类换出"：
        # 只在第 i 天自己的区域里找更轻的替补，不动跨区结构
        # （跨区换会把原本合理的"一天一片区"打散，得不偿失）。
        # 换不到就如实说明，绝不假装做到。
        for i in range(1, days):
            if not _is_heavy_day(i - 1) or not _is_heavy_day(i):
                continue
            day = itinerary[i]
            heavy = [s for s in day if s.get("_stamina") == "需要体力"]
            if not heavy:
                continue
            # 当天可能横跨多个区，按景点所在区域逐个找替补
            swapped = False
            for victim in sorted(heavy, key=lambda s: (s.get("_minutes") or 0, s.get("名称") or "")):
                area = (victim.get("区域") or "").strip()
                _, end_limit = _day_bounds(i)
                start, _ = _day_bounds(i)
                candidates = [
                    s for s in by_area.get(area, [])
                    if s["名称"] not in used
                    and _is_light_spot(s)
                    and s.get("_cat") not in EVENING_CATEGORIES
                ]
                # 容量按时间轴判断，跟 take() 同一口径
                candidates = [
                    s for s in candidates
                    if _day_timeline(
                        sorted([x for x in day if x is not victim] + [s], key=_slot_sort_key),
                        start_min=start, meals=True)[1] <= end_limit
                ]
                if not candidates:
                    continue
                # 优先挑体力最轻的，其次时长短的
                candidates.sort(key=lambda s: (
                    {"轻松不累": 0, "强度适中": 1}.get(s.get("_stamina"), 2),
                    s["_minutes"], s.get("名称") or "",
                ))
                pick = candidates[0]
                day.remove(victim)
                day.append(pick)
                used.discard(victim["名称"])
                used.add(pick["名称"])
                day_notes[i].append(
                    f"Day{i + 1} 原本要承接前一天的体力消耗，"
                    f"已把「{victim['名称']}」换成较轻的「{pick['名称']}」"
                )
                swapped = True
                break
            if not swapped:
                day_notes[i].append(
                    f"同区域已没有更轻的替代景点，Day{i + 1} 仍承接前一天的体力消耗，"
                    f"建议放慢节奏、留出休息时间"
                )

        # ---------------- pass 3：晚间延长（规则 3） ----------------
        #
        # 条件：当天没有爬山/大量步行 + 还没排满 + 能赶在 20:00 前结束。
        # 用户显式要求的 max_spots 优先级高于"多排一个"，
        # 所以 max_spots 已满的天不会延长。
        for i in range(days):
            day = itinerary[i]
            if not day:
                continue
            if _is_heavy_day(i):
                # 当天已经爬山了，别再往上加
                continue
            if len(day) >= evening_room:
                continue
            # 从全城（同区域优先）找可排到晚间的景点
            evening_pool = [
                s for s in pool
                if s["名称"] not in used and s.get("_cat") in EVENING_CATEGORIES
            ]
            if not evening_pool:
                # 当天可能本来就排进了商业街/夜景（区聚类时带进来的），
                # 这时候不该说"本城没有夜间景点"——那是自相矛盾
                if any(s.get("_cat") in EVENING_CATEGORIES for s in day):
                    day_notes[i].append("当天已有夜间时段景点，不再追加")
                else:
                    day_notes[i].append(
                        "本城库内没有可排的夜间景点（商业街 / 夜市 / 夜景），当天按白天结束"
                    )
                continue
            areas_today = {(s.get("区域") or "").strip() for s in day}
            evening_pool.sort(key=lambda s: (
                0 if (s.get("区域") or "").strip() in areas_today else 1,
                -s["_minutes"], s.get("名称") or "",
            ))
            added = False
            d_start, d_end_limit = _day_bounds(i)
            for cand in evening_pool:
                # 先给候选打上"这次排晚间"的标记，再算时刻。
                # 不标记的话，商业街区（时段=午后）会被当成下午景点，
                # 永远过不了"18:00 之后"这道门控——晚间延长就形同虚设。
                cand["_evening"] = True
                trial = sorted(day + [cand], key=_slot_sort_key)
                events, end_minute = _day_timeline(
                    trial, start_min=d_start, rest_extra_min=_rest_extra(trial), meals=True)
                item = next((e for e in events
                             if e["kind"] == "spot" and e["spot"] is cand), None)
                if (item is None or item["start"] < EVENING_START_MIN
                        or end_minute > min(EVENING_CAP_MIN, d_end_limit)):
                    cand.pop("_evening", None)
                    continue
                day[:] = trial
                used.add(cand["名称"])
                day_notes[i].append(
                    f"当天没有爬山或长时间步行，晚间加入「{cand['名称']}」"
                    f"（{_clock(item['start'])}-{_clock(item['end'])}），"
                    f"全天 {_clock(end_minute)} 结束"
                )
                added = True
                break
            if not added:
                _, end_minute = _day_timeline(
                    day, start_min=d_start, rest_extra_min=_rest_extra(day), meals=True)
                if end_minute > min(EVENING_CAP_MIN, d_end_limit):
                    day_notes[i].append(
                        f"当天已排到 {_clock(end_minute)}，不再增加景点"
                    )
                elif any(s.get("_cat") in EVENING_CATEGORIES for s in day):
                    day_notes[i].append("当天已有夜间时段景点，不再追加")
                else:
                    day_notes[i].append("晚间没有能赶上的景点，当天按白天结束")

        # ---------------- pass 4：补满下午 ----------------
        #
        # 这一趟是最后加上的，因为它要等排序/体力平衡/晚间延长都定下来，
        # 才知道每天到底还剩多少空档。
        #
        # 实测（16 城 × 3 天）39% 的日子 15:00 前就结束了、窗口只用了 65%，
        # 根因是每天景点数被硬卡在 3 个。这里把它补起来：
        # 只要结束得早于 FILL_UNTIL_MIN，就从剩余池子里继续加，直到排满。
        for i in range(days):
            if not itinerary[i]:
                continue
            d_start, d_end_limit = _day_bounds(i)
            filled = 0
            while len(itinerary[i]) < fill_room:
                _, end_minute = _day_timeline(
                    itinerary[i], start_min=d_start,
                    rest_extra_min=_rest_extra(itinerary[i]), meals=True)
                if end_minute >= FILL_UNTIL_MIN:
                    break
                areas_today = {(s.get("区域") or "").strip() for s in itinerary[i]}
                cands = [
                    s for s in pool
                    if s["名称"] not in used
                    # 补位不限于晚间品类，但如果会排到 18:00 后就只能是夜间类
                    and (s.get("_cat") in EVENING_CATEGORIES or s.get("_slot") != "晚上")
                ]
                if not cands:
                    break
                cands.sort(key=lambda s: (
                    0 if (s.get("区域") or "").strip() in areas_today else 1,
                    _slot_sort_key(s),
                ))
                placed = False
                for cand in cands:
                    trial = sorted(itinerary[i] + [cand], key=_slot_sort_key)
                    events, end2 = _day_timeline(
                        trial, start_min=d_start,
                        rest_extra_min=_rest_extra(trial), meals=True)
                    item = next((e for e in events
                                 if e["kind"] == "spot" and e["spot"] is cand), None)
                    if item is None:
                        continue
                    # 18:00 后开始的景点必须是商业街/夜市/夜景（规则 3 的硬门控）
                    if item["start"] >= EVENING_START_MIN and cand.get("_cat") not in EVENING_CATEGORIES:
                        continue
                    if end2 > min(EVENING_CAP_MIN, d_end_limit):
                        continue
                    itinerary[i][:] = trial
                    used.add(cand["名称"])
                    placed = True
                    filled += 1
                    break
                if not placed:
                    break
            if filled:
                day_notes[i].append(
                    f"下午原本结束较早，已补排 {filled} 个景点把当天填满"
                    f"（补到 {_clock(_day_timeline(itinerary[i], start_min=d_start)[1])}）"
                )

        # 三趟都跑完再统一排一次，保证最终顺序仍然是"上午→白天→午后→晚上"
        for i in range(days):
            _sort_day(i)

        lines = [f"{city} {days} 天行程（{pace}节奏，偏好：{tags or '不限'}）", ""]

        # 用户指定的必去地点：优先塞进"同区域的那一天"，否则塞进当天最闲的一天
        placed: list[tuple[str, int, str]] = []
        if must_visit:
            for raw in _split_tags(must_visit):
                name = raw.strip()
                if not name:
                    continue
                item = _resolve_must(city, name, rows, foods)
                # 用户指定的地点也要有时段/体力，否则会插到早上或者被晚间门控判错
                traits = spot_traits.classify(item)
                item["_cat"] = (item.get("类别") or "").strip() or traits["类别"]
                item["_stamina"] = (item.get("体力") or "").strip() or traits["体力"]
                item["_slot"] = (item.get("时段") or "").strip() or traits["时段"]
                target = None
                if item["区域"]:
                    for idx, day in enumerate(itinerary):
                        if any(s["区域"] == item["区域"] for s in day):
                            target = idx
                            break
                if target is None:
                    target = min(range(days), key=lambda idx: sum(s["_minutes"] for s in itinerary[idx]))
                if all(s["名称"] != item["名称"] for s in itinerary[target]):
                    # 不再 insert(0)——那会把夜景景点塞到早上。插入后走同一套排序键。
                    itinerary[target].append(item)
                    itinerary[target].sort(key=_slot_sort_key)
                placed.append((item["名称"], target + 1, item.get("备注", "")))
            if placed:
                lines.append("## 你指定的地点")
                lines.append("")
                lines.append("| 地点 | 安排到 | 说明 |")
                lines.append("| --- | --- | --- |")
                for nm, day_no, tip in placed:
                    lines.append(f"| {nm} | 第 {day_no} 天 | {tip} |")
                lines.append("")
                lines.append("成品里请保留这些地点，并在对应那天用 ★ 标出（表示用户指定）。")
                lines.append("")

        used_foods: set[str] = set()
        food_lines: list[tuple[int, str, list[str]]] = []
        total_ticket = 0.0
        total_transfer_cost = 0
        total_unknown = 0
        for i, day in enumerate(itinerary, start=1):
            if not day:
                lines.append(f"Day{i}：暂无可安排景点（景点数不足）")
                continue
            areas = {s["区域"] for s in day if s["区域"].strip()}
            minutes = sum(s["_minutes"] for s in day)
            # 待查(None)不计入门票合计，避免把"不知道"算成 0 元
            known = [s["_price"] for s in day if s["_price"] is not None]
            price = sum(known)
            unknown_n = sum(1 for s in day if s["_price"] is None)
            total_ticket += price
            total_unknown += unknown_n

            # 先算当天景点之间的转移
            transfers = []
            for idx in range(1, len(day)):
                transfers.append(estimate_transfer(day[idx - 1], day[idx]))
            move_minutes = sum(taxi_of(t, 20, 30)[0] for t in transfers)
            move_cost = sum(taxi_of(t, 20, 30)[1] for t in transfers)
            total_transfer_cost += move_cost

            move_text = f"，含路上约 {move_minutes} 分钟" if transfers else ""
            lines.append(f"### Day{i}｜{'、'.join(sorted(areas)) if areas else '你指定的地点'}")
            # 交通时间窗：只在有有效出发地时出现，且不放进 ### 标题里
            # （parse_first_area 靠 `### Day1｜` 那条正则取区域，标题不能加料）
            d_start, d_end_limit = _day_bounds(i - 1)
            if effective_origin and win["lines"] and (i == 1 or i == days):
                for w in win["lines"]:
                    if i == 1 and "去程" in w:
                        lines.append(w)
                    elif i == days and "回程" in w:
                        lines.append(w)
            # 门票口径：明确价才计入；不明/多价单独说明，不混入金额
            day_ambig = sum(1 for s in day if s.get("_price_info", {}).get("kind") == "ambiguous")
            ticket_text = (
                "门票免费" if (known and price == 0 and not unknown_n and not day_ambig)
                else f"门票 {price:.0f} 元/人"
            )
            notes_day = []
            if unknown_n:
                notes_day.append(f"{unknown_n} 个票价不明")
            if day_ambig:
                notes_day.append(f"{day_ambig} 个多来源报价不一")
            if notes_day:
                ticket_text += f"（另有 {'、'.join(notes_day)}）"
            # 当日体力负荷 + 预计结束时刻（跟时间轴图同一份 _day_timeline 数据）
            heavy_n = sum(1 for s in day if s.get("_stamina") == "需要体力")
            if heavy_n:
                stamina_text = "偏重"
            elif any(s.get("_stamina") == "强度适中" for s in day):
                stamina_text = "中等"
            else:
                stamina_text = "轻度"
            events, end_minute = _day_timeline(
                day, start_min=d_start, rest_extra_min=_rest_extra(day), meals=True)
            # 景点实际占用的时长（晚饭并入时会长于 spots.csv 里的建议时长）
            real_span = {
                id(e["spot"]): (e["start"], e["end"])
                for e in events if e["kind"] == "spot"
            }
            over_cap = "（已超 20:00）" if end_minute > EVENING_CAP_MIN else ""
            lines.append(
                f"{' · '.join(s['名称'] for s in day)}｜游览约 {minutes // 60} 小时{move_text}，"
                f"{ticket_text}"
            )
            lines.append(
                f"体力：{stamina_text}｜预计 {_clock(end_minute)} 结束{over_cap}"
            )
            lines.append("")
            lines.append("| 景点 | 时段 | 时长 | 门票 | 看点 | 衔接下一站 |")
            lines.append("| --- | --- | --- | --- | --- | --- |")
            for spot_idx, s in enumerate(day):
                price_text = s["_price_info"]["text"] if "_price_info" in s else "待查"
                note = notes.get(s["名称"], "") or "—"
                # 表格里的时段要反映**实际安排在什么时候**，不是它的天生属性。
                # 商业街区天生是「午后」，但被晚间延长挑中后实际排在 18:00，
                # 这时还写「午后」就跟下面那行"18:00-20:00"自相矛盾了。
                shown_slot = "晚上" if s.get("_evening") else (s.get("_slot") or "白天")
                # 时长要写**实际占用**：晚饭并入商业街时，45 分钟会变成 120 分钟。
                # 照抄 spots.csv 的建议时长会跟下面「18:00-19:15 晚饭在此解决」自相矛盾。
                span = real_span.get(id(s))
                shown_minutes = (
                    int(round(span[1] - span[0])) if span else s["_minutes"]
                )
                if spot_idx < len(transfers):
                    t = transfers[spot_idx]
                    tm, tc = taxi_of(t, 20, 30)
                    real = t.get("real") or {}
                    tr = real.get("transit") or {}
                    if tr.get("minutes") is not None:
                        # 有真实公交数据时把两种方式都写出来，用户自己权衡
                        next_text = (
                            f"打车约 {tm} 分钟 {tc} 元；"
                            f"公交约 {tr['minutes']:.0f} 分钟"
                            + (f" {tr['fare']:.1f} 元" if tr.get("fare") is not None else "")
                        )
                    else:
                        next_text = f"打车约 {tm} 分钟 {tc} 元"
                else:
                    next_text = "—"
                lines.append(
                    f"| {'★ ' if s.get('_must') else ''}{s['名称']} "
                    f"| {shown_slot} | {shown_minutes} 分钟 "
                    f"| {price_text} | {note} | {next_text} |"
                )
            lines.append("")
            # 吃饭与休息单独成行，不塞进表格（表格列变了会破坏下游解析）
            for e in events:
                if e["kind"] == "lunch":
                    lines.append(f"· {_clock(e['start'])}-{_clock(e['end'])} 午饭")
                elif e["kind"] == "dinner":
                    if e["meta"].get("embedded"):
                        lines.append(
                            f"· {_clock(e['start'])}-{_clock(e['end'])} "
                            f"晚饭在「{e['meta'].get('at', '')}」游览时解决"
                            f"（已含在景点时长里）"
                        )
                    else:
                        lines.append(f"· {_clock(e['start'])}-{_clock(e['end'])} 晚饭")
                elif e["kind"] == "rest":
                    lines.append(
                        f"· {_clock(e['start'])}-{_clock(e['end'])} 休息 30 分钟"
                        f"（当天体力消耗大）"
                    )
            if any(e["kind"] in ("lunch", "dinner", "rest") for e in events):
                lines.append("")
            lines.append(f"提示：{BREAKFAST_NOTE}，不计入时间轴。")
            # 排程理由：说清「为什么这么排」——同区聚类、时段排序、体力衔接/晚间延长
            reason_bits = []
            if len(areas) == 1:
                reason_bits.append(f"当日景点同属{next(iter(areas))}，可减少往返奔波")
            heavy_in_day = [s["名称"] for s in day if s.get("_stamina") == "需要体力"]
            if heavy_in_day:
                if day and day[0].get("_stamina") == "需要体力":
                    reason_bits.append(
                        f"「{'、'.join(heavy_in_day)}」需要体力，排在当天最前面，趁体力好时走"
                    )
                else:
                    reason_bits.append(
                        f"「{'、'.join(heavy_in_day)}」需要体力，建议趁早去、留足时间"
                    )
            reason_bits.extend(day_notes.get(i - 1, []))
            if reason_bits:
                lines.append("排程理由｜" + "；".join(reason_bits) + "。")

            # 美食不在每日行程里逐餐罗列，收集起来单独成节
            if foods:
                day_areas_ordered = list(dict.fromkeys(s["区域"].strip() for s in day))

                def pick_food(slot_kw: str):
                    """优先级：同区且时段匹配 → 同区任意 → 时段匹配 → 任意。"""
                    for area in day_areas_ordered:
                        for f in foods:
                            if (f["_区域"] == area and f["名称"] not in used_foods
                                    and slot_kw in f.get("时段", "")):
                                return f
                    for area in day_areas_ordered:
                        for f in foods:
                            if f["_区域"] == area and f["名称"] not in used_foods:
                                return f
                    for f in foods:
                        if f["名称"] not in used_foods and slot_kw in f.get("时段", ""):
                            return f
                    for f in foods:
                        if f["名称"] not in used_foods:
                            return f
                    return None

                picks = []
                for slot in ("午餐", "晚餐"):
                    item = pick_food(slot)
                    if item:
                        used_foods.add(item["名称"])
                        picks.append((slot, item))
                if picks:
                    food_lines.append((i, "、".join(sorted(areas)), picks))
            lines.append("")
        tail_unknown = (
            f"（另有 {total_unknown} 个景点票价待查，未计入合计，请自行核实）"
            if total_unknown else ""
        )
        lines.append(
            f"门票合计约 {total_ticket:.0f} 元／人{tail_unknown}；未安排的景点可作备选。"
        )

        # 门票置信度汇总：让成品能如实标注哪些价格是估算的
        used_spots = [s for day in itinerary for s in day]
        conf = {"已核": 0, "参考": 0, "待填": 0}
        for s in used_spots:
            key = s.get("置信度") or "参考"
            conf[key] = conf.get(key, 0) + 1
        if used_spots:
            lines.append(
                f"门票置信度（本次行程涉及 {len(used_spots)} 个景点）："
                f"已核 {conf['已核']}｜参考 {conf['参考']}｜待填 {conf['待填']}。"
                "请在成品里注明「参考/待填的价格为估算，实际以景区公布为准」。"
            )
        if total_transfer_cost:
            lines.append(
                f"景点间市内交通（按打车估算，整车）：约 {total_transfer_cost:.0f} 元；"
                f"调用 estimate_budget 时把 {total_transfer_cost:.0f} 传给 intra_city。"
            )

        if food_lines:
            lines.append("")
            lines.append("## 当地美食推荐（按当天所在区域）")
            lines.append("")
            lines.append("| 区域 | 美食 | 类型 | 人均 | 建议餐次 |")
            lines.append("| --- | --- | --- | --- | --- |")
            for day_idx, area_text, picks in food_lines:
                for slot, f in picks:
                    lines.append(
                        f"| Day{day_idx} {area_text} | {f['名称']} | {f['类型']} "
                        f"| {f['_人均']:.0f} 元 | {slot} |"
                    )
            lines.append("")
            lines.append("提示：以上为就近推荐，人均为参考值。成品里请把美食单独成节，不要塞进每日行程。")

        # 附带生成"行程时间轴"图，方便直接插入 Word
        chart_rel = f"output/{city}{days}日行程时间轴.png"
        chart_path = ROOT / chart_rel
        try:
            message = draw_timeline(city, itinerary, chart_path)
            lines.append("")
            lines.append(f"时间轴图已生成：{chart_rel}（在 export_docx 里用 [图片:{chart_rel}] 插入）")
            lines.append(message)
        except Exception as exc:  # 画图失败不影响行程本身
            lines.append("")
            lines.append(f"（时间轴图未能生成：{type(exc).__name__}: {exc}）")

        # 结构化备份：供界面右侧统计栏使用
        need = _num  # 别名，下面闭包里用得上

        def _stamina_of_day(day: list[dict]) -> str:
            if any(s.get("_stamina") == "需要体力" for s in day):
                return "偏重"
            if any(s.get("_stamina") == "强度适中" for s in day):
                return "中等"
            return "轻度"

        def _day_json(i: int, day: list[dict]) -> dict:
            d_start, d_end_limit = _day_bounds(i)
            rest = _rest_extra(day)
            events, end_minute = _day_timeline(
                day, start_min=d_start, rest_extra_min=rest, meals=True)
            return {
                "index": i + 1,
                "areas": sorted({s.get("区域", "") for s in day if s.get("区域")}),
                "minutes": round(sum(need(s.get("建议时长"), 90) for s in day)),
                "ticket": round(sum(need(s.get("门票")) for s in day)),
                "stamina": _stamina_of_day(day),
                "end_minute": round(end_minute) if day else 0,
                # 当天可用时间窗（有交通限制时才不同于默认值）
                "window": {
                    "start_min": d_start,
                    "end_min": d_end_limit,
                    "start": _clock(d_start),
                    "end": _clock(d_end_limit),
                },
                # 饭点与休息：整合页/文档可以直接读，不用再自己推时间
                "meals": [
                    {"kind": e["kind"], "name": e["name"],
                     "start": round(e["start"]), "end": round(e["end"]),
                     "start_text": _clock(e["start"]), "end_text": _clock(e["end"]),
                     "at": e["meta"].get("at", ""),
                     "embedded": bool(e["meta"].get("embedded"))}
                    for e in events if e["kind"] in ("lunch", "dinner")
                ],
                "rests": [
                    {"start": round(e["start"]), "end": round(e["end"]),
                     "start_text": _clock(e["start"]), "end_text": _clock(e["end"]),
                     "after": e["meta"].get("since", "")}
                    for e in events if e["kind"] == "rest"
                ],
                "spots": [
                    {
                        "name": s.get("名称", ""),
                        "minutes": round(need(s.get("建议时长"), 90)),
                        "price": round(need(s.get("门票"))),
                        "area": s.get("区域", ""),
                        "cat": s.get("_cat", ""),
                        "stamina": s.get("_stamina", ""),
                        "slot": "晚上" if s.get("_evening") else s.get("_slot", ""),
                    }
                    for s in day
                ],
                # 当天第一个/最后一个景点的实际时刻，供校验断言"是否跨饭点"
                "first_spot_start": round(next(
                    (e["start"] for e in events if e["kind"] == "spot"), 0)),
                "last_spot_end": round(next(
                    (e["end"] for e in reversed(events) if e["kind"] == "spot"), 0)),
            }
        _dump_json("itinerary.json", {
            "city": city,
            "days": len(itinerary),
            "travel": {
                "origin": effective_origin,
                "default_origin": (not origin.strip() and not ignore_transport),
                "ignored": bool(ignore_transport),
                "start_date": (str(start_date).strip() or default_train_date())
                if effective_origin else "",
                "mode": win.get("kind", ""),
                "lines": win.get("lines", []),
                "notes": win.get("notes", []),
            } if effective_origin or ignore_transport else None,
            "day_list": [_day_json(i, day) for i, day in enumerate(itinerary)],
        })
        return "\n".join(lines)


# ---------------------------------------------------------------- make_budget_chart

class BudgetChart(Tool):
    name = "make_budget_chart"
    description = (
        "把预算数据画成环形图（饼图），保存为 PNG，可插入 Word 报告。"
        "categories 与 values 用逗号分隔，一一对应。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "categories": {
                "type": "string",
                "description": "项目名，逗号分隔，例如 交通,住宿,餐饮,市内交通,门票",
            },
            "values": {
                "type": "string",
                "description": "对应金额，逗号分隔，例如 292,800,900,300,220",
            },
            "out": {"type": "string", "description": "输出图片路径，默认 output/budget.png"},
            "title": {"type": "string", "description": "图表标题"},
        },
        "required": ["categories", "values"],
    }

    COLORS = ["#2563eb", "#7c3aed", "#0ea5e9", "#22c55e", "#f59e0b", "#ef4444", "#14b8a6"]

    def run(self, categories: str, values: str, out: str = "output/budget.png",
            title: str = "预算构成") -> str:
        try:
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot as plt
        except ImportError as e:
            raise RuntimeError("缺少 matplotlib，请先执行：pip install matplotlib") from e

        cats = [c.strip() for c in str(categories).replace("，", ",").split(",") if c.strip()]
        vals = [_num(v, 0) for v in str(values).replace("，", ",").split(",") if v.strip()]
        if len(cats) != len(vals):
            raise ValueError(f"categories 有 {len(cats)} 项，values 有 {len(vals)} 项，数量必须一致")
        if not vals or sum(vals) <= 0:
            raise ValueError("金额合计为 0，无法画图")

        plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "Arial Unicode MS"]
        plt.rcParams["axes.unicode_minus"] = False

        fig, ax = plt.subplots(figsize=(7.6, 4.4), dpi=150)
        colors = self.COLORS[: len(cats)]
        wedges, _texts, autotexts = ax.pie(
            vals,
            autopct=lambda p: f"{p:.0f}%" if p >= 4 else "",
            startangle=90,
            colors=colors,
            wedgeprops=dict(width=0.42, edgecolor="white", linewidth=1.5),
            pctdistance=0.79,
        )
        for text in autotexts:
            text.set_color("white")
            text.set_fontsize(10)
            text.set_fontweight("bold")

        total = sum(vals)
        ax.text(0, 0.10, f"{total:.0f}", ha="center", va="center", fontsize=20, fontweight="bold")
        ax.text(0, -0.14, "元", ha="center", va="center", fontsize=10, color="#64748b")

        legend_labels = [f"{c}  {v:.0f} 元（{v / total * 100:.0f}%）" for c, v in zip(cats, vals)]
        ax.legend(wedges, legend_labels, loc="center left", bbox_to_anchor=(1.0, 0.5),
                  frameon=False, fontsize=10)
        ax.set_title(title, fontsize=14, pad=16)
        fig.tight_layout()

        target = Path(out)
        target.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(target, bbox_inches="tight")
        plt.close(fig)

        top = max(zip(cats, vals), key=lambda kv: kv[1])
        return (
            f"已生成预算环形图：{out}（合计 {total:.0f} 元，"
            f"占比最高：{top[0]} {top[1]:.0f} 元）"
        )


class QueryTransit(Tool):
    name = "query_transit"
    description = (
        "查两个地点之间的市内交通：公交/地铁的耗时与票价、打车的时长与费用。"
        "数据来自离线预计算的高德算路结果，查表不联网、秒回。"
        "适用于用户问「从A到B要多久/多少钱」「这两个地方远不远」「住哪附近方便」"
        "这类问题，也可用于核对行程里的景点间转移是否合理。"
        "只能查同一个城市内的两个地点；跨城交通请用 compare_transport。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "origin": {"type": "string", "description": "出发地点名称，例如 西湖、灵隐寺"},
            "destination": {"type": "string", "description": "目的地地点名称，例如 雷峰塔"},
            "city": {
                "type": "string",
                "description": "两个地点所在的城市名，例如 杭州。同城查询时强烈建议填写，"
                               "避免「人民广场」这类全国重名的地点串城。",
            },
        },
        "required": ["origin", "destination"],
    }

    def run(self, origin: str, destination: str, city: str = "") -> str:
        from . import transit_db

        origin = str(origin or "").strip()
        destination = str(destination or "").strip()
        city = str(city or "").strip()
        if not origin or not destination:
            raise ValueError("出发地和目的地都不能为空")

        if not transit_db.db_exists():
            return (
                "[提示] 还没有市内交通数据库，暂时无法查询真实耗时。\n"
                "数据是一次性预计算出来的，需要先运行：\n"
                "  python scripts/geocode_spots.py                       （景点名 → 坐标）\n"
                "  python scripts/build_od_matrix.py --mode taxi --all    （打车，便宜，半天跑完）\n"
                "  python scripts/build_od_matrix.py --mode transit --city <城市>  （公交，较贵）\n"
                "在此之前，行程里的景点间转移按「同区/跨区」粗略估算，精确度较低。"
            )

        res = transit_db.lookup(origin, destination, city=city)

        if res.get("same_place"):
            return f"{origin} 和 {destination} 是同一个地点，无需交通。"

        taxi = res.get("taxi") or {}
        has_transit = bool(res.get("ok"))
        has_taxi = taxi.get("duration_min") is not None

        if not has_transit and not has_taxi:
            return self._explain_miss(res, origin, destination)

        lines = [f"{origin} → {destination}"]
        if has_transit:
            metro_n = res.get("metro_cnt") or 0
            bits = [f"{res['duration_min']:.0f} 分钟"]
            if res.get("fare_yuan") is not None:
                bits.append(f"{res['fare_yuan']:.1f} 元")
            else:
                bits.append("票价未知")
            bits.append(f"换乘 {res['transfers']} 次" if res.get("transfers") else "可直达")
            if metro_n:
                bits.append("可坐地铁" if not res.get("transfers") else f"含 {metro_n} 段地铁")
            lines.append("  公交：" + "，".join(bits))
            # 票价几十上百的不是错，是跨县/含轮渡的长途线路（机场大巴、城乡公交）。
            # 不说明的话用户会以为我们把打车价当成公交价了。
            fare = res.get("fare_yuan")
            if fare is not None and fare >= 20:
                lines.append(
                    f"        （这条路要跨县、含轮渡或机场班线，所以票价 {fare:.0f} 元，"
                    "不是普通市内公交价）"
                )
            # 换乘明细：只列乘车段，步行段合起来报一个总数就够了
            detail = _legs_brief(res.get("legs"), reversed_=bool(res.get("legs_reversed")))
            if detail:
                lines.append(f"        路线：{detail}")
            if res.get("walk_m"):
                lines.append(f"        含步行 {res['walk_m']} 米")
            if res.get("walk_heavy"):
                lines.append("        ⚠ 该方案步行过多，实际不太可行，建议改打车")

        if has_taxi:
            km = taxi.get("distance_km") or 0
            bits = [f"{taxi['duration_min']:.0f} 分钟"]
            if taxi.get("distance_km") is not None:
                bits.append(f"{km:.1f} 公里")
            if taxi.get("fare_yuan") is not None:
                bits.append(f"约 {taxi['fare_yuan']:.0f} 元")
            else:
                bits.append("费用未收录（该城市缺计价表）")
            lines.append("  打车：" + "，".join(bits))
            if km and km < 1.5:
                # 1.5 公里内走路十几分钟就到，还收起步价，不划算
                lines.append("        （距离很近，走路可能更快，打车主要付起步价）")
            elif taxi.get("fare_detail"):
                lines.append(f"        计价：{taxi['fare_detail']}")

        # 只有打车没有公交时，说明公交这条线没数据，要讲清楚
        if has_taxi and not has_transit and res.get("reason") == "no_route":
            lines.append("  （这一对没有可行的公交方案，只能打车）")
        elif has_taxi and not has_transit and res.get("reason") == "taxi_only":
            lines.append("  （公交数据尚未覆盖这一对，只有打车数据）")

        warn = []
        if res.get("match") and any(
            v in ("fuzzy", "alias", "keyword", "near") for v in res["match"].values()
        ):
            warn.append("地名是模糊匹配到的，请确认是不是你要的地点")

        period = res.get("period") or taxi.get("period") or transit_db.DEFAULT_PERIOD
        at = res.get("measured_at") or taxi.get("measured_at") or "未知时间"
        lines.append(f"  数据口径：{period} 时段（平峰），取自 {at} 的高德算路结果。")
        if warn:
            lines.append("  注意：" + "；".join(warn))
        return "\n".join(lines)

    def _explain_miss(self, res: dict, origin: str, destination: str) -> str:
        """查不到时给可操作的说明，而不是一句"失败"。"""
        reason = res.get("reason")
        if reason == "unknown_place":
            which = "、".join(res.get("which") or [origin, destination])
            return (
                f"[提示] 库里没有「{which}」这个地点。\n"
                "目前库里有的是项目收录的景点（data/spots.csv）。"
                "如果这是你自定义的地点，需要先给它做地理编码才能查。"
            )
        if reason == "not_computed":
            return (
                f"[提示] 「{origin} → {destination}」这一对还没有算过。\n"
                "预计算是按城市逐个跑的，这个组合可能还没覆盖到。"
                "可以改用行程里的估算值，或先补跑该城市的数据。"
            )
        if reason == "no_route":
            # 三种 no_route 含义完全不同，别混成一句话
            nr = res.get("no_route_reason") or ""
            if nr == "too_close":
                return (
                    f"[提示] 「{origin} → {destination}」距离很近（1 公里出头以内），"
                    "走路就到了，不需要坐车。"
                )
            if nr == "taxi_only_transit":
                return (
                    f"[提示] 「{origin} → {destination}」找不到纯公交方案。\n"
                    "高德给的方案都要「先打车到车站」再换乘，这种不算公共交通，已排除。"
                    "建议直接打车。"
                )
            return (
                f"[提示] 「{origin} → {destination}」没有公共交通方案。\n"
                "通常是因为两地太近（走路就到，不用坐车），或位置偏远没有公交覆盖。"
            )
        if reason == "error":
            return (
                "[提示] 这一对上次取数失败了（网络或配额问题），数据缺失。"
                "这不是「没有公交」，只是还没取到，可以稍后补跑。"
            )
        if reason == "no_db":
            return (
                "[提示] 还没有市内交通数据库，暂时无法查询。\n"
                "数据是一次性预计算出来的，需要先运行：\n"
                "  python scripts/geocode_spots.py                    （景点名 → 坐标）\n"
                "  python scripts/build_od_matrix.py --mode taxi --all   （打车，便宜）\n"
                "  python scripts/build_od_matrix.py --mode transit --city <城市>  （公交，较贵）"
            )
        return f"[提示] 查询失败：{reason}"
