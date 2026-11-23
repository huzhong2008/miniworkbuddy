"""MiniWorkBuddy 入口（命令行版）。

用法：
    python app.py --tools                             # 看有哪些工具
    python app.py --mock                              # 不花钱、不联网，验证主循环
    python app.py "把 data/sales.csv 按月份汇总，出一份报告"   # 真实调用大模型
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from agent.loop import run_agent
from tools.registry import TOOLS


def load_env(path: str = ".env") -> None:
    """极简 .env 读取器，不依赖第三方库。"""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def printer(kind: str, data: dict) -> None:
    """把主循环里发生的事打印到终端 —— 这就是"执行过程可见"的最小版本。

    注意：这里只用 ASCII 符号（> + x =），因为 Windows 终端默认是 GBK 编码，
    ▶ ✓ ✗ 这类符号会直接抛 UnicodeEncodeError。
    """
    if kind == "start":
        print(f"\n>> 任务：{data['task']}\n")
    elif kind == "plan":
        print("执行计划：")
        for i, text in enumerate(data["steps"], start=1):
            print(f"  {i}. {text}")
        print()
    elif kind == "thinking":
        print(f"[第 {data['step']} 步] 思考中…")
    elif kind == "tool_call":
        print(f"  -> 调用 {data['name']}({data['args']})")
    elif kind == "tool_result":
        mark = "+" if data["ok"] else "x"
        lines = data["result"].splitlines() or [""]
        print(f"  [{mark}] 返回：{lines[0]}")
        for line in lines[1:]:
            print(f"        {line}")
    elif kind == "final":
        print(f"\n== 完成：{data['content']}\n")


def main() -> int:
    # 统一用 UTF-8 输出，避免 Windows 终端/管道下的编码报错
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    parser = argparse.ArgumentParser(description="MiniWorkBuddy —— 一句话 → 成品")
    parser.add_argument("task", nargs="?", help="要完成的任务，例如：把 data/sales.csv 整理成报告")
    parser.add_argument("--mock", action="store_true", help="用假模型跑通主循环，不需要 API key")
    parser.add_argument("--tools", action="store_true", help="列出所有可用工具")
    args = parser.parse_args()

    load_env()

    if args.tools:
        print(f"共 {len(TOOLS)} 个工具：\n")
        for tool in TOOLS.values():
            print(f"- {tool.name}：{tool.description}")
        return 0

    task = args.task or "上海出发，杭州3天，两个人，预算3000，喜欢自然和人文"

    if args.mock:
        from llm.client import MockLLM
        llm = MockLLM()
    else:
        from llm.client import LLMClient
        try:
            llm = LLMClient()
        except RuntimeError as exc:
            print(f"× {exc}", file=sys.stderr)
            return 1

    run_agent(task, llm, emit=printer)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
