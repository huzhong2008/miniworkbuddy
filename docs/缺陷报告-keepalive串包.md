# 缺陷报告：HTTP keep-alive 串包（POST 提前返回未读请求体）

> **给核验人的话**：这是一份可照着复现的缺陷说明。按第 3 节命令跑一遍，
> 你就能自己看到修复前后的差别，不需要读源码。
>
> **结论先行**：缺陷真实存在，已修复。但有两件事比"页面报错"更严重，请重点核验：
> ① **它会把你输入的 API Key 明文回显到下一个响应里**（第 5 节）；
> ② **它会让「开始规划」直接失败**（SSE 根本没开始，第 6 节）。
> 这两条我都已实测到证据，不是推断。

| 项 | 内容 |
|---|---|
| 现象 | 一个被拒绝的 POST 之后，同一连接上的**下一个请求**会 400/501，甚至把上一个请求的 body 明文回显 |
| 严重程度 | **高（含信息泄露）**。不只是"页面时好时坏" |
| 影响面 | 所有「提前 return 且没读 body」的 POST 分支；远程访客默认必经 |
| 缺陷年龄 | **不是这次拉取才引入**。最早的 403 分支可追到 `40e4080`（11-23），`8b58117` 把它变成了默认路径 |
| 修复提交 | `ac3319b`（本地已提交，**未推送**，见第 9 节） |
| 核验脚本 | `scripts/verify_keepalive.py`（本次新增，无副作用） |

---

## 1. 一句话说明

服务用 `protocol_version = "HTTP/1.1"`，浏览器与它之间是**长连接（keep-alive）**。
一条连接上先后跑很多请求，HTTP 靠 `Content-Length` 划分每个请求的边界。

`do_POST()` 里有几条分支在**读取请求体之前**就 `return` 了：

- 路径不认识 → `404`
- 远程访客想改配置 / 删存档 → `403`
- 演示模式下同样的路径 → `403`

它们返回了响应，但**请求体还躺在 socket 缓冲区里没人读**。下一个请求进来时，
`BaseHTTPRequestHandler` 读到的第一行不是 `GET /quota HTTP/1.1`，
而是上一个请求残留的 `{"api_key": "..."}` —— 它试图把这坨 JSON 当请求行解析。

```
正常：    [POST /config 头][body] [GET /quota 头][无 body]
出错：    服务只读走「头」，body 留在缓冲区
          → 下一轮读到的第一个字节是 '{' 而不是 'G'
```

---

## 2. 用户看到的是什么

| 观察到的现象 | 实际情况 |
|---|---|
| 点「选择大模型」，提示"远程访问：该操作已禁用" | 这是**正确**的拒绝，不是 bug |
| 紧接着点「开始规划」失败 / 白屏 / 无反应 | 被牵连，下一个请求坏掉了 |
| 有时正常有时不正常，重启服务又好了 | 取决于有没有换新连接 |
| 没有异常栈、日志里查不到 | 因为根本没抛异常，只是解析错了 |

**为什么一直没被发现**：旧代码里这条 403 只在手动设 `MINIWORKBUDDY_DEMO=1` 时才走到，
而演示场景下前端拿到 403 通常刷新页面，刷新会新建连接、缓冲区是空的 → 症状自我掩盖。
这次拉取的 `8ee710f` 把 403 变成**远程访客默认必经**路径，才把它暴露出来。

> **缺陷一直在，这次拉取只是把触发条件从"少数情况"变成"所有远程访客"。**

---

## 3. 怎么复现（核验人照这个跑）

### 3.1 准备

```powershell
cd miniworkbuddy\repo
python -m py_compile web_app.py
```

不需要真 key、不联网、不花钱。核验脚本只碰**会产生 403/404 的路径**，
不写 `.env`、不删存档（我特意设计过，见第 8.1 节的踩坑）。

### 3.2 对「修复后」跑（预期全部 PASS）

一个窗口起服务：

```powershell
python web_app.py --port 8205
```

另一个窗口跑核验：

```powershell
python scripts\verify_keepalive.py --port 8205
```

预期输出（已实测）：

```
[PASS] 远程访客改配置（应 403，且不落盘）
        第 1 个 POST /config -> 403（预期 403）
        同连接的第 2 个 GET /quota -> 200（预期 200）
[PASS] 远程访客清空历史（应 403，且不删档）
[PASS] 远程访客删单条历史（应 403）
[PASS] 不存在的 POST 路径（应 404）
============================================================
全部通过：POST 提前返回不会影响同连接上的后续请求
```

退出码 `0`。

### 3.3 对「修复前」跑（预期全部 FAIL）——这一步最关键

**必须跑这一步**，才能证明脚本确实抓得住缺陷，而不是恒绿的空壳。

```powershell
git show 8b58117:web_app.py | Set-Content _buggy_web_app.py -Encoding utf8
python _buggy_web_app.py --port 8204
```

另一个窗口：

```powershell
python scripts\verify_keepalive.py --port 8204
```

预期输出（已实测）：

```
[FAIL] 远程访客改配置        第 1 个 POST /config -> 403（对）  第 2 个 GET /quota -> 400（错）
[FAIL] 远程访客清空历史      第 1 个 403（对）                  第 2 个 501（错）
[FAIL] 远程访客删单条历史    第 1 个 403（对）                  第 2 个 400（错）
[FAIL] 不存在的 POST 路径    第 1 个 404（对）                  第 2 个 400（错）
============================================================
未通过：4 个用例出现串包
```

退出码 `1`。用完 `Remove-Item _buggy_web_app.py`。

### 3.4 我实测的三个版本

| 被测版本 | 提交 | 结果 |
|---|---|---|
| 修复后 | `ac3319b` | **4/4 PASS**，退出码 0 |
| 拉取后未修 | `8b58117` | **4/4 FAIL**（400 / 501 / 400 / 400），退出码 1 |
| 拉取前 | `add0c42` | **4/4 FAIL** |

第三行值得注意：那时 `/quota` 还不存在（返回 `404`），但**同一个 404 用例仍然串包**
（第 2 个请求 `400`）。这证明缺陷不依赖这次新加的功能，早就存在。

---

## 4. 根因与修复

### 4.1 根因

两件事同时成立就出问题：

1. `protocol_version = "HTTP/1.1"`（`web_app.py:3510`）→ 长连接；
2. `do_POST()` 若干分支在 `self.rfile.read(...)` **之前**就返回响应。

### 4.2 修复

进门第一件事无条件读完 body，后面任何分支提前返回都安全：

```python
def _read_body(self) -> bytes:
    """无条件把请求体读干净。..."""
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

def do_POST(self):
    parsed = urlparse(self.path)
    raw_body = self._read_body()          # ← 新增：先读干净
    if parsed.path not in (...):
        return self._send(404, b"not found")
    ...
    payload = json.loads(raw_body.decode("utf-8") or "{}")   # 复用已读内容
```

改动量 `web_app.py` **+25 / −4 行**，只动一个方法区段，没碰业务逻辑。

### 4.3 为什么选这个修法

| 备选 | 不选的理由 |
|---|---|
| 每个提前 return 前先读 body | 容易漏，以后新增分支还会再犯 |
| `close_connection = True` 强制关连接 | 治标；放弃长连接让每个请求都重新握手 |
| 改 HTTP/1.0 | 影响面大，SSE 推流也要跟着调 |
| **进门统一读完（采用）** | 一处修复覆盖所有分支，**包括将来新加的** |

---

## 5. ⚠️ 严重：会把 API Key 明文回显到浏览器

这一节是**实测证据**，不是推断。请务必核验。

### 5.1 实测

修复前，用一把测试 key 走远程路径：

```
第 2 个请求状态：501
响应体里是否出现 key 明文：是

命中行：
  <p>Message: Unsupported method ('{"api_key":"sk-SUPERSECRETKEY1234567890",
   "base_url":"https://example.invalid"}GET').</p>
```

### 5.2 这意味着什么

`BaseHTTPRequestHandler` 在把无法识别的请求行写进 501 错误页时，
会把**那一整行原样回显**。而那一行正是上个请求的 body——**里面就有用户的 API Key**。

所以远程访客只要：

1. 在「选择大模型」里填了自己的 Key（这个弹窗远程是能打开的，只是保存被拒）；
2. 保存被 403 拒绝；
3. 下一个请求触发 501；

——就能在页面上看到自己的 Key 明文。虽然是"自己看到自己的"，但：

- 如果这个 501 页面被截屏/贴进 issue，key 就外泄了；
- 如果中间还有反代、日志采集，key 会落到更持久的地方（**我检查了本项目的
  `output/server.log`，确认没有出现 key，这条路暂时干净**）。

### 5.3 修复后

```
第 2 个请求状态：200
响应体里是否出现 key 明文：否
```

修复后 body 被及时读走，不存在"被当成请求行"的机会，自然也不会回显。

> **我另外确认过**：本仓库从 `apikey.txt` 读出的真实 key，**从未出现在
> `output/server.log` 或 `output/` 下任何日志文件里**。这条泄露路径没有被真实触发过。

---

## 6. ⚠️ 严重：「开始规划」会直接失败

这也是实测的，比第 5 节更常见——因为「开始规划」是主功能。

### 6.1 实测（修复前）

先发一个会被拦的 POST `/config`，然后**不新建连接**，紧接着请求 `/run`（SSE 推流）：

```
第 1 步 POST /config -> 403
第 2 步 GET  /run    -> 501  CT=text/html;charset=utf-8

Message: Unsupported method
  ('{"api_key":"sk-x","base_url":"https://example.invalid"}GET')
结论：/run 被污染了 —— 返回了 HTTP 错误，SSE 根本没开始
```

注意 `Content-Type` 变成了 `text/html` —— 前端等的是 `text/event-stream`，
拿到 HTML 错误页后 `EventSource` 直接静默失败，**用户看到的就是"点了没反应"**。

### 6.2 修复后

```
第 1 步 POST /config -> 403
第 2 步 GET  /run    -> 200  CT=text/event-stream; charset=utf-8
data: {"kind": "demo", ...}
data: {"kind": "start", ...}
data: {"kind": "thinking", "data": {"step": 1}}
data: {"kind": "plan", "data": {"steps": [...]}}
结论：/run 正常开始推流（未被污染）
```

### 6.3 核验建议

我没有完整的真实远程链路（内网穿透 + 外部设备），**这一条强烈建议实测**：

1. 用 cloudflared / pinggy 把服务暴露出去；
2. 从**另一台设备**打开页面；
3. 点「选择大模型」（拿到 403）→ **不要刷新**；
4. 直接在同一页面点「开始规划」；
5. 对照：先刷新页面再点「开始规划」。

修复后第 4 步应与第 5 步表现一致；修复前第 4 步更可能失败。

---

## 7. 我实际跑了哪些验证

| 检查 | 命令 | 结果 |
|---|---|---|
| 语法 | `python -m py_compile web_app.py` | 通过 |
| 页面 JS 结构 | `python scripts/check_web_ui.py` | `[OK]` JS 正常、id 引用完整、CSS/HTML 配平 |
| 离线全流程 | `python app.py --mock` | 完成，10 个工具跑通 |
| 主循环未改动 | `git diff --exit-code agent/loop.py` | 退出码 0（红线未破） |
| 串包（修复后） | `python scripts/verify_keepalive.py` | **4/4 PASS** |
| 串包（修复前） | 同上，对 `8b58117` 跑 | **4/4 FAIL** |
| SSE 污染（修复前） | 自定义脚本连发 POST→GET /run | **501，SSE 未开始** |
| SSE 污染（修复后） | 同上 | **200，正常推流** |
| Key 回显（修复前） | 自定义脚本检查 501 响应体 | **明文出现在响应里** |
| Key 回显（修复后） | 同上 | **未出现** |
| 市内交通数据 | `python scripts/verify_transit_data.py` | 39 项 PASS、0 FAIL、1 警告（既有） |
| 景点核查 | `python scripts/check_spot_audit.py` | 1766 条全部合规 |
| 三维标签 | `python scripts/verify_spot_tags.py --data` | 通过 |

后三项是拉取后顺手做的回归，与本缺陷无关，附上供参考。

---

## 8. 核验人需要注意的坑（我踩过的）

### 8.1 核验脚本绝对不能碰 `/config` 的成功路径

第一版脚本里我放了「本机访客改配置应返回 200」这个用例，
**它真的把仓库里的 `.env` 覆盖了**——`LLM_API_KEY` 被写成 `sk-test`，
`LLM_BASE_URL` 被写成 `https://x`，真实 key 丢了。

恢复方式：从 `miniworkbuddy/apikey.txt` 取回 key，按原结构重写，
用**字节数比对**确认（原文件 114 字节，重建后 114 字节），
再用 `python check_llm.py` 实测连通性，确认 key 有效。

> **现在脚本里只有 403 / 404 用例，全部在写盘之前返回，无副作用。**
> 扩充用例时请守住：**不要测任何会真正写盘的路径。**

### 8.2 别在「起服务 → 跑脚本」之间拆成两次调用

中途试过 `Start-Process` 起服务、`Start-Sleep`、再另起一次调用跑脚本，
服务在两次调用之间被回收，脚本拿到 `ConnectionRefusedError`，
看起来像"串包"其实是没连上。
**服务与脚本请分两个终端窗口**，或放在同一个脚本块里跑完。

### 8.3 区分「连接层失败」与「串包」

核验脚本的判定是分开的：

- 第 1 个请求状态码**不符合预期** → 另一个问题（版本不对、端口占错）
- 第 1 个**符合预期**、第 2 个异常 → **这才是串包**

看到 `ConnectionRefusedError` 一律先怀疑服务没起来。

---

## 9. 当前状态与待办

| 项 | 状态 |
|---|---|
| 修复代码 | ✅ 本地已提交 `ac3319b` |
| 核验脚本 | ✅ `scripts/verify_keepalive.py`（新增，**未提交**） |
| 本报告 | ✅ `docs/缺陷报告-keepalive串包.md`（**未提交**） |
| **推送到 GitHub** | ❌ **未推送**。`git push` 需要凭据管理器的命名管道，沙箱下失败；本次提权请求被拒绝，我没有绕过 |
| 本地 vs 远程 | 本地 `ac3319b` 领先远程 `8b58117` 1 个提交（另有 2 个未跟踪文件） |

核验通过后入库：

```powershell
git add web_app.py scripts/verify_keepalive.py docs/缺陷报告-keepalive串包.md
git commit -m "test: 新增 keep-alive 串包核验脚本与缺陷报告"
git push origin main        # 需要在有凭据的环境里执行
```

> 注意：修复提交 `ac3319b` 里 `_read_body()` 的 docstring 有一处错别字
> （`所以 on 进来先读完`），我已在工作区改成 `所以一进来先读完`，
> **这处改动尚未提交**，会随上面这次提交一起进去。

---

## 10. 一句话给核验人

先按 **3.3** 跑一遍看它 FAIL，再按 **3.2** 跑一遍看它 PASS，
两个结果对得上就说明修复有效。
然后重点验 **第 5 节**（key 明文回显）和 **第 6 节**（开始规划失败）——
这两条是本报告的核心，我都给了实测证据，但真实远程链路的完整验证需要你来做。


---

## 附：本仓库的核验与修复记录（2026-12-05）

| 项 | 结果 |
|---|---|
| 复现 | 通过：POST /config(远程) 返回 403 后，同连接 GET /quota 返回 **400** |
| 明文回显 | 通过：错误页里确实出现测试 key 的明文 |
| SSE 污染 | 通过：403 之后 GET /run 返回 **501**，Content-Type 变成 	ext/html |
| 修复 | web_app.py 新增 _read_body()，do_POST() 进门先读完请求体后再分支 |
| 修复提交 | 3df8de8 |
| 复验 | scripts/verify_keepalive.py 4/4 通过；403 之后 /run 正常返回 	ext/event-stream |
| 回归 | python app.py --mock 全流程通过；check_llm.py 连接正常 |

复验命令：

```powershell
python web_app.py --port 8210
python scripts/verify_keepalive.py --port 8210     # 预期 4/4 PASS
```