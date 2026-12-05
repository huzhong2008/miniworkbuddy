"""途策 TripCraft 网页界面（零依赖版）。

只用了 Python 标准库，不需要 pip install 任何东西：
    python web_app.py
然后浏览器打开 http://127.0.0.1:8000

为什么不用 Streamlit？
  答辩现场可能没有网络、也没装额外库。这个文件拷到任何装了 Python 的电脑上都能跑。

界面能力（对应作业"硬性要求"）：
  - 输入一句话任务
  - 实时看到每一步：思考 → 调用哪个工具 → 返回什么
  - 成品文件在线查看 / 下载
"""

from __future__ import annotations

import json
import mimetypes
import os
import shutil
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from agent.loop import run_agent
from llm.client import DEMO_TASKS, demo_key_for
from tools.registry import TOOLS, set_replay

# 「关于本项目」直接复用工具层已经在用的 CSV 读取与门票解析，
# 保证弹窗里显示的门票文案（免费 / 40元 / 票价不明 / 可能30/45 / 待查）
# 与 plan_itinerary、estimate_budget 的口径完全一致，不会出现
# "弹窗写 0 元、预算按 50 元算" 这种前后矛盾。
from tools.travel_tools import STATION_CODES, _parse_price_cell, _read_csv, _split_tags

ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "output"
ENV_FILE = ROOT / ".env"
PORT = 8000

# ---------------- 免费体验额度（保护站长的 Key） ----------------
# 设计前提：
#   1. Key 只存在服务端 .env 与进程内存里，任何接口都不回传明文（config_status 只给首尾几位）
#   2. 远程访客可以用站长额度体验真模型，但有硬上限，防止被刷爆
#   3. 内网穿透（cloudflared 等）会把请求转成本机，所以判断"是否远程"要看转发头
QUOTA_FILE = ROOT / "data" / "quota.json"
QUOTA_PER_IP = 3        # 每个 IP 每天可免费用几次真模型
QUOTA_GLOBAL = 50       # 每天全局硬上限（保护钱包的最后一道闸）
# 远程访客单次最多走几步。
# 一次完整流程要 10 个工具调用（含 export_docx），10 步刚好卡在边缘，
# 中途失败重试一次就会在导出前被截断；留 6 步余量，正常任务都能走完。
# 可用环境变量调整，方便演示时临时放开。
REMOTE_MAX_STEPS = int(__import__("os").getenv("MINIWORKBUDDY_REMOTE_STEPS", "18"))


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def _load_quota() -> dict:
    """按天重置的配额文件；损坏或跨天就当作全新的一天。"""
    try:
        data = json.loads(QUOTA_FILE.read_text(encoding="utf-8"))
        if data.get("date") != _today():
            raise ValueError("跨天重置")
        data.setdefault("ips", {})
        data["total"] = int(data.get("total", 0))
        return data
    except Exception:
        return {"date": _today(), "total": 0, "ips": {}}


def _save_quota(data: dict) -> None:
    try:
        QUOTA_FILE.parent.mkdir(parents=True, exist_ok=True)
        QUOTA_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def quota_state(ident: str) -> dict:
    data = _load_quota()
    used = int(data["ips"].get(ident, 0))
    return {
        "per_ip_limit": QUOTA_PER_IP,
        "used": used,
        "left": max(0, QUOTA_PER_IP - used),
        "global_left": max(0, QUOTA_GLOBAL - int(data["total"])),
    }


def consume_quota(ident: str) -> tuple[bool, str]:
    """扣一次额度；返回 (是否放行, 拒绝原因)。"""
    data = _load_quota()
    used = int(data["ips"].get(ident, 0))
    if int(data["total"]) >= QUOTA_GLOBAL:
        return False, "今天的全局免费体验额度已用完，明天再来，或在「选择大模型」里填自己的 Key"
    if used >= QUOTA_PER_IP:
        return False, (
            f"你今天 {QUOTA_PER_IP} 次免费体验已用完。"
            "可以改用「离线模拟模式」，或在「选择大模型」里填自己的 Key"
        )
    data["ips"][ident] = used + 1
    data["total"] = int(data["total"]) + 1
    _save_quota(data)
    return True, ""

# 离线演示的预存结果（scripts/record_demo.py 录的）
DEMO_DIR = ROOT / "data" / "demo"

# main() 里会按 --lan / --port 覆盖这两个。
# BIND_HOST 单独记一份：/shutdown 要判断"是不是只绑了本机回环"，
# 共享模式（0.0.0.0）下不允许远程把服务关掉。
BIND_HOST = "127.0.0.1"

# 退出接口要求带这个自定义请求头。
# 浏览器给跨域请求加自定义头会先发预检，别的网页伪造不了；
# 单纯 <form> 或 <img> 也带不上自定义头。
SHUTDOWN_HEADER = "X-TripCraft-Action"
SHUTDOWN_TOKEN = "quit"

# 模块加载时刻：用来判断"服务里跑的是不是最新代码"
MODULE_LOADED_AT = time.time()

# 用 pythonw（无控制台）启动时，所有 print / traceback 都落到这里。
# output/ 已在 .gitignore 里。
LOG_FILE = OUTPUT / "server.log"
LOG_MAX_BYTES = 2 * 1024 * 1024


class _Tee:
    """把写入同时送到原始流和日志文件。

    只判断 sys.stdout is None 是不够的：启动器可能把 pythonw 的 stdout
    重定向到 NUL 或别的文件，那时 stdout 不是 None，但依然"看不见"。
    所以只要有日志文件，就始终镜像一份。
    """

    def __init__(self, raw, log):
        self._raw = raw
        self._log = log

    def write(self, text):
        for stream in (self._raw, self._log):
            if stream is None:
                continue
            try:
                stream.write(text)
            except Exception:
                pass
        return len(text) if text else 0

    def flush(self):
        for stream in (self._raw, self._log):
            if stream is None:
                continue
            try:
                stream.flush()
            except Exception:
                pass

    def isatty(self):
        # 委托给原流：包了真实终端时 isatty() 应该继续是 True，
        # 否则有的库会据此关掉彩色输出/进度条。
        try:
            return bool(self._raw is not None and self._raw.isatty())
        except Exception:
            return False

    def writable(self):
        return True

    def readable(self):
        return False

    def fileno(self):
        # datetime/traceback 偶尔会碰 fileno()，原始流没有就直接报错
        if self._raw is None:
            raise OSError("no fileno")
        return self._raw.fileno()


def _stdout_is_pipe() -> bool:
    """stdout 是不是父进程传来的管道（或干脆没有）。

    管道必须接管：我们不退出，那个管道就一直不关，父进程的
    subprocess.run() 会一直等到子进程结束（实测冻结 8 秒以上）。
    普通重定向到文件不受此影响 —— 文件不会"等我们退出"。
    """
    try:
        import stat as _stat
        mode = os.fstat(1).st_mode
        return _stat.S_ISFIFO(mode) or _stat.S_ISSOCK(mode)
    except Exception:
        # 拿不到就当作管道处理，宁可多接管也不要冒挂起的风险
        return True


def _ensure_streams() -> None:
    """保证输出一定能被看见，否则崩溃会完全无痕。

    四种情况：
      1. pythonw 启动（无控制台）→ sys.stdout / sys.stderr 是 None，
         print() 不报错但什么都不做，traceback 也直接丢弃
      2. 有控制台但编码是 GBK → 打中文就抛 UnicodeEncodeError
      3. stdout 被重定向到 NUL → 不是 None，但同样看不见
      4. stdout 是父进程给的管道 → 我们不退出，那个管道就一直不关，
         父进程的 subprocess.run() 会一直等下去

    做法：
      · 无控制台，或 stdout 是管道 → 用 os.dup2 把日志文件顶到 fd 1、2 上。
        这一步同时解决第 3、4 种情况：进程不再持有那个继承来的管道，
        父进程能立刻拿到 EOF。
      · 有控制台，或只是普通重定向到文件 → 保留原流，转 UTF-8，
        再镜像一份到 output/server.log。这样 `python web_app.py > x.txt`
        该写 x.txt 还是写 x.txt，行为不变。

    幂等：已经装好就直接返回，避免重复包一层导致日志出现双份。
    """
    if isinstance(sys.stdout, _Tee) or getattr(sys.stdout, "_tripcraft_log", False):
        return

    raw_out, raw_err = sys.stdout, sys.stderr

    for stream in (raw_out, raw_err):
        if stream is not None:
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    # 什么时候必须接管 fd：没有 stdout，或者 stdout 是被父进程读的管道
    must_take_over = raw_out is None or _stdout_is_pipe()

    log = None
    try:
        OUTPUT.mkdir(parents=True, exist_ok=True)
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > LOG_MAX_BYTES:
            # 只留最近这一段，避免日志无限膨胀
            LOG_FILE.write_bytes(LOG_FILE.read_bytes()[-LOG_MAX_BYTES // 2:])
        log = open(LOG_FILE, "a", encoding="utf-8", errors="replace", buffering=1)
    except Exception:
        log = None

    if log is None:
        if raw_out is None:
            # 连日志都开不出来：至少别让服务因为 write 到 None 而崩
            import io
            sys.stdout = io.StringIO()
            sys.stderr = sys.stdout
        return

    if must_take_over:
        try:
            fd = log.fileno()
            os.dup2(fd, 1)
            os.dup2(fd, 2)
        except Exception:
            pass
        setattr(log, "_tripcraft_log", True)
        sys.stdout = log
        sys.stderr = log
    else:
        sys.stdout = _Tee(raw_out, log)
        sys.stderr = _Tee(raw_err, log)

    print(f"\n===== 服务启动 {time.strftime('%Y-%m-%d %H:%M:%S')} =====")


def config_status() -> dict:
    """返回当前模型配置（key 只回显首尾几位，不返回明文）。"""
    import os
    key = os.getenv("LLM_API_KEY", "").strip()
    configured = bool(key) and "REPLACE" not in key
    return {
        "has_key": configured,
        "key_hint": (key[:6] + "…" + key[-4:]) if configured and len(key) > 12 else "",
        "base_url": os.getenv("LLM_BASE_URL", "https://api.deepseek.com"),
        "model": os.getenv("LLM_MODEL", "deepseek-chat"),
        "env_file": str(ENV_FILE),
    }


def load_stats(run_id: str = "") -> dict:
    """读取结构化结果（output/itinerary.json、output/budget.json）。

    带 run_id 时从 output/history/<run_id>/ 读——历史记录点开也能看到当时的统计。
    """
    base = OUTPUT
    if run_id:
        safe = "".join(ch for ch in run_id if ch.isdigit() or ch == "-")
        if safe:
            base = OUTPUT / "history" / safe
    out: dict = {}
    for key, name in (("itinerary", "itinerary.json"), ("budget", "budget.json")):
        path = base / name
        if not path.is_file():
            continue
        try:
            out[key] = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
    return out


HISTORY_DIR = OUTPUT / "history"


# ---------------------------------------------------------------- 离线演示回放
#
# 四个示例按钮在离线模式下走预存结果：scripts/record_demo.py 录好的
# data/demo/<key>/replay.json 提供每个工具的返回文本，files/ 提供成品文件。
# 主循环照常运行（真循环、真事件流），只是工具结果来自预存 —— 这样界面
# 上的"执行过程"仍是真实发生的，不是伪造的。


def load_demo_replay(key: str) -> dict | None:
    """读某个示例的预存结果。缺失或损坏返回 None（调用方退回现场跑）。"""
    if not key:
        return None
    path = DEMO_DIR / key / "replay.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data.get("tool_results"), dict) or not data["tool_results"]:
        return None
    return data


def copy_demo_files(key: str, started: float = 0.0) -> list[dict]:
    """把预存成品复制进 output/，返回 list_outputs 同构的清单。

    必须复制而不是直接链到 data/demo/：
      1. 结果卡片与 /doc 解析走的是 output/ 与 output/history/ 的路径
      2. list_outputs(since=started) 按 mtime 过滤，复制后 mtime 才是"现在"
    """
    src_dir = DEMO_DIR / key / "files"
    if not src_dir.is_dir():
        return []
    items: list[dict] = []
    for src in sorted(src_dir.iterdir()):
        if not src.is_file():
            continue
        try:
            shutil.copy2(src, OUTPUT / src.name)
        except Exception:
            continue
        items.append({"name": src.name, "size": max(1, round(src.stat().st_size / 1024))})
    return items


def archive_run(files: list[dict], task: str = "") -> str:
    """把本次成品复制进 output/history/<run_id>/。

    这样历史记录点开的是当时那份文件，不会被后续运行覆盖。
    同时记下这次的任务原文，供"接着上一版改"使用。
    """
    run_id = time.strftime("%Y%m%d-%H%M%S")
    if not files:
        return run_id
    try:
        target = HISTORY_DIR / run_id
        target.mkdir(parents=True, exist_ok=True)
        for item in files:
            src = OUTPUT / item["name"]
            if src.is_file():
                shutil.copy2(src, target / item["name"])
        for name in ("itinerary.json", "budget.json"):
            src = OUTPUT / name
            if src.is_file():
                shutil.copy2(src, target / name)
        if task:
            (target / "task.txt").write_text(task, encoding="utf-8")
    except Exception:
        pass
    return run_id


def plan_summary(run_id: str) -> tuple[str, list[dict]]:
    """把上一版方案压成一段短摘要（约 200 字），用于"接着改"。

    返回 (上次任务, 摘要消息列表)；找不到存档时返回 ("", [])。
    """
    safe = "".join(ch for ch in run_id if ch.isdigit() or ch == "-")
    if not safe:
        return "", []
    base = HISTORY_DIR / safe
    if not base.is_dir():
        return "", []

    last_task = ""
    task_file = base / "task.txt"
    if task_file.is_file():
        last_task = task_file.read_text(encoding="utf-8").strip()

    stats = load_stats(safe)
    it = stats.get("itinerary") or {}
    bd = stats.get("budget") or {}
    if not it and not bd:
        return last_task, []

    lines = ["【上一版方案】"]
    if it:
        head = f"{it.get('city', '')}｜{it.get('days', '')} 天"
        if bd.get("people"):
            head += f"｜{bd['people']} 人"
        lines.append(head)
        for day in it.get("day_list") or []:
            spots = "、".join(
                f"{s.get('name', '')}({s.get('minutes', 0)}分)" for s in day.get("spots") or []
            )
            areas = "、".join(day.get("areas") or [])
            lines.append(f"D{day.get('index')} {areas}：{spots}")
    if bd.get("items"):
        parts = "｜".join(f"{x['name']} {x['amount']}" for x in bd["items"])
        lines.append(f"预算构成：{parts}；合计 {bd.get('total', 0)} 元")
    lines.append("（这是上一版的结果，用户接下来会提出修改要求，请在此基础上调整。）")

    return last_task, [
        {"role": "user", "content": last_task or "上一次的规划任务"},
        {"role": "assistant", "content": "\n".join(lines)},
    ]


PROFILE_FILE = ROOT / "data" / "profile.json"

PROFILE_TAGS = ["不吃辣", "少吃肉", "节奏慢", "少走路", "预算优先", "带孩子", "爱拍照"]


def load_profile() -> dict:
    """用户长期偏好（跨会话、跨浏览器都在，存在 data/profile.json）。

    tags   = 预设标签（受白名单约束）
    custom = 用户自己写的偏好（自由文本，最多 10 条）
    """
    try:
        data = json.loads(PROFILE_FILE.read_text(encoding="utf-8"))
        tags = [t for t in (data.get("tags") or []) if t in PROFILE_TAGS]
        custom = [str(x).strip() for x in (data.get("custom") or []) if str(x).strip()][:10]
        return {"tags": tags, "custom": custom}
    except Exception:
        return {"tags": [], "custom": []}


def save_profile(payload: dict) -> dict:
    tags = [t for t in (payload.get("tags") or []) if t in PROFILE_TAGS]
    custom = []
    for item in payload.get("custom") or []:
        text = str(item).strip()[:16]
        if text and text not in custom:
            custom.append(text)
    custom = custom[:10]
    PROFILE_FILE.parent.mkdir(parents=True, exist_ok=True)
    PROFILE_FILE.write_text(
        json.dumps({"tags": tags, "custom": custom}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return {"tags": tags, "custom": custom}


# ---------------------------------------------------------------- 关于本项目
#
# 界面上「关于本项目」弹窗的数据来源。
#
# 两条硬约束：
#   1. **每次请求都现读 CSV**，不做模块级缓存。另一个会话正在改数据，
#      如果缓存住，用户打开弹窗看到的就是旧数字，而且必须重启服务才刷新。
#   2. 只读。不写 data/、不写 output/，所以共享模式与演示模式下同样可用，
#      不需要像 /config 那样在 do_POST 里挡一道。

ABOUT_REPO = "https://github.com/huzhong2008/miniworkbuddy"
ABOUT_TITLE = "途策 TripCraft"
ABOUT_TAGLINE = "一句话 → 自动拆步骤 → 调用工具 → 交出一份可执行的行程方案"

# 城市景点列表的排序权重：有等级的景区排前面，同级别按名字排。
_LEVEL_RANK = {"5A": 0, "4A": 1, "3A": 2, "2A": 3, "1A": 4}


def _about_city_stats() -> tuple[list[dict], dict]:
    """统计每个城市的景点数量，返回 (城市列表, 全局汇总)。"""
    stats: dict[str, dict] = {}
    total = a5 = a4 = free = reserve = 0

    try:
        rows = _read_csv("spots.csv")
    except Exception:
        rows = []

    for row in rows:
        city = (row.get("城市") or "").strip()
        if not city:
            continue
        bucket = stats.setdefault(city, {"city": city, "spots": 0, "a5": 0, "a4": 0})
        bucket["spots"] += 1
        total += 1

        level = (row.get("等级_景区") or "").strip().upper()
        if level == "5A":
            bucket["a5"] += 1
            a5 += 1
        elif level == "4A":
            bucket["a4"] += 1
            a4 += 1

        # 门票口径必须和预算算法一致，所以复用 _parse_price_cell
        if _parse_price_cell(row.get("门票"))["kind"] == "free":
            free += 1
        if (row.get("需预约") or "").strip() == "是":
            reserve += 1

    return list(stats.values()), {
        "spots": total, "a5": a5, "a4": a4, "free": free, "reserve": reserve,
    }


def load_about() -> dict:
    """弹窗第一屏：项目信息 + 已支持的城市清单。"""
    city_rows = _read_csv("cities.csv")
    per_city, agg = _about_city_stats()

    by_name = {item["city"]: item for item in per_city}
    cities: list[dict] = []
    warning = ""

    # cities.csv 是权威城市清单（含还没有景点数据的城市，例如徐州）。
    # 顺序也以它为准，保持和文档/站表一致的手工编排。
    for row in city_rows:
        name = (row.get("城市") or "").strip()
        if not name:
            continue
        item = by_name.get(name) or {"spots": 0, "a5": 0, "a4": 0}
        cities.append({
            "city": name,
            "spots": item["spots"],
            "a5": item["a5"],
            "a4": item["a4"],
        })

    # 防御：spots.csv 里出现但 cities.csv 没登记的城市（当前为 0 个）也要列出来，
    # 否则用户会看到"有景点却查不到这个城市"。
    known = {c["city"] for c in cities}
    for item in per_city:
        if item["city"] not in known:
            cities.append(item)
    if not per_city:
        warning = "找不到 data/spots.csv，暂时只能显示城市清单"

    station_total = sum(len(v) for v in STATION_CODES.values())
    with_spots = sum(1 for c in cities if c["spots"] > 0)

    facts = [
        {"k": "支持城市", "v": f"{len(cities)} 个，其中 {with_spots} 个已有景点数据"},
        {"k": "景点数据", "v": f"{agg['spots']} 条，逐条联网核查过开放状态与门票"},
        {"k": "5A / 4A", "v": f"{agg['a5']} 家 / {agg['a4']} 家"},
        {"k": "免费景点", "v": f"{agg['free']} 个；需预约 {agg['reserve']} 个"},
        {"k": "可用工具", "v": f"{len(TOOLS)} 个（规划 / 交通 / 预算 / 导出）"},
        {"k": "铁路车站", "v": f"{len(STATION_CODES)} 城 {station_total} 站，票价直连 12306"},
    ]

    return {
        "ok": True,
        "title": ABOUT_TITLE,
        "tagline": ABOUT_TAGLINE,
        "repo": ABOUT_REPO,
        "facts": facts,
        "tools": [{"name": t.name, "description": t.description} for t in TOOLS.values()],
        "city_count": len(cities),
        "cities": cities,
        "warning": warning,
    }


def load_city_spots(city: str) -> dict | None:
    """弹窗第二屏：某城市已支持的景点清单。城市不存在返回 None。

    这里必须把 cities.csv 也读进来：徐州这类城市在 cities.csv 里登记了、
    但 spots.csv 里一条都没有。只查 spots.csv 的话，
    "徐州"会和"随便输一个不存在的城市"得到同一个空结果，前端就没法区分
    "支持但暂无景点"和"根本没有这个城市"。
    """
    wanted = str(city or "").strip()
    if not wanted:
        return None

    try:
        known = {(r.get("城市") or "").strip() for r in _read_csv("cities.csv")}
        rows = [r for r in _read_csv("spots.csv") if (r.get("城市") or "").strip() == wanted]
    except Exception:
        return None

    if not rows and wanted not in known:
        return None

    spots: list[dict] = []
    for row in rows:
        price = _parse_price_cell(row.get("门票"))["text"]
        try:
            minutes = int(float(str(row.get("建议时长") or "0").strip() or 0))
        except ValueError:
            minutes = 0
        level = (row.get("等级_景区") or "").strip().upper()
        spots.append({
            "name": (row.get("名称") or "").strip(),
            "area": (row.get("区域") or "").strip(),
            "price": price,
            "minutes": minutes,
            "level": level,
            "tags": _split_tags(row.get("标签") or ""),
            # 三维标签：只在弹窗里展示，帮用户判断"这个要不要留到最后一天"
            "cat": (row.get("类别") or "").strip(),
            "stamina": (row.get("体力") or "").strip(),
            "slot": (row.get("时段") or "").strip(),
            "reserve": (row.get("需预约") or "").strip() == "是",
            "note": (row.get("备注") or "").strip(),
        })

    spots.sort(key=lambda s: (_LEVEL_RANK.get(s["level"], 9), s["name"]))

    return {"ok": True, "city": wanted, "count": len(spots), "spots": spots}


def fetch_models(base_url: str, api_key: str) -> list[str]:
    """向服务商拉取可用模型列表（OpenAI 兼容的 GET /models）。"""
    import urllib.request

    url = (base_url or "https://api.deepseek.com").rstrip("/") + "/models"
    headers = {"User-Agent": "TripCraft/1.0"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=12) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    data = payload.get("data") or payload.get("models") or []
    ids = sorted({(item.get("id") or item.get("name") or "").strip() for item in data if isinstance(item, dict)})
    return [i for i in ids if i]


def save_config(payload: dict) -> list[str]:
    """把 key / base_url / model 写入 .env，并立刻更新进程内环境变量。

    这样不需要重启服务——每次执行任务都会重新读取 os.environ。
    """
    import os

    updates: dict[str, str] = {}
    api_key = (payload.get("api_key") or "").strip()
    if api_key:
        # 只保留可见 ASCII：从网页复制 key 时常把「复制」二字带进来，
        # 非 ASCII 会让 HTTP 头编码失败，报一个看不懂的 UnicodeEncodeError。
        cleaned = "".join(ch for ch in api_key if 32 < ord(ch) < 127).strip()
        if not cleaned:
            raise ValueError("Key 里没有可用字符，请粘贴 sk- 开头的完整字符串")
        updates["LLM_API_KEY"] = cleaned
    for field, env_name in (("base_url", "LLM_BASE_URL"), ("model", "LLM_MODEL")):
        value = (payload.get(field) or "").strip()
        if value:
            updates[env_name] = "".join(ch for ch in value if 32 < ord(ch) < 127).strip()

    if not updates:
        raise ValueError("没有需要保存的内容")

    lines: list[str] = []
    if ENV_FILE.exists():
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines()

    written: set[str] = set()
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if "=" in stripped and not stripped.startswith("#"):
            key = stripped.split("=", 1)[0].strip()
            if key in updates:
                out.append(f"{key}={updates[key]}")
                written.add(key)
                continue
        out.append(line)
    for key, value in updates.items():
        if key not in written:
            out.append(f"{key}={value}")

    ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
    ENV_FILE.write_text("\n".join(out) + "\n", encoding="utf-8")
    for key, value in updates.items():
        os.environ[key] = value
    return sorted(updates)


def load_env(path: Path = ROOT / ".env") -> None:
    import os
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


# ---------------------------------------------------------------- 关于本项目弹窗
#
# PAGE（浅色 /v1）与 PAGE_V2（深色 /）是两份独立 HTML，但「关于本项目」的
# 结构与逻辑完全一样，所以只写一份，用占位符注进去。
#
# 为什么不再复制一份 JS：这个项目吃过"改一处忘一处"的亏 —— 两页各有一份
# openConfig，改样式时只改了其中一页。共用的东西就只留一份。
# 唯一的例外是 CSS：两页的主题变量名不同（PAGE 用 --line/--card，
# PAGE_V2 用 --stroke/--panel），样式没法共用，两页各写一份。

ABOUT_MODAL = """
<div class="mask" id="aboutMask">
  <div class="dialog about-dialog">
    <div class="dlg-title">关于本项目</div>
    <div class="dlg-hint" id="aboutTagline">一句话 → 自动拆步骤 → 调用工具 → 交出一份可执行的行程方案</div>
    <div class="about-body">
      <div class="about-facts" id="aboutFacts">正在读取项目数据…</div>
      <div class="about-sec" id="aboutToolSec">可用工具 <span id="aboutToolCount">—</span></div>
      <div class="about-tools" id="aboutTools"></div>
      <div class="about-sec">支持的城市 <span id="aboutCityCount">—</span>，点城市看景点</div>
      <input class="about-search" id="aboutSearch" placeholder="输入城市名筛选，例如：杭州">
      <div class="about-chips" id="aboutChips"></div>
      <div class="about-spots" id="aboutSpots"></div>
    </div>
    <div class="dlg-actions">
      <a class="about-repo" id="aboutRepo" href="#" target="_blank" rel="noopener">查看项目仓库 →</a>
      <button class="about-close" id="aboutClose">关闭</button>
    </div>
  </div>
</div>
"""

# 注意：下面所有文案都写成一行。Python 三引号里写 \n，渲染到浏览器就是
# 真实换行，落在 JS 单引号字符串中间会让整个 <script> 块失效
# （按钮看得见、点不动）。改完必须跑 scripts/check_web_ui.py。
ABOUT_JS = """
/* ---------- 关于本项目 ----------
   数据全部现读后端 CSV：另一个会话改了 data/spots.csv 或 cities.csv，
   重新打开弹窗（或刷新页面）就能看到新数字，不需要重启服务。 */
const ABOUT_NOTE_MAX = 90;
let aboutData = null;
const aboutSpotCache = {};
let aboutActive = '';

function aboutEl(id) { return document.getElementById(id); }

function aboutHint(text, isError) {
  const box = aboutEl('aboutSpots');
  if (!box) { return; }
  box.innerHTML = '';
  const p = document.createElement('div');
  p.className = 'about-hint' + (isError ? ' err' : '');
  p.textContent = text;
  box.appendChild(p);
}

function renderAboutFacts(d) {
  const box = aboutEl('aboutFacts');
  box.innerHTML = '';
  if (d.tagline) { aboutEl('aboutTagline').textContent = d.tagline; }
  (d.facts || []).forEach(function (f) {
    const row = document.createElement('div');
    row.className = 'about-fact';
    const k = document.createElement('div');
    k.className = 'k';
    k.textContent = f.k || '';
    const v = document.createElement('div');
    v.className = 'v';
    v.textContent = f.v || '';
    row.appendChild(k);
    row.appendChild(v);
    box.appendChild(row);
  });
  if (d.warning) {
    const row = document.createElement('div');
    row.className = 'about-fact';
    const k = document.createElement('div');
    k.className = 'k';
    k.textContent = '注意';
    const v = document.createElement('div');
    v.className = 'v';
    v.textContent = d.warning;
    row.appendChild(k);
    row.appendChild(v);
    box.appendChild(row);
  }
  aboutEl('aboutCityCount').textContent = d.city_count ? ('共 ' + d.city_count + ' 个') : '';
  renderAboutTools(d.tools || []);
  const repo = aboutEl('aboutRepo');
  if (d.repo) { repo.href = d.repo; }
  else { repo.style.display = 'none'; }
}

/* 十三个工具逐条列出：名字（等宽体）+ 一句话说明。
   说明来自各工具的 description，和模型看到的说明书是同一份。 */
function renderAboutTools(tools) {
  const box = aboutEl('aboutTools');
  if (!box) { return; }
  box.innerHTML = '';
  aboutEl('aboutToolCount').textContent = tools.length ? ('共 ' + tools.length + ' 个') : '';
  if (!tools.length) {
    const p = document.createElement('div');
    p.className = 'about-hint';
    p.textContent = '工具清单读取失败。';
    box.appendChild(p);
    return;
  }
  tools.forEach(function (t, i) {
    const row = document.createElement('div');
    row.className = 'about-tool';
    const idx = document.createElement('span');
    idx.className = 'at-idx';
    idx.textContent = String(i + 1);
    const name = document.createElement('code');
    name.className = 'at-name';
    name.textContent = t.name || '';
    const desc = document.createElement('span');
    desc.className = 'at-desc';
    desc.textContent = t.description || '';
    row.appendChild(idx);
    row.appendChild(name);
    row.appendChild(desc);
    box.appendChild(row);
  });
}

function renderAboutChips(cities, filter) {
  const box = aboutEl('aboutChips');
  box.innerHTML = '';
  const q = (filter || '').trim();
  let shown = 0;
  (cities || []).forEach(function (c) {
    if (q && c.city.indexOf(q) < 0) { return; }
    shown += 1;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'about-chip' + (c.spots ? '' : ' empty') + (c.city === aboutActive ? ' active' : '');
    btn.textContent = c.city;
    const n = document.createElement('b');
    n.textContent = String(c.spots || 0);
    btn.appendChild(n);
    btn.onclick = function () { selectAboutCity(c.city); };
    box.appendChild(btn);
  });
  if (!shown) {
    const p = document.createElement('div');
    p.className = 'about-hint';
    p.textContent = '没有匹配「' + q + '」的城市。';
    box.appendChild(p);
  }
}

function renderAboutSpots(d) {
  const box = aboutEl('aboutSpots');
  box.innerHTML = '';
  const spots = d.spots || [];
  if (!spots.length) {
    aboutHint('「' + d.city + '」的景点数据还没补充，目前只能做交通、中转与预算规划。', false);
    return;
  }
  const head = document.createElement('div');
  head.className = 'about-sec';
  head.textContent = d.city + '：' + spots.length + ' 个景点';
  box.appendChild(head);
  spots.forEach(function (s) {
    const item = document.createElement('div');
    item.className = 'about-spot';
    const h = document.createElement('div');
    h.className = 'as-h';
    const name = document.createElement('span');
    name.textContent = s.name || '';
    h.appendChild(name);
    if (s.level) {
      const lv = document.createElement('span');
      lv.className = 'as-lv';
      lv.textContent = s.level;
      h.appendChild(lv);
    }
    const price = document.createElement('span');
    price.className = 'as-p';
    price.textContent = (s.price || '') + (s.minutes ? (' · ' + s.minutes + ' 分钟') : '');
    h.appendChild(price);
    item.appendChild(h);
    const meta = [];
    if (s.area) { meta.push(s.area); }
    if (s.reserve) { meta.push('需预约'); }
    if (s.stamina) { meta.push(s.stamina); }
    if (s.slot) { meta.push(s.slot); }
    if (s.tags && s.tags.length) { meta.push(s.tags.join(' / ')); }
    if (meta.length) {
      const m = document.createElement('div');
      m.className = 'as-m';
      m.textContent = meta.join(' · ');
      item.appendChild(m);
    }
    if (s.note) {
      const note = document.createElement('div');
      note.className = 'as-note';
      note.textContent = s.note.length > ABOUT_NOTE_MAX
        ? (s.note.slice(0, ABOUT_NOTE_MAX) + '…') : s.note;
      note.title = s.note;
      item.appendChild(note);
    }
    box.appendChild(item);
  });
}

function selectAboutCity(city) {
  aboutActive = city;
  renderAboutChips(aboutData ? aboutData.cities : [], aboutEl('aboutSearch').value);
  if (aboutSpotCache[city]) {
    renderAboutSpots(aboutSpotCache[city]);
    return;
  }
  aboutHint('正在读取「' + city + '」的景点…', false);
  fetch('/about/spots?city=' + encodeURIComponent(city))
    .then(function (r) { return r.json(); })
    .then(function (d) {
      if (!d.ok) {
        aboutHint('读取失败：' + (d.error || '未知原因'), true);
        return;
      }
      aboutSpotCache[city] = d;
      renderAboutSpots(d);
    })
    .catch(function (e) { aboutHint('读取失败：' + e, true); });
}

function openAbout() {
  aboutEl('aboutMask').style.display = 'flex';
  if (aboutData) { return; }
  aboutEl('aboutFacts').textContent = '正在读取项目数据…';
  fetch('/about').then(function (r) { return r.json(); }).then(function (d) {
    if (!d.ok) {
      aboutEl('aboutFacts').textContent = '读取失败：' + (d.error || '未知原因');
      return;
    }
    aboutData = d;
    renderAboutFacts(d);
    renderAboutChips(d.cities || []);
  }).catch(function (e) {
    aboutEl('aboutFacts').textContent = '读取失败：' + e;
  });
}

function closeAbout() { aboutEl('aboutMask').style.display = 'none'; }

if (aboutEl('aboutBtn')) { aboutEl('aboutBtn').onclick = openAbout; }
aboutEl('aboutClose').onclick = closeAbout;
aboutEl('aboutMask').onclick = function (e) {
  if (e.target === aboutEl('aboutMask')) { closeAbout(); }
};
aboutEl('aboutSearch').oninput = function () {
  renderAboutChips(aboutData ? aboutData.cities : [], this.value);
};
document.addEventListener('keydown', function (e) {
  if (e.key === 'Escape' && aboutEl('aboutMask').style.display === 'flex') { closeAbout(); }
});

/* ---------- 预存演示横幅 ----------
   四个示例按钮在离线模式下回放的是预跑好的结果，
   这里必须把"这不是刚算出来的"写在结果区顶部，
   否则用户会以为票价是刚才实时查的。 */
function showDemoBanner(recordedAt) {
  const el = aboutEl('demoBanner');
  if (!el) { return; }
  el.textContent = '⚠ 本次为预存演示结果，不是实时生成'
    + (recordedAt ? ('（数据定格于 ' + recordedAt + '）') : '')
    + '；票价与天气请以购票平台、景区公布为准。';
  el.style.display = 'block';
}

function hideDemoBanner() {
  const el = aboutEl('demoBanner');
  if (!el) { return; }
  el.style.display = 'none';
  el.textContent = '';
}
"""

# 注入时发现占位符缺失就记在这里，由 main() 在 _ensure_streams() 之后打印。
# 不能在模块导入阶段直接 print：pythonw.exe 下 sys.stdout 是 None，
# 模块级 print 会抛 AttributeError，把整个服务启动流程搞挂。
ABOUT_INJECT_ERRORS: list[str] = []


def _inject_about(page: str) -> str:
    """把共用的弹窗 HTML / JS 注入到某一页。

    两个占位符**各自独立替换**：早先写成"缺任何一个就整页返回原样"，
    结果 PAGE_V2 漏了 {{ABOUT_JS}}，连带已经把 {{ABOUT_MODAL}} 也放弃了，
    页面上直接出现字面量 "{{ABOUT_MODAL}}" —— 按钮点了毫无反应，还不报错。
    现在缺哪个记哪个，其余照常注入。
    """
    for tag, body in (("{{ABOUT_MODAL}}", ABOUT_MODAL), ("{{ABOUT_JS}}", ABOUT_JS)):
        if tag in page:
            page = page.replace(tag, body)
        else:
            ABOUT_INJECT_ERRORS.append(f"缺占位符 {tag}")
    return page


def _inject_examples(page: str) -> str:
    """把演示任务清单注入成 JS 数组字面量。

    四个示例句原本在两页各抄一份，MockLLM 里还有第三份。
    现在统一来自 llm/client.py 的 DEMO_TASKS，页面只拿一份 JSON。
    """
    if "{{EXAMPLES}}" not in page:
        ABOUT_INJECT_ERRORS.append("缺占位符 {{EXAMPLES}}")
        return page
    body = json.dumps([d["task"] for d in DEMO_TASKS], ensure_ascii=False)
    return page.replace("{{EXAMPLES}}", body)


PAGE = """
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="{{FAVICON}}">
<title>途策 TripCraft · 一句话 → 行程方案</title>
<style>
  :root{
    --bg:#f5f7fa; --card:#ffffff; --text:#1f2937; --muted:#6b7280;
    --line:#e5e7eb; --accent:#2563eb; --accent2:#7c3aed;
    --ok:#16a34a; --err:#dc2626;
    --radius:14px;
    --shadow:0 1px 3px rgba(16,24,40,.06), 0 8px 24px rgba(16,24,40,.05);
  }
  *{box-sizing:border-box}
  body{
    margin:0;padding:28px 18px 60px;background:var(--bg);color:var(--text);
    font-family:"Microsoft YaHei","Segoe UI",system-ui,sans-serif;line-height:1.65;
    -webkit-font-smoothing:antialiased;
  }
  .wrap{max-width:920px;margin:0 auto}
  header{display:flex;align-items:center;gap:12px}
  header img{width:42px;height:42px;border-radius:11px;box-shadow:var(--shadow)}
  h1{font-size:22px;margin:0;letter-spacing:.3px}
  .sub{color:var(--muted);font-size:13px;margin:1px 0 0}
  .caps{display:flex;gap:8px;flex-wrap:wrap;margin:16px 0 18px}
  .chip{font-size:12px;padding:4px 11px;border-radius:999px;background:#eef2ff;
        color:#3730a3;border:1px solid #e0e7ff}
  .chip.plain{background:#f8fafc;color:#475569;border-color:var(--line)}
  .card{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
        box-shadow:var(--shadow);padding:18px;margin-bottom:16px}
  textarea{
    width:100%;min-height:76px;resize:vertical;padding:12px 14px;border-radius:10px;
    border:1px solid var(--line);font:inherit;color:var(--text);background:#fbfdff;
  }
  textarea:focus{outline:2px solid #dbeafe;border-color:var(--accent)}
  .chips{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}
  .ex{
    font-size:12px;padding:5px 10px;border-radius:8px;border:1px dashed #cbd5e1;
    background:#f8fafc;color:#475569;cursor:pointer;user-select:none;
  }
  .ex:hover{border-color:var(--accent);color:var(--accent);background:#eff6ff}
  .row{display:flex;align-items:center;gap:14px;margin-top:14px;flex-wrap:wrap}
  button.primary{
    padding:10px 24px;border:0;border-radius:10px;color:#fff;font:inherit;font-weight:600;
    background:linear-gradient(135deg,var(--accent),var(--accent2));cursor:pointer;
    transition:filter .15s,transform .1s;
  }
  button.primary:hover:not(:disabled){filter:brightness(1.07)}
  button.primary:active:not(:disabled){transform:translateY(1px)}
  button.primary:disabled{opacity:.6;cursor:not-allowed}
  .hint{font-size:13px;color:var(--muted)}
  .timer{margin-left:auto;font-size:13px;color:var(--muted);font-variant-numeric:tabular-nums}
  .plan{margin:0;padding:0;list-style:none;display:flex;flex-direction:column;gap:9px}
  .plan li{display:flex;align-items:flex-start;gap:9px;font-size:14px;color:#334155;transition:color .2s}
  .plan li .box{
    width:18px;height:18px;border-radius:5px;border:1.5px solid #cbd5e1;background:#fff;
    flex:0 0 auto;margin-top:2px;display:flex;align-items:center;justify-content:center;
    font-size:11px;color:#fff;transition:background .2s,border-color .2s;
  }
  .plan li.done .box{background:#16a34a;border-color:#16a34a}
  .plan li.done{color:#94a3b8;text-decoration:line-through}
  .plan-head{font-size:12px;color:#6b7280;margin-bottom:10px;display:flex;justify-content:space-between}
  #planCard{display:none}
  .status{font-size:14px;color:#334155;display:flex;align-items:center;gap:9px}
  .pulse{width:9px;height:9px;border-radius:50%;background:#2563eb;animation:pulse 1.1s infinite}
  @keyframes pulse{
    0%{opacity:.25;transform:scale(.8)}
    50%{opacity:1;transform:scale(1.2)}
    100%{opacity:.25;transform:scale(.8)}
  }
  #statusCard{display:none}
  #resultCard{display:none}
  .result-label{font-size:12px;color:#6b7280;margin-bottom:10px;letter-spacing:.5px}
  #resultBody{font-size:15px;line-height:1.8;white-space:pre-wrap;color:#1f2937}
  details#detailCard summary{
    cursor:pointer;font-size:13px;color:#475569;font-weight:600;
    list-style:none;user-select:none;
  }
  details#detailCard summary::-webkit-details-marker{display:none}
  details#detailCard summary:before{content:"▸ ";color:#94a3b8}
  details#detailCard[open] summary:before{content:"▾ "}
  details#detailCard summary:hover{color:#2563eb}
  #log{margin-top:14px}
  .cfg-btn{
    margin-left:auto;font:inherit;font-size:13px;color:#475569;background:#fff;
    border:1px solid var(--line);border-radius:9px;padding:7px 13px;cursor:pointer;
    transition:border-color .15s,color .15s;
  }
  .cfg-btn:hover{border-color:var(--accent);color:var(--accent)}
  .quit-btn{margin-left:8px;display:inline-flex;align-items:center;gap:6px}
  .quit-btn svg{width:13px;height:13px;fill:none;stroke:currentColor;stroke-width:2.2;
    stroke-linecap:round;stroke-linejoin:round}
  .quit-btn:hover{border-color:#dc2626;color:#dc2626}
  .quit-btn[hidden]{display:none}
  /* 关于本项目
     按钮本身也带 .cfg-btn，而 PAGE 的 .cfg-btn 有 margin-left:auto；
     不覆盖成固定间距的话，浏览器会把剩余空隙平分给两个 auto 边距，
     两个按钮之间会被拉开一大段。 */
  .about-btn{margin-left:8px}
  /* 用 .dialog.about-dialog 两个类提高优先级：这一条写在 PAGE 的 .dialog
     之前，单类选择器会被后面的 .dialog{max-width:460px} 覆盖掉，
     弹窗就卡在 460px 宽、城市列表挤成一条。 */
  .dialog.about-dialog{max-width:660px;max-height:88vh;display:flex;flex-direction:column}
  .about-dialog .dlg-hint{margin-bottom:10px}
  .about-body{overflow:auto;margin:2px 0 10px;padding-right:2px}
  .about-facts{display:flex;flex-direction:column;gap:5px;font-size:12.5px;color:#374151}
  .about-fact{display:flex;gap:10px;line-height:1.6}
  .about-fact .k{flex:0 0 76px;color:#64748b}
  .about-fact .v{flex:1;word-break:break-word}
  .about-sec{margin:14px 0 6px;font-size:12.5px;color:#64748b}
  .about-tools{display:flex;flex-direction:column;gap:5px;max-height:150px;overflow:auto;
    padding:2px}
  .about-tool{display:flex;gap:8px;align-items:baseline;font-size:12px;line-height:1.5}
  .about-tool .at-idx{flex:0 0 16px;color:#94a3b8;font-variant-numeric:tabular-nums}
  .about-tool .at-name{flex:0 0 132px;font-family:Consolas,monospace;font-size:11.5px;
    color:#2563eb;word-break:break-all}
  .about-tool .at-desc{flex:1;color:#475569;word-break:break-word}
  .about-search{width:100%;padding:8px 11px;border:1px solid var(--line);border-radius:9px;
    font:inherit;font-size:13px;color:var(--text);background:#fbfdff}
  .about-search:focus{outline:2px solid #dbeafe;border-color:var(--accent)}
  .about-chips{display:flex;flex-wrap:wrap;gap:6px;max-height:150px;overflow:auto;margin-top:8px;padding:2px}
  .about-chip{padding:4px 10px;border-radius:999px;border:1px solid var(--line);background:#fff;
    color:#475569;font:inherit;font-size:12px;cursor:pointer}
  .about-chip:hover{border-color:#bfdbfe;color:var(--accent);background:#f8fbff}
  .about-chip.active{border-color:var(--accent);background:#eff6ff;color:var(--accent)}
  .about-chip.empty{opacity:.55}
  .about-chip b{font-weight:600;margin-left:4px;font-size:11px;color:#94a3b8}
  .about-spots{margin-top:10px;max-height:34vh;overflow:auto}
  .about-hint{font-size:12.5px;color:#94a3b8;padding:10px 0}
  .about-hint.err{color:#dc2626}
  .about-spot{padding:9px 0;border-top:1px solid var(--line)}
  .about-spot .as-h{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap;
    font-size:13px;font-weight:600;color:#1f2937}
  .about-spot .as-lv{font-size:10.5px;padding:1px 6px;border-radius:5px;
    background:#eff6ff;color:#2563eb;font-weight:600}
  .about-spot .as-p{font-size:11.5px;font-weight:400;color:#64748b}
  .about-spot .as-m{font-size:11.5px;color:#8291a6;margin-top:2px}
  .about-spot .as-note{font-size:11.5px;color:#94a3b8;margin-top:3px;line-height:1.6}
  .about-repo{margin-right:auto;font-size:12px;align-self:center;color:var(--accent)}
  .about-close{padding:9px 16px;border:1px solid var(--line);background:#fff;border-radius:9px;
    font:inherit;font-size:13px;cursor:pointer;color:#475569}
  .about-close:hover{border-color:var(--accent);color:var(--accent)}
  /* 预存演示横幅 */
  .demo-banner{margin:4px 0 14px;padding:10px 13px;border-radius:9px;font-size:12.5px;
    background:#fffbeb;border:1px solid #fde68a;color:#92400e;line-height:1.7}
  /* 服务停止后的整屏提示 */
  #stopScreen{
    display:none;position:fixed;inset:0;z-index:200;background:#f5f7fb;
    align-items:center;justify-content:center;padding:24px;
  }
  #stopScreen.show{display:flex}
  .stopbox{
    background:#fff;border:1px solid var(--line);border-radius:16px;padding:30px 34px;
    max-width:430px;text-align:center;box-shadow:0 20px 50px rgba(15,23,42,.16);
  }
  .stopbox .ic{font-size:34px;line-height:1;margin-bottom:12px}
  .stopbox .ic svg{width:38px;height:38px;fill:none;stroke:#dc2626;stroke-width:2}
  .stopbox h2{margin:0 0 10px;font-size:19px;color:#1f2937}
  .stopbox p{margin:6px 0;color:#6b7280;font-size:13.5px;line-height:1.7}
  .stopbox code{background:#f3f4f6;border-radius:5px;padding:1px 6px;
    font-family:Consolas,monospace;font-size:12.5px;color:#374151}
  .mask{
    display:none;position:fixed;inset:0;background:rgba(15,23,42,.45);z-index:50;
    align-items:center;justify-content:center;padding:20px;
  }
  .dialog{
    background:#fff;border-radius:14px;width:100%;max-width:460px;padding:22px;
    box-shadow:0 20px 50px rgba(15,23,42,.28);
  }
  .dlg-title{font-size:17px;font-weight:700;margin-bottom:6px}
  .dlg-hint{font-size:13px;color:#64748b;margin-bottom:16px;line-height:1.6}
  .fld{display:block;margin-bottom:12px}
  .fld span{display:block;font-size:12px;color:#475569;margin-bottom:4px}
  .fld input{
    width:100%;padding:9px 11px;border:1px solid var(--line);border-radius:8px;
    font:inherit;font-size:13px;color:var(--text);
  }
  .fld input:focus{outline:2px solid #dbeafe;border-color:var(--accent)}
  .dlg-msg{font-size:13px;min-height:20px;margin:6px 0 2px}
  .dlg-msg.ok{color:#15803d}
  .dlg-msg.err{color:#dc2626}
  .dlg-actions{display:flex;justify-content:flex-end;gap:10px;margin-top:10px}
  .btn-ghost{
    padding:9px 16px;border:1px solid var(--line);background:#fff;border-radius:9px;
    font:inherit;font-size:13px;cursor:pointer;color:#475569;
  }
  .presets{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:16px}
  .preset{
    text-align:left;padding:9px 11px;border:1.5px solid var(--line);border-radius:9px;
    background:#fff;cursor:pointer;font:inherit;transition:all .15s;
  }
  .preset:hover{border-color:#bfdbfe;background:#f8fbff}
  .preset.active{border-color:var(--accent);background:#eff6ff;box-shadow:0 0 0 2px #dbeafe}
  .preset .p-name{font-size:13px;font-weight:600;color:#1f2937}
  .preset .p-desc{font-size:11px;color:#8291a6;margin-top:2px}
  .preset.active .p-name{color:var(--accent)}
  .mini-link{
    margin-left:6px;font-size:11px;color:var(--accent);background:none;border:0;
    cursor:pointer;padding:0;font-family:inherit;text-decoration:underline;
  }
  .model-list{
    display:none;width:100%;margin-top:6px;padding:8px 10px;border:1px solid var(--line);
    border-radius:8px;font:inherit;font-size:13px;color:var(--text);background:#fff;
  }
  .empty{color:#94a3b8;font-size:14px;padding:8px 0}
  .step{position:relative;padding:0 0 20px 34px}
  .step:before{content:"";position:absolute;left:11px;top:26px;bottom:2px;width:2px;background:var(--line)}
  .step:last-child{padding-bottom:0}
  .step:last-child:before{display:none}
  .dot{
    position:absolute;left:0;top:2px;width:24px;height:24px;border-radius:50%;
    display:flex;align-items:center;justify-content:center;
    font-size:11px;font-weight:700;color:#fff;background:#94a3b8;
  }
  .s-think .dot{background:#64748b}
  .s-call  .dot{background:var(--accent)}
  .s-ok    .dot{background:var(--ok)}
  .s-fail  .dot{background:var(--err)}
  .s-final .dot{background:var(--accent2)}
  .head{font-size:12px;color:var(--muted);margin-bottom:4px}
  .body{
    font-size:14px;white-space:pre-wrap;word-break:break-word;
    background:#f8fafc;border:1px solid var(--line);border-radius:8px;padding:9px 11px;
  }
  .s-call .body{background:#f0f7ff;border-color:#dbeafe;font-family:Consolas,monospace;font-size:13px}
  .s-final .body{background:#faf5ff;border-color:#e9d5ff}
  .s-fail .body{background:#fef2f2;border-color:#fecaca}
  .files{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px;margin-top:14px}
  .file{border:1px solid var(--line);border-radius:10px;padding:12px;background:#fbfdff}
  .file .name{font-size:13px;font-weight:600;word-break:break-all}
  .file .meta{font-size:12px;color:var(--muted);margin:2px 0 8px}
  .file a{display:inline-block;font-size:13px;color:var(--accent);text-decoration:none;font-weight:600}
  .file a:hover{text-decoration:underline}
  .file img{width:100%;border-radius:6px;margin-top:10px;border:1px solid var(--line);background:#fff}
  @media(max-width:560px){
    body{padding:18px 12px 44px}
    h1{font-size:19px}
    .timer{margin-left:0;width:100%}
  }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <img src="{{FAVICON}}" alt="途策 TripCraft">
    <div>
      <h1>途策 TripCraft</h1>
      <p class="sub">一句话 → 自动拆步骤 → 调用工具 → 交出一份可执行的行程方案</p>
    </div>
    <button id="cfgBtn" class="cfg-btn">⚙ 选择大模型</button>
    <button id="aboutBtn" class="cfg-btn about-btn">📖 关于本项目</button>
    <button id="quitBtn" class="cfg-btn quit-btn" title="停止后台服务">
      <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v9"/><path d="M6.4 6.4a8 8 0 1 0 11.2 0"/></svg>
      <span>退出</span>
    </button>
  </header>

  <div class="caps">
    <span class="chip">支持：杭州 / 西安 / 成都 / 北京 · 行程 + 交通对比 + 预算</span>
    <span class="chip plain" id="toolCount">工具加载中…</span>
  </div>

  <div class="card">
    <textarea id="task">上海出发，杭州3天，两个人，预算3000，喜欢自然和人文</textarea>
    <div class="chips" id="examples"></div>
    <div class="row">
      <button class="primary" id="run">开始执行</button>
      <label class="hint"><input type="checkbox" id="mock" checked> 离线模式（Mock，不花钱）</label>
      <span class="timer" id="timer"></span>
    </div>
  </div>

  <div class="card" id="planCard">
    <div class="plan-head"><span>执行计划（模型自己拆的）</span><span id="planCounter"></span></div>
    <ul class="plan" id="planList"></ul>
  </div>

  <div class="card" id="statusCard">
    <div class="status"><span class="pulse"></span><span id="statusText">准备就绪</span></div>
  </div>

  <div class="card" id="resultCard">
    <div class="result-label">最终结果</div>
    <div class="demo-banner" id="demoBanner" style="display:none"></div>
    <div id="resultBody"></div>
    <div class="files" id="files"></div>
  </div>

  <details class="card" id="detailCard" open>
    <summary id="detailSummary">执行过程</summary>
    <div id="log"><div class="empty">执行过程会实时显示在这里。点「开始执行」试试。</div></div>
  </details>

  <div id="stopScreen">
    <div class="stopbox">
      <div class="ic"><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="5" y="5" width="14" height="14" rx="2.5"/></svg></div>
      <h2>服务已停止</h2>
      <p>后台服务已经退出，可以关闭这个标签页了。</p>
      <p>下次使用：双击桌面上的 <code>TripCraft</code> 图标。</p>
    </div>
  </div>

  <div class="mask" id="cfgMask">
    <div class="dialog">
      <div class="dlg-title">选择大模型</div>
      <div class="dlg-hint" id="cfgHint">正在读取当前配置…</div>

      <div class="presets" id="cfgPresets"></div>

      <label class="fld">
        <span>API Key</span>
        <input id="cfgKey" type="password" placeholder="sk-..." autocomplete="off">
      </label>
      <label class="fld">
        <span>接口地址</span>
        <input id="cfgBase" placeholder="https://api.deepseek.com">
      </label>
      <label class="fld">
        <span>模型名
          <button type="button" class="mini-link" id="cfgFetchModels">获取可用列表</button>
        </span>
        <input id="cfgModel" placeholder="deepseek-chat">
        <select id="cfgModelList" class="model-list"></select>
      </label>

      <div class="dlg-msg" id="cfgMsg"></div>
      <div class="dlg-actions">
        <button class="btn-ghost" id="cfgCancel">取消</button>
        <button class="primary" id="cfgSave">保存</button>
      </div>
    </div>
  </div>

{{ABOUT_MODAL}}
</div>

<script>
const EXAMPLES = {{EXAMPLES}};

const logEl = document.getElementById('log');
const filesEl = document.getElementById('files');
const statusCard = document.getElementById('statusCard');
const statusText = document.getElementById('statusText');
const resultCard = document.getElementById('resultCard');
const resultBody = document.getElementById('resultBody');
const detailCard = document.getElementById('detailCard');
const detailSummary = document.getElementById('detailSummary');
let stepCount = 0;

/* ---------------- 选择大模型 ---------------- */
const MODEL_PRESETS = [
  { name: 'DeepSeek Flash', desc: '便宜快速，推荐', base: 'https://api.deepseek.com', model: 'deepseek-flash', key: 'sk-...' },
  { name: 'DeepSeek V4 Pro', desc: '更强，单价更高', base: 'https://api.deepseek.com', model: 'deepseek-v4-pro', key: 'sk-...' },
  { name: '通义千问', desc: '阿里云 DashScope', base: 'https://dashscope.aliyuncs.com/compatible-mode/v1', model: 'qwen-plus', key: 'sk-...' },
  { name: '智谱 GLM', desc: 'glm-4-flash 有免费额度', base: 'https://open.bigmodel.cn/api/paas/v4', model: 'glm-4-flash', key: '填写智谱的 key' },
  { name: 'Moonshot Kimi', desc: '长上下文', base: 'https://api.moonshot.cn/v1', model: 'moonshot-v1-8k', key: 'sk-...' },
  { name: 'OpenAI', desc: '需要海外网络', base: 'https://api.openai.com/v1', model: 'gpt-4o-mini', key: 'sk-...' },
  { name: '本地 Ollama', desc: '不联网、不花钱', base: 'http://localhost:11434/api', model: 'qwen2.5:7b', key: '本地模型不需要，随便填 ollama' }
];

/* ---------------- 设置 API Key ---------------- */
const cfgBtn = document.getElementById('cfgBtn');
const cfgMask = document.getElementById('cfgMask');
const cfgKey = document.getElementById('cfgKey');
const cfgBase = document.getElementById('cfgBase');
const cfgModel = document.getElementById('cfgModel');
const cfgHint = document.getElementById('cfgHint');
const cfgMsg = document.getElementById('cfgMsg');
const cfgSave = document.getElementById('cfgSave');
const cfgCancel = document.getElementById('cfgCancel');

function openConfig() {
  cfgMsg.textContent = '';
  cfgMsg.className = 'dlg-msg';
  cfgKey.value = '';
  cfgHint.textContent = '正在读取当前配置…';
  renderPresets(null);
  cfgMask.style.display = 'flex';
  fetch('/config').then(function (r) { return r.json(); }).then(function (d) {
    cfgKey.placeholder = d.has_key ? ('已设置 ' + d.key_hint + '，留空则不修改') : 'sk-...';
    cfgBase.value = d.base_url || '';
    cfgModel.value = d.model || '';
    cfgHint.textContent = d.has_key
      ? '已配置 Key，可以取消勾选「离线模式」使用真模型。'
      : '尚未设置 Key，当前只能用离线模式（写死的演示剧本）。';
    renderPresets(d.base_url || '');
  }).catch(function () {
    cfgHint.textContent = '读取配置失败，但仍然可以选择并保存。';
    renderPresets(null);
  });
}

function renderPresets(currentBase) {
  const box = document.getElementById('cfgPresets');
  box.innerHTML = '';
  const norm = function (s) {
    let t = (s || '').trim().toLowerCase();
    while (t.length && t.charAt(t.length - 1) === '/') { t = t.slice(0, -1); }
    return t;
  };
  MODEL_PRESETS.forEach(function (p) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'preset' + (norm(currentBase) && norm(currentBase) === norm(p.base) ? ' active' : '');
    const name = document.createElement('div');
    name.className = 'p-name';
    name.textContent = p.name;
    const desc = document.createElement('div');
    desc.className = 'p-desc';
    desc.textContent = p.desc;
    btn.appendChild(name);
    btn.appendChild(desc);
    btn.onclick = function () {
      cfgBase.value = p.base;
      cfgModel.value = p.model;
      cfgKey.placeholder = p.key;
      const all = box.querySelectorAll('.preset');
      for (let i = 0; i < all.length; i++) { all[i].classList.remove('active'); }
      btn.classList.add('active');
      cfgMsg.className = 'dlg-msg';
      cfgMsg.textContent = '已选择 ' + p.name + '，填入 Key 后点保存即可。';
    };
    box.appendChild(btn);
  });
}

function closeConfig() { cfgMask.style.display = 'none'; }

cfgBtn.onclick = openConfig;
cfgCancel.onclick = closeConfig;
cfgMask.onclick = function (e) { if (e.target === cfgMask) { closeConfig(); } };

/* 向服务商拉取真实可用的模型列表 */
document.getElementById('cfgFetchModels').onclick = function () {
  const btn = this;
  const sel = document.getElementById('cfgModelList');
  btn.disabled = true;
  btn.textContent = '获取中…';
  cfgMsg.className = 'dlg-msg';
  cfgMsg.textContent = '正在向服务商查询可用模型…';
  fetch('/models', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ base_url: cfgBase.value.trim(), api_key: cfgKey.value.trim() })
  }).then(function (r) { return r.json(); }).then(function (d) {
    if (d.ok && d.models && d.models.length) {
      sel.innerHTML = '';
      d.models.forEach(function (m) {
        const opt = document.createElement('option');
        opt.value = m;
        opt.textContent = m;
        sel.appendChild(opt);
      });
      // 当前模型若在列表里，默认选中
      if (d.models.indexOf(cfgModel.value.trim()) >= 0) { sel.value = cfgModel.value.trim(); }
      sel.style.display = 'block';
      sel.onchange = function () { cfgModel.value = sel.value; };
      cfgMsg.className = 'dlg-msg ok';
      cfgMsg.textContent = '找到 ' + d.models.length + ' 个可用模型，从下拉里选一个即可。';
    } else {
      sel.style.display = 'none';
      cfgMsg.className = 'dlg-msg err';
      cfgMsg.textContent = (d.error || '没有返回模型列表') + '（可以直接手填模型名）';
    }
  }).catch(function (e) {
    sel.style.display = 'none';
    cfgMsg.className = 'dlg-msg err';
    cfgMsg.textContent = '查询失败：' + e;
  }).finally(function () {
    btn.disabled = false;
    btn.textContent = '获取可用列表';
  });
};

cfgSave.onclick = function () {
  cfgSave.disabled = true;
  cfgMsg.className = 'dlg-msg';
  cfgMsg.textContent = '保存中…';
  fetch('/config', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      api_key: cfgKey.value.trim(),
      base_url: cfgBase.value.trim(),
      model: cfgModel.value.trim()
    })
  }).then(function (r) { return r.json(); }).then(function (d) {
    if (d.ok) {
      cfgMsg.className = 'dlg-msg ok';
      cfgMsg.textContent = '已保存并立即生效：取消勾选「离线模式」再执行即可。';
      if (d.status && d.status.has_key) {
        cfgKey.value = '';
        cfgKey.placeholder = '已设置 ' + d.status.key_hint + '，留空则不修改';
        cfgHint.textContent = '已配置 Key，可以取消勾选「离线模式」使用真模型。';
      }
    } else {
      cfgMsg.className = 'dlg-msg err';
      cfgMsg.textContent = d.error || '保存失败';
    }
  }).catch(function (e) {
    cfgMsg.className = 'dlg-msg err';
    cfgMsg.textContent = '网络错误：' + e;
  }).finally(function () {
    cfgSave.disabled = false;
  });
};
const btn = document.getElementById('run');
const mock = document.getElementById('mock');
const timerEl = document.getElementById('timer');
const examplesEl = document.getElementById('examples');
const planCard = document.getElementById('planCard');
const planList = document.getElementById('planList');
const planCounter = document.getElementById('planCounter');

function renderPlan(steps) {
  planList.innerHTML = '';
  if (!steps || !steps.length) { return; }
  steps.forEach(function (text, i) {
    const li = document.createElement('li');
    const box = document.createElement('span');
    box.className = 'box';
    const label = document.createElement('span');
    label.textContent = (i + 1) + '. ' + text;
    li.appendChild(box);
    li.appendChild(label);
    planList.appendChild(li);
  });
  planCard.style.display = 'block';
  planCounter.textContent = '0 / ' + steps.length;
}

function updatePlan(done, total) {
  const items = planList.children;
  for (let i = 0; i < items.length; i++) {
    if (i < done) {
      items[i].classList.add('done');
      items[i].querySelector('.box').textContent = '✓';
    }
  }
  planCounter.textContent = Math.min(done, total) + ' / ' + total;
}
const taskEl = document.getElementById('task');

EXAMPLES.forEach(function (text, i) {
  const chip = document.createElement('span');
  chip.className = 'ex';
  chip.textContent = (i + 1) + '．' + (text.length > 20 ? text.slice(0, 20) + '…' : text);
  chip.title = text;
  chip.onclick = function () { taskEl.value = text; taskEl.focus(); };
  examplesEl.appendChild(chip);
});

fetch('/info').then(function (r) { return r.json(); }).then(function (d) {
  const chip = document.getElementById('toolCount');
  chip.textContent = d.tools.length + ' 个工具已就绪';
  if (d.built) { chip.title = '服务代码加载于 ' + d.built + '，如果刚改过代码请重启服务'; }
  // 共享模式 / 演示模式下不允许退出，按钮直接藏起来
  if (d.shutdown === false) { document.getElementById('quitBtn').hidden = true; }
}).catch(function () {
  document.getElementById('toolCount').textContent = '工具信息不可用';
});

/* 退出（停止后台服务）的挂载点在本文件末尾 ——
   它引用了 es / stopTimer，必须等这两个先声明。 */

let es = null;
let startedAt = 0;
let ticker = null;

function addStep(cls, dotText, label, text) {
  const step = document.createElement('div');
  step.className = 'step ' + cls;

  const dot = document.createElement('div');
  dot.className = 'dot';
  dot.textContent = dotText;

  const head = document.createElement('div');
  head.className = 'head';
  head.textContent = label;

  const body = document.createElement('div');
  body.className = 'body';
  body.textContent = text;

  step.appendChild(dot);
  step.appendChild(head);
  step.appendChild(body);
  logEl.appendChild(step);
  step.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
}

function renderFiles(list) {
  filesEl.innerHTML = '';
  if (!list || !list.length) {
    const p = document.createElement('div');
    p.className = 'empty';
    p.textContent = '本次没有生成新的成品文件（可展开下方执行过程查看详情）';
    filesEl.appendChild(p);
    return;
  }
  const imageExts = ['.png', '.jpg', '.jpeg', '.webp', '.gif'];
  list.forEach(function (f) {
    const card = document.createElement('div');
    card.className = 'file';

    const name = document.createElement('div');
    name.className = 'name';
    name.textContent = f.name;

    const meta = document.createElement('div');
    meta.className = 'meta';
    meta.textContent = f.size + ' KB';

    const link = document.createElement('a');
    link.href = '/output/' + encodeURIComponent(f.name);
    link.target = '_blank';
    link.textContent = '打开 / 下载';

    card.appendChild(name);
    card.appendChild(meta);
    card.appendChild(link);

    const lower = f.name.toLowerCase();
    let isImage = false;
    for (let i = 0; i < imageExts.length; i++) {
      if (lower.endsWith(imageExts[i])) { isImage = true; break; }
    }
    if (isImage) {
      const img = document.createElement('img');
      img.src = '/output/' + encodeURIComponent(f.name);
      img.alt = f.name;
      card.appendChild(img);
    }
    filesEl.appendChild(card);
  });
}

function stopTimer() {
  if (ticker) { clearInterval(ticker); ticker = null; }
}

btn.onclick = function () {
  if (es) { es.close(); es = null; }
  stopTimer();

  logEl.innerHTML = '';
  filesEl.innerHTML = '';
  planList.innerHTML = '';
  planCard.style.display = 'none';
  planCounter.textContent = '';
  resultCard.style.display = 'none';
  resultBody.textContent = '';
  hideDemoBanner();
  statusCard.style.display = 'block';
  statusText.textContent = '正在请求模型…';
  detailCard.open = true;
  detailSummary.textContent = '执行过程';
  stepCount = 0;
  btn.disabled = true;
  btn.textContent = '执行中…';

  startedAt = Date.now();
  timerEl.textContent = '已用时 0.0 秒';
  ticker = setInterval(function () {
    timerEl.textContent = '已用时 ' + ((Date.now() - startedAt) / 1000).toFixed(1) + ' 秒';
  }, 100);

  const task = taskEl.value.trim() || '上海出发，杭州3天，两个人，预算3000，喜欢自然和人文';
  const mode = mock.checked ? 'mock' : 'llm';
  es = new EventSource('/run?task=' + encodeURIComponent(task) + '&mode=' + mode);

  es.onmessage = function (e) {
    const ev = JSON.parse(e.data);
    const d = ev.data || {};

    if (ev.kind === 'start') {
      addStep('s-think', '▶', '任务', d.task);
      statusText.textContent = '正在规划…';
    } else if (ev.kind === 'plan') {
      renderPlan(d.steps);
    } else if (ev.kind === 'plan_progress') {
      updatePlan(d.done, d.total);
    } else if (ev.kind === 'tool_call') {
      statusText.textContent = '第 ' + d.step + ' 步 · 调用 ' + d.name;
      addStep('s-call', String(d.step), '调用工具 ' + d.name, JSON.stringify(d.args, null, 2));
    } else if (ev.kind === 'tool_result') {
      stepCount += 1;
      statusText.textContent = '第 ' + d.step + ' 步 · ' + d.name + (d.ok ? ' 完成' : ' 失败');
      addStep(d.ok ? 's-ok' : 's-fail', d.ok ? '✓' : '!',
        d.name + (d.ok ? ' 返回' : ' 失败'), d.result);
    } else if (ev.kind === 'demo') {
      // 预存演示：在结果区顶部挂一条警示，别让人误以为是刚算出来的
      showDemoBanner(d.recorded_at);
    } else if (ev.kind === 'final') {
      statusText.textContent = '已完成';
      resultBody.textContent = d.content;
      resultCard.style.display = 'block';
      addStep('s-final', '★', '完成', d.content);
    } else if (ev.kind === 'files') {
      renderFiles(d.files);
    } else if (ev.kind === 'error') {
      statusText.textContent = '执行出错';
      addStep('s-fail', '!', '出错', d.message);
    } else if (ev.kind === 'done') {
      stopTimer();
      const secs = ((Date.now() - startedAt) / 1000).toFixed(1);
      timerEl.textContent = '总用时 ' + secs + ' 秒';
      detailSummary.textContent = '执行过程（' + stepCount + ' 步，用时 ' + secs + ' 秒）· 点开查看';
      detailCard.open = false;
      statusCard.style.display = 'none';
      btn.disabled = false;
      btn.textContent = '再执行一次';
      if (es) { es.close(); es = null; }
    }
  };

  es.onerror = function () {
    if (!es) { return; }
    stopTimer();
    addStep('s-fail', '!', '连接中断', '与服务器的连接断开了。详情见 output/server.log。');
    es.close();
    es = null;
    btn.disabled = false;
    btn.textContent = '重新执行';
  };
};

/* ---------- 退出（停止后台服务） ----------
   服务现在是无窗口后台进程，没有 cmd 窗口可关，所以由界面提供出口。
   放在最后，确保 es / stopTimer 都已声明。 */
function showStopped() {
  if (es) { es.close(); es = null; }
  stopTimer();
  document.getElementById('stopScreen').classList.add('show');
}

document.getElementById('quitBtn').onclick = function () {
  if (!window.confirm('停止后台服务？正在生成的任务会中断，未完成的成品不会保存。')) { return; }
  fetch('/shutdown', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-TripCraft-Action': 'quit' },
    body: '{}'
  }).then(function (r) { return r.json(); }).then(function (d) {
    if (d.ok) { showStopped(); return; }
    window.alert('没能停止服务：' + (d.error || '未知原因'));
  }).catch(function () {
    // 请求本身失败通常就是服务已经退出了，同样按已停止处理
    showStopped();
  });
};

{{ABOUT_JS}}
</script>
</body>
</html>
"""

PAGE_V2 = """
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="{{FAVICON}}">
<title>途策 TripCraft · 一句话生成行程方案</title>
<style>
  :root{
    --bg-1:#0a1120; --bg-2:#132238; --bg-3:#0d1728;
    --panel:rgba(255,255,255,.055);
    --panel-2:rgba(255,255,255,.085);
    --stroke:rgba(255,255,255,.12);
    --stroke-2:rgba(255,255,255,.22);
    --text:#e9effa; --muted:#9db0ca; --dim:#6f8099;
    --accent:#3b82f6; --accent-2:#2563eb;
    --ok:#22c55e; --warn:#f59e0b; --err:#ef4444;
    --r:16px;
  }
  *{box-sizing:border-box}
  html,body{height:100%}
  body{
    margin:0;color:var(--text);font-family:"Microsoft YaHei","Segoe UI",system-ui,sans-serif;
    background:
      radial-gradient(1200px 700px at 20% -10%, #1b3a6b 0%, transparent 60%),
      radial-gradient(900px 600px at 85% 0%, #2a1d4d 0%, transparent 55%),
      linear-gradient(160deg, var(--bg-1), var(--bg-2) 55%, var(--bg-3));
    background-attachment:fixed;min-height:100vh;
  }
  a{color:#7db3ff}
  .topbar{
    display:flex;align-items:center;gap:14px;padding:18px 26px;
  }
  .brand{display:flex;align-items:center;gap:10px}
  .brand img{width:34px;height:34px;border-radius:9px;box-shadow:0 4px 14px rgba(59,130,246,.35)}
  .brand h1{font-size:20px;margin:0;letter-spacing:.4px;font-weight:800}
  .brand .en{color:#7aa2d8;font-weight:600;margin-left:2px}
  .pill{
    margin-left:auto;display:flex;align-items:center;gap:8px;
    padding:8px 16px;border-radius:999px;font-size:13px;
    background:rgba(255,255,255,.07);border:1px solid var(--stroke);
    backdrop-filter:blur(8px);
  }
  .pill .dot{width:8px;height:8px;border-radius:50%;background:var(--warn)}
  .pill.run .dot{background:var(--accent);animation:blink 1.1s infinite}
  .pill.done .dot{background:var(--ok)}
  @keyframes blink{0%,100%{opacity:.35}50%{opacity:1}}

  .layout{
    display:grid;grid-template-columns:246px minmax(0,1fr) 318px;gap:18px;
    padding:0 26px 40px;align-items:start;
  }
  .panel{
    background:var(--panel);border:1px solid var(--stroke);border-radius:var(--r);
    backdrop-filter:blur(14px);box-shadow:0 10px 40px rgba(0,0,0,.28);
  }

  /* 左侧：我的攻略 */
  .side{padding:16px 12px;min-height:520px}
  .side h2{font-size:13px;color:var(--muted);margin:2px 6px 12px;letter-spacing:.5px}
  .newbtn{
    width:100%;display:flex;align-items:center;gap:8px;padding:10px 12px;margin-bottom:12px;
    border-radius:10px;border:1px dashed var(--stroke-2);background:transparent;color:var(--text);
    font:inherit;font-size:13px;cursor:pointer;
  }
  .newbtn:hover{border-color:var(--accent);color:#cfe3ff;background:rgba(59,130,246,.08)}
  .hist{display:flex;flex-direction:column;gap:4px}
  .hist-item{
    display:flex;align-items:center;gap:9px;padding:9px 10px;border-radius:10px;
    font-size:13px;color:#cbd8ea;cursor:pointer;border:1px solid transparent;
  }
  .hist-item:hover{background:rgba(255,255,255,.06);border-color:var(--stroke)}
  .hist-item .ic{width:16px;height:16px;border-radius:4px;border:1.5px solid #6b7f9c;flex:0 0 auto;position:relative}
  .hist-item .ic:after{content:"";position:absolute;left:3px;right:3px;top:4px;height:1.5px;background:#6b7f9c;box-shadow:0 4px 0 #6b7f9c}
  .hist-item .txt{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}
  .hist-item .tm{font-size:11px;color:var(--dim);flex:0 0 auto}
  .hist-item .del{
    flex:0 0 auto;width:18px;height:18px;line-height:16px;text-align:center;
    border-radius:6px;color:#7a8ba3;font-size:15px;opacity:0;transition:.15s;
  }
  .hist-item:hover .del{opacity:1}
  .hist-item .del:hover{background:rgba(239,68,68,.2);color:#fca5a5}
  .hist-clear{
    margin-top:10px;padding:8px 10px;text-align:center;font-size:12px;color:#7a8ba3;
    border:1px dashed rgba(255,255,255,.12);border-radius:9px;cursor:pointer;
  }
  .hist-clear:hover{color:#fca5a5;border-color:rgba(239,68,68,.4)}
  .chk{display:flex;align-items:center;gap:8px;font-size:13px;color:#c3d3e8;margin:6px 0 10px}
  .chk input{width:16px;height:16px;accent-color:#3b82f6}
  .hist-item.active{background:rgba(59,130,246,.16);border-color:rgba(59,130,246,.45)}
  .hist-empty{color:var(--dim);font-size:12px;padding:8px 6px;line-height:1.7}

  /* 主区 */
  .main{display:flex;flex-direction:column;gap:16px;min-width:0}
  .card{padding:18px 20px}
  .card-title{font-size:13px;color:var(--muted);margin-bottom:12px;display:flex;justify-content:space-between;align-items:center}

  textarea{
    width:100%;min-height:86px;resize:vertical;padding:14px 16px;border-radius:12px;
    border:1px solid var(--stroke);background:rgba(9,16,28,.55);color:var(--text);
    font:inherit;font-size:15px;line-height:1.7;
  }
  textarea::placeholder{color:#6d8099}
  textarea:focus{outline:none;border-color:rgba(59,130,246,.7);box-shadow:0 0 0 3px rgba(59,130,246,.16)}

  .chips{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}
  .mustrow{margin-top:12px}
  .mustrow input{
    width:100%;padding:10px 14px;border-radius:10px;border:1px solid var(--stroke);
    background:rgba(9,16,28,.5);color:var(--text);font:inherit;font-size:13px;
  }
  .mustrow input::placeholder{color:#6d8099}
  .mustrow input:focus{outline:none;border-color:rgba(59,130,246,.6)}
  .chip.must{background:rgba(59,130,246,.18);border-color:rgba(59,130,246,.5);color:#dbeafe}
  .chip.must .x{margin-left:7px;color:#9db8e0;font-weight:700}
  .prefrow{margin-top:12px}
  .preflabel{font-size:11.5px;color:var(--dim)}
  .customrow{margin-top:10px;display:none}
  .customrow.show{display:block}
  .customrow input{
    width:100%;padding:9px 13px;border-radius:9px;border:1px dashed var(--stroke-2);
    background:rgba(9,16,28,.45);color:var(--text);font:inherit;font-size:12.5px;
  }
  .customrow input::placeholder{color:#6d8099}
  .customrow input:focus{outline:none;border-color:rgba(59,130,246,.6);border-style:solid}
  .chip.custom{background:rgba(168,85,247,.16);border-color:rgba(168,85,247,.45);color:#e9d5ff}
  .chip.custom .x{margin-left:7px;color:#c4a5e8;font-weight:700}
  .chip.pref{opacity:.55}
  .chip.pref.on{opacity:1;background:rgba(59,130,246,.2);border-color:rgba(59,130,246,.55);color:#dbeafe}
  .refine{display:flex;gap:10px;margin-top:18px}
  .refine input{
    flex:1;padding:10px 14px;border-radius:10px;border:1px solid var(--stroke);
    background:rgba(9,16,28,.55);color:var(--text);font:inherit;font-size:13px;
  }
  .refine input::placeholder{color:#6d8099}
  .refine input:focus{outline:none;border-color:rgba(59,130,246,.6)}
  .refine .primary{margin-left:0;padding:10px 18px;font-size:13.5px}
  .refine-hint{font-size:12px;color:#f0a868;margin-top:6px;min-height:14px}
  .chip{
    font-size:12.5px;padding:7px 13px;border-radius:999px;cursor:pointer;user-select:none;
    background:rgba(255,255,255,.06);border:1px solid var(--stroke);color:#c6d5e8;
  }
  .chip:hover{border-color:rgba(59,130,246,.6);color:#dceaff;background:rgba(59,130,246,.12)}

  .controls{display:flex;align-items:center;gap:16px;margin-top:16px}
  .quota{font-size:12px;color:#8ea3bd;margin-left:2px}
  .quota.ok{color:#86efac}
  .quota.warn{color:#fca5a5}
  .switch{display:flex;align-items:center;gap:9px;font-size:13px;color:#c6d5e8;cursor:pointer}
  .track{
    width:44px;height:24px;border-radius:999px;background:rgba(255,255,255,.16);
    position:relative;transition:.2s;flex:0 0 auto;
  }
  .track:after{
    content:"";position:absolute;top:3px;left:3px;width:18px;height:18px;border-radius:50%;
    background:#fff;transition:.2s;
  }
  .switch input{display:none}
  .switch input:checked + .track{background:rgba(59,130,246,.9)}
  .switch input:checked + .track:after{left:23px}

  .primary{
    margin-left:auto;padding:11px 30px;border:0;border-radius:11px;cursor:pointer;
    font:inherit;font-size:15px;font-weight:700;color:#fff;
    background:linear-gradient(135deg,var(--accent),var(--accent-2));
    box-shadow:0 8px 22px rgba(37,99,235,.38);transition:.15s;
  }
  .primary:hover:not(:disabled){filter:brightness(1.08);transform:translateY(-1px)}
  .primary:disabled{opacity:.55;cursor:not-allowed;box-shadow:none}
  .ghost{
    padding:9px 16px;border-radius:10px;border:1px solid var(--stroke-2);background:rgba(255,255,255,.05);
    color:#d7e4f6;font:inherit;font-size:13px;cursor:pointer;
  }
  .ghost:hover{border-color:var(--accent);color:#e6f0ff}

  /* 执行态 */
  .runhead{display:flex;align-items:center;gap:12px}
  .runhead .task{font-size:14px;color:#dbe7f7;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .bar{height:8px;border-radius:999px;background:rgba(255,255,255,.1);margin-top:14px;overflow:hidden}
  .bar > i{display:block;height:100%;width:0;border-radius:999px;
    background:linear-gradient(90deg,#3b82f6,#60a5fa);transition:width .35s ease}
  .bar-txt{font-size:12px;color:var(--muted);margin-top:8px}

  /* 步骤链 */
  .chain{display:flex;align-items:flex-start;gap:0;overflow-x:auto;padding:6px 2px 2px}
  .node{display:flex;align-items:center;flex:0 0 auto}
  .node .dot{
    width:22px;height:22px;border-radius:50%;display:flex;align-items:center;justify-content:center;
    font-size:11px;font-weight:700;color:#9db0ca;border:1.5px solid rgba(255,255,255,.22);
    background:rgba(10,18,32,.6);flex:0 0 auto;
  }
  .node .lbl{font-size:12.5px;color:#9db0ca;margin:0 10px;white-space:nowrap}
  .node.done .dot{background:var(--ok);border-color:var(--ok);color:#06240f}
  .node.done .lbl{color:#cfe8d8}
  .node.active .dot{background:var(--accent);border-color:var(--accent);color:#fff;
    box-shadow:0 0 0 4px rgba(59,130,246,.2)}
  .node.active .lbl{color:#e6f0ff;font-weight:600}
  .link{width:24px;height:1.5px;background:rgba(255,255,255,.16);margin:0 2px;align-self:center}

  /* 结果态 */
  .summary{display:flex;align-items:center;gap:14px;flex-wrap:wrap}
  .summary .big{font-size:17px;font-weight:700}
  .tag{font-size:12px;padding:5px 11px;border-radius:999px;background:rgba(34,197,94,.16);
    border:1px solid rgba(34,197,94,.4);color:#9ff0bd}
  .cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:14px;margin-top:16px}
  .fcard{
    border:1px solid var(--stroke);border-radius:13px;padding:14px;background:rgba(255,255,255,.045);
    display:flex;flex-direction:column;gap:10px;
  }
  .fcard .top{display:flex;align-items:center;gap:9px}
  .fcard .ficon{width:30px;height:30px;border-radius:8px;background:rgba(59,130,246,.18);
    display:flex;align-items:center;justify-content:center;font-size:14px}
  .fcard .fname{font-size:13px;font-weight:600;word-break:break-all}
  .fcard .fmeta{font-size:11.5px;color:var(--dim)}
  .fcard img{width:100%;border-radius:8px;border:1px solid var(--stroke);background:#fff}
  .fcard .acts{display:flex;gap:8px;margin-top:auto}

  /* 右侧统计 */
  .stats{display:flex;flex-direction:column;gap:14px}
  .stat{display:flex;justify-content:space-between;font-size:13px;padding:6px 0;
    border-bottom:1px dashed rgba(255,255,255,.08)}
  .stat:last-child{border-bottom:0}
  .stat b{font-weight:700;color:#eaf2ff}

  /* 执行过程（底部折叠） */
  details.process{padding:0;overflow:hidden}
  details.process summary{
    list-style:none;cursor:pointer;padding:15px 20px;display:flex;align-items:center;gap:10px;
    font-size:14px;font-weight:600;color:#cfe0f5;
  }
  details.process summary::-webkit-details-marker{display:none}
  details.process summary .arrow{margin-left:auto;transition:.2s;color:var(--dim)}
  details.process[open] summary .arrow{transform:rotate(90deg)}

  /* 方案文档预览（网页内直接读 Word 方案，不用下载） */
  .doc-dot{width:20px;height:20px;border-radius:50%;background:rgba(16,185,129,.2);
    display:flex;align-items:center;justify-content:center;font-size:11px;color:#6ee7b7}
  .doc-body{padding:4px 22px 22px;max-height:70vh;overflow:auto;
    border-top:1px solid rgba(255,255,255,.07)}
  .doc-body .doc-hint{font-size:12.5px;color:var(--dim);padding:14px 0}
  .doc-body .doc-err{font-size:12.5px;color:#fca5a5;padding:14px 0}
  .doc-h{color:#eaf2ff;font-weight:700;line-height:1.45;margin:20px 0 10px}
  .doc-title{font-size:20px;font-weight:800;color:#f2f7ff;margin:16px 0 6px;line-height:1.4}
  .doc-h1{font-size:15.5px;border-left:3px solid var(--accent);padding-left:10px}
  .doc-h2{font-size:14px;color:#bcd7f8}
  .doc-p{font-size:13.5px;line-height:1.85;color:var(--text);margin:8px 0}
  .doc-li{font-size:13.5px;line-height:1.85;color:var(--text);margin:5px 0 5px 4px;padding-left:18px;
    position:relative}
  .doc-li:before{content:"•";position:absolute;left:4px;color:var(--accent)}
  .doc-img{display:block;max-width:100%;margin:14px 0;border-radius:10px;
    border:1px solid var(--stroke);background:#fff}
  .doc-table{width:100%;border-collapse:collapse;margin:12px 0;font-size:12.5px}
  .doc-table th,.doc-table td{border:1px solid rgba(255,255,255,.14);padding:8px 10px;
    text-align:left;color:var(--text);vertical-align:top;line-height:1.6}
  .doc-table th{background:rgba(59,130,246,.2);font-weight:700;color:#dbeafe}
  .doc-table tr:nth-child(even) td{background:rgba(255,255,255,.03)}
  .log{padding:0 16px 16px;display:flex;flex-direction:column;gap:8px;max-height:420px;overflow:auto}
  .row{
    display:grid;grid-template-columns:34px 62px minmax(0,1fr);gap:10px;align-items:start;
    padding:10px 12px;border-radius:10px;background:rgba(255,255,255,.04);border:1px solid rgba(255,255,255,.06);
  }
  .row .idx{font-size:11px;color:var(--dim);padding-top:2px}
  .row .badge{font-size:10.5px;padding:3px 7px;border-radius:999px;text-align:center;
    background:rgba(59,130,246,.18);color:#a9cdfb;border:1px solid rgba(59,130,246,.32)}
  .row.fail .badge{background:rgba(239,68,68,.16);color:#fca5a5;border-color:rgba(239,68,68,.4)}
  .row .body{min-width:0}
  .row .name{font-size:12.5px;color:#dce8f8;font-weight:600;margin-bottom:3px;word-break:break-all}
  .row .res{font-size:12px;color:#9db0ca;white-space:pre-wrap;word-break:break-word;
    max-height:110px;overflow:auto;font-family:Consolas,"Courier New",monospace}

  /* 设置弹窗 */
  .mask{display:none;position:fixed;inset:0;background:rgba(4,9,18,.66);z-index:60;
    align-items:center;justify-content:center;padding:20px;backdrop-filter:blur(4px)}
  .dialog{background:#101a2c;border:1px solid var(--stroke-2);border-radius:16px;width:100%;
    max-width:470px;padding:22px;box-shadow:0 24px 60px rgba(0,0,0,.5)}
  .dlg-title{font-size:17px;font-weight:700;margin-bottom:6px}
  .dlg-hint{font-size:12.5px;color:var(--muted);margin-bottom:16px;line-height:1.7}
  .presets{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:16px}
  .preset{text-align:left;padding:9px 11px;border:1.5px solid var(--stroke);border-radius:10px;
    background:rgba(255,255,255,.04);cursor:pointer;font:inherit;color:var(--text);transition:.15s}
  .preset:hover{border-color:rgba(59,130,246,.6);background:rgba(59,130,246,.1)}
  .preset.active{border-color:var(--accent);background:rgba(59,130,246,.18)}
  .preset .p-name{font-size:13px;font-weight:600}
  .preset .p-desc{font-size:11px;color:var(--dim);margin-top:2px}
  .fld{display:block;margin-bottom:12px}
  .fld span{display:block;font-size:12px;color:var(--muted);margin-bottom:5px}
  .fld input{width:100%;padding:9px 12px;border-radius:9px;border:1px solid var(--stroke);
    background:rgba(8,14,25,.7);color:var(--text);font:inherit;font-size:13px}
  .fld input:focus{outline:none;border-color:rgba(59,130,246,.7)}
  .mini-link{margin-left:6px;font-size:11px;color:#8fb8f5;background:none;border:0;
    cursor:pointer;padding:0;font-family:inherit;text-decoration:underline}
  .model-list{display:none;width:100%;margin-top:6px;padding:8px 10px;border-radius:9px;
    border:1px solid var(--stroke);background:rgba(8,14,25,.9);color:var(--text);font:inherit;font-size:13px}
  .dlg-msg{font-size:12.5px;min-height:18px;margin:4px 0}
  .dlg-msg.ok{color:#8ff0b4}
  .dlg-msg.err{color:#fca5a5}
  .dlg-actions{display:flex;justify-content:flex-end;gap:10px;margin-top:8px}

  .cfg-btn{
    display:flex;align-items:center;gap:7px;padding:8px 14px;border-radius:10px;
    border:1px solid var(--stroke);background:rgba(255,255,255,.05);color:#cfdcec;
    font:inherit;font-size:13px;cursor:pointer;
  }
  .cfg-btn:hover{border-color:var(--accent);color:#e8f1ff}

  /* 退出按钮（停止后台服务） */
  .quit-btn svg{width:13px;height:13px;fill:none;stroke:currentColor;stroke-width:2.2;
    stroke-linecap:round;stroke-linejoin:round}
  .quit-btn:hover{border-color:#f87171;color:#fca5a5;background:rgba(239,68,68,.12)}
  .quit-btn[hidden]{display:none}

  /* 关于本项目
     PAGE_V2 的 .cfg-btn 没有 margin-left:auto，三个按钮靠 .topbar 的 gap 排开，
     所以这里不需要补间距（.about-btn 只是为了让两页标记一致，无样式）。
     弹窗宽度用两个类提权，避免被后面的 .dialog 覆盖。 */
  .dialog.about-dialog{max-width:660px;max-height:88vh;display:flex;flex-direction:column}
  .about-dialog .dlg-hint{margin-bottom:10px}
  .about-body{overflow:auto;margin:2px 0 10px;padding-right:2px}
  .about-facts{display:flex;flex-direction:column;gap:5px;font-size:12.5px}
  .about-fact{display:flex;gap:10px;line-height:1.6}
  .about-fact .k{flex:0 0 76px;color:var(--muted)}
  .about-fact .v{flex:1;word-break:break-word;color:#dbe7f7}
  .about-sec{margin:14px 0 6px;font-size:12.5px;color:var(--muted)}
  .about-tools{display:flex;flex-direction:column;gap:5px;max-height:150px;overflow:auto;
    padding:2px}
  .about-tool{display:flex;gap:8px;align-items:baseline;font-size:12px;line-height:1.5}
  .about-tool .at-idx{flex:0 0 16px;color:var(--dim);font-variant-numeric:tabular-nums}
  .about-tool .at-name{flex:0 0 132px;font-family:Consolas,monospace;font-size:11.5px;
    color:#8fb8f5;word-break:break-all}
  .about-tool .at-desc{flex:1;color:#b9cbe2;word-break:break-word}
  .about-search{width:100%;padding:8px 11px;border:1px solid var(--stroke);border-radius:9px;
    font:inherit;font-size:13px;color:var(--text);background:rgba(8,14,25,.7)}
  .about-search:focus{outline:none;border-color:rgba(59,130,246,.7)}
  .about-chips{display:flex;flex-wrap:wrap;gap:6px;max-height:150px;overflow:auto;margin-top:8px;padding:2px}
  .about-chip{padding:4px 10px;border-radius:999px;border:1px solid var(--stroke);
    background:rgba(255,255,255,.04);color:#c6d5e8;font:inherit;font-size:12px;cursor:pointer}
  .about-chip:hover{border-color:rgba(59,130,246,.6);color:#e6f0ff;background:rgba(59,130,246,.1)}
  .about-chip.active{border-color:var(--accent);background:rgba(59,130,246,.2);color:#e8f1ff}
  .about-chip.empty{opacity:.5}
  .about-chip b{font-weight:600;margin-left:4px;font-size:11px;color:var(--dim)}
  .about-spots{margin-top:10px;max-height:34vh;overflow:auto}
  .about-hint{font-size:12.5px;color:var(--dim);padding:10px 0}
  .about-hint.err{color:#fca5a5}
  .about-spot{padding:9px 0;border-top:1px solid rgba(255,255,255,.08)}
  .about-spot .as-h{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap;
    font-size:13px;font-weight:600;color:#eaf2ff}
  .about-spot .as-lv{font-size:10.5px;padding:1px 6px;border-radius:5px;
    background:rgba(59,130,246,.2);color:#a9cdfb;font-weight:600}
  .about-spot .as-p{font-size:11.5px;font-weight:400;color:var(--muted)}
  .about-spot .as-m{font-size:11.5px;color:var(--dim);margin-top:2px}
  .about-spot .as-note{font-size:11.5px;color:var(--dim);margin-top:3px;line-height:1.6}
  .about-repo{margin-right:auto;font-size:12px;align-self:center;color:#8fb8f5}
  .about-close{padding:9px 16px;border-radius:10px;border:1px solid var(--stroke-2);
    background:rgba(255,255,255,.05);color:#d7e4f6;font:inherit;font-size:13px;cursor:pointer}
  .about-close:hover{border-color:var(--accent);color:#e6f0ff}

  /* 预存演示横幅 */
  .demo-banner{margin:4px 0 14px;padding:10px 13px;border-radius:10px;font-size:12.5px;
    background:rgba(245,158,11,.12);border:1px solid rgba(245,158,11,.45);
    color:#fcd34d;line-height:1.7}

  /* 服务停止后的整屏提示 */
  #stopScreen{
    display:none;position:fixed;inset:0;z-index:200;
    background:radial-gradient(circle at 50% 0%,#12213a,#070c15 78%);
    align-items:center;justify-content:center;padding:24px;
  }
  #stopScreen.show{display:flex}
  .stopbox{
    background:var(--panel);border:1px solid var(--stroke);border-radius:18px;
    padding:34px 40px;max-width:440px;text-align:center;
    box-shadow:0 24px 60px rgba(0,0,0,.55);
  }
  .stopbox .ic{font-size:34px;line-height:1;margin-bottom:14px}
  .stopbox .ic svg{width:40px;height:40px;fill:none;stroke:#f87171;stroke-width:2}
  .stopbox h2{margin:0 0 12px;font-size:20px;color:#eaf2ff}
  .stopbox p{margin:7px 0;color:#9db0ca;font-size:13.5px;line-height:1.75}
  .stopbox code{background:rgba(255,255,255,.08);border-radius:5px;padding:1px 7px;
    font-family:Consolas,"Courier New",monospace;font-size:12.5px;color:#cfe0f5}

  /* 状态切换 */
  body[data-state="input"] .only-run,
  body[data-state="input"] .only-result{display:none}
  body[data-state="running"] .only-input,
  body[data-state="running"] .only-result{display:none}
  body[data-state="result"] .only-run{display:none}
  .only-result{display:none}
  body[data-state="result"] .only-result{display:block}
  body[data-state="input"] .stats,
  body[data-state="running"] .stats{display:none}

  /* 右侧统计栏 */
  .stats{padding:18px 16px;display:flex;flex-direction:column;gap:14px}
  .st-head{display:flex;gap:11px;align-items:center;padding-bottom:14px;
    border-bottom:1px solid rgba(255,255,255,.08)}
  .st-badge{width:40px;height:40px;border-radius:12px;flex:0 0 auto;
    background:linear-gradient(135deg,#3b82f6,#6366f1);
    display:flex;align-items:center;justify-content:center;font-size:16px;
    box-shadow:0 6px 18px rgba(59,130,246,.35)}
  .st-title{font-size:14px;font-weight:700}
  .st-sub{font-size:11.5px;color:var(--muted);margin-top:3px}
  .st-label{font-size:12px;color:var(--muted);margin-bottom:10px;
    display:flex;justify-content:space-between}
  .bar-row{margin-bottom:9px}
  .bar-row .bl{display:flex;justify-content:space-between;font-size:11.5px;
    color:#c3d3e8;margin-bottom:4px}
  .bar-row .tr{height:7px;border-radius:999px;background:rgba(255,255,255,.09);overflow:hidden}
  .bar-row .tr i{display:block;height:100%;border-radius:999px;
    background:linear-gradient(90deg,#3b82f6,#60a5fa)}
  .st-days{position:relative}
  .st-days svg{width:100%;height:auto;display:block;overflow:visible}
  .st-days .axis{stroke:rgba(255,255,255,.09);stroke-width:1}
  .st-days .grid{stroke:rgba(255,255,255,.06);stroke-width:1;stroke-dasharray:3 4}
  .st-days .ln{fill:none;stroke:#60a5fa;stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
  .st-days .dot{fill:#0f1a2c;stroke:#60a5fa;stroke-width:2}
  .st-days .vtext{fill:#cfe0f5;font-size:9.5px;text-anchor:middle}
  .st-days .dtext{fill:#6f8099;font-size:9.5px;text-anchor:middle}
  .st-actions{display:flex;gap:8px;margin-top:auto;flex-wrap:wrap;padding-top:6px}
  .st-actions .ghost{flex:1;font-size:12.5px;padding:9px 8px;text-align:center;text-decoration:none}

  @media (max-width:980px){
    .layout{grid-template-columns:1fr;padding:0 14px 30px}
    .side{min-height:0}
    .brand h1{font-size:17px}
    .primary{padding:11px 20px}
  }
</style>
</head>
<body data-state="input">

<div class="topbar">
  <div class="brand">
    <img src="{{FAVICON}}" alt="logo">
    <h1>途策 <span class="en">TripCraft</span></h1>
  </div>
  <button class="cfg-btn" id="cfgBtn">⚙ 选择大模型</button>
  <button class="cfg-btn about-btn" id="aboutBtn">📖 关于本项目</button>
  <button class="cfg-btn quit-btn" id="quitBtn" title="停止后台服务">
    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v9"/><path d="M6.4 6.4a8 8 0 1 0 11.2 0"/></svg>
    <span>退出</span>
  </button>
  <div class="pill" id="statusPill"><span class="dot"></span><span id="statusText">等待开始</span></div>
</div>

<div class="layout">
  <!-- 左侧历史 -->
  <aside class="panel side">
    <h2>我的攻略</h2>
    <button class="newbtn" id="newBtn">＋ 新建规划</button>
    <div class="hist" id="histList"></div>
  </aside>

  <!-- 主区 -->
  <main class="main">

    <!-- 输入态 -->
    <section class="panel card only-input">
      <div class="card-title"><span>描述你的行程</span><span id="toolBadge" style="font-size:11.5px;color:var(--dim)"></span></div>
      <textarea id="task" placeholder="输入出发地、目的地、天数、人数、预算和偏好&#10;例如：上海出发，杭州3天，两个人，预算3000，喜欢自然和人文"></textarea>
      <div class="chips" id="examples"></div>
      <div class="mustrow">
        <input id="mustInput" placeholder="想去的地方 / 想吃的店（可选），按回车添加，例如：楼外楼">
      </div>
      <div class="chips" id="mustChips"></div>
      <div class="prefrow">
        <span class="preflabel">偏好（点一下记住，下次自动生效）</span>
        <div class="chips" id="prefChips"></div>
        <div class="chips" id="customChips"></div>
        <div class="customrow" id="customRow">
          <input id="customPref" placeholder="写一条自己的偏好，回车保存（例如：不吃香菜 / 想泡温泉）">
        </div>
      </div>
      <div class="controls">
        <label class="switch">
          <input type="checkbox" id="mock" checked>
          <span class="track"></span>
          <span>离线模拟模式</span>
        </label>
        <span id="quotaHint" class="quota"></span>
        <button class="primary" id="run">开始规划</button>
      </div>
    </section>

    <!-- 执行态 -->
    <section class="panel card only-run">
      <div class="runhead">
        <span class="task" id="runTask">—</span>
        <span class="tag" id="runElapsed">0.0 秒</span>
      </div>
      <div class="bar"><i id="barFill"></i></div>
      <div class="bar-txt" id="barText">正在理解需求…</div>
      <div class="chain" id="chain"></div>
    </section>

    <!-- 结果态 -->
    <section class="panel card only-result">
      <div class="summary">
        <span class="big" id="resTitle">规划完成</span>
        <span class="tag" id="resTag">已完成</span>
        <span style="font-size:12.5px;color:var(--muted)" id="resMeta"></span>
      </div>
      <div class="demo-banner" id="demoBanner" style="display:none"></div>
      <div class="cards" id="resCards"></div>
      <div class="refine">
        <input id="refineInput" placeholder="想改哪里？例如：第二天太满了，去掉一个景点，预算压到 2500">
        <button class="primary" id="refineBtn">按这个改一版</button>
      </div>
      <div class="refine-hint" id="refineHint"></div>
    </section>

    <!-- 方案文档（在网页内直接读，不用下载） -->
    <details class="panel process only-result" id="docCard">
      <summary>
        <span class="doc-dot">▤</span>
        预览方案文档
        <span class="arrow">›</span>
      </summary>
      <div class="doc-body" id="docBody"></div>
    </details>

    <!-- 执行过程（折叠） -->
    <details class="panel process" id="processCard">
      <summary>
        <span style="width:20px;height:20px;border-radius:50%;background:rgba(59,130,246,.2);
          display:flex;align-items:center;justify-content:center;font-size:11px;color:#8fb8f5">✓</span>
        查看完整规划过程
        <span class="arrow">›</span>
      </summary>
      <div class="log" id="log"></div>
    </details>

  </main>

  <!-- 右侧统计栏 -->
  <aside class="panel stats only-result" id="statsPanel">
    <div class="st-head">
      <div class="st-badge">◆</div>
      <div>
        <div class="st-title" id="stTitle">本次方案</div>
        <div class="st-sub" id="stSub">—</div>
      </div>
    </div>
    <div>
      <div class="st-label"><span>预算分布</span><span id="stTotal"></span></div>
      <div id="stBudget"></div>
    </div>
    <div>
      <div class="st-label"><span>每日安排（分钟）</span></div>
      <div class="st-days" id="stDays"></div>
    </div>
    <div class="st-actions">
      <a class="ghost" id="stExport" href="#" target="_blank">导出文档</a>
      <a class="ghost" id="stTimeline" href="#" target="_blank">查看时间轴</a>
    </div>
  </aside>
</div>

<!-- 设置弹窗 -->
<div class="mask" id="cfgMask">
  <div class="dialog">
    <div class="dlg-title">选择大模型</div>
    <div class="dlg-hint" id="cfgHint">正在读取当前配置…</div>
    <div class="presets" id="cfgPresets"></div>
    <label class="fld"><span>API Key</span>
      <input id="cfgKey" type="password" placeholder="sk-..." autocomplete="off"></label>
    <label class="fld"><span>接口地址</span>
      <input id="cfgBase" placeholder="https://api.deepseek.com"></label>
    <label class="fld"><span>模型名
      <button type="button" class="mini-link" id="cfgFetchModels">获取可用列表</button></span>
      <input id="cfgModel" placeholder="deepseek-flash">
      <select id="cfgModelList" class="model-list"></select></label>
    <div class="dlg-msg" id="cfgMsg"></div>
    <div class="dlg-actions">
      <button class="ghost" id="cfgCancel">取消</button>
      <button class="primary" id="cfgSave" style="margin-left:0">保存</button>
    </div>
  </div>
</div>

<!-- 删除确认弹窗 -->
<div class="mask" id="askMask">
  <div class="dialog" style="max-width:392px">
    <div class="dlg-title" id="askTitle">删除这条记录？</div>
    <div class="dlg-hint" id="askHint">对应的成品存档也会一起删掉。</div>
    <label class="chk"><input type="checkbox" id="askNoMore"> 以后不再询问</label>
    <div class="dlg-actions">
      <button class="ghost" id="askCancel">取消</button>
      <button class="primary" id="askOk" style="margin-left:0">确定</button>
    </div>
  </div>
</div>

<!-- 服务已停止 -->
<div id="stopScreen">
  <div class="stopbox">
    <div class="ic"><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="5" y="5" width="14" height="14" rx="2.5"/></svg></div>
    <h2>服务已停止</h2>
    <p>后台服务已经退出，可以关闭这个标签页了。</p>
    <p>下次使用：双击桌面上的 <code>TripCraft</code> 图标。</p>
  </div>
</div>

{{ABOUT_MODAL}}

<script>
const $ = function (id) { return document.getElementById(id); };
const EXAMPLES = {{EXAMPLES}};

let state = 'input';
let history = [];
let stepCount = 0;
let planSteps = [];
let startedAt = 0;
let ticker = null;
let es = null;
let lastFiles = [];
let lastRunId = '';
let viewRunId = '';

/* ---------- 状态切换 ---------- */
function setState(next) {
  state = next;
  document.body.setAttribute('data-state', next);
  const pill = $('statusPill');
  pill.className = 'pill';
  if (next === 'running') { pill.classList.add('run'); $('statusText').textContent = '规划中'; }
  else if (next === 'result') { pill.classList.add('done'); $('statusText').textContent = '规划完成'; }
  else { $('statusText').textContent = '等待开始'; }
}

/* ---------- 删除确认（带"以后不再询问"） ---------- */
let askResolve = null;

function askConfirm(title, hint, onOk) {
  if (localStorage.getItem('skipDeleteConfirm') === '1') { onOk(); return; }
  $('askTitle').textContent = title;
  $('askHint').textContent = hint;
  $('askNoMore').checked = false;
  $('askMask').style.display = 'flex';
  askResolve = function (ok) {
    $('askMask').style.display = 'none';
    if (!ok) return;
    if ($('askNoMore').checked) localStorage.setItem('skipDeleteConfirm', '1');
    onOk();
  };
}

$('askOk').onclick = function () { if (askResolve) askResolve(true); };
$('askCancel').onclick = function () { if (askResolve) askResolve(false); };
$('askMask').onclick = function (e) { if (e.target === $('askMask') && askResolve) askResolve(false); };

/* ---------- 历史记录 ---------- */
function loadHistory() {
  try {
    const raw = localStorage.getItem('tripcraft_history');
    history = raw ? JSON.parse(raw) : [];
  } catch (e) { history = []; }
  renderHistory();
}
function saveHistory() {
  try { localStorage.setItem('tripcraft_history', JSON.stringify(history.slice(0, 30))); } catch (e) {}
}
function relTime(ts) {
  const d = Math.floor((Date.now() - ts) / 1000);
  if (d < 60) return '刚刚';
  if (d < 3600) return Math.floor(d / 60) + ' 分钟前';
  if (d < 86400) return Math.floor(d / 3600) + ' 小时前';
  return Math.floor(d / 86400) + ' 天前';
}
function renderHistory() {
  const box = $('histList');
  box.innerHTML = '';
  if (!history.length) {
    const p = document.createElement('div');
    p.className = 'hist-empty';
    p.textContent = '还没有记录。完成一次规划后会自动保存在这里。';
    box.appendChild(p);
    return;
  }
  history.forEach(function (h, i) {
    const item = document.createElement('div');
    item.className = 'hist-item';
    const ic = document.createElement('span'); ic.className = 'ic';
    const txt = document.createElement('span'); txt.className = 'txt'; txt.textContent = h.task;
    const tm = document.createElement('span'); tm.className = 'tm'; tm.textContent = relTime(h.ts);
    const del = document.createElement('span'); del.className = 'del'; del.textContent = '×';
    del.title = '删除这条记录';
    del.onclick = function (e) {
      e.stopPropagation();
      askConfirm('删除这条记录？', '对应的成品存档也会一起删掉，无法恢复。', function () {
        history.splice(i, 1);
        saveHistory();
        renderHistory();
        if (h.id) {
          fetch('/history/delete', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ run_id: h.id })
          }).catch(function () {});
        }
      });
    };
    item.appendChild(ic); item.appendChild(txt); item.appendChild(tm); item.appendChild(del);
    item.onclick = function () {
      if (h.files && h.files.length) {
        // 有存档：直接展示当时的结果，不重新规划
        viewRunId = h.id || '';
        $('resTitle').textContent = h.task;
        $('resTag').textContent = '历史记录';
        $('resMeta').textContent = relTime(h.ts);
        renderResult(h.files, viewRunId);
        setState('result');
        // 历史记录也有方案文档，但默认折叠，等用户点开再解析
        docLoadedKey = '';
        $('docCard').open = false;
        fetch('/stats' + (viewRunId ? ('?run=' + encodeURIComponent(viewRunId)) : ''))
          .then(function (r) { return r.json(); }).then(renderStats).catch(function () {});
      } else {
        // 旧记录没有存档，只能回填输入框
        $('task').value = h.task;
        setState('input');
      }
      renderHistory();
    };
    box.appendChild(item);
  });

  const clear = document.createElement('div');
  clear.className = 'hist-clear';
  clear.textContent = '清空全部记录';
  clear.onclick = function () {
    askConfirm('清空全部记录？', '所有记录和对应的成品存档都会删除，无法恢复。', function () {
      history = [];
      saveHistory();
      renderHistory();
      setState('input');
      fetch('/history/clear', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}'
      }).catch(function () {});
    });
  };
  box.appendChild(clear);
}

/* ---------- 示例任务 ---------- */
EXAMPLES.forEach(function (text, i) {
  const chip = document.createElement('span');
  chip.className = 'chip';
  chip.textContent = text.length > 26 ? text.slice(0, 26) + '…' : text;
  chip.title = text;
  chip.onclick = function () { $('task').value = text; $('task').focus(); };
  $('examples').appendChild(chip);
});

fetch('/info').then(function (r) { return r.json(); }).then(function (d) {
  $('toolBadge').textContent = d.tools.length + ' 个工具就绪';
  // 共享模式 / 演示模式下不允许退出，按钮直接藏起来
  if (d.shutdown === false) { $('quitBtn').hidden = true; }
}).catch(function () {});

/* ---------- 退出（停止后台服务） ----------
   服务现在是无窗口后台进程，没有 cmd 窗口可关，所以由界面提供出口。 */
function showStopped() {
  if (es) { es.close(); es = null; }
  stopTimer();
  $('stopScreen').classList.add('show');
}

$('quitBtn').onclick = function () {
  // 用原生 confirm 而不是 askConfirm：askConfirm 带「以后不再询问」复选框，
  // 那个复选框写入的是 skipDeleteConfirm，会被删记录复用，语义串了。
  if (!window.confirm('停止后台服务？正在生成的任务会中断，未完成的成品不会保存。')) { return; }
  fetch('/shutdown', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-TripCraft-Action': 'quit' },
    body: '{}'
  }).then(function (r) { return r.json(); }).then(function (d) {
    if (d.ok) { showStopped(); return; }
    window.alert('没能停止服务：' + (d.error || '未知原因'));
  }).catch(function () {
    // 请求本身失败通常就是服务已经退出了，同样按已停止处理
    showStopped();
  });
};

/* ---------- 执行过程日志 ---------- */
function addRow(step, tool, text, ok) {
  const row = document.createElement('div');
  row.className = 'row' + (ok === false ? ' fail' : '');
  const idx = document.createElement('div'); idx.className = 'idx'; idx.textContent = step;
  const badge = document.createElement('div'); badge.className = 'badge'; badge.textContent = ok === false ? '失败' : '调用';
  const body = document.createElement('div'); body.className = 'body';
  const name = document.createElement('div'); name.className = 'name'; name.textContent = tool;
  const res = document.createElement('div'); res.className = 'res'; res.textContent = text;
  body.appendChild(name); body.appendChild(res);
  row.appendChild(idx); row.appendChild(badge); row.appendChild(body);
  $('log').appendChild(row);
}

/* ---------- 步骤链 ---------- */
function renderChain(steps) {
  planSteps = steps || [];
  const box = $('chain');
  box.innerHTML = '';
  planSteps.forEach(function (text, i) {
    if (i > 0) {
      const link = document.createElement('span'); link.className = 'link';
      box.appendChild(link);
    }
    const node = document.createElement('div');
    node.className = 'node';
    const dot = document.createElement('span'); dot.className = 'dot'; dot.textContent = String(i + 1);
    const lbl = document.createElement('span'); lbl.className = 'lbl'; lbl.textContent = text;
    node.appendChild(dot); node.appendChild(lbl);
    box.appendChild(node);
  });
  updateChain(0);
}
function updateChain(done, totalHint) {
  const nodes = $('chain').querySelectorAll('.node');
  for (let i = 0; i < nodes.length; i++) {
    nodes[i].classList.remove('done', 'active');
    if (i < done) nodes[i].classList.add('done');
    else if (i === done) nodes[i].classList.add('active');
  }
  const total = totalHint || planSteps.length || 1;
  const pct = Math.min(100, Math.round(done / total * 100));
  $('barFill').style.width = pct + '%';
  $('barText').textContent = done >= total ? '全部步骤已完成' : '已完成 ' + done + ' / ' + total + ' 步';
}

/* ---------- 结果卡片 ---------- */
function fileUrl(name, runId) {
  const segs = runId ? ['history', runId, name] : [name];
  return '/output/' + segs.map(encodeURIComponent).join('/');
}

function renderResult(files, runId) {
  lastFiles = files || [];
  const box = $('resCards');
  box.innerHTML = '';
  if (!lastFiles.length) {
    const p = document.createElement('div');
    p.className = 'hist-empty';
    p.textContent = '本次没有生成成品文件，请展开下方执行过程查看详情。';
    box.appendChild(p);
    return;
  }
  const imageExts = ['.png', '.jpg', '.jpeg', '.webp', '.gif'];
  lastFiles.forEach(function (f) {
    const card = document.createElement('div');
    card.className = 'fcard';
    const top = document.createElement('div'); top.className = 'top';
    const lower = f.name.toLowerCase();
    let isImage = false;
    for (let i = 0; i < imageExts.length; i++) { if (lower.slice(-imageExts[i].length) === imageExts[i]) isImage = true; }
    const icon = document.createElement('div'); icon.className = 'ficon';
    icon.textContent = isImage ? '🖼' : '📄';
    const nm = document.createElement('div');
    nm.className = 'fname';
    let label = '行程方案文档';
    if (isImage) {
      if (lower.indexOf('timeline') >= 0 || lower.indexOf('时间轴') >= 0) label = '行程时间轴';
      else if (lower.indexOf('budget') >= 0 || lower.indexOf('预算') >= 0) label = '预算构成图';
      else label = '图表';
    }
    nm.textContent = label;
    top.appendChild(icon); top.appendChild(nm);
    const meta = document.createElement('div'); meta.className = 'fmeta';
    meta.textContent = f.name + ' · ' + f.size + ' KB';
    card.appendChild(top); card.appendChild(meta);
    if (isImage) {
      const img = document.createElement('img');
      img.src = fileUrl(f.name, runId);
      img.alt = f.name;
      card.appendChild(img);
    }
    const acts = document.createElement('div'); acts.className = 'acts';
    const open = document.createElement('a');
    open.className = 'ghost'; open.href = fileUrl(f.name, runId);
    open.target = '_blank'; open.textContent = isImage ? '查看大图' : '查看文档';
    open.style.textDecoration = 'none';
    const dl = document.createElement('a');
    dl.className = 'ghost'; dl.href = fileUrl(f.name, runId);
    dl.download = f.name; dl.textContent = '下载';
    dl.style.textDecoration = 'none';
    acts.appendChild(open); acts.appendChild(dl);
    card.appendChild(acts);
    box.appendChild(card);
  });
}

/* ---------- 每日安排折线图（纯 SVG，无第三方库） ---------- */
function drawLineChart(dayList) {
  const W = 268, H = 108;
  const padL = 16, padR = 16, padT = 16, padB = 20;
  const innerW = W - padL - padR;
  const innerH = H - padT - padB;

  const values = dayList.map(function (d) { return d.minutes || 0; });
  const maxV = Math.max.apply(null, values.concat([1]));
  const top = Math.ceil(maxV / 60) * 60;
  const n = values.length;

  function xAt(i) { return n > 1 ? padL + innerW * i / (n - 1) : padL + innerW / 2; }
  function yAt(v) { return padT + innerH - (v / top) * innerH; }

  const parts = [];
  parts.push('<svg viewBox="0 0 ' + W + ' ' + H + '" >');
  parts.push('<defs><linearGradient id="areaG" x1="0" y1="0" x2="0" y2="1">'
    + '<stop offset="0" stop-color="#3b82f6" stop-opacity="0.38"/>'
    + '<stop offset="1" stop-color="#3b82f6" stop-opacity="0"/></linearGradient></defs>');

  // 横向网格与刻度
  [0, 0.5, 1].forEach(function (r) {
    const v = top * r;
    const y = yAt(v);
    parts.push('<line class="grid" x1="' + padL + '" y1="' + y + '" x2="' + (W - padR) + '" y2="' + y + '"/>');
    parts.push('<text class="dtext" x="' + (padL - 2) + '" y="' + (y + 3) + '" text-anchor="end">' + Math.round(v) + '</text>');
  });
  parts.push('<line class="axis" x1="' + padL + '" y1="' + (H - padB) + '" x2="' + (W - padR) + '" y2="' + (H - padB) + '"/>');

  // 折线与面积
  let line = '';
  for (let i = 0; i < n; i++) {
    line += (i === 0 ? 'M' : 'L') + xAt(i).toFixed(1) + ',' + yAt(values[i]).toFixed(1) + ' ';
  }
  parts.push('<path d="' + line + 'L' + xAt(n - 1).toFixed(1) + ',' + (H - padB)
    + ' L' + xAt(0).toFixed(1) + ',' + (H - padB) + ' Z" fill="url(#areaG)"/>');
  parts.push('<path class="ln" d="' + line + '"/>');

  // 数据点与标签
  for (let i = 0; i < n; i++) {
    const x = xAt(i), y = yAt(values[i]);
    parts.push('<circle class="dot" cx="' + x + '" cy="' + y + '" r="3"/>');
    parts.push('<text class="vtext" x="' + x + '" y="' + (y - 7) + '">' + values[i] + '</text>');
    parts.push('<text class="dtext" x="' + x + '" y="' + (H - 6) + '">D' + (dayList[i].index || (i + 1)) + '</text>');
  }

  parts.push('</svg>');
  return parts.join('');
}

/* ---------- 右侧统计栏 ---------- */
function renderStats(s) {
  const it = s && s.itinerary;
  const bd = s && s.budget;

  if (it) {
    $('stTitle').textContent = (it.city || '本次') + (it.days ? ' ' + it.days + ' 日方案' : '方案');
    let count = 0;
    (it.day_list || []).forEach(function (d) { count += (d.spots || []).length; });
    $('stSub').textContent = count + ' 个景点 · ' + (it.days || 0) + ' 天';
  }

  if (bd && bd.items && bd.items.length) {
    $('stTotal').textContent = '合计 ' + bd.total + ' 元';
    const box = $('stBudget');
    box.innerHTML = '';
    const amounts = bd.items.map(function (x) { return x.amount; });
    const max = Math.max.apply(null, amounts.concat([1]));
    bd.items.forEach(function (x) {
      const row = document.createElement('div'); row.className = 'bar-row';
      const bl = document.createElement('div'); bl.className = 'bl';
      const n1 = document.createElement('span'); n1.textContent = x.name;
      const n2 = document.createElement('span'); n2.textContent = x.amount + ' 元';
      bl.appendChild(n1); bl.appendChild(n2);
      const tr = document.createElement('div'); tr.className = 'tr';
      const fill = document.createElement('i');
      fill.style.width = Math.max(3, Math.round(x.amount / max * 100)) + '%';
      tr.appendChild(fill);
      row.appendChild(bl); row.appendChild(tr);
      box.appendChild(row);
    });
  }

  if (it && it.day_list && it.day_list.length) {
    $('stDays').innerHTML = drawLineChart(it.day_list);
  }

  const doc = lastFiles.filter(function (f) { return f.name.toLowerCase().slice(-5) === '.docx'; })[0];
  const png = lastFiles.filter(function (f) { return f.name.indexOf('时间轴') >= 0; })[0];
  if (doc) {
    // 用 fileUrl：历史记录的成品在 output/history/<id>/ 下，直接拼 /output/ 会 404
    $('stExport').href = fileUrl(doc.name, viewRunId);
    $('stExport').setAttribute('download', doc.name);
  }
  if (png) { $('stTimeline').href = fileUrl(png.name, viewRunId); }
}

/* ---------- 方案文档预览（网页内直接读 Word 方案） ---------- */
let docLoadedKey = '';

function docHint(text, isError) {
  const box = $('docBody');
  box.innerHTML = '';
  const p = document.createElement('div');
  p.className = isError ? 'doc-err' : 'doc-hint';
  p.textContent = text;
  box.appendChild(p);
}

function renderDoc(payload) {
  const box = $('docBody');
  box.innerHTML = '';
  const blocks = payload.blocks || [];
  if (!blocks.length) {
    docHint('这份文档是空的，没有可显示的内容。', false);
    return;
  }
  blocks.forEach(function (b) {
    let el;
    if (b.t === 'table') {
      el = document.createElement('table');
      el.className = 'doc-table';
      const tb = document.createElement('tbody');
      (b.rows || []).forEach(function (row, ri) {
        const tr = document.createElement('tr');
        row.forEach(function (cellText) {
          const cell = document.createElement(ri === 0 ? 'th' : 'td');
          cell.textContent = cellText;
          tr.appendChild(cell);
        });
        tb.appendChild(tr);
      });
      el.appendChild(tb);
      box.appendChild(el);
      return;
    }
    if (b.t === 'img') {
      el = document.createElement('img');
      el.className = 'doc-img';
      el.src = b.src;
      el.alt = '文档插图';
      box.appendChild(el);
      return;
    }
    if (b.t === 'title') { el = document.createElement('div'); el.className = 'doc-title'; }
    else if (b.t === 'h1') { el = document.createElement('div'); el.className = 'doc-h doc-h1'; }
    else if (b.t === 'h2') { el = document.createElement('div'); el.className = 'doc-h doc-h2'; }
    else if (b.t === 'li') { el = document.createElement('div'); el.className = 'doc-li'; }
    else { el = document.createElement('div'); el.className = 'doc-p'; }
    // 用 run 还原粗体；没有 runs 就退回整段文字
    const runs = b.runs || [];
    if (runs.length) {
      runs.forEach(function (r) {
        if (r.bold) {
          const st = document.createElement('strong');
          st.textContent = r.text;
          el.appendChild(st);
        } else {
          el.appendChild(document.createTextNode(r.text));
        }
      });
    } else {
      el.textContent = b.text || '';
    }
    box.appendChild(el);
  });
}

function loadDoc() {
  const doc = (lastFiles || []).filter(function (f) {
    return f.name.toLowerCase().slice(-5) === '.docx';
  })[0];
  if (!doc) {
    docLoadedKey = '';
    docHint('本次没有生成方案文档。可以先点上方「开始规划」跑一次。', false);
    return;
  }
  const key = (viewRunId || '') + '/' + doc.name;
  if (key === docLoadedKey) { return; }
  docLoadedKey = key;

  docHint('正在读取方案文档…', false);
  let url = '/doc?name=' + encodeURIComponent(doc.name);
  if (viewRunId) { url += '&run=' + encodeURIComponent(viewRunId); }
  fetch(url).then(function (r) { return r.json(); }).then(function (d) {
    if (!d.ok) {
      docLoadedKey = '';
      docHint('读取失败：' + (d.error || '未知原因'), true);
      return;
    }
    renderDoc(d);
  }).catch(function (e) {
    docLoadedKey = '';
    docHint('读取失败：' + e, true);
  });
}

// 首次展开时才解析，避免没看也要跑一遍
$('docCard').addEventListener('toggle', function () {
  if ($('docCard').open) { loadDoc(); }
});

/* ---------- 必去地点 ---------- */
let mustList = [];
function renderMust() {
  const box = $('mustChips');
  box.innerHTML = '';
  mustList.forEach(function (name, i) {
    const chip = document.createElement('span');
    chip.className = 'chip must';
    chip.textContent = name;
    const x = document.createElement('span');
    x.className = 'x';
    x.textContent = '×';
    chip.appendChild(x);
    chip.title = '点击移除';
    chip.onclick = function () { mustList.splice(i, 1); renderMust(); };
    box.appendChild(chip);
  });
}
$('mustInput').addEventListener('keydown', function (e) {
  if (e.key !== 'Enter') return;
  e.preventDefault();
  const v = this.value.trim();
  if (v && mustList.indexOf(v) < 0) { mustList.push(v); renderMust(); }
  this.value = '';
});

/* ---------- 偏好记忆 ---------- */
const PROFILE_TAGS = ['不吃辣', '少吃肉', '节奏慢', '少走路', '预算优先', '带孩子', '爱拍照'];
let prefs = [];
let customPrefs = [];

function saveProfile() {
  fetch('/profile', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ tags: prefs, custom: customPrefs })
  }).catch(function () {});
}

function renderPrefs() {
  const box = $('prefChips');
  box.innerHTML = '';
  PROFILE_TAGS.forEach(function (tag) {
    const chip = document.createElement('span');
    const on = prefs.indexOf(tag) >= 0;
    chip.className = 'chip pref' + (on ? ' on' : '');
    chip.textContent = tag;
    chip.title = on ? '点击取消' : '点击记住这个偏好';
    chip.onclick = function () {
      if (prefs.indexOf(tag) >= 0) { prefs = prefs.filter(function (x) { return x !== tag; }); }
      else { prefs.push(tag); }
      renderPrefs();
      saveProfile();
    };
    box.appendChild(chip);
  });
}

function renderCustom() {
  const box = $('customChips');
  box.innerHTML = '';
  customPrefs.forEach(function (text, i) {
    const chip = document.createElement('span');
    chip.className = 'chip custom';
    chip.textContent = text;
    const x = document.createElement('span');
    x.className = 'x';
    x.textContent = '×';
    chip.appendChild(x);
    chip.title = '点击移除';
    chip.onclick = function () {
      customPrefs.splice(i, 1);
      renderCustom();
      saveProfile();
    };
    box.appendChild(chip);
  });

  // 「＋ 自定义」入口：点一下才展开输入框
  if (customPrefs.length < 10) {
    const add = document.createElement('span');
    add.className = 'chip addcust';
    add.textContent = '＋ 自定义';
    add.title = '添加一条自己的偏好';
    add.onclick = function () {
      const row = $('customRow');
      row.classList.toggle('show');
      if (row.classList.contains('show')) { $('customPref').focus(); }
    };
    box.appendChild(add);
  }
}

$('customPref').addEventListener('keydown', function (e) {
  if (e.key === 'Escape') { this.value = ''; $('customRow').classList.remove('show'); return; }
  if (e.key !== 'Enter') return;
  e.preventDefault();
  const v = this.value.trim().slice(0, 16);
  if (v && customPrefs.indexOf(v) < 0 && customPrefs.length < 10) {
    customPrefs.push(v);
    renderCustom();
    saveProfile();
  }
  this.value = '';
  $('customRow').classList.remove('show');
});

fetch('/profile').then(function (r) { return r.json(); }).then(function (d) {
  prefs = d.tags || [];
  customPrefs = d.custom || [];
  renderPrefs();
  renderCustom();
}).catch(function () { renderPrefs(); });

/* ---------- 开始规划 ---------- */
function stopTimer() { if (ticker) { clearInterval(ticker); ticker = null; } }

function startRun(explicitTask, refId) {
  if (es) { es.close(); es = null; }
  stopTimer();
  $('log').innerHTML = '';
  $('chain').innerHTML = '';
  $('resCards').innerHTML = '';
  hideDemoBanner();
  // 清掉上一版的方案文档，避免新结果出来前显示旧文档
  docLoadedKey = '';
  $('docBody').innerHTML = '';
  $('stBudget').innerHTML = '';
  $('stDays').innerHTML = '';
  $('stTotal').textContent = '';
  $('stTitle').textContent = '本次方案';
  $('stSub').textContent = '生成中…';
  $('barFill').style.width = '0%';
  stepCount = 0; planSteps = [];

  const task = explicitTask || $('task').value.trim() || EXAMPLES[0];
  $('runTask').textContent = (refId ? '［在上一版基础上修改］' : '') + task;
  setState('running');
  $('processCard').open = true;
  startedAt = Date.now();
  ticker = setInterval(function () {
    $('runElapsed').textContent = ((Date.now() - startedAt) / 1000).toFixed(1) + ' 秒';
  }, 100);

  const mode = $('mock').checked ? 'mock' : 'llm';
  let url = '/run?task=' + encodeURIComponent(task) + '&mode=' + mode;
  if (mustList.length) { url += '&must=' + encodeURIComponent(mustList.join(',')); }
  if (refId) { url += '&ref=' + encodeURIComponent(refId); }
  es = new EventSource(url);

  es.onmessage = function (e) {
    const ev = JSON.parse(e.data);
    const d = ev.data || {};

    if (ev.kind === 'start') {
      $('barText').textContent = '正在规划…';
    } else if (ev.kind === 'plan') {
      renderChain(d.steps);
    } else if (ev.kind === 'plan_progress') {
      updateChain(d.done, d.total);
    } else if (ev.kind === 'thinking') {
      $('barText').textContent = '第 ' + d.step + ' 步 · 思考中…';
    } else if (ev.kind === 'tool_call') {
      $('barText').textContent = '第 ' + d.step + ' 步 · 调用 ' + d.name;
    } else if (ev.kind === 'tool_result') {
      stepCount += 1;
      addRow(String(d.step), d.name, d.result, d.ok);
      $('barText').textContent = '第 ' + d.step + ' 步 · ' + d.name + (d.ok ? ' 完成' : ' 失败');
    } else if (ev.kind === 'demo') {
      // 预存演示：在结果区顶部挂一条警示，别让人误以为是刚算出来的
      showDemoBanner(d.recorded_at);
    } else if (ev.kind === 'final') {
      $('resTitle').textContent = '规划完成';
      $('resTag').textContent = stepCount + ' 项校验通过';
      $('resMeta').textContent = '用时 ' + ((Date.now() - startedAt) / 1000).toFixed(1) + ' 秒';
    } else if (ev.kind === 'files') {
      lastFiles = d.files || [];
      lastRunId = d.run_id || '';
      viewRunId = lastRunId;
      renderResult(lastFiles, lastRunId);
      // 新结果到达：清掉上次的缓存标记，等面板展开时重新解析
      docLoadedKey = '';
      if ($('docCard').open) { loadDoc(); }
    } else if (ev.kind === 'error') {
      $('resTitle').textContent = '执行出错';
      $('resTag').textContent = '失败';
      addRow(String(stepCount + 1), 'error', d.message, false);
    } else if (ev.kind === 'done') {
      stopTimer();
      setState('result');
      refreshQuota();
      $('processCard').open = false;
      // 方案文档默认折叠，用户点开时才解析（省一次 docx 解析）
      $('docCard').open = false;
      $('run').disabled = false;
      $('run').textContent = '重新规划';
      const entry = { task: task, ts: Date.now(), steps: stepCount, id: lastRunId, files: lastFiles };
      const last = history[0];
      const dup = last && last.task === task && (Date.now() - last.ts) < 300000;
      if (!dup) {
        history.unshift(entry);
      } else {
        last.ts = Date.now();
        last.id = lastRunId;
        last.files = lastFiles;
      }
      saveHistory();
      renderHistory();
      fetch('/stats').then(function (r) { return r.json(); }).then(renderStats).catch(function () {});
      if (es) { es.close(); es = null; }
    }
  };

  es.onerror = function () {
    if (!es) return;
    stopTimer();
    addRow('!', '连接中断', '与服务端的连接断开，请检查启动窗口中的报错', false);
    $('run').disabled = false;
    $('run').textContent = '重新规划';
    es.close(); es = null;
  };
}

$('run').onclick = function () { startRun(null, ''); };

$('refineBtn').onclick = function () {
  const text = $('refineInput').value.trim();
  const baseId = viewRunId || lastRunId;
  if (!text) { $('refineInput').focus(); return; }
  if (!baseId) {
    $('refineHint').textContent = '还没有可修改的上一版，请先完成一次规划。';
    return;
  }
  $('refineHint').textContent = '';
  startRun(text, baseId);
};

$('newBtn').onclick = function () {
  $('task').value = '';
  $('log').innerHTML = '';
  $('chain').innerHTML = '';
  $('resCards').innerHTML = '';
  $('run').textContent = '开始规划';
  setState('input');
  renderHistory();
};

/* ---------- 设置：选择大模型 ---------- */
const MODEL_PRESETS = [
  { name: 'DeepSeek Flash', desc: '便宜快速，推荐', base: 'https://api.deepseek.com', model: 'deepseek-flash', key: 'sk-...' },
  { name: 'DeepSeek V4 Pro', desc: '更强，单价更高', base: 'https://api.deepseek.com', model: 'deepseek-v4-pro', key: 'sk-...' },
  { name: '通义千问', desc: '阿里云 DashScope', base: 'https://dashscope.aliyuncs.com/compatible-mode/v1', model: 'qwen-plus', key: 'sk-...' },
  { name: '智谱 GLM', desc: 'glm-4-flash 有免费额度', base: 'https://open.bigmodel.cn/api/paas/v4', model: 'glm-4-flash', key: '填写智谱的 key' },
  { name: 'Moonshot Kimi', desc: '长上下文', base: 'https://api.moonshot.cn/v1', model: 'moonshot-v1-8k', key: 'sk-...' },
  { name: 'OpenAI', desc: '需要海外网络', base: 'https://api.openai.com/v1', model: 'gpt-4o-mini', key: 'sk-...' },
  { name: '本地 Ollama', desc: '不联网、不花钱', base: 'http://localhost:11434/v1', model: 'qwen2.5:7b', key: '本地模型不需要，随便填 ollama' }
];

function normBase(s) {
  let t = (s || '').trim().toLowerCase();
  while (t.length && t.charAt(t.length - 1) === '/') { t = t.slice(0, -1); }
  return t;
}

function renderPresets(currentBase) {
  const box = $('cfgPresets');
  box.innerHTML = '';
  MODEL_PRESETS.forEach(function (p) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'preset' + (normBase(currentBase) && normBase(currentBase) === normBase(p.base) ? ' active' : '');
    const nm = document.createElement('div'); nm.className = 'p-name'; nm.textContent = p.name;
    const ds = document.createElement('div'); ds.className = 'p-desc'; ds.textContent = p.desc;
    btn.appendChild(nm); btn.appendChild(ds);
    btn.onclick = function () {
      $('cfgBase').value = p.base;
      $('cfgModel').value = p.model;
      $('cfgKey').placeholder = p.key;
      const all = box.querySelectorAll('.preset');
      for (let i = 0; i < all.length; i++) { all[i].classList.remove('active'); }
      btn.classList.add('active');
      $('cfgMsg').className = 'dlg-msg';
      $('cfgMsg').textContent = '已选择 ' + p.name + '，填入 Key 后保存即可。';
    };
    box.appendChild(btn);
  });
}

function openConfig() {
  $('cfgMsg').textContent = '';
  $('cfgMsg').className = 'dlg-msg';
  $('cfgKey').value = '';
  $('cfgHint').textContent = '正在读取当前配置…';
  renderPresets(null);
  $('cfgMask').style.display = 'flex';
  fetch('/config').then(function (r) { return r.json(); }).then(function (d) {
    $('cfgKey').placeholder = d.has_key ? ('已设置 ' + d.key_hint + '，留空则不修改') : 'sk-...';
    $('cfgBase').value = d.base_url || '';
    $('cfgModel').value = d.model || '';
    $('cfgHint').textContent = d.has_key
      ? '已配置 Key，可以关闭「离线模拟模式」使用真模型。'
      : '尚未配置 Key，当前仅可使用离线模拟模式（写死的演示剧本）。';
    renderPresets(d.base_url || '');
  }).catch(function () {
    $('cfgHint').textContent = '读取配置失败，但仍可选择并保存。';
    renderPresets(null);
  });
}
function closeConfig() { $('cfgMask').style.display = 'none'; }

$('cfgBtn').onclick = openConfig;
$('cfgCancel').onclick = closeConfig;
$('cfgMask').onclick = function (e) { if (e.target === $('cfgMask')) closeConfig(); };

$('cfgFetchModels').onclick = function () {
  const btn = this;
  const sel = $('cfgModelList');
  btn.disabled = true; btn.textContent = '获取中…';
  $('cfgMsg').className = 'dlg-msg';
  $('cfgMsg').textContent = '正在向服务商查询可用模型…';
  fetch('/models', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ base_url: $('cfgBase').value.trim(), api_key: $('cfgKey').value.trim() })
  }).then(function (r) { return r.json(); }).then(function (d) {
    if (d.ok && d.models && d.models.length) {
      sel.innerHTML = '';
      d.models.forEach(function (m) {
        const o = document.createElement('option'); o.value = m; o.textContent = m; sel.appendChild(o);
      });
      if (d.models.indexOf($('cfgModel').value.trim()) >= 0) sel.value = $('cfgModel').value.trim();
      sel.style.display = 'block';
      sel.onchange = function () { $('cfgModel').value = sel.value; };
      $('cfgMsg').className = 'dlg-msg ok';
      $('cfgMsg').textContent = '找到 ' + d.models.length + ' 个可用模型，从下拉里选一个。';
    } else {
      sel.style.display = 'none';
      $('cfgMsg').className = 'dlg-msg err';
      $('cfgMsg').textContent = (d.error || '没有返回模型列表') + '（可直接手填模型名）';
    }
  }).catch(function (e) {
    sel.style.display = 'none';
    $('cfgMsg').className = 'dlg-msg err';
    $('cfgMsg').textContent = '查询失败：' + e;
  }).finally(function () {
    btn.disabled = false; btn.textContent = '获取可用列表';
  });
};

$('cfgSave').onclick = function () {
  const btn = this;
  btn.disabled = true;
  $('cfgMsg').className = 'dlg-msg';
  $('cfgMsg').textContent = '保存中…';
  fetch('/config', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      api_key: $('cfgKey').value.trim(),
      base_url: $('cfgBase').value.trim(),
      model: $('cfgModel').value.trim()
    })
  }).then(function (r) { return r.json(); }).then(function (d) {
    if (d.ok) {
      $('cfgMsg').className = 'dlg-msg ok';
      $('cfgMsg').textContent = '已保存并立即生效：关闭「离线模拟模式」即可使用真模型。';
      if (d.status && d.status.has_key) {
        $('cfgKey').value = '';
        $('cfgKey').placeholder = '已设置 ' + d.status.key_hint + '，留空则不修改';
      }
    } else {
      $('cfgMsg').className = 'dlg-msg err';
      $('cfgMsg').textContent = d.error || '保存失败';
    }
  }).catch(function (e) {
    $('cfgMsg').className = 'dlg-msg err';
    $('cfgMsg').textContent = '网络错误：' + e;
  }).finally(function () { btn.disabled = false; });
};

/* 启动 */
loadHistory();
setState('input');

{{ABOUT_JS}}

/* ---------------- 免费体验额度 ---------------- */
function refreshQuota() {
  const el = document.getElementById('quotaHint');
  if (!el) { return; }
  fetch('/quota').then(function (r) { return r.json(); }).then(function (d) {
    if (!d.remote) {
      el.textContent = '本机使用：不限次数';
      el.className = 'quota';
    } else if (d.left > 0) {
      el.textContent = '免费体验剩余 ' + d.left + ' 次';
      el.className = 'quota ok';
    } else {
      el.textContent = '今日免费次数已用完，可填自己的 Key 或改用离线模式';
      el.className = 'quota warn';
    }
  }).catch(function () {});
}
refreshQuota();
</script>
</body>
</html>
"""







































def list_outputs(since: float | None = None) -> list[dict]:
    """列出 output/ 里"能给用户看"的成品。

    since 给定时，只返回该时间点之后生成/修改的文件——
    避免把历史运行留下的成品混进"本次结果"里。

    只列白名单后缀：itinerary.json / budget.json 是给界面读的中间数据，
    不能当成品展示给用户（否则会出现一堆看不懂的 JSON 卡片）。
    """
    if not OUTPUT.exists():
        return []
    allowed = {".docx", ".pdf", ".xlsx", ".pptx", ".png", ".jpg", ".jpeg", ".webp"}
    items = []
    for f in sorted(OUTPUT.iterdir()):
        if not (f.is_file() and not f.name.startswith(".")):
            continue
        if f.suffix.lower() not in allowed:
            continue
        if since is not None and f.stat().st_mtime < since - 2:
            continue
        items.append({"name": f.name, "size": max(1, round(f.stat().st_size / 1024))})
    return items


# ---------------------------------------------------------------- 方案文档预览
#
# 把导出好的 .docx 拆成有序的块列表，交给前端渲染，让用户在浏览器里直接读方案，
# 不用下载 / 打开 Word。
#
# 为什么不用 mammoth.js / docx.js：那需要 Node 构建或 CDN，
# 会破坏"零第三方依赖、离线可跑"这个卖点。python-docx 本来就在
# requirements.txt 里（导出 Word 用的就是它），直接复用它来读。

DOCX_BLOCK_TYPES = {
    "Title": "title",
    "Heading 1": "h1",
    "Heading 2": "h2",
    "Heading 3": "h2",
    "List Bullet": "li",
}


def _image_data_uri(part, content_type: str) -> str:
    import base64
    data = base64.b64encode(part.blob).decode("ascii")
    return f"data:{content_type or 'image/png'};base64,{data}"


def _paragraph_runs(para) -> list[dict]:
    """取段落的文字片段，保留粗体标记（文档用粗体区分「证件」「电子」这类标签）。"""
    runs = []
    for run in para.runs:
        text = run.text
        if not text:
            continue
        runs.append({"text": text, "bold": bool(run.bold)})
    return runs


def parse_docx_blocks(path: Path) -> dict:
    """把一个 .docx 解析成前端可直接渲染的有序块列表。

    按 body 里子元素的**原始顺序**遍历（段落与表格交替出现），
    这样还原出来的顺序和 Word 里看到的一致。

    返回 {"title": str, "blocks": [...]}
    """
    try:
        from docx import Document
        from docx.oxml.ns import qn
        from docx.table import Table
        from docx.text.paragraph import Paragraph
    except ImportError as exc:
        raise RuntimeError("缺少 python-docx，请先执行：pip install python-docx") from exc

    doc = Document(str(path))
    body = doc.element.body

    # rId -> 图片部分的映射，用于把段落里的图片取出来
    image_parts: dict[str, object] = {}
    try:
        for rid, rel in doc.part.rels.items():
            if "image" in rel.reltype:
                image_parts[rid] = rel.target_part
    except Exception:
        pass

    blocks: list[dict] = []
    title = ""

    for child in body.iterchildren():
        tag = child.tag.split("}")[-1]

        if tag == "p":
            para = Paragraph(child, doc)
            style = para.style.name if para.style is not None else "Normal"

            # 图片优先：本项目的文档里图片是单独成段的
            blips = child.findall(".//" + qn("a:blip"))
            if blips:
                for blip in blips:
                    rid = blip.get(qn("r:embed"))
                    part = image_parts.get(rid)
                    if part is None:
                        continue
                    try:
                        src = _image_data_uri(part, getattr(part, "content_type", ""))
                    except Exception:
                        continue
                    blocks.append({"t": "img", "src": src})
                # 图片段里若还有文字，也一并保留
                if not para.text.strip():
                    continue

            text = para.text.strip()
            if not text:
                continue

            kind = DOCX_BLOCK_TYPES.get(style, "p")
            if kind == "title" and not title:
                title = text
            blocks.append({"t": kind, "runs": _paragraph_runs(para), "text": text})

        elif tag == "tbl":
            table = Table(child, doc)
            rows: list[list[str]] = []
            for row in table.rows:
                cells = [cell.text.strip() for cell in row.cells]
                if any(cells):
                    rows.append(cells)
            if rows:
                blocks.append({"t": "table", "rows": rows})

    return {"title": title, "blocks": blocks}


def doc_url_path(name: str, run_id: str = "") -> Path | None:
    """把「文件名 + 可选历史 id」解析成本地绝对路径，非法则返回 None。

    与 /output/ 路由同一套安全检查：解析后必须仍落在允许的根目录下。
    """
    raw = str(name or "").strip()
    if not raw or not raw.lower().endswith(".docx"):
        return None

    base = OUTPUT
    safe = "".join(ch for ch in str(run_id or "") if ch.isdigit() or ch == "-")
    if safe:
        base = HISTORY_DIR / safe
    if not base.is_dir():
        return None

    target = (base / raw).resolve()
    if base.resolve() not in target.parents:
        return None
    if not target.is_file():
        return None
    return target


def shutdown_allowed() -> bool:
    """「退出」按钮和 /shutdown 接口是否可用。

    只绑本机回环时才允许；共享模式（0.0.0.0）或演示模式下关掉，
    免得同一 WiFi 里任何人都能把别人的服务停掉。
    """
    if BIND_HOST not in ("127.0.0.1", "localhost", "::1"):
        return False
    if os.environ.get("MINIWORKBUDDY_DEMO") == "1":
        return False
    return True


class Server(ThreadingHTTPServer):
    """本机单实例 HTTP 服务。

    allow_reuse_address 必须关掉：Windows 上 SO_REUSEADDR 的语义和 Linux
    不同，它允许同一个端口被两个进程同时绑定（实测第二个 bind 照样成功），
    重复双击启动器就会出现"两个服务抢 8000 端口"的诡异现象。
    关掉之后第二个实例会拿到 WinError 10048，可以明确提示用户。
    """

    allow_reuse_address = False
    daemon_threads = True


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 少打点日志
        pass

    def _client_ip(self) -> tuple[str, bool]:
        """返回 (用于计额的标识, 是否远程访问)。

        内网穿透（cloudflared / pinggy 等）会把外部请求转成本机连接，
        所以只看 client_address 会把所有人都当成本机。必须先看转发头：
          CF-Connecting-IP  ← Cloudflare Tunnel
          X-Forwarded-For   ← 通用反代
        只有在既没有转发头、对端又是回环地址时，才认为"本机使用"。
        """
        cf = (self.headers.get("CF-Connecting-IP") or "").strip()
        if cf:
            return cf, True
        xff = (self.headers.get("X-Forwarded-For") or "").strip()
        if xff:
            return xff.split(",")[0].strip(), True
        peer = self.client_address[0] if self.client_address else ""
        local = peer.startswith("127.") or peer == "::1" or peer == "localhost"
        return peer or "unknown", not local

    def _read_body(self) -> bytes:
        """无条件把请求体读干净。

        早退分支（404 / 403 / shutdown）以前不读 body，长连接下残留的 body
        会被当成下一个请求的请求行 —— 轻则 400/501 让「开始规划」失败，
        重则把上一个请求里的 {"api_key": ...} 原样回显到错误页上。
        所以一进来先读完，后面任何分支提前返回都安全。
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            return b""
        try:
            return self.rfile.read(length)
        except Exception:
            return b""

    def _send(self, code: int, body: bytes, ctype: str = "text/plain; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html", "/v2", "/v2/"):
            return self._send(200, PAGE_V2.encode("utf-8"), "text/html; charset=utf-8")

        if path in ("/v1", "/v1/"):
            return self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")

        if path == "/info":
            body = json.dumps({
                "app": "tripcraft",
                "tools": [{"name": t.name, "description": t.description} for t in TOOLS.values()],
                "built": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(MODULE_LOADED_AT)),
                "shutdown": shutdown_allowed(),
                "port": self.server.server_address[1],
            }, ensure_ascii=False).encode("utf-8")
            return self._send(200, body, "application/json; charset=utf-8")

        if path == "/config":
            body = json.dumps(config_status(), ensure_ascii=False).encode("utf-8")
            return self._send(200, body, "application/json; charset=utf-8")

        if path == "/stats":
            run_id = (parse_qs(parsed.query).get("run") or [""])[0]
            body = json.dumps(load_stats(run_id), ensure_ascii=False).encode("utf-8")
            return self._send(200, body, "application/json; charset=utf-8")

        if path == "/profile":
            body = json.dumps(load_profile(), ensure_ascii=False).encode("utf-8")
            return self._send(200, body, "application/json; charset=utf-8")

        if path == "/quota":
            ident, remote = self._client_ip()
            state = quota_state(ident)
            state["remote"] = remote
            state["global_limit"] = QUOTA_GLOBAL
            body = json.dumps(state, ensure_ascii=False).encode("utf-8")
            return self._send(200, body, "application/json; charset=utf-8")

        if path == "/about":
            # 界面上「关于本项目」的第一屏：项目信息 + 支持城市清单。
            # 每次现读 CSV，另一个会话改了数据，刷新弹窗就能看到新数字。
            try:
                payload = load_about()
            except Exception as exc:
                payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                return self._send(500, body, "application/json; charset=utf-8")
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            return self._send(200, body, "application/json; charset=utf-8")

        if path == "/about/spots":
            # 第二屏：某个城市已支持的景点清单
            city = (parse_qs(parsed.query).get("city") or [""])[0]
            if not city.strip():
                body = json.dumps(
                    {"ok": False, "error": "缺少城市名参数 city"},
                    ensure_ascii=False,
                ).encode("utf-8")
                return self._send(400, body, "application/json; charset=utf-8")

            try:
                payload = load_city_spots(unquote(city))
            except Exception as exc:
                payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                return self._send(500, body, "application/json; charset=utf-8")

            if payload is None:
                body = json.dumps(
                    {"ok": False, "error": f"没有城市「{city.strip()}」"},
                    ensure_ascii=False,
                ).encode("utf-8")
                return self._send(404, body, "application/json; charset=utf-8")

            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            return self._send(200, body, "application/json; charset=utf-8")

        if path == "/doc":
            # 把 .docx 解析成有序块，供前端在网页内直接展示方案文档
            query = parse_qs(parsed.query)
            name = (query.get("name") or [""])[0]
            run_id = (query.get("run") or [""])[0]

            target = doc_url_path(unquote(name), run_id)
            if target is None:
                body = json.dumps(
                    {"ok": False, "error": "找不到该文档，或文件名不合法"},
                    ensure_ascii=False,
                ).encode("utf-8")
                return self._send(404, body, "application/json; charset=utf-8")

            try:
                parsed_doc = parse_docx_blocks(target)
            except Exception as exc:
                body = json.dumps(
                    {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                    ensure_ascii=False,
                ).encode("utf-8")
                return self._send(500, body, "application/json; charset=utf-8")

            body = json.dumps({
                "ok": True,
                "name": target.name,
                "title": parsed_doc["title"],
                "blocks": parsed_doc["blocks"],
            }, ensure_ascii=False).encode("utf-8")
            return self._send(200, body, "application/json; charset=utf-8")

        if path.startswith("/output/"):
            name = unquote(path[len("/output/"):])
            target = (OUTPUT / name).resolve()
            if OUTPUT.resolve() not in target.parents or not target.is_file():
                return self._send(404, b"not found")
            ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            return self._send(200, target.read_bytes(), ctype)

        if path == "/run":
            return self._run(parse_qs(parsed.query))

        return self._send(404, b"not found")

    def _shutdown(self):
        """停止后台服务（供界面「退出」按钮和 停止.bat 调用）。

        因为现在服务是无窗口后台进程，没有 cmd 窗口可关，所以必须有一个
        明确的退出通道。四道校验，任何一道不过都不关：

          1. 只绑了本机回环（共享模式 --lan 下拒绝，否则同网段的人能关你的服务）
          2. 不是演示模式
          3. 请求确实来自本机（防止反向代理转发进来的外部请求）
          4. 带自定义请求头 X-TripCraft-Action: quit
             —— 浏览器给跨域请求加自定义头会先发预检，别的网页伪造不了，
                单纯 <form>/<img> 也带不上自定义头
        """
        def reply(code: int, payload: dict):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            return self._send(code, body, "application/json; charset=utf-8")

        if not shutdown_allowed():
            return reply(403, {"ok": False, "error": "共享模式或演示模式下不允许退出服务"})

        client = (self.client_address or ("",))[0]
        if client not in ("127.0.0.1", "::1", "localhost"):
            return reply(403, {"ok": False, "error": f"只允许本机退出，当前来源 {client}"})

        if self.headers.get(SHUTDOWN_HEADER, "").strip() != SHUTDOWN_TOKEN:
            return reply(400, {"ok": False, "error": f"缺少退出标记 {SHUTDOWN_HEADER}"})

        # 先回包再关：反过来的话浏览器只会看到连接被重置，前端没法给出友好提示
        reply(200, {"ok": True})
        try:
            self.wfile.flush()
        except Exception:
            pass
        print(f"收到退出请求（来自 {client}），服务即将停止")
        # 延迟一点点，让这次响应真正写出去
        threading.Timer(0.15, self.server.shutdown).start()

    def do_POST(self):
        """接收界面上的「选择大模型」，以及停止服务的「退出」。"""
        parsed = urlparse(self.path)
        # 必须放在所有 return 之前：否则早退分支会把未读的 body 留在 socket 里，
        # 长连接下污染下一个请求（详见 _read_body 的说明）。
        raw_body = self._read_body()
        if parsed.path not in ("/config", "/models", "/profile", "/history/delete",
                               "/history/clear", "/shutdown"):
            return self._send(404, b"not found")

        # 退出：放在读 body 之前，因为它不需要 body，而且要在服务关掉前先回包
        if parsed.path == "/shutdown":
            return self._shutdown()

        # 演示模式：给别人用公网链接时，禁止改模型配置、删存档，避免被误改/恶意改
        import os
        if os.environ.get("MINIWORKBUDDY_DEMO") == "1" and parsed.path in (
            "/config", "/models", "/history/clear", "/history/delete"
        ):
            body = json.dumps(
                {"ok": False, "error": "演示模式：该操作已禁用"}, ensure_ascii=False
            )
            return self._send(403, body.encode("utf-8"), "application/json; charset=utf-8")

        # 远程访客一律不能改模型配置 / 删存档：站长自己的 Key 与历史不能被外部动到。
        # 与上面那层（需手动设 MINIWORKBUDDY_DEMO=1）叠加，形成默认安全。
        _ident, _remote = self._client_ip()
        if _remote and parsed.path in ("/config", "/models", "/history/clear", "/history/delete"):
            body = json.dumps(
                {"ok": False, "error": "远程访问：该操作已禁用（只能在本机修改）"},
                ensure_ascii=False,
            )
            return self._send(403, body.encode("utf-8"), "application/json; charset=utf-8")

        try:
            payload = json.loads(raw_body.decode("utf-8") or "{}")
            if not isinstance(payload, dict):
                payload = {}
        except Exception as exc:
            body = json.dumps({"ok": False, "error": f"请求格式错误：{exc}"}, ensure_ascii=False)
            return self._send(400, body.encode("utf-8"), "application/json; charset=utf-8")

        if parsed.path == "/history/clear":
            removed = 0
            if HISTORY_DIR.is_dir():
                for child in HISTORY_DIR.iterdir():
                    if child.is_dir():
                        shutil.rmtree(child, ignore_errors=True)
                        removed += 1
            body = json.dumps({"ok": True, "removed": removed}, ensure_ascii=False)
            return self._send(200, body.encode("utf-8"), "application/json; charset=utf-8")

        if parsed.path == "/history/delete":
            run_id = str(payload.get("run_id") or "")
            safe = "".join(ch for ch in run_id if ch.isdigit() or ch == "-")
            if not safe:
                body = json.dumps({"ok": False, "error": "run_id 不合法"}, ensure_ascii=False)
                return self._send(400, body.encode("utf-8"), "application/json; charset=utf-8")
            target = HISTORY_DIR / safe
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            body = json.dumps({"ok": True, "deleted": safe}, ensure_ascii=False)
            return self._send(200, body.encode("utf-8"), "application/json; charset=utf-8")

        if parsed.path == "/profile":
            try:
                saved = save_profile(payload)
                body = json.dumps({"ok": True, "profile": saved}, ensure_ascii=False)
                return self._send(200, body.encode("utf-8"), "application/json; charset=utf-8")
            except Exception as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
                return self._send(400, body.encode("utf-8"), "application/json; charset=utf-8")

        if parsed.path == "/models":
            import os
            base_url = (payload.get("base_url") or os.getenv("LLM_BASE_URL") or "").strip()
            api_key = (payload.get("api_key") or os.getenv("LLM_API_KEY") or "").strip()
            try:
                models = fetch_models(base_url, api_key)
                body = json.dumps({"ok": True, "models": models}, ensure_ascii=False)
                return self._send(200, body.encode("utf-8"), "application/json; charset=utf-8")
            except Exception as exc:
                body = json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)
                return self._send(200, body.encode("utf-8"), "application/json; charset=utf-8")

        try:
            saved = save_config(payload)
            body = json.dumps({"ok": True, "saved": saved, "status": config_status()}, ensure_ascii=False)
            return self._send(200, body.encode("utf-8"), "application/json; charset=utf-8")
        except Exception as exc:
            body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
            return self._send(400, body.encode("utf-8"), "application/json; charset=utf-8")

    def _run(self, query: dict):
        raw_task = (query.get("task") or ["上海出发，杭州3天，两个人，预算3000"])[0]
        task = raw_task
        must = (query.get("must") or [""])[0].strip()
        if must:
            # 把"用户点名要去的地点"拼进任务描述，模型据此调用 plan_itinerary(must_visit=...)
            task = f"{task}（用户点名必去：{must}）"
        mode = (query.get("mode") or ["mock"])[0]

        # 离线演示：只有"原样点了四个示例之一"才回放预存结果。
        # 加了必去地点、或者是在上一版基础上改，都不属于演示脚本，
        # 照旧现场跑 —— 否则会回放出一份和用户要求无关的方案。
        demo_key = ""
        if mode == "mock" and not must and not (query.get("ref") or [""])[0].strip():
            demo_key = demo_key_for(raw_task)
        demo_data = load_demo_replay(demo_key) if demo_key else None

        # 会话记忆：带 ref 表示"在上一版基础上改"
        ref = (query.get("ref") or [""])[0].strip()
        last_task, history_msgs = plan_summary(ref) if ref else ("", [])
        if ref and history_msgs:
            # 把存档 id 透给模型，它才能调用 revise_plan 在上一版上改
            task = f"{task}\n（上一版存档 id：{ref}；如需增删景点请调用 revise_plan）"

        # 偏好记忆：长期生效，拼进 system prompt
        profile = load_profile()
        preferences = list(profile.get("tags") or []) + list(profile.get("custom") or [])

        # 免费体验额度：远程访客用站长 Key 跑真模型时扣次；本机不限。
        # 拒绝时不进入主循环，直接把原因推给前端（并把剩余次数一起带上）。
        ident, remote = self._client_ip()
        quota_error = ""
        if mode != "mock" and remote and not demo_data:
            ok, reason = consume_quota(ident)
            if not ok:
                quota_error = reason
        max_steps = REMOTE_MAX_STEPS if remote else 18

        started = __import__("time").time()

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        lock = threading.Lock()

        def emit(kind: str, data: dict) -> None:
            payload = json.dumps({"kind": kind, "data": data}, ensure_ascii=False)
            with lock:
                try:
                    self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass

        try:
            if quota_error:
                # 超额：不发模型请求，直接把原因推给前端
                emit("error", {"message": quota_error, "quota": quota_state(ident)})
            elif mode == "mock":
                from llm.client import MockLLM
                llm = MockLLM(raw_task)
                if demo_data:
                    # 装回放表：命中的工具直接给预存结果，不联网、不落盘。
                    # 未命中（比如脚本参数变了）就照常执行，只是会联网。
                    set_replay(demo_data["tool_results"])
                    emit("demo", {
                        "key": demo_key,
                        "recorded_at": demo_data.get("recorded_at", ""),
                        "note": "本次为预存演示结果，票价与天气定格于录制时刻",
                    })
            else:
                from llm.client import LLMClient
                llm = LLMClient()
            if not quota_error:
                run_agent(raw_task if demo_data else task, llm, emit=emit, max_steps=max_steps,
                          history=history_msgs, preferences=preferences)
        except Exception as exc:  # 任何异常都反馈给前端，页面不会卡住
            emit("error", {"message": f"{type(exc).__name__}: {exc}"})
        finally:
            # 回放表必须在 finally 里复位：漏掉会把预存结果漏给下一个请求。
            set_replay(None)

            files = copy_demo_files(demo_key, started) if demo_data else []
            if not files:
                files = list_outputs(started)
            run_id = archive_run(files, task)
            extra = {"base_task": last_task, "refined": bool(history_msgs)}
            if demo_data:
                extra["demo"] = True
                extra["recorded_at"] = demo_data.get("recorded_at", "")
            emit("files", {"files": files, "run_id": run_id, **extra})
            emit("done", {"files": files, "run_id": run_id, **extra})


def _inject_favicon(page: str) -> str:
    """把图标内联成 data URI，让浏览器标签页上显示自己的图标。"""
    icon = ROOT / "assets" / "app-icon.png"
    if not icon.exists():
        return page.replace('<link rel="icon" href="{{FAVICON}}">', "")
    import base64
    data = base64.b64encode(icon.read_bytes()).decode("ascii")
    return page.replace("{{FAVICON}}", f"data:image/png;base64,{data}")


PAGE = _inject_examples(_inject_about(_inject_favicon(PAGE)))
PAGE_V2 = _inject_examples(_inject_about(_inject_favicon(PAGE_V2)))


def lan_ip() -> str:
    """取本机在局域网里的 IPv4 地址（用来告诉同伴访问哪个网址）。"""
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))  # 不会真的发包，只是让系统选一张网卡
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def main(argv: list[str] | None = None) -> int:
    """启动网页服务。返回退出码：0 正常停止，1 启动失败。

    argv 显式传入是为了让 launcher.pyw 能在同进程里带着参数调它，
    也方便测试；不传时退回 sys.argv[1:]。
    """
    global BIND_HOST

    _ensure_streams()
    load_env()

    # 弹窗注入失败是可恢复的（页面照常工作，只是没有「关于本项目」），
    # 但必须让人看见 —— 所以放到 stream 就绪之后打印，并写进 server.log。
    for err in ABOUT_INJECT_ERRORS:
        print(f"× 关于本项目弹窗注入失败：{err}（页面缺少占位符，按钮点了没反应）")

    args = list(sys.argv[1:] if argv is None else argv)

    port = PORT
    bind = "127.0.0.1"
    if "--lan" in args:
        bind = "0.0.0.0"  # 允许同一局域网内的其他电脑访问
    if "--port" in args:
        idx = args.index("--port")
        if idx + 1 < len(args):
            port = int(args[idx + 1])

    BIND_HOST = bind

    try:
        server = Server((bind, port), Handler)
    except OSError as exc:
        print(f"× 端口 {port} 启动失败：{exc}")
        print(f"  可能已经被占用，换个端口：python web_app.py --port {port + 1}")
        return 1

    url = f"http://127.0.0.1:{port}"
    print("=" * 52)
    print(f"本机访问：   {url}")
    print(f"已加载工具： {len(TOOLS)} 个 —— {', '.join(TOOLS)}")
    print(f"代码加载于： {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(MODULE_LOADED_AT))}")
    print("            （改了代码必须重启本服务，否则仍在跑旧代码）")
    if bind == "0.0.0.0":
        print(f"局域网访问： http://{lan_ip()}:{port}")
        print("            （同一 WiFi 下的电脑/手机都能打开）")
        print("            首次运行若弹防火墙提示，点“允许访问”")
        print("            共享模式下「退出」按钮已禁用，关掉本窗口即可停止")
    else:
        print("停止服务：   界面右上角「退出」，或双击 停止.bat")
    print("=" * 52)

    try:
        if not __import__("os").environ.get("MINIWORKBUDDY_NO_BROWSER"):
            webbrowser.open(url)
    except Exception:
        pass

    code = 0
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止（Ctrl+C）")
    except Exception as exc:
        # 无窗口模式下这里必须记下来，否则用户只看到窗口一闪就没了
        import traceback
        print(f"× 服务异常退出：{type(exc).__name__}: {exc}")
        traceback.print_exc()
        code = 1
    finally:
        try:
            server.server_close()
        except Exception:
            pass
    return code


if __name__ == "__main__":
    raise SystemExit(main())
