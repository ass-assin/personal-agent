"""工具声明、签名校验与动态注册表。"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Callable

from .file_tools import edit_file, glob, grep, read_file, write_file
from .agent_tools import (
    dispose_agent, interrupt_agent, list_agents, send_message, spawn_agent,
    structured_output, wait_agent,
)
from .job_tools import job_kill, job_poll, job_start
from .schedule_tools import (
    schedule_create, schedule_edit, schedule_list, schedule_view,
)
from ..isolation.policy import MODE_PERMISSIONS, Mode, Policy
from .runtime import TOOL_DEPENDENCIES
from .session_tools import ask_user, memory_add, skill_load, todo_write
from .shell_tools import run_shell
from .specs import _SPECS_BY_NAME, guidance_of, model_spec
from .web_tools import web_fetch, web_search


@dataclass(frozen=True)
class ToolScope:
    """一个 agent 可见且可调用的工具范围。

    `permission_mode` 决定权限档（read/write/exec/net/mcp），
    `allowed_names` 是额外的固定工具名白名单；None 表示该权限档下的全部工具。
    这是工具可见性和名称级授权的唯一来源，子 agent 创建时固定下来，不能靠
    单次升权或动态注册扩大。
    """

    permission_mode: Mode = "workspace-write"
    allowed_names: frozenset[str] | None = None

    def __post_init__(self) -> None:
        if self.permission_mode not in MODE_PERMISSIONS:
            raise ValueError(
                f"未知的工具权限模式：{self.permission_mode}；"
                f"可用模式：{', '.join(MODE_PERMISSIONS)}")
        if self.allowed_names is not None:
            names = frozenset(self.allowed_names)
            if any(not isinstance(name, str) for name in names):
                raise TypeError("ToolScope.allowed_names 只能包含字符串")
            object.__setattr__(self, "allowed_names", names)

    @classmethod
    def from_policy(cls, policy: Policy, *,
                    allowed_names: frozenset[str] | None = None) -> "ToolScope":
        return cls(permission_mode=policy.mode, allowed_names=allowed_names)

    def permits_name(self, name: str) -> bool:
        """工具名是否在固定白名单内；None 表示不按名称额外限制。"""
        return self.allowed_names is None or name in self.allowed_names

    def allows(self, name: str, permission: str, *,
               mode: Mode | None = None) -> bool:
        """名称与权限档都允许才返回 True。"""
        if not self.permits_name(name):
            return False
        return permission in MODE_PERMISSIONS[mode or self.permission_mode]


@dataclass(frozen=True)
class Tool:
    """一个工具的全部声明。

    并发默认**关着**：`concurrency_safe()` 返回 False，模型一次发多个调用时
    它就是一段屏障（前一段先落地、它单独跑、然后才继续）。忘记声明只会让
    工具变慢，不会让它和别的调用抢同一个文件——fail-closed 是默认值。
    """

    name: str
    permission: str
    impl: Callable[..., str]
    spec: dict
    # 实现需要的运行时依赖名；按声明顺序以关键字参数注入：
    #     impl(policy, **{dep: value for dep in dependencies}, **args)
    # 可选值见 TOOL_DEPENDENCIES；不声明就只接收 policy + 模型参数。
    dependencies: tuple[str, ...] = ()
    # 仅根 agent 可见且可调用（例如会话级定时任务管理）。子 agent 的
    # ToolScope 可以从父级继承，但这类工具仍按 agent 身份单独过滤。
    root_only: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.dependencies, tuple):
            raise TypeError(
                f"工具 {self.name} 的 dependencies 必须是 tuple，"
                f"收到 {type(self.dependencies).__name__}")
        if any(not isinstance(dep, str) for dep in self.dependencies):
            raise TypeError(
                f"工具 {self.name} 的 dependencies 只能包含字符串")
        duplicates = []
        for dependency in self.dependencies:
            if self.dependencies.count(dependency) > 1 and dependency not in duplicates:
                duplicates.append(dependency)
        if duplicates:
            raise ValueError(
                f"工具 {self.name} 声明了重复依赖：{', '.join(duplicates)}")
        unknown = [dep for dep in self.dependencies
                   if dep not in TOOL_DEPENDENCIES]
        if unknown:
            raise ValueError(
                f"工具 {self.name} 声明了未知依赖：{', '.join(unknown)}；"
                f"可用依赖：{', '.join(TOOL_DEPENDENCIES)}")
        self._validate_signature()

    def _validate_signature(self) -> None:
        """在注册时尽早发现实现签名与声明不一致。

        只检查 policy、声明的依赖和 schema 的必填参数：可选参数可能由实现
        自己忽略，调用时再由 `_signature_error_text()` 兜底。
        """
        try:
            signature = inspect.signature(self.impl)
        except (TypeError, ValueError):
            return
        parameters = self.spec.get("function", {}).get("parameters", {})
        if not isinstance(parameters, dict):
            parameters = {}
        required = parameters.get("required", ())
        if not isinstance(required, (list, tuple)):
            required = ()
        probe = {dependency: None for dependency in self.dependencies}
        probe.update({name: None for name in required
                      if isinstance(name, str)})
        try:
            signature.bind(None, **probe)
        except TypeError as exc:
            raise ValueError(
                f"工具 {self.name} 的实现签名与声明不匹配：{exc}") from exc

    def concurrency_safe(self, args: dict) -> bool:
        """这个工具 + 这组参数能否与相邻调用同时跑。默认：不能。"""
        return False

    @property
    def guidance(self) -> str:
        """工具定义自带的跨工具使用要点；空串表示没有额外说明。"""
        return guidance_of(self.spec)


class ReadOnlyTool(Tool):
    """只读、无副作用（对应 DSH 的 `isConcurrencySafe: () => true`）。

    「声明可以」只是允许，真正并发还要过 `may_run_concurrently()` 的策略与升权检查：
    只读也可能被 fence 拒，而被拒的调用要去问真人，问人必须独占终端。
    """

    def concurrency_safe(self, args: dict) -> bool:
        return True


def _register_tool(cls: type[Tool], name: str, permission: str,
          impl: Callable[..., str], *,
          dependencies: tuple[str, ...] = (),
          root_only: bool = False) -> Tool:
    """按名字取 schema 合同，声明里只写「类别 + 权限 + 实现 + 依赖」。"""
    return cls(name, permission, impl, _SPECS_BY_NAME[name],
               dependencies=dependencies, root_only=root_only)


TOOL_REGISTRY: dict[str, Tool] = {tool.name: tool for tool in (
    _register_tool(ReadOnlyTool, "read_file", "read", read_file),
    _register_tool(ReadOnlyTool, "glob", "read", glob),
    _register_tool(ReadOnlyTool, "grep", "read", grep),
    _register_tool(Tool, "write_file", "write", write_file),
    _register_tool(Tool, "edit_file", "write", edit_file),
    _register_tool(Tool, "run_shell", "exec", run_shell,
                   dependencies=("shell_jobs", "session_env")),
    _register_tool(ReadOnlyTool, "web_search", "net", web_search),
    _register_tool(ReadOnlyTool, "web_fetch", "net", web_fetch),
    _register_tool(Tool, "memory_add", "write", memory_add),
    _register_tool(ReadOnlyTool, "skill", "read", skill_load,
                   dependencies=("skills",)),
    # 待办是会话状态，不是文件写入：放在 read 档，read-only 模式也能用
    _register_tool(Tool, "todo_write", "read", todo_write,
                   dependencies=("state",)),
    # 定时任务属于会话/调度状态，不是文件写入；read-only 也能管理。
    _register_tool(Tool, "schedule_create", "read", schedule_create,
                   dependencies=("scheduler", "session"), root_only=True),
    _register_tool(ReadOnlyTool, "schedule_list", "read", schedule_list,
                   dependencies=("scheduler",), root_only=True),
    _register_tool(ReadOnlyTool, "schedule_view", "read", schedule_view,
                   dependencies=("scheduler",), root_only=True),
    _register_tool(Tool, "schedule_edit", "read", schedule_edit,
                   dependencies=("scheduler", "session"), root_only=True),
    # 提问要独占终端（非并发）：注册成普通 Tool，权限放 read 让 read-only 也能问
    _register_tool(Tool, "ask_user", "read", ask_user,
                   dependencies=("ask_handler",)),
    _register_tool(Tool, "job_start", "exec", job_start,
                   dependencies=("jobs",)),
    _register_tool(Tool, "job_poll", "exec", job_poll,
                   dependencies=("jobs",)),
    _register_tool(Tool, "job_kill", "exec", job_kill,
                   dependencies=("jobs",)),
    _register_tool(Tool, "spawn_agent", "read", spawn_agent,
                   dependencies=("agents", "agent_id", "scope")),
    _register_tool(Tool, "send_message", "read", send_message,
                   dependencies=("agents", "agent_id")),
    _register_tool(Tool, "wait_agent", "read", wait_agent,
                   dependencies=("agents", "agent_id")),
    _register_tool(Tool, "list_agents", "read", list_agents,
                   dependencies=("agents", "agent_id")),
    _register_tool(Tool, "interrupt_agent", "read", interrupt_agent,
                   dependencies=("agents", "agent_id")),
    _register_tool(Tool, "dispose_agent", "read", dispose_agent,
                   dependencies=("agents", "agent_id")),
    _register_tool(Tool, "structured_output", "read", structured_output,
                   dependencies=("_bwrap_output_capture",)),
)}

# 派生视图：给模型看的 schema 清单、权限位表（两者都由 TOOL_REGISTRY 决定）
TOOL_SPECS: list[dict] = [tool.spec for tool in TOOL_REGISTRY.values()]
TOOL_PERMISSIONS: dict[str, str] = {name: tool.permission for name, tool in TOOL_REGISTRY.items()}


def register_tool(tool: Tool) -> None:
    """动态注册一个工具（MCP 用）。新工具追加在末尾：顺序稳定，前缀才好复用。"""
    TOOL_REGISTRY[tool.name] = tool
    TOOL_PERMISSIONS[tool.name] = tool.permission
    if all(s["function"]["name"] != tool.name for s in TOOL_SPECS):
        TOOL_SPECS.append(tool.spec)


def unregister_tool(name: str) -> None:
    """摘掉一个动态工具；不存在的名字当作成功（close 可能被调用两次）。"""
    TOOL_REGISTRY.pop(name, None)
    TOOL_PERMISSIONS.pop(name, None)
    TOOL_SPECS[:] = [s for s in TOOL_SPECS if s["function"]["name"] != name]


def specs_for_granted(granted: frozenset[str]) -> list[dict]:
    """只把已授予权限的工具暴露给模型（未授予的连 schema 都不给）。"""
    return [model_spec(s) for s in TOOL_SPECS
            if TOOL_PERMISSIONS[s["function"]["name"]] in granted]


def _visible_specs(scope: ToolScope, *, is_root: bool = True) -> list[dict]:
    """按 ToolScope 返回可见工具的原始定义（含 prompt 元数据，保持注册顺序）。

    这是 scope 可见性的**唯一判定点**：模型 schema 和工具 guidance 都从这里
    取，避免权限档/白名单规则变化时两处逻辑漂移。
    """
    specs: list[dict] = []
    for spec in TOOL_SPECS:
        name = spec["function"]["name"]
        permission = TOOL_PERMISSIONS.get(name)
        tool = TOOL_REGISTRY.get(name)
        if tool is not None and tool.root_only and not is_root:
            continue
        if permission is not None and scope.allows(name, permission):
            specs.append(spec)
    return specs


def specs_for_scope(scope: ToolScope, *, is_root: bool = True) -> list[dict]:
    """按一个 agent 的 ToolScope 过滤暴露给模型的工具 schema（保持注册顺序）。"""
    return [model_spec(spec) for spec in _visible_specs(scope, is_root=is_root)]


def guidance_for_scope(scope: ToolScope, *, is_root: bool = True) -> list[str]:
    """当前 scope 可见工具自带的使用要点（保持注册顺序、去重）。

    与 ``specs_for_scope`` 共享 ``_visible_specs`` 的可见性判定：工具被权限档、
    白名单排除或动态卸载后，它的 guidance 也不会再进 prompt。
    """
    lines: list[str] = []
    for spec in _visible_specs(scope, is_root=is_root):
        text = guidance_of(spec)
        if text and text not in lines:
            lines.append(text)
    return lines


__all__ = [
    "Tool", "ReadOnlyTool", "ToolScope", "TOOL_REGISTRY", "TOOL_SPECS",
    "TOOL_PERMISSIONS", "register_tool", "unregister_tool",
    "specs_for_granted", "specs_for_scope", "guidance_for_scope",
]
