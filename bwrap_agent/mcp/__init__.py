"""外部 MCP 服务器接入：目录常驻、schema 按需加载。

    mcp/config.py   mcp.json → ServerConfig（怎么把服务器拉起来）
    mcp/client.py   stdio 上的 JSON-RPC（initialize / tools/list / tools/call）
    mcp/catalog.py  名字映射、schema 转换、目录文本
    mcp/runtime.py  串联：启动服务器、注册 loader、加载工具、转发调用

「按需加载」的代价与约束见 README「MCP 工具」一节：加载会改变工具数组，
等价于换一次 prompt 前缀；所以只允许追加、不许卸载，且一次批量加载。
"""

from .config import ServerConfig, load_servers
from .runtime import McpRuntime

__all__ = ["McpRuntime", "ServerConfig", "load_servers"]
