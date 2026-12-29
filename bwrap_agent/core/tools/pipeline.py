"""工具执行的洋葱模型中间件与统一入口。"""

from __future__ import annotations

from dataclasses import replace
from typing import Callable

from ..isolation import escalation
from ..runtime import spill
from ..isolation.policy import Policy
from ..runtime.tool_pipeline import (
    ARGUMENT_ERROR_METADATA, ToolCall, ToolPipeline, ToolResult, ToolText,
)
from .authorization import _authorize_tool_call
from .registry import TOOL_REGISTRY
from .runtime import ToolRuntime, _resolve_tool_dependencies
from .validation import _schema_error_text

class ValidateToolMiddleware:
    """参数与工具声明校验。"""

    name = "schema"

    def __call__(self, call: ToolCall,
                 next: Callable[[ToolCall], ToolResult]) -> ToolResult:
        tool = call.tool or TOOL_REGISTRY.get(call.name)
        if tool is None:
            return ToolResult(f"错误：未知工具 {call.name}")
        updated = call if call.tool is tool else replace(call, tool=tool)
        if (error := _schema_error_text(tool, call.args)):
            return ToolResult(error, {ARGUMENT_ERROR_METADATA: True})
        return next(updated)


class AuthorizeToolMiddleware:
    """权限检查与逐次升权审批。"""

    name = "authorize"

    def __call__(self, call: ToolCall,
                 next: Callable[[ToolCall], ToolResult]) -> ToolResult:
        tool = call.tool or TOOL_REGISTRY.get(call.name)
        if tool is None:
            return ToolResult(f"错误：未知工具 {call.name}")
        try:
            decision = _authorize_tool_call(
                call.name, call.args, call.policy,
                call.requested, call.justification, call.approve,
                scope=call.scope, runtime=call.runtime)
        except (KeyError, ValueError) as exc:  # 防线：校验与判定不同步时也不许放行
            return ToolResult(
                f"错误：参数不合法：{exc}",
                {ARGUMENT_ERROR_METADATA: True},
            )
        if decision.policy is None:
            return ToolResult(decision.refusal)
        return next(replace(
            call,
            tool=tool,
            policy=decision.policy,
            prefix=call.prefix + decision.prefix,
        ))


class SpillToolResultMiddleware:
    """统一处理工具结果过长时的落盘兜底。"""

    name = "spill"

    def __call__(self, call: ToolCall,
                 next: Callable[[ToolCall], ToolResult]) -> ToolResult:
        result = next(call)
        # skill 正文是 agent 下一步要执行的指令，必须完整进入上下文；
        # 正常 spill 会把它换成「头 + 指针 + 尾」，模型看不到中间规则。
        if call.name == "skill":
            return result
        return replace(
            result,
            text=spill.render(result.text, kind="tool", note=call.name),
        )


def _execute_tool_call(call: ToolCall) -> ToolResult:
    """执行器：解析声明依赖，调用工具实现并拼上升权提示。"""
    tool = call.tool or TOOL_REGISTRY.get(call.name)
    if tool is None:
        return ToolResult(f"错误：未知工具 {call.name}")
    injected, missing_error = _resolve_tool_dependencies(
        tool, policy=call.policy, runtime=call.runtime)
    if missing_error:
        return ToolResult(missing_error)
    text = call.prefix + _call_implementation(
        tool.impl, call.policy, call.args, tool_name=call.name, **injected)
    return ToolResult(text)


def build_tool_pipeline() -> ToolPipeline:
    """构建默认工具流水线：校验 → 授权 → 结果净化 → 执行。"""
    return ToolPipeline(
        executor=_execute_tool_call,
        middlewares=(
            ValidateToolMiddleware(),
            AuthorizeToolMiddleware(),
            SpillToolResultMiddleware(),
        ),
    )


TOOL_PIPELINE = build_tool_pipeline()


def run_tool(
    name: str,
    args: dict,
    policy: Policy,
    *,
    approve: Callable[[escalation.EscalationRequest], bool] = escalation.ask_for_approval,
    runtime: ToolRuntime | None = None,
    pipeline: ToolPipeline | None = None,
    scope=None,
) -> str:
    """执行一次工具调用，返回给模型看的文本。永不抛异常。

    运行时依赖统一通过 `runtime=ToolRuntime(...)` 传入；不传等价于默认运行时
    （`ask_handler` 默认 `prompt_user`，显式传 `None` 才禁用提问）。
    """
    runtime = runtime if runtime is not None else ToolRuntime()
    tool = TOOL_REGISTRY.get(name)

    args = dict(args or {})
    # 升权字段不是工具参数，取出后从参数里删掉
    requested = args.pop("sandbox_permissions", None)
    justification = args.pop("justification", None)
    call = ToolCall(
        name=name,
        args=args,
        policy=policy,
        runtime=runtime,
        approve=approve,
        tool=tool,
        requested=requested,
        justification=justification,
        scope=scope,
    )
    active_pipeline = pipeline if pipeline is not None else TOOL_PIPELINE
    result = active_pipeline.run(call)
    return ToolText(result.text, result.metadata)


def _call_implementation(impl: Callable, policy: Policy, args: dict, *,
                         tool_name: str = "", **injected) -> str:
    """执行工具实现；任何异常都变成文本回给模型，不打断 agent 循环。"""
    try:
        result = impl(policy, **injected, **args)
    except Exception as exc:
        return f"错误：工具内部异常：{type(exc).__name__}: {exc}"
    if not isinstance(result, str):
        name = tool_name or getattr(impl, "__name__", "?")
        return (f"错误：工具 {name} 的实现返回了 {type(result).__name__}，"
                "必须返回字符串")
    return result
