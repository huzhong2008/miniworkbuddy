# -*- coding: utf-8 -*-
"""录制离线演示的预跑结果（一次性开发动作，需要联网）。

为什么需要它
------------
离线演示要"点四个示例都能出方案"，但真实工具链慢且依赖网络
（12306 票价、open-meteo 天气）。做法是：现在跑一遍，把每个工具的
返回文本和产出的文件存进 data/demo/，演示时直接回放。

存下来的东西
------------
    data/demo/<key>/
        replay.json     # 任务原文、每个工具调用的返回、final 文案、录制时间
        files/          # 本次产出的 docx 与图片（演示时复制到 output/）

用法
----
    python scripts/record_demo.py              # 录制全部四个示例
    python scripts/record_demo.py --only cd-3d2p
    python scripts/record_demo.py --list       # 只看有哪些示例

注意：录制会**真的联网**（12306 + 天气），耗时约十几秒到一分钟。
录完之后，演示就不再需要网络了。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("MINIWORKBUDDY_NO_BROWSER", "1")

from agent.loop import run_agent            # noqa: E402
from llm.client import DEMO_TASKS, MockLLM  # noqa: E402
import tools.registry as registry           # noqa: E402

DEMO_DIR = ROOT / "data" / "demo"
OUTPUT = ROOT / "output"

# 录制时这些后缀算"成品"，要一起存进 files/
KEEP_SUFFIX = (".docx", ".png")


def record_one(item: dict) -> bool:
    key, task = item["key"], item["task"]
    target = DEMO_DIR / key
    print(f"\n=== 录制 {key}：{task}")

    # 清掉上一次的残留，避免新旧文件混在一起
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True, exist_ok=True)

    recorded: dict[str, str] = {}
    final_text = ""
    started = time.time()

    # 先清掉 output/ 里的旧成品，否则上一次录制的文件会被当成这次的产物收进来
    # （实测：录到第二份时把第一份的 docx 也拷了进去）。
    for f in list(OUTPUT.iterdir()) if OUTPUT.exists() else []:
        if f.is_file() and f.suffix.lower() in KEEP_SUFFIX:
            try:
                f.unlink()
            except OSError:
                pass

    def emit(kind: str, data: dict) -> None:
        nonlocal final_text
        if kind == "tool_call":
            print(f"    调用 {data.get('name')}")
        elif kind == "final":
            final_text = str(data.get("content") or "")
        elif kind == "tool_result" and data.get("ok") is False:
            print(f"    ! {data.get('name')} 失败：{str(data.get('result'))[:120]}")

    # ① 先正常跑一遍主循环，拿到每个工具的真实返回
    original_run_tool = registry.run_tool

    def recording_run_tool(name: str, args: dict) -> str:
        result = original_run_tool(name, args)
        recorded[registry.replay_key(name, args)] = result
        return result

    registry.set_replay(None)
    # 主循环用 `from ... import run_tool` 绑定了函数对象，所以这里换的是
    # 循环实际引用的那个名字（模块内已导入），而不是 registry.run_tool。
    import agent.loop as loop_mod
    patched = getattr(loop_mod, "run_tool", None)
    loop_mod.run_tool = recording_run_tool
    try:
        run_agent(task, MockLLM(task), emit=emit)
    finally:
        if patched is not None:
            loop_mod.run_tool = patched

    elapsed = time.time() - started

    # ② 把这次生成的成品拷进 data/demo/<key>/files/
    files_dir = target / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    kept: list[str] = []
    for f in sorted(OUTPUT.iterdir()) if OUTPUT.exists() else []:
        if not f.is_file() or f.name.startswith("."):
            continue
        if f.suffix.lower() not in KEEP_SUFFIX:
            continue
        shutil.copy2(f, files_dir / f.name)
        kept.append(f.name)

    if not kept:
        print("    ! 没有抓到成品文件，录制失败")
        return False

    payload = {
        "key": key,
        "task": task,
        "recorded_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started)),
        "elapsed_seconds": round(elapsed, 1),
        "final": final_text,
        "tool_results": recorded,
        "files": kept,
    }
    (target / "replay.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(f"    录制完成：{len(recorded)} 个工具结果，{len(kept)} 个文件，"
          f"耗时 {elapsed:.1f} 秒")
    for name in kept:
        print(f"      - {name}")
    return True


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    parser = argparse.ArgumentParser(description="录制离线演示预跑结果")
    parser.add_argument("--only", default="", help="只录某个 key")
    parser.add_argument("--list", action="store_true", help="列出可录制的示例")
    args = parser.parse_args()

    if args.list:
        for item in DEMO_TASKS:
            print(f"{item['key']:12s} {item['task']}")
        return 0

    picked = [d for d in DEMO_TASKS if not args.only or d["key"] == args.only]
    if not picked:
        print(f"× 没有 key 为「{args.only}」的示例，用 --list 看可选项")
        return 1

    print(f"共 {len(picked)} 个示例要录制（会联网查 12306 与天气，请稍候）")
    ok = 0
    for item in picked:
        if record_one(item):
            ok += 1

    print(f"\n完成 {ok}/{len(picked)} 个。产物在 data/demo/")
    return 0 if ok == len(picked) else 1


if __name__ == "__main__":
    raise SystemExit(main())
