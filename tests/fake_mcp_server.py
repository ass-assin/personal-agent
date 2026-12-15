#!/usr/bin/env python3
"""测试用的假 MCP 服务器：换行分隔 JSON-RPC，只实现 initialize/tools/list/tools/call。

工具：
  echo   （required: text）      → "echo:<text>"
  fail   （无参数）              → isError=true
  slow   （无参数）              → 睡 5 秒（测超时）
  big    （无参数）              → 30000 个字符（测截断）

`MCP_FAKE_LOG` 指向一个文件时，把收到的每个请求追加进去（测时序/退出用）。
"""

import json
import os
import sys
import time

TOOLS = [
    {"name": "echo", "description": "原样回声。用于测试文本往返。",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}},
                     "required": ["text"]}},
    {"name": "fail", "description": "总是失败。", "inputSchema": {"type": "object"}},
    {"name": "slow", "description": "睡 5 秒。", "inputSchema": {"type": "object"}},
    {"name": "big", "description": "返回 30000 字符。", "inputSchema": {"type": "object"}},
]


def _log(entry: dict) -> None:
    path = os.environ.get("MCP_FAKE_LOG")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _call(name: str, arguments: dict) -> dict:
    if name == "echo":
        return {"content": [{"type": "text", "text": "echo:" + str(arguments.get("text"))}]}
    if name == "fail":
        return {"content": [{"type": "text", "text": "服务器内部错误"}], "isError": True}
    if name == "slow":
        time.sleep(5)
        return {"content": [{"type": "text", "text": "醒来了"}]}
    if name == "big":
        return {"content": [{"type": "text", "text": "x" * 30000}]}
    raise KeyError(name)


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        _log({"got": message})
        method = message.get("method")
        if method == "notifications/initialized":
            continue
        response = {"jsonrpc": "2.0", "id": message.get("id")}
        try:
            if method == "initialize":
                response["result"] = {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "fake", "version": "1.0"},
                }
            elif method == "tools/list":
                response["result"] = {"tools": TOOLS}
            elif method == "tools/call":
                params = message.get("params") or {}
                response["result"] = _call(params.get("name"), params.get("arguments") or {})
            else:
                response["error"] = {"code": -32601, "message": f"unknown method {method}"}
        except KeyError as exc:
            response["error"] = {"code": -32602, "message": f"unknown tool {exc}"}
        sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
