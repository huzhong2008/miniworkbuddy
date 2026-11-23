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
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from agent.loop import run_agent
from tools.registry import TOOLS

ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "output"
ENV_FILE = ROOT / ".env"
PORT = 8000

# 模块加载时刻：用来判断"服务里跑的是不是最新代码"
MODULE_LOADED_AT = time.time()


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


def fetch_models(base_url: str, api_key: str) -> list[str]:
    """向服务商拉取可用模型列表（OpenAI 兼容的 GET /models）。"""
    import urllib.request

    url = (base_url or "https://api.deepseek.com").rstrip("/") + "/models"
    headers = {"User-Agent": "MiniWorkBuddy/1.0"}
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
        if not api_key.startswith("sk-") and "REPLACE" in api_key:
            raise ValueError("这不是有效的 key，请粘贴完整的 sk- 开头的字符串")
        updates["LLM_API_KEY"] = api_key
    for field, env_name in (("base_url", "LLM_BASE_URL"), ("model", "LLM_MODEL")):
        value = (payload.get(field) or "").strip()
        if value:
            updates[env_name] = value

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


PAGE = """
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="{{FAVICON}}">
<title>MiniWorkBuddy · 一句话 → 行程方案</title>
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
    <img src="{{FAVICON}}" alt="MiniWorkBuddy">
    <div>
      <h1>MiniWorkBuddy</h1>
      <p class="sub">一句话 → 自动拆步骤 → 调用工具 → 交出一份可执行的行程方案</p>
    </div>
    <button id="cfgBtn" class="cfg-btn">⚙ 选择大模型</button>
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
    <div id="resultBody"></div>
    <div class="files" id="files"></div>
  </div>

  <details class="card" id="detailCard" open>
    <summary id="detailSummary">执行过程</summary>
    <div id="log"><div class="empty">执行过程会实时显示在这里。点「开始执行」试试。</div></div>
  </details>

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
</div>

<script>
const EXAMPLES = [
  '上海出发，杭州3天，两个人，预算3000，喜欢自然和人文',
  '从北京去西安，4天，2个人，想看历史古迹，预算4000',
  '成都3天，两个人，爱吃也爱看熊猫，节奏别太赶',
  '广州出发去杭州，2天，一个人，预算1500，想安静一点'
];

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
}).catch(function () {
  document.getElementById('toolCount').textContent = '工具信息不可用';
});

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
    addStep('s-fail', '!', '连接中断', '与服务器的连接断开了。请看启动服务的那个窗口里有没有报错。');
    es.close();
    es = null;
    btn.disabled = false;
    btn.textContent = '重新执行';
  };
};
</script>
</body>
</html>
"""


def list_outputs(since: float | None = None) -> list[dict]:
    """列出 output/ 里的成品。

    since 给定时，只返回该时间点之后生成/修改的文件——
    避免把历史运行留下的成品混进"本次结果"里。
    """
    if not OUTPUT.exists():
        return []
    items = []
    for f in sorted(OUTPUT.iterdir()):
        if f.is_file() and not f.name.startswith("."):
            if since is not None and f.stat().st_mtime < since - 2:
                continue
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
                "built": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(MODULE_LOADED_AT)),
            }, ensure_ascii=False).encode("utf-8")
            return self._send(200, body, "application/json; charset=utf-8")

        if path == "/config":
            body = json.dumps(config_status(), ensure_ascii=False).encode("utf-8")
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

    def do_POST(self):
        """接收界面上的「选择大模型」。"""
        parsed = urlparse(self.path)
        if parsed.path not in ("/config", "/models"):
            return self._send(404, b"not found")

        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            payload = json.loads(raw or "{}")
        except Exception as exc:
            body = json.dumps({"ok": False, "error": f"请求格式错误：{exc}"}, ensure_ascii=False)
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
        task = (query.get("task") or ["上海出发，杭州3天，两个人，预算3000"])[0]
        mode = (query.get("mode") or ["mock"])[0]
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
            emit("files", {"files": list_outputs(started)})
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
    print(f"已加载工具： {len(TOOLS)} 个 —— {', '.join(TOOLS)}")
    print(f"代码加载于： {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(MODULE_LOADED_AT))}")
    print("            （改了代码必须重启本服务，否则仍在跑旧代码）")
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
