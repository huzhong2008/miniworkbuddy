"""途策 TripCraft 无窗口启动器。

由桌面快捷方式通过 pythonw.exe 拉起，所以**全程不会出现 cmd 黑框**。

它做四件事：

  1. 把 stdout/stderr 接到 output/server.log
     （pythonw 下这两个是 None，任何 print/traceback 都会被静默丢弃）
  2. 探测 8000 端口上是不是已经有本服务在跑
     - 是，且代码没变   → 只把浏览器打开，不启第二个进程
     - 是，但代码更新了 → 问一下要不要重启
     - 是，但不是本服务 → 提示端口被别的程序占用
  3. 没有在跑 → 在**本进程内**调用 web_app.main() 启动服务
  4. 启动失败 → 弹窗说明原因（附日志路径），而不是一闪就没了

用法（一般不用手敲，双击桌面图标即可）：
    pythonw launcher.pyw
    pythonw launcher.pyw --port 8001
    pythonw launcher.pyw --lan          # 共享给同一 WiFi 的朋友
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "output"
LOG_FILE = OUTPUT / "server.log"

# 探活超时要短：双击启动器时用户不该等太久
PROBE_TIMEOUT = 1.5
# 旧版本退出后等端口释放的最长时间
STOP_WAIT_SECONDS = 6.0


# --------------------------------------------------------------------------
# 输出保底：pythonw 下 sys.stdout / sys.stderr 是 None
# --------------------------------------------------------------------------
def _capture_output() -> None:
    """让启动器的输出（含异常）一定落进 output/server.log。

    直接复用 web_app._ensure_streams()：它已经处理了三种情况
    （stdout 为 None / 控制台是 GBK / stdout 被重定向到 NUL），
    而且是幂等的 —— 后面 main() 再调一次也不会把日志写成双份。
    """
    try:
        import web_app
        web_app._ensure_streams()
        return
    except Exception:
        pass
    # 极端情况下（web_app 连导入都失败）自己兜一层
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        OUTPUT.mkdir(parents=True, exist_ok=True)
        log = open(LOG_FILE, "a", encoding="utf-8", errors="replace", buffering=1)
    except Exception:
        import io
        log = io.StringIO()
    sys.stdout = log
    sys.stderr = log


def _say(message: str) -> None:
    """写一行到日志（有无控制台都不报错）。"""
    try:
        print(f"[launcher] {message}")
        if sys.stdout is not None:
            sys.stdout.flush()
    except Exception:
        pass


# --------------------------------------------------------------------------
# 弹窗：无控制台时唯一能让用户看见错误的方式
# --------------------------------------------------------------------------
MB_YESNO = 0x00000004
MB_ICONERROR = 0x00000010
MB_ICONQUESTION = 0x00000020
MB_TOPMOST = 0x00040000
MB_SETFOREGROUND = 0x00010000
IDYES = 6


def _message(text: str, title: str = "途策 TripCraft", flags: int = 0) -> int:
    """弹一个系统对话框，返回用户点了什么（非 Windows 或失败时返回 0）。"""
    _say(f"弹窗：{title} / {text}")
    try:
        import ctypes
        return int(ctypes.windll.user32.MessageBoxW(0, text, title, flags | MB_TOPMOST | MB_SETFOREGROUND))
    except Exception:
        return 0


def _fail(text: str) -> int:
    _message(text, "途策 TripCraft · 启动失败", MB_ICONERROR)
    return 1


# --------------------------------------------------------------------------
# 探活
# --------------------------------------------------------------------------
def _probe(port: int) -> dict | None:
    """问一下端口上跑的是不是我们。

    返回 /info 的 JSON；不是本服务或连不上时返回 None。
    """
    url = f"http://127.0.0.1:{port}/info"
    try:
        with urllib.request.urlopen(url, timeout=PROBE_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    # 我们自己的 /info 一定带 tools 列表；别的程序占了端口但刚好返回 JSON 也不会长这样
    if isinstance(data, dict) and isinstance(data.get("tools"), list):
        data["_ours"] = True
        return data
    return None


def _port_in_use(port: int) -> bool:
    import socket
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.4).close()
        return True
    except OSError:
        return False


def _ask_stop(port: int) -> bool:
    """让正在跑的服务自己退出，成功返回 True。"""
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/shutdown",
        data=b"{}",
        method="POST",
        headers={"Content-Type": "application/json", "X-TripCraft-Action": "quit"},
    )
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            return bool(json.loads(resp.read().decode("utf-8")).get("ok"))
    except Exception as exc:
        _say(f"请求旧服务退出失败：{exc}")
        return False


def _wait_port_free(port: int, timeout: float = STOP_WAIT_SECONDS) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not _port_in_use(port):
            return True
        time.sleep(0.2)
    return not _port_in_use(port)


def _code_is_newer_than(info: dict) -> bool:
    """服务里跑的是不是旧代码（现场改过文件但没重启）。"""
    built = info.get("built")
    if not built:
        return False
    try:
        built_at = time.mktime(time.strptime(built, "%Y-%m-%d %H:%M:%S"))
        newest = max(
            p.stat().st_mtime
            for p in (ROOT / "web_app.py", ROOT / "agent" / "loop.py", ROOT / "tools" / "registry.py")
            if p.exists()
        )
    except Exception:
        return False
    return newest > built_at + 2


# --------------------------------------------------------------------------
# 参数
# --------------------------------------------------------------------------
def _parse_args(argv: list[str]) -> tuple[int, bool]:
    import web_app  # 只为拿默认端口；导入本身没有副作用

    port = web_app.PORT
    lan = False
    if "--lan" in argv:
        lan = True
    if "--port" in argv:
        idx = argv.index("--port")
        if idx + 1 < len(argv):
            try:
                port = int(argv[idx + 1])
            except ValueError:
                pass
    return port, lan


def _open_browser(port: int) -> None:
    try:
        webbrowser.open(f"http://127.0.0.1:{port}")
    except Exception as exc:
        _say(f"打开浏览器失败：{exc}")


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def run(argv: list[str]) -> int:
    # 无论从哪里被拉起（快捷方式的“起始位置”可能不对），都切到项目根目录，
    # 否则 .env / data/ 会找不到。
    os.chdir(ROOT)
    _say(f"启动器开始，cwd={os.getcwd()}")

    port, lan = _parse_args(argv)
    _say(f"目标端口 {port}，共享模式={lan}")

    info = _probe(port)
    if info:
        _say(f"端口 {port} 上已有服务在跑，built={info.get('built')}")
        if not lan and _code_is_newer_than(info):
            choice = _message(
                f"检测到一个旧版本的服务还在运行。\n\n"
                f"  服务里跑的代码加载于：{info.get('built')}\n"
                f"  但 web_app.py 之后又被改过\n\n"
                f"要停止旧服务并按当前代码重新启动吗？\n"
                f"（选「否」则只是把现有页面打开）",
                "途策 TripCraft · 代码已更新",
                MB_YESNO | MB_ICONQUESTION,
            )
            if choice != IDYES:
                _open_browser(port)
                return 0
            if not _ask_stop(port) or not _wait_port_free(port):
                return _fail(
                    "旧服务没能自动停止（那个版本可能还没有退出接口）。\n\n"
                    "请手动关掉它一次：\n"
                    "  · 打开任务管理器，结束 python.exe / pythonw.exe\n"
                    "  或\n"
                    "  · 在项目目录里运行：python stop_server.py\n\n"
                    "然后再双击本图标。"
                )
            _say("旧服务已停止，继续启动新版本")
        else:
            _open_browser(port)
            return 0

    elif _port_in_use(port):
        # 端口被别的程序占着，/info 却不是我们的
        return _fail(
            f"端口 {port} 已经被其他程序占用了。\n\n"
            f"办法一：先关掉占用 {port} 的那个程序。\n\n"
            f"办法二：换一个端口启动，在项目目录里运行\n"
            f"    pythonw launcher.pyw --port {port + 1}\n"
            f"（之后浏览器地址变成 http://127.0.0.1:{port + 1}）"
        )

    # 真正启动
    import web_app

    _say("开始启动服务")
    try:
        code = web_app.main(argv)
    except SystemExit as exc:  # main 内部理论上不会抛，兜一层
        code = int(exc.code or 0)
    except Exception:
        import traceback
        traceback.print_exc()
        return _fail(
            f"服务启动时出错。\n\n详细信息已写入：\n{LOG_FILE}\n\n"
            f"请把这个文件发给开发者，或先看最后几行。"
        )

    if code != 0:
        return _fail(
            f"服务没能正常启动。\n\n详细信息已写入：\n{LOG_FILE}\n\n"
            f"常见原因：端口被占用、依赖缺失（pip install -r requirements.txt）。"
        )

    _say("服务已正常退出")
    return 0


def main() -> int:
    _capture_output()
    try:
        return run(sys.argv[1:])
    except Exception:
        import traceback
        traceback.print_exc()
        return _fail(f"启动器异常退出。详细信息已写入：\n{LOG_FILE}")


if __name__ == "__main__":
    raise SystemExit(main())
