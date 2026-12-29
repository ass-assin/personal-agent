"""模型侧子 agent 管理工具：spawn/send/wait/list/interrupt/dispose。"""

from __future__ import annotations

import copy
import dataclasses
import json
import math
import time
from typing import TYPE_CHECKING

from ..interaction import inbox as inbox_mod
from ..isolation import policy as policy_mod
from ..runtime import schema
from ..runtime import validators as validators_mod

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


def _tree_handles(agents: "AgentRuntime", current: "AgentHandle") -> list["AgentHandle"]:
    """返回与 current 属于同一协作树的已注册 agent。"""
    root_id = current.descriptor.root_id
    return [item for item in agents.list()
            if item.descriptor.root_id == root_id]


def _resolve_target(agents: "AgentRuntime", current: "AgentHandle",
                    target: object) -> tuple["AgentHandle | None", str]:
    # 找到target agent的handle
    text = str(target or "").strip()
    if not text:
        return None, "错误：target 必须是非空的 agent_id 或 name"
    tree_scope = _tree_handles(agents, current)
    root_id = current.descriptor.root_id
    handle = agents.get(text)
    if handle is not None and handle.descriptor.root_id != root_id:
        return None, (
            f"错误：agent {text!r} 不属于当前协作树（root_id={root_id}）")
    if handle is None:
        matches = [item for item in tree_scope if item.name == text]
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
        existing = ", ".join(item.agent_id for item in tree_scope) or "无"
        return None, f"错误：未知 agent {text!r}（现有：{existing}）"
    if handle.descriptor.root_id != root_id:
        return None, (
            f"错误：agent {text!r} 不属于当前协作树（root_id={root_id}）")
    if handle.agent_id == current.agent_id:
        return None, f"错误：target 不能是当前 agent 自己（{current.agent_id}）"
    return handle, ""


def _normalize_spawn_arguments(
        *, prompt: object, prompt_path: object, name: object, preset: object,
        model: object, base_url: object, temperature: object,
        max_output_tokens: object, allowed_tools: object,
        permission_mode: object, max_steps: object,
        max_seconds: object, output_schema: object,
        checkpoint_fraction: object = None,
        checkpoint_artifact: object = None) -> tuple[dict | None, str]:
    """校验并归一化 spawn_agent 参数，返回 (参数, 错误信息)。"""
    if prompt is None and prompt_path is None:
        return None, "错误：prompt 或 prompt_path 必须提供其一"
    if prompt is not None and prompt_path is not None:
        return None, "错误：prompt 和 prompt_path 只能提供其一"
    if prompt is not None and (not isinstance(prompt, str) or not prompt.strip()):
        return None, "错误：prompt 必须是非空字符串"
    if prompt_path is not None and (
            not isinstance(prompt_path, str) or not prompt_path.strip()):
        return None, "错误：prompt_path 必须是非空字符串"
    if name is not None and not isinstance(name, str):
        return None, "错误：name 必须是字符串"
    label = (name or "").strip() or "worker"
    if len(label) > 64:
        return None, "错误：name 不能超过 64 个字符"
    if preset is not None and (not isinstance(preset, str) or not preset.strip()):
        return None, "错误：preset 必须是非空字符串"
    if preset is not None:
        preset = preset.strip()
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
    if checkpoint_fraction is not None:
        if (not isinstance(checkpoint_fraction, (int, float))
                or isinstance(checkpoint_fraction, bool)):
            return None, "错误：checkpoint_fraction 必须是 0~1 之间的数字"
        fraction = float(checkpoint_fraction)
        if not math.isfinite(fraction) or not (0 < fraction < 1):
            return None, "错误：checkpoint_fraction 必须满足 0 < x < 1"
        checkpoint_fraction = fraction
    if checkpoint_artifact is not None and (
            not isinstance(checkpoint_artifact, str)
            or not checkpoint_artifact.strip()):
        return None, "错误：checkpoint_artifact 必须是非空字符串"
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
        "prompt": prompt,
        "prompt_path": prompt_path,
        "label": label,
        "preset": preset,
        "model": model,
        "base_url": base_url,
        "temperature": temperature,
        "max_output_tokens": max_output_tokens,
        "allowed_tools": allowed_tools,
        "permission_mode": permission_mode,
        "max_steps": max_steps,
        "max_seconds": max_seconds,
        "checkpoint_fraction": checkpoint_fraction,
        "checkpoint_artifact": checkpoint_artifact,
        "output_schema": output_schema,
    }, ""


def _cap_child_wall_clock(policy: "policy_mod.Policy",
                          requested: float | None) -> tuple[float | None, bool]:
    """把子 agent 的墙钟预算截到父 agent 本轮剩余时间之内。

    返回 (实际预算, 父预算是否已耗尽)。父无 deadline 时保持请求值；
    未指定/0（不限制）/超过剩余时间都改成父剩余时间。
    """
    left = policy.time_left()
    if left is None:
        return requested, False
    if left <= 0:
        return None, True
    if requested is None or requested == 0 or requested > left:
        return left, False
    return requested, False


def _wait_handle(handle: "AgentHandle", timeout: float, cancel_event) -> object:
    """等待 handle 当前任务结束；小切片轮询以便父被中断时及时退出。"""
    deadline = time.monotonic() + timeout
    while True:
        if cancel_event is not None and cancel_event.is_set():
            from ...loop.helpers import TurnCancelled

            raise TurnCancelled("等待子 agent 时收到中断请求")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            # 最后一次探测，避免子 agent 恰好完成时误报超时。
            return handle.wait(timeout=0)
        try:
            return handle.wait(timeout=min(remaining, 0.2))
        except TimeoutError:
            if handle.state != "running":
                return handle.wait(timeout=0)
            continue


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


def _build_child_model(base_model, args: dict):
    """根据父 descriptor 和覆盖参数构造子 agent 模型配置。"""
    from ...config import settings as settings_mod

    child_model = base_model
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


def _spawn_success_message(child, wall_clock_note: str = "") -> str:
    return (
        f"已启动子 agent {child.name}（agent_id={child.agent_id}，"
        f"session_id={child.descriptor.session_id}）。它在后台独立运行，"
        "完成或失败时会自动发消息通知你。"
        f"可用 list_agents 查看状态，wait_agent(\"{child.agent_id}\") 等待结果，"
        f"send_message(\"{child.agent_id}\", ...) 补充要求，"
        f"interrupt_agent(\"{child.agent_id}\") 请求中断。"
        f"{wall_clock_note}"
    )


def spawn_agent(policy: "policy_mod.Policy", agents: "AgentRuntime",
                agent_id: str,
                prompt: str | None = None, name: str | None = None,
                prompt_path: str | None = None,
                max_steps: int | None = None,
                max_seconds: float | None = None,
                checkpoint_fraction: float | None = None,
                checkpoint_artifact: str | None = None,
                output_schema: dict | None = None,
                scope=None,
                preset: str | None = None,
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
        prompt=prompt, prompt_path=prompt_path, name=name, preset=preset, model=model,
        base_url=base_url, temperature=temperature,
        max_output_tokens=max_output_tokens, allowed_tools=allowed_tools,
        permission_mode=permission_mode, max_steps=max_steps,
        max_seconds=max_seconds, output_schema=output_schema,
        checkpoint_fraction=checkpoint_fraction,
        checkpoint_artifact=checkpoint_artifact)
    if error:
        return error
    prompt_text = args["prompt"]
    if args["prompt_path"]:
        resolved_prompt_path = policy.resolve_path(args["prompt_path"])
        denial = policy.check_path(resolved_prompt_path, "read")
        if denial is not None:
            return "错误：无法读取 prompt_path：\n" + denial.render(policy.mode)
        if not resolved_prompt_path.is_file():
            return f"错误：prompt_path 不是文件：{resolved_prompt_path}"
        try:
            if resolved_prompt_path.stat().st_size > 2_000_000:
                return (
                    f"错误：prompt_path 文件过大（>2MB）：{resolved_prompt_path}"
                )
            prompt_text = resolved_prompt_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            return f"错误：无法读取 prompt_path {resolved_prompt_path}：{exc}"
        if not prompt_text.strip():
            return f"错误：prompt_path 文件为空：{resolved_prompt_path}"
    try:
        parent_desc = parent.descriptor
        resolved_preset = None
        if args["preset"] is not None:
            from ..runtime import presets as presets_mod

            preset_parent = parent_desc
            if scope is not None:
                preset_parent = dataclasses.replace(
                    parent_desc, tool_scope=scope)
            try:
                resolved_preset = presets_mod.resolve_preset(
                    preset_parent, args["preset"], policy=policy)
            except presets_mod.PresetError as exc:
                return f"错误：{exc}"
        preset_budget = (
            resolved_preset.budget if resolved_preset is not None else None
        )
        preset_steps = (
            preset_budget.max_steps if preset_budget is not None else None
        )
        preset_seconds = (
            preset_budget.max_seconds if preset_budget is not None else None
        )
        effective_steps = args["max_steps"]
        if preset_steps is not None:
            if effective_steps is None or effective_steps == 0:
                effective_steps = preset_steps
            elif preset_steps != 0:
                effective_steps = min(effective_steps, preset_steps)
        effective_seconds = args["max_seconds"]
        if preset_seconds is not None:
            if effective_seconds is None or effective_seconds == 0:
                effective_seconds = preset_seconds
            elif preset_seconds != 0:
                effective_seconds = min(effective_seconds, preset_seconds)
        child_max_seconds, parent_exhausted = _cap_child_wall_clock(
            policy, effective_seconds)
        if parent_exhausted:
            return ("错误：本轮墙钟预算已用尽，不能启动新的子 agent；"
                    "请立即收口本轮结果。")
        base_scope = (resolved_preset.tool_scope if resolved_preset is not None
                      else (scope if scope is not None
                            else parent_desc.tool_scope))
        child_tool_scope, error = _build_child_tool_scope(
            policy, parent_desc, base_scope, args["permission_mode"],
            args["allowed_tools"])
        if error:
            return error
        child_policy = dataclasses.replace(
            policy, mode=child_tool_scope.permission_mode, deadline=None)
        base_model = (resolved_preset.model if resolved_preset is not None
                      else parent_desc.model)
        child_model = _build_child_model(base_model, args)
        child_prompt = (resolved_preset.prompt if resolved_preset is not None
                        else parent_desc.prompt)
        child_output_schema = (
            args["output_schema"] if args["output_schema"] is not None
            else (resolved_preset.output_schema
                  if resolved_preset is not None else None))
        # descriptor 里的 policy 是配置默认值，不带当前 turn 的墙钟 deadline。
        from ..runtime.agent import AgentDescriptor

        child_desc = AgentDescriptor.child(
            parent_desc, name=args["label"], model=child_model,
            prompt=child_prompt, tool_scope=child_tool_scope,
            policy=child_policy, output_schema=child_output_schema,
            preset=args["preset"],
            validators=(resolved_preset.validators
                        if resolved_preset is not None else None))
        child = agents.spawn(parent, descriptor=child_desc)
        try:
            agents.start_turn(child, prompt_text, max_steps=effective_steps,
                              max_seconds=child_max_seconds,
                              checkpoint_fraction=args["checkpoint_fraction"],
                              checkpoint_artifact=args["checkpoint_artifact"])
        except BaseException:
            try:
                agents.dispose(child.agent_id)
            except BaseException:
                pass
            raise
    except Exception as exc:
        return f"错误：无法启动子 agent：{exc}"
    wall_clock_note = ""
    if child_max_seconds is not None:
        requested = effective_seconds
        if requested is not None and requested > child_max_seconds:
            wall_clock_note = (
                f"\n注意：父会话剩余墙钟更短，子 agent 请求的 {requested:.0f}s "
                f"已截断为 {child_max_seconds:.0f}s；请尽早收口。"
            )
        elif requested is None or requested == 0:
            wall_clock_note = (
                f"\n注意：子 agent 墙钟预算已按父会话剩余时间设为 "
                f"{child_max_seconds:.0f}s；请在父预算内完成。"
            )
    return _spawn_success_message(child, wall_clock_note)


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
    specs = _bwrap_output_capture.get("validators")
    results = validators_mod.run_validators(
        specs or [], payload, policy=policy,
        session=_bwrap_output_capture.get("session"))
    if any(result.problems for result in results):
        return validators_mod.format_validator_error(results)
    _bwrap_output_capture["called"] = True
    _bwrap_output_capture["value"] = copy.deepcopy(payload)
    if results:
        _bwrap_output_capture["validator_results"] = [
            result.audit() for result in results]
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
    parent_left = policy.time_left()
    if parent_left is not None and parent_left <= 0:
        return (
            f"错误：本轮墙钟预算已用尽，不能唤醒 agent {handle.name}"
            f"（{handle.agent_id}）；请立即收口本轮结果。"
        )
    try:
        agents.start_turn(
            handle, message,
            max_seconds=parent_left if parent_left is not None else None)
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
        return "错误：timeout_seconds 必须是数字"
    if timeout <= 0:
        return "错误：timeout_seconds 必须大于 0"
    if handle.state == "stopped" and handle.last_result is None and handle.last_error is None:
        return f"错误：agent {handle.name}（{handle.agent_id}）已停止，没有结果"
    parent_left = policy.time_left()
    budget_capped = False
    if parent_left is not None and parent_left <= 0:
        if handle.is_running:
            return (
                f"错误：本轮墙钟预算已用尽，无法继续等待 agent {handle.name}"
                f"（{handle.agent_id}）；请立即收口本轮结果。"
            )
        timeout = 0.0
    elif parent_left is not None and parent_left < timeout:
        timeout = max(parent_left, 0.01)
        budget_capped = True
    try:
        result = _wait_handle(
            handle, timeout, getattr(current, "cancel_event", None))
    except TimeoutError:
        child_error = handle.last_error
        if not handle.is_running and child_error is not None:
            return (
                f"错误：agent {handle.name}（{handle.agent_id}）执行失败："
                f"{type(child_error).__name__}: {child_error}"
            )
        if budget_capped:
            return (
                f"等待超时：本轮墙钟预算已用尽（等待上限 {timeout:g}s），"
                f"agent {handle.name}（{handle.agent_id}）仍在运行；"
                "请立即收口本轮结果，子 agent 完成后会通过通知送达。"
            )
        return (
            f"等待超时（{timeout:g}s）：agent {handle.name}（{handle.agent_id}）"
            "仍在运行，可稍后再次 wait_agent。"
        )
    except BaseException as exc:
        from ...loop.helpers import TurnCancelled

        # 子 agent 的协作式取消继承 KeyboardInterrupt，不能在父 agent 的
        # 工具调用里继续向上抛，否则会把父 turn 也中断。
        cancel_event = getattr(current, "cancel_event", None)
        if (isinstance(exc, TurnCancelled)
                and cancel_event is not None and cancel_event.is_set()):
            raise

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
    """列出当前 agent 所在协作树的节点、状态和运行时容量。"""
    current, error = _agent_context(agents, agent_id)
    if error:
        return error
    try:
        tree = agents.tree(current.descriptor.root_id)
    except Exception as exc:
        return f"错误：无法读取 agent 树：{exc}"
    tree_nodes = _tree_handles(agents, current)
    running = sum(1 for item in tree_nodes if item.is_running)
    lines = [
        f"当前 agent：{current.name}（{current.agent_id}）",
        f"当前协作树 root_id={current.descriptor.root_id}，"
        f"树内 agent 数 {len(tree_nodes)}（运行中 {running}），"
        f"运行时上限 {agents.max_agents}，并发上限 {agents.max_concurrent}，"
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

    walk([tree] if isinstance(tree, dict) else tree, "")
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


def dispose_agent(policy: "policy_mod.Policy", agents: "AgentRuntime",
                  agent_id: str,
                  target: str, recursive: bool = False) -> str:
    """释放当前 agent 的后代，关闭其会话并为运行时腾出容量。"""
    current, error = _agent_context(agents, agent_id)
    if error:
        return error
    handle, error = _resolve_target(agents, current, target)
    if error:
        return error
    if not isinstance(recursive, bool):
        return "错误：recursive 必须是布尔值"
    ancestor = handle.descriptor.parent_id
    inherited = False
    while ancestor is not None:
        if ancestor == current.agent_id:
            inherited = True
            break
        parent = agents.get(ancestor)
        ancestor = parent.descriptor.parent_id if parent is not None else None
    if not inherited:
        return (
            f"错误：只能释放当前 agent {current.name} 的后代，"
            f"不能释放 {handle.name}（{handle.agent_id}）")
    try:
        agents.dispose(handle.agent_id, recursive=recursive)
    except Exception as exc:
        return f"错误：无法释放 agent {handle.name}（{handle.agent_id}）：{exc}"
    suffix = "及其全部后代" if recursive else ""
    return f"已释放 agent {handle.name}（{handle.agent_id}）{suffix}。"
