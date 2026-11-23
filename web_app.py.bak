"""MiniWorkBuddy 网页界面（零依赖版）。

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
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from agent.loop import run_agent
from tools.registry import TOOLS

ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "output"
PORT = 8000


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


PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="{{FAVICON}}">
<title>MiniWorkBuddy · 一句话 → 成品</title>
<style>
  * { box-sizing: border-box; }
  body {
    margin: 0; min-height: 100vh; font-family: "Microsoft YaHei", system-ui, sans-serif;
    background: linear-gradient(160deg, #0f172a 0%, #1e293b 55%, #0b1220 100%);
    color: #e2e8f0; display: flex; justify-content: center; padding: 32px 20px;
  }
  .wrap { width: 100%; max-width: 980px; }
  h1 { font-size: 26px; margin: 0 0 6px; letter-spacing: .5px; }
  .sub { color: #94a3b8; font-size: 14px; margin-bottom: 22px; }
  .card {
    background: rgba(30, 41, 59, .75); border: 1px solid #334155;
    border-radius: 14px; padding: 18px; margin-bottom: 18px;
    backdrop-filter: blur(6px);
  }
  textarea {
    width: 100%; min-height: 76px; resize: vertical; padding: 12px 14px;
    border-radius: 10px; border: 1px solid #475569; background: #0f172a;
    color: #e2e8f0; font-size: 15px; font-family: inherit; line-height: 1.6;
  }
  textarea:focus { outline: 2px solid #38bdf8; border-color: transparent; }
  .row { display: flex; align-items: center; gap: 12px; margin-top: 12px; flex-wrap: wrap; }
  button {
    padding: 10px 22px; border: 0; border-radius: 10px; cursor: pointer;
    background: linear-gradient(135deg, #0ea5e9, #2563eb); color: #fff;
    font-size: 15px; font-weight: 600; font-family: inherit; transition: .15s;
  }
  button:hover:not(:disabled) { transform: translateY(-1px); box-shadow: 0 6px 18px rgba(37,99,235,.4); }
  button:disabled { opacity: .55; cursor: not-allowed; }
  .hint { color: #64748b; font-size: 13px; }
  .tag {
    font-size: 12px; padding: 3px 9px; border-radius: 999px;
    background: #1e3a8a; color: #bfdbfe; border: 1px solid #1d4ed8;
  }
  #log { display: flex; flex-direction: column; gap: 10px; }
  .step {
    border-left: 3px solid #334155; padding: 8px 0 8px 14px;
    animation: fade .25s ease;
  }
  @keyframes fade { from { opacity: 0; transform: translateY(4px); } to { opacity: 1; } }
  .step .head { font-size: 13px; color: #94a3b8; margin-bottom: 6px; }
  .step .body { font-size: 14px; line-height: 1.65; white-space: pre-wrap; word-break: break-word; }
  .s-think { border-left-color: #64748b; }
  .s-call  { border-left-color: #38bdf8; }
  .s-ok    { border-left-color: #22c55e; }
  .s-fail  { border-left-color: #ef4444; }
  .s-final { border-left-color: #a855f7; }
  .mono { font-family: Consolas, "Courier New", monospace; font-size: 13px; }
  .bad { color: #fca5a5; }
  .good { color: #86efac; }
  .files { display: flex; gap: 10px; flex-wrap: wrap; margin-top: 10px; }
  .files a {
    display: inline-block; padding: 9px 14px; border-radius: 9px; text-decoration: none;
    background: #0e7490; color: #cffafe; font-size: 14px; border: 1px solid #0891b2;
  }
  .files a:hover { background: #0891b2; }
  .empty { color: #475569; font-size: 14px; padding: 8px 0; }
</style>
</head>
<body>
<div class="wrap">
  <h1>MiniWorkBuddy</h1>
  <div class="sub">输入一句话，自动拆步骤、调工具、交出成品文件</div>

  <div class="card">
    <textarea id="task">把 data/sales.csv 按月份汇总，生成图表，并导出一份 Word 报告</textarea>
    <div class="row">
      <button id="run">开始执行</button>
      <label class="hint"><input type="checkbox" id="mock" checked> 离线模式（Mock，不花钱）</label>
      <span class="tag" id="tools"></span>
    </div>
  </div>

  <div class="card">
    <div id="log"><div class="empty">执行过程会实时显示在这里…</div></div>
    <div class="files" id="files"></div>
  </div>
</div>

<script>
const logEl = document.getElementById('log');
const filesEl = document.getElementById('files');
const btn = document.getElementById('run');
const mock = document.getElementById('mock');

fetch('/info').then(r => r.json()).then(d => {
  document.getElementById('tools').textContent = d.tools.length + ' 个工具已就绪';
});

function addStep(cls, head, body) {
  const div = document.createElement('div');
  div.className = 'step ' + cls;
  div.innerHTML = '<div class="head"></div><div class="body"></div>';
  div.querySelector('.head').textContent = head;
  div.querySelector('.body').textContent = body;
  logEl.appendChild(div);
  div.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
}

let es = null;
btn.onclick = () => {
  if (es) { es.close(); }
  logEl.innerHTML = '';
  filesEl.innerHTML = '';
  btn.disabled = true;
  btn.textContent = '执行中…';

  const task = document.getElementById('task').value.trim();
  const url = '/run?task=' + encodeURIComponent(task) + '&mode=' + (mock.checked ? 'mock' : 'llm');
  es = new EventSource(url);

  es.onmessage = e => {
    const ev = JSON.parse(e.data);
    const d = ev.data || {};
    if (ev.kind === 'start')  addStep('s-think', '任务', d.task);
    if (ev.kind === 'thinking') addStep('s-think', '第 ' + d.step + ' 步', '思考中…');
    if (ev.kind === 'tool_call') addStep('s-call', '第 ' + d.step + ' 步 · 调用工具 ' + d.name, JSON.stringify(d.args, null, 2));
    if (ev.kind === 'tool_result') addStep(d.ok ? 's-ok' : 's-fail',
        '第 ' + d.step + ' 步 · ' + d.name + ' 返回', d.result);
    if (ev.kind === 'final') { addStep('s-final', '完成', d.content); }
    if (ev.kind === 'files') {
      if (!d.files.length) { filesEl.innerHTML = '<div class="empty">没有生成成品文件</div>'; }
      d.files.forEach(f => {
        const a = document.createElement('a');
        a.href = '/output/' + encodeURIComponent(f.name);
        a.textContent = '下载 ' + f.name + ' (' + f.size + ' KB)';
        a.target = '_blank';
        filesEl.appendChild(a);
      });
    }
    if (ev.kind === 'error') { addStep('s-fail', '出错', d.message); }
    if (ev.kind === 'done') {
      btn.disabled = false;
      btn.textContent = '开始执行';
      es.close(); es = null;
    }
  };
  es.onerror = () => {
    if (es) { addStep('s-fail', '连接中断', '与服务器的连接断开了，请看服务器终端输出'); es.close(); es = null; }
    btn.disabled = false; btn.textContent = '开始执行';
  };
};
</script>
</body>
</html>
"""


def list_outputs() -> list[dict]:
    if not OUTPUT.exists():
        return []
    items = []
    for f in sorted(OUTPUT.iterdir()):
        if f.is_file() and not f.name.startswith("."):
            items.append({"name": f.name, "size": max(1, round(f.stat().st_size / 1024))})
    return items


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 少打点日志
        pass

    def _send(self, code: int, body: bytes, ctype: str = "text/plain; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            return self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")

        if path == "/info":
            body = json.dumps({
                "tools": [{"name": t.name, "description": t.description} for t in TOOLS.values()],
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

    def _run(self, query: dict):
        task = (query.get("task") or ["把 data/sales.csv 按月份汇总出一份报告"])[0]
        mode = (query.get("mode") or ["mock"])[0]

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
            if mode == "mock":
                from llm.client import MockLLM
                llm = MockLLM()
            else:
                from llm.client import LLMClient
                llm = LLMClient()
            run_agent(task, llm, emit=emit)
        except Exception as exc:  # 任何异常都反馈给前端，页面不会卡住
            emit("error", {"message": f"{type(exc).__name__}: {exc}"})
        finally:
            emit("files", {"files": list_outputs()})
            emit("done", {})


def _inject_favicon(page: str) -> str:
    """把图标内联成 data URI，让浏览器标签页上显示自己的图标。"""
    icon = ROOT / "assets" / "app-icon.png"
    if not icon.exists():
        return page.replace('<link rel="icon" href="{{FAVICON}}">', "")
    import base64
    data = base64.b64encode(icon.read_bytes()).decode("ascii")
    return page.replace("{{FAVICON}}", f"data:image/png;base64,{data}")


PAGE = _inject_favicon(PAGE)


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


def main() -> None:
    import sys

    load_env()

    port = PORT
    bind = "127.0.0.1"
    if "--lan" in sys.argv:
        bind = "0.0.0.0"  # 允许同一局域网内的其他电脑访问
    if "--port" in sys.argv:
        idx = sys.argv.index("--port")
        if idx + 1 < len(sys.argv):
            port = int(sys.argv[idx + 1])

    try:
        server = ThreadingHTTPServer((bind, port), Handler)
    except OSError as exc:
        print(f"× 端口 {port} 启动失败：{exc}")
        print(f"  可能已经被占用，换个端口：python web_app.py --port {port + 1}")
        return

    url = f"http://127.0.0.1:{port}"
    print("=" * 52)
    print(f"本机访问：   {url}")
    if bind == "0.0.0.0":
        print(f"局域网访问： http://{lan_ip()}:{port}")
        print("            （同一 WiFi 下的电脑/手机都能打开）")
        print("            首次运行若弹防火墙提示，点“允许访问”")
    print("停止服务：   Ctrl + C")
    print("=" * 52)

    try:
        if not __import__("os").environ.get("MINIWORKBUDDY_NO_BROWSER"):
            webbrowser.open(url)
    except Exception:
        pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
        server.server_close()


if __name__ == "__main__":
    main()
