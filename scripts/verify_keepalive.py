"""keep-alive 串包核验脚本。

背景：服务用 HTTP/1.1 长连接，靠 Content-Length 划分请求边界。
如果 do_POST 在读取 body 之前就 return（404 / 403 / shutdown），
残留的 body 会被当成下一个请求的请求行 → 400/501，还可能导致
上一个请求里的 API Key 被错误页原样回显。

本脚本只打「必然被拒绝」的路径（403 / 404），不写盘、不改 .env、不删存档。

用法：
    python web_app.py --port 8210          # 终端 1
    python scripts/verify_keepalive.py --port 8210   # 终端 2

退出码：0 全通过；1 有串包
"""

from __future__ import annotations

import argparse
import http.client
import json
import sys

sys.stdout.reconfigure(encoding="utf-8")

REMOTE = {"X-Forwarded-For": "203.0.113.9"}   # 伪装远程访客，触发 403
SECRET = "sk-SUPERSECRETKEY1234567890"


def one_case(port: int, name: str, method_path: str, body: dict | None,
             expect_first: int, second_path: str) -> bool:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    headers = {"Content-Type": "application/json", **REMOTE}

    conn.request("POST", method_path,
                 body=json.dumps(body) if body else None, headers=headers)
    r1 = conn.getresponse()
    r1.read()

    ok_first = r1.status == expect_first

    try:
        conn.request("GET", second_path, headers=REMOTE)
        r2 = conn.getresponse()
        text = r2.read(2048).decode("utf-8", "replace")
        status2 = r2.status
        ctype2 = r2.getheader("Content-Type") or ""
    except Exception as exc:
        print(f"[FAIL] {name}")
        print(f"        第 1 个 {method_path} -> {r1.status}（预期 {expect_first}）")
        print(f"        第 2 个请求异常：{type(exc).__name__}: {exc}")
        conn.close()
        return False

    leaked = SECRET in text
    ok = ok_first and status2 == 200 and not leaked

    print(("[PASS] " if ok else "[FAIL] ") + name)
    print(f"        第 1 个 {method_path} -> {r1.status}（预期 {expect_first}）")
    print(f"        同连接第 2 个 GET {second_path} -> {status2}  CT={ctype2}")
    if leaked:
        print("        !! 响应里出现 key 明文")
    conn.close()
    return ok


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()

    cases = [
        ("远程访客改配置（应 403）", "/config", {"api_key": SECRET}, 403, "/quota"),
        ("远程访客清空历史（应 403）", "/history/clear", {}, 403, "/quota"),
        ("远程访客删单条历史（应 403）", "/history/delete", {"run_id": "x"}, 403, "/quota"),
        ("不存在的 POST 路径（应 404）", "/nope", {}, 404, "/quota"),
    ]

    passed = 0
    for name, path, body, expect, second in cases:
        if one_case(args.port, name, path, body, expect, second):
            passed += 1

    print("=" * 60)
    if passed == len(cases):
        print(f"全部通过（{passed}/{len(cases)}）：POST 提前返回不会影响同连接上的后续请求")
        return 0
    print(f"未通过：{len(cases) - passed} 个用例出现串包")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
