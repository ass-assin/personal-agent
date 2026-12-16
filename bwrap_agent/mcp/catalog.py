"""工具名映射、schema 转换、目录文本。

命名沿用 DSH 的规则：`mcp__<服务器名>__<原始工具名>`，例如 `mcp__ssh__ssh_execute`。
前缀是稳定契约：模型在目录里看到的名字，就是加载后工具列表里的名字，不需要
「换名字」这一步 —— 加载只是把 schema 从提示词外搬进工具数组。
"""

from __future__ import annotations

import re

LOADER_TOOL = "mcp_load_tools"
NAMESPACE = "mcp__"
MAX_DESCRIPTION = 900
MAX_CATALOG_LINE = 220


def namespaced(server: str, tool: str) -> str:
    return f"{NAMESPACE}{server}__{tool}"


def split_namespaced(name: str) -> tuple[str, str] | None:
    """`mcp__ssh__ssh_execute` → ("ssh", "ssh_execute")；不是 MCP 名字返回 None。"""
    if not name.startswith(NAMESPACE):
        return None
    server, _, tool = name[len(NAMESPACE):].partition("__")
    if not server or not tool:
        return None
    return server, tool


def tool_spec(server: str, raw: dict) -> dict:
    """MCP 的 tools/list 条目 → 本项目的 OpenAI 风格 function schema。"""
    schema = raw.get("inputSchema")
    if not isinstance(schema, dict) or schema.get("type") != "object":
        schema = {"type": "object", "properties": {}}
    schema = {key: schema[key] for key in ("type", "properties", "required")
              if key in schema}
    schema.setdefault("properties", {})
    return {
        "type": "function",
        "function": {
            "name": namespaced(server, str(raw.get("name") or "")),
            "description": _description(raw.get("description"), MAX_DESCRIPTION),
            "parameters": schema,
        },
    }


def loader_spec(servers: list[str]) -> dict:
    """loader 自己的 schema：server 用 enum 收窄，防止模型瞎编名字。"""
    return {
        "type": "function",
        "function": {
            "name": LOADER_TOOL,
            "description": (
                "加载远程 MCP 服务器的工具。先加载、再调用："
                "加载后这些工具会出现在工具列表里（名字形如 mcp__<服务器>__<工具>），"
                "下一轮直接调用即可。一次尽量把本轮要用的都加载上，不要逐个试探。"
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "server": {"type": "string", "enum": sorted(servers)},
                    "tools": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1, "maxLength": 64},
                        "minItems": 1,
                    },
                },
                "required": ["server", "tools"],
            },
        },
    }


def render_catalog(servers: dict[str, list[dict]], loaded: set[str]) -> str:
    """目录文本：服务器 → 工具名 → 参数 → 一句描述。

    `loaded` 只用来标注「已加载」（提示模型不要重复加载），不改变目录本身，
    这样同一轮里目录文本稳定，不会因为加载动作抖动。
    """
    if not servers:
        return ""
    lines = ["## 远程 MCP 工具（按需加载）",
             f"以下工具不在你的工具列表里。需要时先调用 `{LOADER_TOOL}`：",
             f'  {{"server": "ssh", "tools": ["ssh_execute"]}}',
             "加载后它们以 `mcp__<服务器>__<工具>` 出现在工具列表里，下一轮可直接调用。",
             "一次把要用的都加载上；加载过的不用再加载。",
             "这些工具运行在宿主侧，不依赖沙箱内是否有同名命令；"
             "若工具报认证/网络错误，按错误提示报告或处理，不要改去安装 CLI。", ""]
    for server in sorted(servers):
        tools = servers[server]
        mark = "（已加载）" if tools and all(namespaced(server, str(t.get("name")))
                                            in loaded for t in tools) else ""
        lines.append(f"服务器 {server}（{len(tools)} 个工具）{mark}：")
        for tool in tools:
            lines.append(_catalog_line(server, tool))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _catalog_line(server: str, tool: dict) -> str:
    """一行一个工具：名字(必填参数, 可选参数…) — 描述第一句。"""
    name = str(tool.get("name") or "?")
    schema = tool.get("inputSchema") if isinstance(tool.get("inputSchema"), dict) else {}
    properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    required = [str(item) for item in schema.get("required") or [] if isinstance(item, str)]
    optional = [key for key in properties if key not in required]
    params = [f"{key}*" for key in required] + optional[:6]
    signature = ", ".join(params)
    description = _first_sentence(tool.get("description"))
    line = f"- {name}({signature})"
    if description:
        line += f" — {description}"
    return line[:MAX_CATALOG_LINE]


def _first_sentence(value: object) -> str:
    """目录用的一句话：先去 docstring 的 Args 段，再取第一句。"""
    text = _description(value, MAX_CATALOG_LINE)
    for sep in ("。", ". "):
        if sep in text:
            text = text.split(sep, 1)[0]
    return text.strip()


_DOCSTRING_TAIL = re.compile(r"\n\s*(?:Args|Arguments|Parameters|Returns|Raises)\s*:")


def _description(value: object, limit: int) -> str:
    """工具描述：去掉 docstring 里的 Args/Returns 段（参数在 schema 里已有），再压成一行。"""
    text = _DOCSTRING_TAIL.split(str(value or ""), maxsplit=1)[0]
    return _one_line(text, limit)


def _one_line(value: object, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"
