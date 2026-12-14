#!/usr/bin/env python3
"""MCP 服务冒烟测试：不依赖任何客户端，直接走 stdio JSON-RPC。

用法：python scripts/smoke_test.py [--tool t2_hot_topics]
退出码 0 表示握手、列工具、调用工具全部成功。
"""

import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER = os.path.join(ROOT, "mcp", "t2_server.py")


def main():
    tool = "t2_hot_topics"
    if "--tool" in sys.argv:
        tool = sys.argv[sys.argv.index("--tool") + 1]

    proc = subprocess.Popen(
        [sys.executable, SERVER],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", bufsize=1,
    )

    def send(obj):
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    def recv():
        line = proc.stdout.readline()
        if not line:
            err = proc.stderr.read()
            raise SystemExit("服务端提前退出：\n" + err[:1500])
        return json.loads(line)

    send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "smoke-test", "version": "0"}}})
    init = recv()["result"]
    print("protocolVersion:", init["protocolVersion"], "| server:", init["serverInfo"])

    send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})

    send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    tools = recv()["result"]["tools"]
    print("tools:", len(tools), "->", ", ".join(t["name"] for t in tools[:6]) + " ...")

    send({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
        "name": tool, "arguments": {"limit": 2}}})
    res = recv()
    if "error" in res:
        raise SystemExit("工具调用失败：%s" % json.dumps(res["error"], ensure_ascii=False))
    text = res["result"]["content"][0]["text"]
    print("%s -> %d chars" % (tool, len(text)))
    print(text.splitlines()[0][:120] if text else "(空)")
    proc.terminate()
    print("OK")


if __name__ == "__main__":
    main()
