"""模型侧子 agent 管理工具：spawn/send/wait/list/interrupt。"""

from __future__ import annotations

import copy
import dataclasses
import json
import math
from typing import TYPE_CHECKING

from ..interaction import inbox as inbox_mod
from ..isolation import policy as policy_mod
from ..runtime import schema

if TYPE_CHECKING:
    from ..runtime.runtime import AgentHandle, AgentRuntime


def _agent_context(agents: "AgentRuntime | None", agent_id: object
                   ) -> tuple["AgentHandle | None", str]:
    # 拿到agent_id对应的handle
    if agents is None:
        return None, "错误：子 agent 工具只在 AgentRuntime 运行时中可用（这里没有 agent 运行时）"
    if not isinstance(agent_id, str) or not agent_id.strip():
        return None, "错误：当前调用没有 agent 身份，不能使用子 agent 工具"
    try:
        return agents.require(agent_id), ""
    except KeyError:
        return None, f"错误：当前 agent {agent_id} 不在运行时中"


def _resolve_target(agents: "AgentRuntime", current: "AgentHandle",
                    target: object) -> tuple["AgentHandle | None", str]:
    # 找到target agent的handle
    text = str(target or "").strip()
    if not text:
        return None, "错误：target 必须是非空的 agent_id 或 name"
    handle = agents.get(text)
    if handle is None:
        matches = [item for item in agents.list() if item.name == text]
        if len(matches) == 1:
            handle = matches[0]
        elif len(matches) > 1:
            ids = ", ".join(item.agent_id for item in matches)
            return None, f"错误：存在多个名为 {text!r} 的 agent，请改用 agent_id（{ids}）"
    if handle is None:
        try:
            handle = agents.resume_persisted_child(current, text)
        except Exception as exc:
            return None, f"错误：无法恢复子 agent {text!r}：{exc}"
    if handle is None:
        existing = ", ".join(item.agent_id for item in agents.list()) or "无"
        return None, f"错误：未知 agent {text!r}（现有：{existing}）"
    if handle.agent_id == current.agent_id:
        return None, f"错误：target 不能是当前 agent 自己（{current.agent_id}）"
    return handle, ""


def _normalize_spawn_arguments(
        *, prompt: object, name: object, preset: object, role: object,
        model: object, base_url: object, temperature: object,
        max_output_tokens: object, allowed_tools: object,
        permission_mode: object, max_steps: object,
        max_seconds: object, output_schema: object) -> tuple[dict | None, str]:
    """校验并归一化 spawn_agent 参数，返回 (参数, 错误信息)。"""
    if not isinstance(prompt, str) or not prompt.strip():
        return None, "错误：prompt 必须是非空字符串"
    if name is not None and not isinstance(name, str):
        return None, "错误：name 必须是字符串"
    label = (name or "").strip() or "worker"
    if len(label) > 64:
        return None, "错误：name 不能超过 64 个字符"
    for field_name, value in (("preset", preset), ("role", role)):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            return None, f"错误：{field_name} 必须是非空字符串"
    if preset is not None:
        preset = preset.strip()
    if role is not None:
        role = role.strip()
    for field_name, value in (("model", model), ("base_url", base_url)):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            return None, f"错误：{field_name} 必须是非空字符串"
    if temperature is not None:
        if (not isinstance(temperature, (int, float))
                or isinstance(temperature, bool)):
            return None, "错误：temperature 必须是数字"
        if not math.isfinite(float(temperature)):
            return None, "错误：temperature 必须是有限数字"
        temperature = float(temperature)
    if max_output_tokens is not None:
        if (not isinstance(max_output_tokens, int)
                or isinstance(max_output_tokens, bool)
                or max_output_tokens <= 0):
            return None, "错误：max_output_tokens 必须是正整数"
    if allowed_tools is not None:
        if (not isinstance(allowed_tools, (list, tuple))
                or any(not isinstance(item, str) or not item.strip()
                       for item in allowed_tools)):
            return None, "错误：allowed_tools 必须是工具名（非空字符串）数组"
        allowed_tools = list(allowed_tools)
    if (permission_mode is not None
            and permission_mode not in policy_mod.MODES):
        return None, (
            f"错误：permission_mode 可选值：{', '.join(policy_mod.MODES)}")
    if max_steps is not None:
        if (not isinstance(max_steps, int) or isinstance(max_steps, bool)
                or max_steps < 0):
            return None, "错误：max_steps 必须是非负整数（0 表示不限制）"
    if max_seconds is not None:
        if (not isinstance(max_seconds, (int, float))
                or isinstance(max_seconds, bool)):
            return None, "错误：max_seconds 必须是非负数（0 表示不限制）"
        seconds = float(max_seconds)
        if not math.isfinite(seconds) or seconds < 0:
            return None, "错误：max_seconds 必须是非负数（0 表示不限制）"
        max_seconds = seconds
    if output_schema is not None:
        try:
            json.dumps(output_schema, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            return None, "错误：output_schema 必须可以 JSON 序列化"
        try:
            schema.validate_output_schema(output_schema)
        except ValueError as exc:
            return None, f"错误：{exc}"
    return {
        "label": label,
        "preset": preset,
        "role": role,
        "model": model,
        "base_url": base_url,
        "temperature": temperature,
        "max_output_tokens": max_output_tokens,
        "allowed_tools": allowed_tools,
        "permission_mode": permission_mode,
        "max_steps": max_steps,
        "max_seconds": max_seconds,
        "output_schema": output_schema,
    }, ""


def _build_child_tool_scope(
        policy: "policy_mod.Policy", parent_desc,
        scope, permission_mode: str | None,
        allowed_tools: list[str] | None):
    """根据父 agent 作用域与请求参数构建子 agent 工具作用域。"""
    from . import registry as registry_mod

    parent_scope = scope if scope is not None else parent_desc.tool_scope
    target_mode = (permission_mode if permission_mode is not None
                   else (parent_scope.permission_mode
                         if parent_scope is not None else policy.mode))
    if policy_mod.MODES.index(target_mode) > policy_mod.MODES.index(policy.mode):
        return None, (f"错误：子 agent 权限 {target_mode} 不能宽于当前策略 "
                      f"{policy.mode}")
    parent_allowed = None
    if parent_scope is not None:
        if (policy_mod.MODES.index(target_mode)
                > policy_mod.MODES.index(parent_scope.permission_mode)):
            return None, (f"错误：子 agent 工具权限 {target_mode} 不能宽于父 agent "
                          f"{parent_scope.permission_mode}")
        parent_allowed = parent_scope.allowed_names
    if allowed_tools is not None:
        target_allowed = frozenset(item.strip() for item in allowed_tools)
        if parent_allowed is not None:
            extra = target_allowed - parent_allowed
            if extra:
                return None, ("错误：allowed_tools 超出父 agent 允许范围："
                              + ", ".join(sorted(extra)))
    else:
        target_allowed = parent_allowed
    return registry_mod.ToolScope(permission_mode=target_mode,
                                  allowed_names=target_allowed), ""


def _build_child_model(parent_desc, args: dict):
    """根据父 descriptor 和覆盖参数构造子 agent 模型配置。"""
    from ...config import settings as settings_mod

    child_model = parent_desc.model
    if not (args["model"] is not None or args["base_url"] is not None
            or args["temperature"] is not None
            or args["max_output_tokens"] is not None):
        return child_model
    if child_model is None:
        child_model = settings_mod.ModelSettings.from_env()
    updates: dict = {}
    if args["model"] is not None:
        updates["model"] = args["model"].strip()
    if args["base_url"] is not None:
        updates["base_url"] = args["base_url"].strip().rstrip("/")
    if args["temperature"] is not None:
        updates["temperature"] = args["temperature"]
    if args["max_output_tokens"] is not None:
        updates["max_output_tokens"] = args["max_output_tokens"]
    return dataclasses.replace(child_model, **updates)


def _spawn_success_message(child) -> str:
    return (
        f"已启动子 agent {child.name}（agent_id={child.agent_id}，"
        f"session_id={child.descriptor.session_id}）。它在后台独立运行，"
        "完成或失败时会自动发消息通知你。"
        f"可用 list_agents 查看状态，wait_agent(\"{child.agent_id}\") 等待结果，"
        f"send_message(\"{child.agent_id}\", ...) 补充要求，"
        f"interrupt_agent(\"{child.agent_id}\") 请求中断。"
    )


def spawn_agent(policy: "policy_mod.Policy", agents: "AgentRuntime",
                agent_id: str,
                prompt: str, name: str | None = None,
                max_steps: int | None = None,
                max_seconds: float | None = None,
                output_schema: dict | None = None,
                scope=None,
                preset: str | None = None,
                role: str | None = None,
                model: str | None = None,
                base_url: str | None = None,
                temperature: float | None = None,
                max_output_tokens: int | None = None,
                allowed_tools: list[str] | None = None,
                permission_mode: str | None = None) -> str:
    """启动一个子 agent 在后台执行任务，立刻返回。"""
    parent, error = _agent_context(agents, agent_id)
    if error:
        return error
    args, error = _normalize_spawn_arguments(
        prompt=prompt, name=name, preset=preset, role=role, model=model,
        base_url=base_url, temperature=temperature,
        max_output_tokens=max_output_tokens, allowed_tools=allowed_tools,
        permission_mode=permission_mode, max_steps=max_steps,
        max_seconds=max_seconds, output_schema=output_schema)
    if error:
        return error
    try:
        parent_desc = parent.descriptor
        child_tool_scope, error = _build_child_tool_scope(
            policy, parent_desc, scope, args["permission_mode"],
            args["allowed_tools"])
        if error:
            return error
        child_policy = dataclasses.replace(
            policy, mode=child_tool_scope.permission_mode, deadline=None)
        child_model = _build_child_model(parent_desc, args)
        # descriptor 里的 policy 是配置默认值，不带当前 turn 的墙钟 deadline。
        child = agents.spawn(parent, name=args["label"],
                             policy=child_policy,
                             tool_scope=child_tool_scope,
                             model=child_model,
                             output_schema=args["output_schema"],
                             preset=args["preset"], role=args["role"])
        try:
            agents.start_turn(child, prompt, max_steps=args["max_steps"],
                              max_seconds=args["max_seconds"])
        except BaseException:
            try:
                agents.dispose(child.agent_id)
            except BaseException:
                pass
            raise
    except Exception as exc:
        return f"错误：无法启动子 agent：{exc}"
    return _spawn_success_message(child)


def structured_output(policy: "policy_mod.Policy",
                      _bwrap_output_capture: dict | None = None,
                      **payload: object) -> str:
    """记录并用 JSON Schema 校验最终结构化结果；仅显式配置输出模式时可用。"""
    if not isinstance(_bwrap_output_capture, dict):
        return "错误：当前没有配置结构化输出模式，不能调用 structured_output"
    output_schema = _bwrap_output_capture.get("schema")
    if not isinstance(output_schema, dict):
        return "错误：结构化输出模式缺少有效的 output_schema"
    if _bwrap_output_capture.get("called"):
        return "错误：本轮已经提交过结构化输出，不能重复提交"
    problems = schema.find_argument_violations(output_schema, payload)
    if problems:
        return schema.format_argument_error("structured_output", problems)
    _bwrap_output_capture["called"] = True
    _bwrap_output_capture["value"] = copy.deepcopy(payload)
    return "已记录结构化输出，本轮将以此作为最终结果结束。"


def send_message(policy: "policy_mod.Policy", agents: "AgentRuntime",
                 agent_id: str,
                 target: str, message: str) -> str:
    """给另一个 agent 发消息；运行中作为下一步插话，空闲时唤醒新 turn。"""
    current, error = _agent_context(agents, agent_id)
    if error:
        return error
    handle, error = _resolve_target(agents, current, target)
    if error:
        return error
    if not isinstance(message, str) or not message.strip():
        return "错误：message 必须是非空字符串"
    if handle.state == "stopped":
        return f"错误：agent {handle.name}（{handle.agent_id}）已停止，不能接收消息"
    if handle.is_running:
        handle.inbox.put(inbox_mod.InboxMessage(
            text=message,
            kind="steer",
            sender=current.name,
            source_type="agent",
        ))
        return (
            f"已发送给 {handle.name}（{handle.agent_id}）；"
            "它正在运行，消息会在下一个 step 开头注入。"
        )
    try:
        agents.start_turn(handle, message)
    except Exception as exc:
        return f"错误：无法唤醒 agent {handle.name}（{handle.agent_id}）：{exc}"
    return f"已发送给 {handle.name}（{handle.agent_id}）并唤醒它开始运行。"


def wait_agent(policy: "policy_mod.Policy", agents: "AgentRuntime",
               agent_id: str,
               target: str, timeout_seconds: float = 60) -> str:
    """等待另一个 agent 当前任务结束并返回最终结果。"""
    current, error = _agent_context(agents, agent_id)
    if error:
        return error
    handle, error = _resolve_target(agents, current, target)
    if error:
        return error
    try:
        timeout = 60.0 if timeout_seconds is None else float(timeout_seconds)
    except (TypeError, ValueError):
        return "错误：timeout_seconds 必须是数字（0-600 秒）"
    if timeout <= 0:
        return "错误：timeout_seconds 必须大于 0"
    timeout = min(timeout, 600.0)
    if handle.state == "stopped" and handle.last_result is None and handle.last_error is None:
        return f"错误：agent {handle.name}（{handle.agent_id}）已停止，没有结果"
    try:
        result = handle.wait(timeout=timeout)
    except TimeoutError:
        return (
            f"等待超时（{timeout:g}s）：agent {handle.name}（{handle.agent_id}）"
            "仍在运行，可稍后再次 wait_agent。"
        )
    except BaseException as exc:
        from ...loop.helpers import TurnCancelled

        # 子 agent 的协作式取消继承 KeyboardInterrupt，不能在父 agent 的
        # 工具调用里继续向上抛，否则会把父 turn 也中断。
        
        # 父的KeyboardInterrupt，SystemExit，继续往上返回
        # GeneratorExit、其他自定义 BaseException 子类——未知的、
        # 不属于“子 agent 失败”语义的控制流信号，一律不擅自处理
        if not isinstance(exc, (Exception, TurnCancelled)):
            raise
        # 子被中断，或者子自己的异常，即子agent失败了，返回错误
        return (
            f"错误：agent {handle.name}（{handle.agent_id}）执行失败："
            f"{type(exc).__name__}: {exc}"
        )
    if result is None:
        return f"agent {handle.name}（{handle.agent_id}）当前没有结果。"
    text = str(result)
    return text if text.strip() else f"agent {handle.name}（{handle.agent_id}）返回了空回答。"


def list_agents(policy: "policy_mod.Policy", agents: "AgentRuntime",
                agent_id: str) -> str:
    """列出运行时中的 agent 树、状态和容量。"""
    current, error = _agent_context(agents, agent_id)
    if error:
        return error
    try:
        roots = agents.tree()
    except Exception as exc:
        return f"错误：无法读取 agent 树：{exc}"
    lines = [
        f"当前 agent：{current.name}（{current.agent_id}）",
        f"agent 总数 {len(agents)}/{agents.max_agents}，"
        f"运行中 {agents.running_count}/{agents.max_concurrent}，"
        f"最大深度 {agents.max_depth}",
    ]

    def walk(nodes: list[dict], indent: str) -> None:
        for node in nodes:
            mark = "（当前）" if node["agent_id"] == current.agent_id else ""
            lines.append(
                f"{indent}- {node['name']} [{node['agent_id']}] "
                f"session={node['session_id']} 状态={node['state']}{mark}"
            )
            walk(node.get("children") or [], indent + "  ")

    walk(roots, "")
    return "\n".join(lines)


def interrupt_agent(policy: "policy_mod.Policy", agents: "AgentRuntime",
                    agent_id: str,
                    target: str) -> str:
    """请求协作式中断另一个 agent 当前运行的任务。"""
    current, error = _agent_context(agents, agent_id)
    if error:
        return error
    handle, error = _resolve_target(agents, current, target)
    if error:
        return error
    if handle.state == "stopped":
        return f"agent {handle.name}（{handle.agent_id}）已停止，无需中断。"
    if not handle.is_running:
        return f"agent {handle.name}（{handle.agent_id}）当前空闲，没有正在运行的任务。"
    if not handle.interrupt():
        return f"错误：无法中断 agent {handle.name}（{handle.agent_id}）"
    return (
        f"已请求中断 agent {handle.name}（{handle.agent_id}）；"
        "它会在下一个模型/步骤边界停止当前任务。"
    )
