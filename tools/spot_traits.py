"""景点三维标签：类别 / 体力 / 时段。

为什么单独一个模块
------------------
这三个标签是**排程算法的输入**，不是展示用的文案。放成纯函数（无 I/O、只用标准库）
有两个好处：

  1. `scripts/tag_spots.py` 批量写进 spots.csv，运行时可以直接读列，不用每次重算；
  2. 新加进来的景点三列为空时，`classify()` 能在运行时兜底，
     不会像「标签」那样留下 457 条空白（26%）让排程失去依据。

为什么不能直接复用 spots.csv 的「标签」列
-----------------------------------------
「标签」是为**偏好检索**设计的（search_spots(tags="自然")、个人偏好白名单），
它里面的「登山」是早期按"名称里有没有山字"猜出来的，实测把
「吴山广场」「凤山水门遗址」都标成了登山——这不是小误差，它会直接让排程
误判体力，把平地广场当成爬山。所以「标签」一字不动，另设「体力」专门服务排程。

类别取值的出处
--------------
11 个类别不是自创词表，每一个都能追到 GB/T 18972-2003《旅游资源分类、调查与评价》
的主类/亚类（8 主类 / 31 亚类 / 155 基本类型）。对照见 docs/数据字典.md。
「夜景夜市」是唯一的例外：国标按资源性状分类，不含"夜间可进入性"这个维度，
它属于本项目为排程补充的派生类。

体力分档的出处
--------------
对应 GB 3869-1997《体力劳动强度分级》的 I/II/III 级思路。判据只认
台阶与持续爬升——步行能耗研究把游步道分平坡/坡道/台阶三类，下台阶能耗
约为上台阶的 1/3，所以"台阶密度"才是真正拉开强度档次的变量。
"""

from __future__ import annotations

import re

# ---------------------------------------------------------------- 枚举

CATEGORIES = (
    "自然风景", "历史古迹", "公园园林", "宗教场所", "博物馆",
    "商业街区", "夜景夜市", "主题乐园", "动植物园", "演艺演出", "城市地标",
)

STAMINA_LEVELS = ("轻松不累", "强度适中", "需要体力")

SLOTS = ("上午", "白天", "午后", "晚上")

# 晚间可以排的类别 —— 只有这两类允许排到 18:00 之后
EVENING_CATEGORIES = ("商业街区", "夜景夜市")

# 类别 -> GB/T 18972-2003 的亚类出处
# 用于 verify_spot_tags.py --gb 自检，也充当文档：每个类别都不是凭空来的
GB_18972_SOURCE = {
    "自然风景": "A 地文景观 / B 水域风光 / C 生物景观",
    "历史古迹": "E 遗址遗迹；FC 景观建筑（FCA佛塔 FCB塔形 FCC楼阁 FCE长城 FCF城·堡）；FDD 名人故居",
    "公园园林": "FAD 园林游憩区域",
    "宗教场所": "FAC 宗教与祭祀活动场所",
    "博物馆": "FBC 展示演示场馆",
    "商业街区": "FDB 特色街巷 / FAG 社会与商贸活动场所 / FDG 特色店铺",
    "主题乐园": "FAB 康体游乐休闲度假地",
    "动植物园": "FAH 动物与植物展示地",
    "演艺演出": "FBE 歌舞游乐场馆",
    "夜景夜市": "（国标无对应；本项目按「夜间可进入性」派生，用于晚间排程门控）",
    "城市地标": "兜底：FCI 广场 / FAK 景物观赏点 等",
}

# ---------------------------------------------------------------- 关键词表

_KI = dict(
    night=("夜景", "夜市", "不夜城", "灯光秀", "喷泉", "夜游", "酒吧街", "啤酒街"),
    museum=("博物馆", "博物院", "纪念馆", "展览馆", "美术馆", "陈列馆", "科技馆", "艺术馆", "展览中心"),
    show=("剧院", "戏院", "大舞台", "千古情", "演艺", "秀场"),
    zoo=("动物园", "植物园", "海洋馆", "水族", "花乡", "花海", "花舞", "百花"),
    theme=("乐园", "欢乐谷", "水世界", "影视城", "方特", "迪士尼", "度假区",
           "海洋世界", "极地", "温泉", "欢乐城", "梦幻王国"),
    religion_name=("寺", "庙", "庵", "教堂", "清真寺", "道观", "祠"),
    street_name=("步行街", "商业街", "老街", "美食街", "巷", "坊", "街", "风情街", "文化街"),
    garden_name=("公园", "花园", "苑"),
    history_name=("遗址", "陵", "墓", "城墙", "古镇", "古城", "古村", "塔", "桥",
                  "楼", "阁", "关", "故居", "会馆", "府", "宅", "宫", "石窟", "碑"),
    nature_name=("山", "湖", "溪", "谷", "林", "峰", "洞", "瀑", "湿地", "岛", "滩",
                 "湾", "草原", "沙漠", "峡", "江", "河", "泉", "潭", "堤", "茶园"),
)

# 「标签」列的值 -> 类别（标签是人工/半自动标的主题词，比名称关键词可信）
_TAG_TO_CATEGORY = {
    "夜景": "夜景夜市",
    "博物馆": "博物馆",
    "演出": "演艺演出",
    "动物": "动植物园",
    "园林": "公园园林",
    "街区": "商业街区",
    "寺庙": "宗教场所",
    "道教": "宗教场所",
    "祠庙": "宗教场所",
    "世界遗产": "历史古迹",
    "遗址": "历史古迹",
    "古建": "历史古迹",
    "建筑": "历史古迹",
    "艺术": "历史古迹",
    "地标": "城市地标",
    "自然": "自然风景",
    "徒步": "自然风景",
    "登山": "自然风景",
    "泉水": "自然风景",
    "茶文化": "自然风景",
    "美食": "商业街区",
    "购物": "商业街区",
    "休闲": "主题乐园",
    "茶馆": "城市地标",
    "水利": "历史古迹",
}

# 需要体力的名称硬信号
_HEAVY_NAME = ("长城", "雪山", "古道", "森林公园", "地质公园", "峡谷", "漂流",
               "索道", "岭", "天梯", "栈道", "大峡谷", "绝壁")
_HEAVY_NOTE = re.compile(r"爬山|登山|徒步|台阶|拾级|索道|全程步行|爬坡|攀爬")

# 「标签=登山」本身不足以判重体力。这个坑是实测出来的：
# spots.csv 的「登山」是早期按"名称含山字"打的，231 条里大量是误标。
# 所以标签只当候选，还要复核名称是不是"能爬的那种地方"。
#
# 注意：不能用"名称里有没有山字"来判断——「佛山市」「山西博物院」「中山路」
# 「孙中山故居」里都有山字，但它们显然不是山。所以改成看**建筑物后缀**：
# 名字落在这些词上，说明是场馆/街区/故居，跟爬山无关。
_HEAVY_DURATION_MIN = 90
_BUILT_SUFFIX = (
    "博物馆", "博物院", "纪念馆", "美术馆", "展览馆", "科技馆", "艺术馆",
    "故居", "会馆", "书院", "街区", "步行街", "老街", "街", "路", "巷",
    "寺", "庵", "祠", "堂", "宫", "观", "广场", "遗址", "石刻", "碑",
    "大楼", "大厦", "中心", "市场", "商城", "酒店", "学校", "大学", "园区",
    "塘",
)


def _is_flat_place(name: str) -> bool:
    """名称是不是场馆/街区/故居这类"平地地点"，而不是能爬的山。

    「吴山广场」「中山路」「佛山市祖庙博物馆」「孙中山故居」都算平地——
    这些名字里的"山"只是地名用字，不是要爬的那座山。
    """
    return any(k in name for k in _BUILT_SUFFIX)

# 轻松档：室内、平地、坐着的场景
_LIGHT_CATEGORIES = {"博物馆", "夜景夜市", "演艺演出", "城市地标", "宗教场所", "公园园林"}
_LIGHT_MINUTES = 120


def _tags_of(tags: str) -> set[str]:
    return {t.strip() for t in str(tags or "").replace("|", ",").replace("、", ",").split(",") if t.strip()}


def _minutes_of(raw) -> int:
    try:
        return int(float(str(raw or "").strip()))
    except (TypeError, ValueError):
        return 90


def _is_flat_place(name: str) -> bool:
    """名称是不是场馆/街区/故居这类"平地地点"，而不是能爬的山。

    「吴山广场」「中山路」「佛山市祖庙博物馆」「孙中山故居」都算平地——
    这些名字里的"山"只是地名用字，不是要爬的那座山。
    """
    return any(k in name for k in _BUILT_SUFFIX)


def classify_category(name: str, tags: str = "", landscape: str = "") -> str:
    """判断景点类别。纯函数，同样输入永远同样输出。"""
    n = str(name or "").strip()
    tg = _tags_of(tags)

    # ① 名称里的夜景信号最优先：'西湖音乐喷泉''大唐不夜城' 白天去等于白去
    if any(k in n for k in _KI["night"]):
        return "夜景夜市"

    # ② 名称里的业态信号次优先。
    # 必须排在「标签含夜景」之前：广州长隆/深圳华侨城这类度假区标签里
    # 同时有「主题」和「夜景」，若先按标签判夜景，就会得出
    # 「夜景夜市 + 需要体力（300 分钟）」这种自相矛盾的结果。
    if any(k in n for k in _KI["museum"]):
        return "博物馆"
    if any(k in n for k in _KI["show"]):
        return "演艺演出"
    if any(k in n for k in _KI["zoo"]):
        return "动植物园"
    if any(k in n for k in _KI["theme"]):
        return "主题乐园"

    # ③ 到这一步才用「标签含夜景」兜底（名称看不出业态，只有标签说是夜景）
    if "夜景" in tg:
        return "夜景夜市"

    # ④ 宗教：先看标签（'文殊院' 名称里没有'寺'），再看名称
    if tg & {"寺庙", "道教", "祠庙"} or any(k in n for k in _KI["religion_name"]):
        return "宗教场所"

    # ⑤ 街区 / 园林
    if "街区" in tg or any(k in n for k in _KI["street_name"]):
        return "商业街区"
    if "园林" in tg or any(k in n for k in _KI["garden_name"]):
        return "公园园林"

    # ⑥ 历史古迹：标签里的遗址/世界遗产/古建，或名称里带塔桥楼阁
    if tg & {"遗址", "古建", "世界遗产", "建筑", "艺术", "水利"}:
        return "历史古迹"
    if any(k in n for k in _KI["history_name"]):
        return "历史古迹"

    # ⑦ 自然风景：标签 / 景观类型 / 名称地貌词
    if tg & {"自然", "徒步", "登山", "泉水", "茶文化"}:
        return "自然风景"
    if str(landscape or "").strip() == "自然":
        return "自然风景"
    if any(k in n for k in _KI["nature_name"]):
        return "自然风景"

    # ⑧ 标签里的兜底映射（'购物'/'美食' 之类）
    for t in tg:
        cat = _TAG_TO_CATEGORY.get(t)
        if cat:
            return cat

    return "城市地标"


def classify_stamina(name: str, tags: str = "", minutes=90, note: str = "",
                     category: str = "") -> str:
    """判断体力强度。

    三档对应 GB 3869-1997《体力劳动强度分级》的 I/II/III 级思路：
      I 级（轻松不累）  —— 室内、平路、可坐着看
      II 级（强度适中） —— 有走动但不持续爬升
      III 级及以上（需要体力）—— 台阶密集、持续爬升、全天户外
    """
    n = str(name or "").strip()
    tg = _tags_of(tags)
    mins = _minutes_of(minutes)
    cat = category or classify_category(name, tags)
    flat = _is_flat_place(n)

    # ① 标签说登山/徒步 —— 但要复核，别被「吴山广场」这种骗过去
    if tg & {"登山", "徒步"} and not flat and mins >= _HEAVY_DURATION_MIN:
        return "需要体力"

    # ② 名称里的硬信号（长城、雪山、森林公园、大峡谷……）
    if any(k in n for k in _HEAVY_NAME):
        return "需要体力"

    # ③ 备注里提到台阶/索道/爬坡
    if _HEAVY_NOTE.search(str(note or "")):
        return "需要体力"

    # ④ 自然风景且要玩 4 小时以上：几乎必然是长线徒步
    if cat == "自然风景" and mins >= 240:
        return "需要体力"

    # ⑤ 任何景点排到 5 小时以上，体力上都算重
    if mins >= 300:
        return "需要体力"

    # ⑥ 轻松档：室内/平地/坐着，且不超过 2 小时
    if cat in _LIGHT_CATEGORIES and mins <= _LIGHT_MINUTES:
        return "轻松不累"
    if cat in ("商业街区", "动植物园") and mins <= _LIGHT_MINUTES:
        return "轻松不累"

    return "强度适中"


def classify_slot(category: str) -> str:
    """推荐时段。只负责排序偏好；硬门控（18:00 后）由排程直接判类别。"""
    if category == "夜景夜市":
        return "晚上"
    if category == "商业街区":
        return "午后"
    if category in ("自然风景", "博物馆", "动植物园", "主题乐园", "历史古迹", "宗教场所"):
        return "上午"
    return "白天"


def classify(row: dict) -> dict:
    """对一行 spots.csv 数据算出三个标签。

    入参用 dict，键名跟 spots.csv 表头一致，方便批量脚本和运行时共用。
    """
    name = row.get("名称") or ""
    tags = row.get("标签") or ""
    landscape = row.get("景观类型") or ""
    minutes = row.get("建议时长") or 90
    note = row.get("备注") or ""

    cat = classify_category(name, tags, landscape)
    stamina = classify_stamina(name, tags, minutes, note, cat)
    slot = classify_slot(cat)
    return {"类别": cat, "体力": stamina, "时段": slot}


# ---------------------------------------------------------------- 校验

def validate(cat: str, stamina: str, slot: str) -> list[str]:
    """返回该行的问题列表（空列表表示合规）。

    除了枚举合法，还查一条**语义矛盾**：夜景夜市不该是「需要体力」——
    它是逛街看灯，跟爬山没关系。出现这种组合一定是判定逻辑坏了。
    """
    problems: list[str] = []
    if cat not in CATEGORIES:
        problems.append(f"类别非法：{cat!r}")
    if stamina not in STAMINA_LEVELS:
        problems.append(f"体力非法：{stamina!r}")
    if slot not in SLOTS:
        problems.append(f"时段非法：{slot!r}")
    if cat == "夜景夜市" and stamina == "需要体力":
        problems.append("夜景夜市不应标为「需要体力」（自相矛盾）")
    if cat in CATEGORIES:
        expected = classify_slot(cat)
        if slot and slot != expected:
            problems.append(f"时段与类别不符：{cat} 应为 {expected}，实际 {slot}")
    return problems
