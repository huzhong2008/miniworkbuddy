# -*- coding: utf-8 -*-
"""检查网页界面（web_app.py 里的 PAGE / PAGE_V2）的 JS 是否会被浏览器正常解析。

为什么需要这个脚本
------------------
PAGE / PAGE_V2 是 Python 三引号字符串，里面写的内容会原样发给浏览器。
如果 Python 里写了 \\n（反斜杠+n），渲染出去就变成**真实换行**；
要是这个换行正好落在 JS 的单引号字符串中间，浏览器会直接抛 SyntaxError，
**整个 <script> 块一行都不执行**。

表现是：静态写死的按钮看得见但点不动，靠 JS 填充的列表/标签全部空白。
数花括号、找子串这类静态检查全都发现不了 —— 必须做真正的词法扫描。

检查内容
--------
1. 普通引号字符串里不能有裸换行（注释、模板字符串、正则允许跨行）
2. JS 里 $('x') / getElementById('x') 引用的 id 必须真的存在于静态 HTML 中
3. 两页的 CSS 花括号、主要 HTML 标签要配平

用法
----
    python scripts/check_web_ui.py

退出码：0 全部通过；1 有问题（详细位置会打印出来）。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 关掉浏览器自动打开：只做静态检查，不需要真的起服务
import os

os.environ.setdefault("MINIWORKBUDDY_NO_BROWSER", "1")

import web_app  # noqa: E402  (必须在 sys.path 设置之后导入)

# 这些容器完全靠 JS 填充，JS 一旦解析失败它们就是空白
JS_FILLED = (
    "examples", "histList", "prefChips", "mustChips", "customChips",
    "cfgPresets", "cfgModelList", "planList", "resCards", "chain",
    "log", "stBudget", "stDays", "toolBadge", "toolCount", "files",
    "aboutFacts", "aboutChips", "aboutSpots",
)


def scan_js_strings(js: str, label: str) -> list[str]:
    """词法扫描：返回"普通字符串跨行"的问题列表（JS 会在这里整块挂掉）。"""
    problems: list[str] = []
    i, n, line = 0, len(js), 1

    while i < n:
        ch = js[i]

        if ch == "\n":
            line += 1
            i += 1
            continue

        # 行注释
        if js.startswith("//", i):
            j = js.find("\n", i)
            i = n if j == -1 else j
            continue

        # 块注释：允许跨行
        if js.startswith("/*", i):
            j = js.find("*/", i + 2)
            end = n if j == -1 else j + 2
            line += js.count("\n", i, end)
            i = end
            continue

        # 模板字符串：允许跨行（其中的 ${} 不深究，跳过整段即可）
        if ch == "`":
            i += 1
            while i < n:
                if js[i] == "\\":
                    i += 2
                    continue
                if js[i] == "`":
                    i += 1
                    break
                if js[i] == "\n":
                    line += 1
                i += 1
            continue

        # 普通引号字符串：不允许裸换行
        if ch in ("'", '"'):
            quote = ch
            start_line = line
            start_i = i
            i += 1
            closed = False
            while i < n:
                c = js[i]
                if c == "\\":
                    i += 2
                    continue
                if c == "\n":
                    snippet = js[start_i:i].replace("\n", "\\n")[:80]
                    problems.append(
                        f"{label} 第 {start_line} 行: 字符串跨行（浏览器会抛 SyntaxError）-> {snippet}"
                    )
                    line += 1
                    i += 1
                    # 恢复到下一个引号，继续扫后面的内容
                    while i < n and js[i] != quote:
                        if js[i] == "\n":
                            line += 1
                        i += 1
                    if i < n:
                        i += 1
                    closed = True
                    break
                if c == quote:
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                problems.append(f"{label} 第 {start_line} 行: 字符串没有闭合")
            continue

        # 正则字面量：/ 前面是运算符或括号时按正则处理，跳过（正则里 / 不结束字符串）
        if ch == "/":
            k = i - 1
            while k >= 0 and js[k] in " \t":
                k -= 1
            prev = js[k] if k >= 0 else ""
            if prev in "=(,:[!&|?{};+-*%~^" or prev == "":
                j = i + 1
                in_class = False
                while j < n:
                    c = js[j]
                    if c == "\\":
                        j += 2
                        continue
                    if c == "[":
                        in_class = True
                    elif c == "]":
                        in_class = False
                    elif c == "/" and not in_class:
                        j += 1
                        break
                    elif c == "\n":
                        break
                    j += 1
                i = j
                continue

        i += 1

    return problems


def check_ids(page: str, label: str) -> list[str]:
    """JS 引用的元素 id 必须真实存在，否则运行时就是 null.onclick 报错。"""
    html = re.sub(r"<script>.*?</script>", "", page, flags=re.S)
    ids = set(re.findall(r'id="([^"]+)"', html))
    js = "\n".join(re.findall(r"<script>(.*?)</script>", page, re.S))

    refs: set[str] = set()
    refs |= set(re.findall(r"\$\('([^']+)'\)", js))
    refs |= set(re.findall(r'\$\("([^"]+)"\)', js))
    refs |= set(re.findall(r"getElementById\('([^']+)'\)", js))
    refs |= set(re.findall(r'getElementById\("([^"]+)"\)', js))
    # aboutEl() 是「关于本项目」弹窗里 getElementById 的简写包装。
    # 它同样会在 id 写错时返回 null（随后 null.onclick 抛错），所以要一起查。
    refs |= set(re.findall(r"aboutEl\('([^']+)'\)", js))
    refs |= set(re.findall(r'aboutEl\("([^"]+)"\)', js))

    return [f"{label}: JS 引用了不存在的 id -> {rid}" for rid in sorted(refs - ids)]


def check_balance(page: str, label: str) -> list[str]:
    """CSS 花括号、主要 HTML 标签配平。"""
    problems: list[str] = []

    css = "\n".join(re.findall(r"<style>(.*?)</style>", page, re.S))
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    if css.count("{") != css.count("}"):
        problems.append(
            f"{label}: CSS 花括号不配平（开 {css.count('{')} 闭 {css.count('}')}）"
        )

    body = re.sub(r"<script>.*?</script>", "", page, flags=re.S)
    body = re.sub(r"<style>.*?</style>", "", body, flags=re.S)
    for tag in ("div", "section", "aside", "main", "header", "body", "html"):
        opens = len(re.findall(rf"<{tag}[\s>]", body))
        closes = len(re.findall(rf"</{tag}>", body))
        if opens != closes:
            problems.append(f"{label}: <{tag}> 不配平（开 {opens} 闭 {closes}）")
    return problems


def check_js_filled(page: str, label: str) -> list[str]:
    """提示哪些容器完全依赖 JS —— 发生问题时首先表现为这些位置空白。"""
    html = re.sub(r"<script>.*?</script>", "", page, flags=re.S)
    empty: list[str] = []
    for cid in JS_FILLED:
        m = re.search(rf'<(\w+)[^>]*id="{cid}"[^>]*>', html)
        if not m:
            continue
        tag = m.group(1)
        start = m.start()
        end = html.find(f"</{tag}>", start)
        inner = html[start:end] if end != -1 else ""
        inner = inner[inner.find(">") + 1:]
        if not re.search(r"<\w+", inner) and not inner.strip():
            empty.append(cid)
    if empty:
        # 不是错误，只是提醒：这些位置的问题一定来自 JS
        print(f"    {label}: 纯靠 JS 填充的容器 {len(empty)} 个 -> {', '.join(empty)}")
    return []


def check_placeholders(page: str, label: str) -> list[str]:
    """页面里不能残留 {{XXX}} 占位符。

    PAGE / PAGE_V2 是先在下面写好、再被 _inject_favicon / _inject_about 替换的。
    如果替换没生效（占位符拼错、注入函数漏调用），浏览器拿到的是字面量
    "{{ABOUT_MODAL}}"，它不报错也不显示 —— 表现为按钮点了毫无反应，
    是最难查的一类问题。这里直接把它变成硬错误。
    """
    left = sorted(set(re.findall(r"\{\{[A-Z_]+\}\}", page)))
    if not left:
        return []
    return [f"{label}: 残留未替换的占位符 -> {', '.join(left)}"]


def main() -> int:
    pages = [("PAGE (/v1)", web_app.PAGE), ("PAGE_V2 (/)", web_app.PAGE_V2)]
    problems: list[str] = []

    for label, page in pages:
        print(f"检查 {label} ...")
        for idx, js in enumerate(re.findall(r"<script>(.*?)</script>", page, re.S)):
            problems += scan_js_strings(js, f"{label} script#{idx}")
        problems += check_ids(page, label)
        problems += check_balance(page, label)
        problems += check_placeholders(page, label)
        check_js_filled(page, label)

    print()
    if problems:
        print(f"[FAIL] 发现 {len(problems)} 个问题：")
        for p in problems:
            print(f"  - {p}")
        print()
        print("提示：最常见的成因是 Python 三引号字符串里写了 \\n，")
        print("      渲染到 JS 单引号字符串中就变成真实换行，整段 script 失效。")
        print("      改成单行文案，或写成 \\\\n。")
        return 1

    print("[OK] 两页 JS 结构正常：字符串无跨行、id 引用完整、CSS/HTML 配平。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
