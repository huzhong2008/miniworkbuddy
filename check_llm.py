"""连通性自检：只验证 key / 地址 / 模型名对不对，不跑整个 Agent。

跑一次花不到 10 个 token，非常便宜。
    python check_llm.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def load_env(path: Path = Path(".env")) -> None:
    if not path.exists():
        print(f"x 找不到 {path.resolve()}")
        print("  请在 D:\\code\\miniworkbuddy 目录下运行本脚本")
        sys.exit(1)
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def main() -> int:
    load_env()

    api_key = os.getenv("LLM_API_KEY", "").strip()
    base_url = os.getenv("LLM_BASE_URL", "https://api.deepseek.com").strip()
    model = os.getenv("LLM_MODEL", "deepseek-chat").strip()

    print(f"地址 : {base_url}")
    print(f"模型 : {model}")

    if not api_key or "REPLACE_ME" in api_key:
        print("\nx LLM_API_KEY 还没填。打开 .env，把 sk-REPLACE_ME 换成你的真实 key")
        return 1

    print(f"key  : {api_key[:6]}...{api_key[-4:]}  （长度 {len(api_key)}）")

    if api_key != api_key.strip():
        print("  ! key 前后有空格，会导致 401")
    if " " in api_key:
        print("  ! key 中间有空格，可能是复制时断行了")

    try:
        from openai import OpenAI
    except ImportError:
        print("\nx 缺少 openai 库，先跑：pip install -r requirements.txt")
        return 1

    print("\n正在请求模型…")
    try:
        client = OpenAI(api_key=api_key, base_url=base_url, timeout=30)
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "只回复两个字：成功"}],
            max_tokens=10,
            temperature=0,
        )
        print("✓ 连接成功！模型回复：", (resp.choices[0].message.content or "").strip())
        print("\n现在可以跑真模型了：")
        print('  python app.py "把 data/sales.csv 按月份汇总，生成图表，并导出一份 Word 报告"')
        return 0
    except Exception as exc:
        print(f"x 失败：{type(exc).__name__}")
        msg = str(exc)
        print(f"  {msg[:300]}")
        print("\n常见原因：")
        if "401" in msg or "Authentication" in msg or "invalid_api_key" in msg:
            print("  · key 不正确，或 base_url 与 key 的平台不匹配")
        elif "model" in msg.lower() and ("exist" in msg.lower() or "not found" in msg.lower()):
            print("  · 模型名写错了，DeepSeek 用 deepseek-chat")
        elif "connect" in msg.lower() or "timeout" in msg.lower():
            print("  · 网络问题，重试；或确认 base_url 没写错")
        elif "insufficient" in msg.lower() or "balance" in msg.lower() or "quota" in msg.lower():
            print("  · 账户余额不足，去平台充值")
        else:
            print("  · 把这段报错原文发给 AI 助手，让它帮你判断")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
