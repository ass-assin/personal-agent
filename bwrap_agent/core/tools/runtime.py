"""工具运行时依赖容器与依赖解析。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from ... import skills as skills_mod
from ..runtime import jobs as jobs_mod
from ..interaction.ask_user import AskUserHandler, prompt_user
from ..isolation.policy import Policy

if TYPE_CHECKING:
    # registry 依赖本模块的 TOOL_DEPENDENCIES，运行时导入会成环
    from .registry import Tool, ToolScope
    from ..runtime.runtime import AgentRuntime


@dataclass(frozen=True)
class ToolRuntime:
    """一轮执行期间提供给工具的运行时对象。

    `ask_handler` 的语义：
      * 不传 / 默认 `prompt_user`：允许回退到终端提问（非 tty 时返回 unavailable）；
      * 显式传 `None`：强制禁用提问，工具直接返回 unavailable，不会碰 stdin。
    """

    state: dict | None = None
    jobs: jobs_mod.JobRegistry | None = None
    skills: skills_mod.SkillRegistry | None = None
    scope: "ToolScope | None" = None
    ask_handler: AskUserHandler | None = prompt_user
    agents: "AgentRuntime | None" = None
    agent_id: str | None = None
    output_capture: dict | None = None
    session: object | None = None
    scheduler: object | None = None


def _resolve_state_dependency(runtime: ToolRuntime,
                              policy: Policy) -> tuple[object, str]:
    """本轮会话的可变状态字典，目前只由 `todo_write` 使用。

    `todo_write` 不能返回结构化数据（工具实现必须返回 str），只能把清单写进
    这个 dict；宿主持有同一份引用（`TurnRunner.todos`），跑完一批调用后从这里
    读回来注入上下文。缺省给空 dict 而不报错：状态丢失不影响正确性。
    """
    return (runtime.state if runtime.state is not None else {}), ""


def _resolve_jobs_dependency(runtime: ToolRuntime,
                             policy: Policy) -> tuple[object, str]:
    if runtime.jobs is None:
        # 没有任务表就不许起后台进程：否则没人 close()，孤儿进程会留下来
        return None, "错误：后台任务只在 agent 的一轮里可用（这里没有任务表）"
    return runtime.jobs, ""


def _resolve_shell_jobs_dependency(runtime: ToolRuntime,
                                   policy: Policy) -> tuple[object, str]:
    """run_shell 的可选任务表：没有任务表时退回同步超时行为。"""
    return runtime.jobs, ""


def _resolve_session_env_dependency(runtime: ToolRuntime,
                                    policy: Policy) -> tuple[object, str]:
    """给 shell 注入当前会话日志路径，供任务收口时汇总消耗台账。"""
    session = runtime.session
    log = getattr(session, "log", None) if session is not None else None
    path = getattr(log, "path", None) if log is not None else None
    if not path:
        return {}, ""
    try:
        path = str(Path(path).expanduser().resolve())
    except OSError:
        path = str(path)
    return {"BWRAP_SESSION_LOG": path}, ""


def _resolve_skills_dependency(runtime: ToolRuntime,
                               policy: Policy) -> tuple[object, str]:
    return (runtime.skills if runtime.skills is not None
            else skills_mod.SkillRegistry(policy)), ""


def _resolve_ask_handler_dependency(runtime: ToolRuntime,
                                    policy: Policy) -> tuple[object, str]:
    # None 是显式禁用（由 ask_user 实现转成 unavailable），不再回退到终端。
    return runtime.ask_handler, ""


def _resolve_scope_dependency(runtime: ToolRuntime,
                             policy: Policy) -> tuple[object, str]:
    """当前 agent 的 ToolScope；None 表示未启用名称级过滤。"""
    return runtime.scope, ""


def _resolve_agents_dependency(runtime: ToolRuntime,
                               policy: Policy) -> tuple[object, str]:
    if runtime.agents is None:
        return None, "错误：子 agent 工具只在 AgentRuntime 运行时中可用（这里没有 agent 运行时）"
    return runtime.agents, ""


def _resolve_agent_id_dependency(runtime: ToolRuntime,
                                 policy: Policy) -> tuple[object, str]:
    if not isinstance(runtime.agent_id, str) or not runtime.agent_id.strip():
        return None, "错误：当前调用没有 agent 身份，不能使用子 agent 工具"
    return runtime.agent_id, ""


def _resolve_output_capture_dependency(runtime: ToolRuntime,
                                       policy: Policy) -> tuple[object, str]:
    """当前 turn 的结构化输出捕获槽；None 表示没有配置 output_schema。"""
    return runtime.output_capture, ""


def _resolve_session_dependency(runtime: ToolRuntime,
                                policy: Policy) -> tuple[object, str]:
    """当前会话对象（目标工具用）；没有会话时明确报错。"""
    if runtime.session is None:
        return None, "错误：会话状态工具只在有会话运行时可用（这里没有会话）"
    return runtime.session, ""


def _resolve_scheduler_dependency(runtime: ToolRuntime,
                                  policy: Policy) -> tuple[object, str]:
    """定时任务存储；缺省按当前日志目录现场构造（轻量、可重建）。"""
    if runtime.scheduler is not None:
        return runtime.scheduler, ""
    from ...scheduler.store import SchedulerStore

    return SchedulerStore(), ""


# 依赖名 → 解析器。工具在 Tool.dependencies 里声明名字，执行时按声明顺序
# 解析成关键字参数注入给 impl，所以「名字」同时就是 impl 的形参名。
#
# 每个依赖的缺省行为各不相同，取决于「缺了会不会出事」：
#   state        → 用哪个工具：todo_write。缺省给空 dict（待办只是本轮内存状态，
#                  写丢了不影响正确性，测试里直接调 run_tool 也能跑）。
#   jobs         → 用哪个工具：job_start / job_poll / job_kill。缺省必须报错，
#                  没有任务表就没人 close()，后台进程会变孤儿。
#   skills       → 用哪个工具：skill。缺省就地新建一个 SkillRegistry（无状态，可重建）。
#   ask_handler  → 用哪个工具：ask_user。None 是显式禁用提问，不能回退到终端。
_DEPENDENCY_RESOLVERS: dict[
    str, Callable[[ToolRuntime, Policy], tuple[object, str]]
] = {
    "state": _resolve_state_dependency,
    "jobs": _resolve_jobs_dependency,
    "shell_jobs": _resolve_shell_jobs_dependency,
    "session_env": _resolve_session_env_dependency,
    "skills": _resolve_skills_dependency,
    "ask_handler": _resolve_ask_handler_dependency,
    "scope": _resolve_scope_dependency,
    "agents": _resolve_agents_dependency,
    "agent_id": _resolve_agent_id_dependency,
    "_bwrap_output_capture": _resolve_output_capture_dependency,
    "session": _resolve_session_dependency,
    "scheduler": _resolve_scheduler_dependency,
}

# 工具实现可声明的运行时依赖（值名即注入时的关键字参数名）
TOOL_DEPENDENCIES = tuple(_DEPENDENCY_RESOLVERS)


def _resolve_tool_dependencies(tool: Tool, *, policy: Policy,
                               runtime: ToolRuntime) -> tuple[dict, str]:
    """把工具声明的依赖解析成 impl 的关键字参数；返回 (injected, error)。"""
    injected: dict = {}
    for dependency in tool.dependencies:
        resolver = _DEPENDENCY_RESOLVERS.get(dependency)
        if resolver is None:
            return {}, f"错误：工具 {tool.name} 声明了未知依赖：{dependency}"
        value, error = resolver(runtime, policy)
        if error:
            return {}, error
        injected[dependency] = value
    return injected, ""
