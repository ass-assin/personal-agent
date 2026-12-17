"""把 MCP 接进工具系统：启动、注册 loader、按需加载、转发调用。

三条不变量（都是为了让 prompt 前缀尽量少动）：

1. **目录常驻、schema 按需**：系统提示词里永远只有目录（一行一个工具），
   完整的 JSON Schema 只有加载时才进工具数组。
2. **加载只增不减**：已经加载的工具不卸载、顺序不动 —— 工具数组一旦变化就
   等于换了一整套前缀，所以宁可在会话早期一次性加载，也不要来回加载/卸载。
3. **加载动作进事件日志**：`mcp_loaded` 事件让 `--resume` 能复现工具数组，
   否则续跑时模型会记得自己「用过 ssh_execute」，但工具却不在列表里。
"""

from __future__ import annotations

import json

from ..core import tools as tool_registry
from . import config as mcp_config
from .catalog import (LOADER_TOOL, namespaced, render_catalog, split_namespaced,
                      tool_spec, loader_spec)
from .client import McpError, StdioServer


_AUTH_ERROR_MARKERS = (
    "token check", "token", "401", "403", "unauthorized", "forbidden",
    "认证", "鉴权", "凭证", "登录失效", "登录已过期",
)
_NETWORK_ERROR_MARKERS = (
    "网络请求失败", "connection", "connect", "timeout", "timed out",
    "resolve", "dns", "0002", "没有响应",
)


def _json_error_text(text: str) -> str:
    """从 JSON 负载里取 error 字段；不是错误负载返回空串。"""
    stripped = text.strip()
    if not stripped.startswith("{"):
        return ""
    try:
        data = json.loads(stripped)
    except (json.JSONDecodeError, TypeError):
        return ""
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, str) and error.strip():
            return error.strip()
    return ""


def _server_error_guidance(server: str, error_text: str) -> str:
    """给认证/网络类 MCP 错误附可操作建议，避免模型绕去重装 CLI 或探测无关服务。"""
    lowered = error_text.lower()
    common_tail = (
        "不要为此安装或重装命令行工具，不要改走其他无关 MCP（如 SSH）反复探测，"
        "也不要在同一错误上连续重试；请直接向用户报告阻塞原因和需要用户处理的步骤。"
    )
    if any(marker in lowered for marker in _AUTH_ERROR_MARKERS):
        lines = [f"\n提示：这是远程 MCP 服务器 {server} 的认证/凭据问题，"
                 "不是沙箱缺少命令行工具。"]
        if server == "edw":
            lines.append(
                "可在宿主机刷新 EDW 凭据：python3 tools/refresh_edw_token.py"
                "（或检查 ~/.edw/config.json 的 coclaw_token），重启 agent 后重试。")
        else:
            lines.append("请在宿主机检查或刷新该 MCP 服务器的凭据后重试。")
        lines.append(common_tail)
        return "".join(lines)
    if any(marker in lowered for marker in _NETWORK_ERROR_MARKERS):
        return (
            f"\n提示：这是远程 MCP 服务器 {server} 的网络/服务可达性问题。"
            "先确认宿主网络、代理或服务状态；" + common_tail)
    return ""


class McpRuntime:
    """一个 agent 进程内的 MCP 运行时；没有配置时完全惰性（不注册任何工具）。"""

    def __init__(self, servers: dict, *, verbose: bool = False, session=None) -> None:
        self.servers = dict(servers)
        self.verbose = verbose
        self.session = session
        self._clients: dict[str, StdioServer] = {}
        self._catalog: dict[str, dict[str, dict]] = {}
        self._loaded: set[str] = set()
        self._registered: set[str] = set()
        self.errors: dict[str, str] = {}

    # -- 生命周期 ---------------------------------------------------------

    def start(self) -> None:
        """逐个拉起服务器；单个失败不影响其他（错误记在 errors 里）。"""
        for name in sorted(self.servers):
            self._start_one(name)
        if self._clients:
            self._register_loader()

    def _start_one(self, name: str) -> None:
        client = StdioServer(self.servers[name], verbose=self.verbose)
        try:
            client.start()
            listed = client.list_tools()
        except McpError as exc:
            client.close()
            self.errors[name] = str(exc)
            if self.verbose:
                print(f"[mcp] {name} 不可用：{exc}", flush=True)
            return
        self._clients[name] = client
        self._catalog[name] = {str(tool.get("name")): tool for tool in listed
                               if tool.get("name")}

    def close(self) -> None:
        """摘掉所有注册过的工具，再关服务器（顺序反了会让调用悬空）。"""
        for name in sorted(self._registered):
            tool_registry.unregister_tool(name)
        self._registered.clear()
        self._loaded.clear()
        tool_registry.unregister_tool(LOADER_TOOL)
        for client in self._clients.values():
            client.close()
        self._clients.clear()

    # -- 目录 / 加载 ------------------------------------------------------

    def available(self) -> bool:
        return bool(self._clients)

    def connected(self) -> list[str]:
        """已连上的服务器名（排好序，方便打印）。"""
        return sorted(self._clients)

    def bind_session(self, session) -> None:
        self.session = session

    def catalog_text(self, policy, scope=None) -> str:
        """系统提示词末尾的目录；没配置、全挂、或策略不放行时返回空串。"""
        if not self._clients or "mcp" not in policy.permissions():
            return ""
        if scope is not None and not scope.allows(LOADER_TOOL, "mcp"):
            return ""
        listing: dict[str, list[dict]] = {}
        for name, tools in self._catalog.items():
            items = list(tools.values())
            if scope is not None:
                items = [
                    tool for tool in items
                    if scope.allows(namespaced(name, str(tool.get("name") or "")), "mcp")
                ]
            if items:
                listing[name] = items
        return render_catalog(listing, self._loaded)

    def load(self, server: str, names: list[str], *, source: str = "model",
             scope=None) -> str:
        """把一个服务器上的若干工具注册进工具表；重复加载是幂等的。"""
        if server not in self.servers:
            return f"错误：没有这个 MCP 服务器：{server}。可用：{', '.join(sorted(self.servers))}"
        client = self._clients.get(server)
        if client is None:
            return f"错误：服务器 {server} 没有启动：{self.errors.get(server, '未知原因')}"
        known = self._catalog.get(server, {})
        unknown = [name for name in names if name not in known]
        if unknown:
            return (f"错误：{server} 没有这些工具：{', '.join(unknown)}。"
                    f"可用工具：{', '.join(sorted(known))}")
        if scope is not None:
            denied = [
                name for name in dict.fromkeys(names)
                if not scope.allows(namespaced(server, name), "mcp")
            ]
            if denied:
                full = ", ".join(namespaced(server, name) for name in denied)
                return f"错误：这些 MCP 工具不在当前 agent 的工具范围内：{full}"
        fresh = [name for name in dict.fromkeys(names) if namespaced(server, name) not in self._loaded]
        if not fresh:
            return f"这些工具已经加载过了：{', '.join(names)}。可以直接调用，不用再加载。"
        for name in sorted(fresh):
            self._register_tool(server, name, known[name])
        self._emit("mcp_loaded", server=server, tools=sorted(fresh),
                   count=len(fresh), source=source)
        return (f"已加载 {len(fresh)} 个工具："
                f"{', '.join(namespaced(server, name) for name in sorted(fresh))}。"
                "下一轮可以直接调用。")

    def restore(self, events: list[dict]) -> int:
        """按事件日志重放加载动作（resume 用），返回恢复的工具数。"""
        count = 0
        for event in events:
            if event.get("kind") != "mcp_loaded":
                continue
            server = str(event.get("server") or "")
            names = [str(name) for name in event.get("tools") or []]
            if server in self._clients:
                for name in names:
                    if name in self._catalog.get(server, {}):
                        self._register_tool(server, name, self._catalog[server][name])
                        count += 1
        return count

    # -- 调用 -------------------------------------------------------------

    def call(self, name: str, arguments: dict) -> str:
        """转发一次 tools/call；异常一律翻译成模型看得懂的文本。"""
        split = split_namespaced(name)
        if split is None:
            return f"错误：不是 MCP 工具名：{name}"
        server, raw = split
        client = self._clients.get(server)
        if client is None:
            return f"错误：服务器 {server} 不可用：{self.errors.get(server, '没有启动')}"
        try:
            text, is_error = client.call_tool(raw, arguments,
                                              timeout=mcp_config.CALL_TIMEOUT)
        except McpError as exc:
            return f"错误：{exc}" + _server_error_guidance(server, str(exc))
        # 不再自己截断：超长结果由 core/runtime/spill.py 落盘，模型按指针分页读全文
        if is_error:
            payload = text or "服务器返回失败，没有附带信息"
            return "错误：" + payload + _server_error_guidance(server, payload)
        payload = text or "（工具没有返回内容）"
        error_text = _json_error_text(payload)
        if error_text:
            return payload + _server_error_guidance(server, error_text)
        return payload

    # -- 内部 -------------------------------------------------------------

    def _register_loader(self) -> None:
        if LOADER_TOOL in self._registered:
            return
        tool_registry.register_tool(tool_registry.Tool(
            name=LOADER_TOOL, permission="mcp", impl=self._load_from_model,
            spec=loader_spec(sorted(self._clients)),
            dependencies=("scope",),
        ))
        self._registered.add(LOADER_TOOL)

    def _load_from_model(self, _policy, *, server: str, tools: list[str],
                         scope=None) -> str:
        """loader 的实现：模型传的是原始工具名列表。"""
        return self.load(server, list(tools), scope=scope)

    def _register_tool(self, server: str, raw_name: str, raw: dict) -> None:
        full = namespaced(server, raw_name)
        if full in self._registered:
            return
        tool_registry.register_tool(tool_registry.Tool(
            name=full, permission="mcp", impl=self._caller(full),
            spec=tool_spec(server, raw),
        ))
        self._registered.add(full)
        self._loaded.add(full)

    def _caller(self, full: str):
        """闭包：把 policy 参数吃掉，其余参数原样转给服务器。"""
        def impl(_policy, **arguments) -> str:
            return self.call(full, arguments)
        impl.__name__ = full.replace("__", "_")
        return impl

    def _emit(self, kind: str, **fields) -> None:
        if self.session is not None:
            self.session.event(kind, **fields)

