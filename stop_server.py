"""停止后台运行的途策 TripCraft 服务。

因为服务是用 pythonw 以无窗口方式跑的，没有 cmd 窗口可关，
所以提供一个命令行工具，被 `停止.bat` 调用。

用法：
    python stop_server.py
    python stop_server.py --port 8001
    python stop_server.py --quiet      # 不打印，只看退出码

退出码：
    0  已经停掉了
    1  服务没有在运行
    2  服务在运行，但拒绝退出（共享模式 / 演示模式）
    3  其他错误
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request


def _parse_port(argv: list[str]) -> int:
    port = 8000
    if "--port" in argv:
        idx = argv.index("--port")
        if idx + 1 < len(argv):
            try:
                port = int(argv[idx + 1])
            except ValueError:
                pass
    return port


def _alive(port: int) -> bool:
    """端口上有没有本服务在听（用 /info 判断，不靠 TCP 连通性）。"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/info", timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return isinstance(data, dict) and isinstance(data.get("tools"), list)
    except Exception:
        return False


def _request_shutdown(port: int) -> tuple[int, str]:
    """发退出请求，返回 (状态码, 说明)。

    状态码： 0 成功 / 2 被拒绝 / 3 请求出错
    """
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/shutdown",
        data=b"{}",
        method="POST",
        headers={"Content-Type": "application/json", "X-TripCraft-Action": "quit"},
    )
    try:
        with urllib.request.urlopen(req, timeout=4) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        if payload.get("ok"):
            return 0, "已停止"
        return 2, str(payload.get("error") or "服务拒绝退出")
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode("utf-8"))
            reason = payload.get("error") or f"HTTP {exc.code}"
        except Exception:
            reason = f"HTTP {exc.code}"
        return 2, str(reason)
    except Exception as exc:
        return 3, f"{type(exc).__name__}: {exc}"


def main(argv: list[str] | None = None) -> int:
    # Windows 终端默认 GBK，直接 print 带符号/中文的文案会抛
    # UnicodeEncodeError（本项目的 1 号老坑）。统一改成 UTF-8。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    argv = list(sys.argv[1:] if argv is None else argv)
    quiet = "--quiet" in argv
    port = _parse_port(argv)

    def say(text: str) -> None:
        if not quiet:
            try:
                print(text)
            except Exception:
                pass

    if not _alive(port):
        say(f"服务没有在运行（127.0.0.1:{port} 上没找到途策）。")
        return 1

    say(f"正在停止 127.0.0.1:{port} ...")
    code, detail = _request_shutdown(port)
    if code != 0:
        say(f"[x] 停止失败：{detail}")
        return code

    # 等服务真正退出、端口释放；最多等 6 秒
    deadline = time.time() + 6
    while time.time() < deadline:
        if not _alive(port):
            say("[OK] 已停止。下次使用双击桌面图标即可。")
            return 0
        time.sleep(0.2)

    say("[x] 请求已发出，但服务 6 秒内没有退出。请在任务管理器里结束 pythonw.exe。")
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
