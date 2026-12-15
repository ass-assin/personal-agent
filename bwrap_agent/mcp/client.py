"""MCP stdio 客户端：换行分隔的 JSON-RPC 2.0。

只实现用得到的部分：`initialize` / `notifications/initialized` / `tools/list` /
`tools/call`。resources、prompts、sampling、elicitation 一律不做 —— 它们是另一套
能力的入口，接进来会炸开工具面，而目录式加载的目的是收窄。

通信模型：一个 `StdioServer` 独占一个子进程、一条 stdin、一条 stdout。读线程把
stdout 的每一行解析成消息塞进队列，`request()` 在队列上等自己那个 id —— 这样超时
是可控的（`select` 在带缓冲的文本管道上并不可靠）。
"""

from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import threading
import time
from collections import deque

from .config import ServerConfig, START_TIMEOUT

MCP_PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO = {"name": "bwrap-agent", "version": "0.1"}


class McpError(RuntimeError):
    """服务器没起来、协议坏了、或者调用失败。"""


class StdioServer:
    """一个 MCP 服务器子进程。不是线程安全的调用器：请求串行发出。"""

    def __init__(self, config: ServerConfig, *, verbose: bool = False) -> None:
        self.config = config
        self.verbose = verbose
        self.server_info: dict = {}
        self._proc: subprocess.Popen | None = None
        self._messages: queue.Queue = queue.Queue()
        self._stderr_tail: deque[str] = deque(maxlen=40)
        self._reader: threading.Thread | None = None
        self._drainer: threading.Thread | None = None
        self._lock = threading.Lock()
        self._next_id = 0

    # -- 生命周期 ---------------------------------------------------------

    def start(self) -> None:
        """拉起子进程并握手。失败抛 McpError（带上 stderr 尾巴）。"""
        command = self.config.resolved_command()
        if command is None:
            raise McpError(f"找不到 MCP 服务器命令：{self.config.command}")
        argv = [command, *self.config.args]
        try:
            self._proc = subprocess.Popen(
                argv, cwd=self.config.cwd, env=self.config.child_env(),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                start_new_session=True,
            )
        except OSError as exc:
            raise McpError(f"启动 {self.config.name} 失败：{exc}") from exc
        self._reader = threading.Thread(target=self._read_loop, name=f"mcp-{self.config.name}-out",
                                       daemon=True)
        self._drainer = threading.Thread(target=self._drain_loop,
                                        name=f"mcp-{self.config.name}-err", daemon=True)
        self._reader.start()
        self._drainer.start()
        self.server_info = self.initialize()

    def close(self) -> None:
        """关 stdin → 等 5 秒 → 杀进程组。幂等。"""
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _kill_process_group(proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

    # -- 协议 -------------------------------------------------------------

    def initialize(self) -> dict:
        result = self.request("initialize", {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": CLIENT_INFO,
        }, timeout=START_TIMEOUT)
        self.notify("notifications/initialized")
        return dict(result.get("serverInfo") or {})

    def list_tools(self) -> list[dict]:
        """取全部工具，按名字排序；翻页直到没有 nextCursor。"""
        tools: list[dict] = []
        cursor = None
        for _ in range(20):
            params = {"cursor": cursor} if cursor else {}
            result = self.request("tools/list", params, timeout=START_TIMEOUT)
            tools.extend(tool for tool in result.get("tools") or [] if isinstance(tool, dict))
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return sorted(tools, key=lambda tool: str(tool.get("name") or ""))

    def call_tool(self, name: str, arguments: dict, *, timeout: float) -> tuple[str, bool]:
        """调一个工具，返回 (文本, 是否报错)。把 content 里的文本块拼起来。"""
        result = self.request("tools/call", {"name": name, "arguments": arguments}, timeout=timeout)
        text = _content_text(result.get("content"))
        return text, bool(result.get("isError"))

    def notify(self, method: str) -> None:
        self._write({"jsonrpc": "2.0", "method": method})

    def request(self, method: str, params: dict | None = None, *,
                timeout: float = START_TIMEOUT) -> dict:
        """发一个请求并等它的响应；超时/进程退出抛 McpError。"""
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
            self._write({"jsonrpc": "2.0", "id": request_id, "method": method,
                         "params": params or {}})
            message = self._await(request_id, method, timeout)
        if "error" in message:
            error = message.get("error") or {}
            raise McpError(f"{self.config.name}.{method}：{error.get('message') or error}")
        return dict(message.get("result") or {})

    # -- 内部 -------------------------------------------------------------

    def _await(self, request_id: int, method: str, timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise McpError(f"{self.config.name}.{method}：{timeout:.0f}s 内没有响应")
            try:
                message = self._messages.get(timeout=remaining)
            except queue.Empty:
                raise McpError(f"{self.config.name}.{method}：{timeout:.0f}s 内没有响应") from None
            if message is None:
                raise McpError(f"{self.config.name} 已退出：{self.stderr_tail() or '无输出'}")
            if message.get("id") != request_id:
                continue  # 通知、别人的响应（理论上不会出现，跳过）
            return message

    def _write(self, payload: dict) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise McpError(f"{self.config.name} 没有在运行")
        try:
            proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise McpError(f"{self.config.name} 写入失败：{exc}") from exc

    def _read_loop(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                self._messages.put(json.loads(line))
            except json.JSONDecodeError:
                if self.verbose:
                    print(f"[mcp] {self.config.name} 丢弃非 JSON 行：{line[:120]}", flush=True)
        self._messages.put(None)

    def _drain_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        for line in proc.stderr:
            self._stderr_tail.append(line.rstrip())

    def stderr_tail(self) -> str:
        return " | ".join(self._stderr_tail)


def _content_text(content: object) -> str:
    """把 MCP 的 content 数组拼成文本；非文本块给占位符。"""
    if not isinstance(content, list):
        return "" if content is None else str(content)
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            parts.append(str(block))
        elif block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
        elif block.get("type") == "image":
            parts.append(f"[图片 {block.get('mimeType') or '?'}]")
        elif block.get("type") == "resource":
            parts.append(str((block.get("resource") or {}).get("text") or "[资源]"))
        else:
            parts.append(f"[{block.get('type') or '未知'} 内容]")
    return "\n".join(part for part in parts if part)


def _kill_process_group(proc: subprocess.Popen) -> None:
    """先礼后兵：整个进程组 SIGTERM，再 SIGKILL。"""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(os.getpgid(proc.pid), sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            proc.wait(timeout=2)
            return
        except subprocess.TimeoutExpired:
            continue
