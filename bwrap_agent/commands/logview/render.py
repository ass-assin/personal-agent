"""事件详情渲染与事件行格式化。"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import textwrap
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from bwrap_agent import config
from bwrap_agent.session import runlog, session
from bwrap_agent.ui.color import (
    BLUE, BOLD, CYAN, DIM, GRAY, GREEN, MAGENTA, Palette, RED, RESET, YELLOW,
)

from .constants import ARGS_PREVIEW, CONTENT_PREVIEW, WIDTH


def _color_for_kind(event: dict) -> str:
    kind = event.get("kind", "")
    if kind == "turn/end":
        return {"completed": GREEN, "aborted": YELLOW,
                "give_up": MAGENTA, "error": RED}.get(event.get("reason"), YELLOW)
    if kind == "step/end":
        return {"completed": GREEN, "aborted": YELLOW, "error": RED}.get(
            event.get("outcome"), YELLOW)
    if kind == "tool/result":
        if event.get("invalid"):
            return YELLOW
        return GREEN if event.get("ok", True) else RED
    if kind == "final_answer":
        return GREEN + BOLD
    if kind == "structured_output":
        return GREEN + BOLD
    if kind == "fatal":
        return RED + BOLD
    if kind in ("assistant",):
        return BLUE
    if kind in ("turn/start", "step/start", "resume", "session/start",
                "agent/created"):
        return CYAN
    if kind == "tool/call":
        return CYAN
    if kind in ("instructions_baseline", "instructions_refresh",
                "memory_baseline", "memory_refresh", "memory_write",
                "skill_load", "skill_load_failed", "todo/write"):
        return CYAN
    if kind == "tool/intent":
        return CYAN
    if kind == "tool/verify":
        return {"applied": GREEN, "not-applied": GRAY}.get(event.get("verdict"), YELLOW)
    if kind in ("approval/asked", "approval/decided",
                "ask_user/asked", "ask_user/answered"):
        return YELLOW
    if kind in ("llm_retry", "tool_args_invalid", "step_budget_exhausted",
                "give_up", "interrupted", "notice",
                "budget_warning", "repeat_warning",
                "retry_warning", "invalid_args_warning",
                "same_error_warning", "time_warning", "turn_timeout"):
        return YELLOW
    if kind == "parallel_batch":
        return CYAN
    if kind in ("breaker", "turn_stuck", "turn_same_error"):
        return MAGENTA
    return DIM


def _wrap_text(text: str, palette: Palette, indent: str = " " * 14) -> list[str]:
    text = " ".join(str(text).split())
    if not text:
        return []
    lines = textwrap.wrap(text, width=WIDTH - len(indent)) or [text]
    return [indent + line for line in lines]


def _preview_content(text: str, palette: Palette, color: str = "") -> list[str]:
    text = str(text)
    first, *rest = text.splitlines() or [""]
    if len(first) > CONTENT_PREVIEW:
        first = first[:CONTENT_PREVIEW] + "…"
    out = [palette.paint(" " * 14 + first.strip(), color) if color else
           " " * 14 + first.strip()]
    for line in rest[:2]:
        out.append(" " * 18 + line.strip()[:CONTENT_PREVIEW])
    if len(rest) > 2:
        out.append(" " * 18 + f"…（共 {len(text)} 字符）")
    return out


# 每种事件一行详情：拆成小函数，`_detail` 只做查表
def _detail_session(event: dict, palette: Palette) -> list[str]:
    head = palette.paint(
        f"session={event.get('session_id', '')} schema={event.get('schema', '')} "
        f"pid={event.get('pid', '')}", DIM)
    agent = _agent_summary(event)
    if agent:
        head += palette.paint(f" {agent}", DIM)
    return [head]


def _agent_summary(event: dict) -> str:
    """日志里携带 Agent 身份时的一行摘要；旧日志没有该字段时返回空串。"""
    agent_id = event.get("agent_id")
    if not agent_id:
        return ""
    fields = [f"agent={agent_id}"]
    if event.get("name"):
        fields.append(f"name={event.get('name')}")
    if event.get("parent_id"):
        fields.append(f"parent={event.get('parent_id')}")
    if event.get("root_id"):
        fields.append(f"root={event.get('root_id')}")
    if event.get("depth") is not None:
        fields.append(f"depth={event.get('depth')}")
    return " ".join(fields)


def _detail_agent(event: dict, palette: Palette) -> list[str]:
    out = [palette.paint(_agent_summary(event) or "（无身份字段）", DIM)]
    config: list[str] = []
    if event.get("preset"):
        config.append(f"preset={event.get('preset')}")
    if event.get("role"):
        config.append(f"role={event.get('role')}")
    model = event.get("model")
    if isinstance(model, dict) and model.get("model"):
        config.append(f"model={model.get('model')}")
    scope = event.get("tool_scope")
    if isinstance(scope, dict):
        mode = scope.get("permission_mode") or scope.get("mode")
        if mode:
            config.append(f"scope={mode}")
        allowed = scope.get("allowed_names")
        if isinstance(allowed, list):
            config.append(f"tools={','.join(str(item) for item in allowed) or '（空）'}")
    schema = event.get("output_schema")
    if isinstance(schema, dict):
        config.append("output_schema=on")
    if config:
        out.append(palette.paint(" ".join(config), DIM))
    return out


def _detail_turn_start(event: dict, palette: Palette) -> list[str]:
    head = palette.paint(
        f"turn={event.get('turn')} tid={event.get('turn_id') or ''} mode={event.get('mode', '')} "
        f"max_steps={event.get('max_steps', '')}", DIM)
    src = event.get("resumed_from")
    if src:
        head += palette.paint(f" resumed_from={src}", DIM)
    return [head] + _wrap_text(event.get("task") or "", palette)


def _detail_assistant(event: dict, palette: Palette) -> list[str]:
    msg = event.get("message") or {}
    if not msg and event.get("content"):
        # 早期 v1 日志把 content/tool_calls 放在事件顶层，没有 message 字段
        msg = {"content": event.get("content"), "tool_calls": event.get("tool_calls") or []}
    calls = [_summarize_call(call) for call in msg.get("tool_calls") or []]
    out = [palette.paint("→ " + ", ".join(calls), YELLOW)] if calls else []
    content = (msg.get("content") or "").strip()
    if content:
        out += _wrap_text(content, palette)
    return out or [palette.paint("（空）", DIM)]


def _summarize_call(call: dict) -> str:
    fn = call.get("function") or {}
    arguments = " ".join(str(fn.get("arguments") or "").split())
    if len(arguments) > ARGS_PREVIEW:
        arguments = arguments[:ARGS_PREVIEW] + "…"
    return f"{fn.get('name', '?')}({arguments})"


def _detail_tool_result(event: dict, palette: Palette) -> list[str]:
    ok = event.get("ok", True)
    head = f"{event.get('name', '')}  " + (palette.paint("✓", GREEN) if ok else palette.paint("✗", RED))
    if event.get("elapsed_s") is not None:
        head += palette.paint(f" {event['elapsed_s']}s", DIM)
    if event.get("aborted"):
        # 中断占位：不是工具失败，是「没等到结果」，看日志的人要能一眼分开
        head += palette.paint(f"  中断({event['aborted']})", YELLOW)
    if event.get("denial"):
        # 被拒 ≠ 失败：标出是谁拦的（fence 判定 / 内核 / 模式未授予）
        head += palette.paint(f"  被拒({event['denial']})", YELLOW)
    if event.get("escalation"):
        color = GREEN if event["escalation"] == "granted" else YELLOW
        head += palette.paint(f"  升权({event['escalation']})", color)
    return [head] + _preview_content(event.get("content") or "", palette, "" if ok else RED)


def _detail_notice(event: dict, palette: Palette) -> list[str]:
    return _wrap_text(event.get("content") or "", palette, " " * 20)


def _detail_step_start(event: dict, palette: Palette) -> list[str]:
    return [palette.paint(f"step={event.get('step')} n_messages={event.get('n_messages')}", DIM)]


def _detail_step_end(event: dict, palette: Palette) -> list[str]:
    return [palette.paint(
        f"step={event.get('step')} outcome={event.get('outcome')} "
        f"calls={event.get('tool_calls', 0)} results={event.get('tool_results', 0)} "
        f"elapsed={event.get('elapsed_s')}s", DIM)]


def _detail_tool_call(event: dict, palette: Palette) -> list[str]:
    return [palette.paint(
        f"{event.get('name', '')} {event.get('subject', '')} "
        f"args_chars={event.get('args_chars', 0)}", DIM)]


def _detail_approval(event: dict, palette: Palette) -> list[str]:
    if event.get("kind") == "approval/decided":
        detail = (f"{event.get('decision', '')} {event.get('tool', '')} "
                  f"{event.get('from_mode', '')} → {event.get('to_mode', '')}")
        if event.get("elapsed_s") is not None:
            detail += f" wait={event.get('elapsed_s')}s"
        return [palette.paint(detail, DIM)]
    return [palette.paint(f"{event.get('tool', '')} {event.get('from_mode', '')} → "
                      f"{event.get('to_mode', '')} {event.get('subject', '')}", DIM)]


def _detail_ask_user(event: dict, palette: Palette) -> list[str]:
    if event.get("kind") == "ask_user/answered":
        detail = f"{event.get('status', '')} answer={event.get('answer', '')}"
        if event.get("source"):
            detail += f" source={event.get('source')}"
        if event.get("reason"):
            detail += f" reason={event.get('reason')}"
        if event.get("error"):
            detail += f" error={event.get('error')}"
        return [palette.paint(detail, DIM)]
    options = " | ".join(
        str(item.get("label", "")) if isinstance(item, dict) else str(item)
        for item in (event.get("options") or []))
    mode = " multi" if event.get("multi_select") else ""
    return _wrap_text(
        f"{event.get('question', '')} 选项: {options}{mode}", palette, " " * 14)


def _detail_compaction(event: dict, palette: Palette) -> list[str]:
    start, end = event.get("start_index"), event.get("end_index")
    span = f" msgs={start}..{end}" if start is not None else ""
    tail = ""
    if event.get("forced"):
        tail += " forced=1"          # 溢出强折（每轮最多 1 次）
    if event.get("summary_tokens"):
        tail += f" summary={event['summary_tokens']}"   # 写摘要自己花掉多少
    return [palette.paint(
        f"at_step={event.get('at_step')} dropped={event.get('dropped')}{span} "
        f"before={event.get('before_tokens')} after={event.get('after_tokens')} "
        f"keep={event.get('keep_steps')} source={event.get('source')}{tail}", DIM)]


def _detail_structured_output(event: dict, palette: Palette) -> list[str]:
    answer = event.get("answer")
    if not isinstance(answer, str) or not answer:
        answer = json.dumps(event.get("value"), ensure_ascii=False, sort_keys=True)
    return [palette.paint(f"step={event.get('step')}", DIM)] + _wrap_text(
        answer, palette)


def _detail_compaction_skipped(event: dict, palette: Palette) -> list[str]:
    return [palette.paint(
        f"at_step={event.get('at_step')} dropped={event.get('dropped')} "
        f"net_gain={event.get('net_gain')} reason={event.get('reason')} "
        f"summary_chars={event.get('summary_chars')}", DIM)]


def _detail_final_answer(event: dict, palette: Palette) -> list[str]:
    return _wrap_text(event.get("answer") or "", palette, " " * 14)


def _detail_turn_end(event: dict, palette: Palette) -> list[str]:
    extra = " ".join(f"{k}={v}" for k, v in event.items()
                     if k not in ("ts", "kind", "reason", "turn_id", "v"))
    return [palette.paint(f"{event.get('reason', '')} {extra}".strip(), DIM)]


def _detail_resume(event: dict, palette: Palette) -> list[str]:
    return [f"n_messages={event.get('n_messages')} mode={event.get('mode', '')}"]


def _detail_run_start(event: dict, palette: Palette) -> list[str]:
    return [palette.paint(
        f"mode={event.get('mode', '')} tools={len(event.get('tools') or [])} "
        f"max_steps={event.get('max_steps')} resumed={event.get('resumed', False)}", DIM)]


def _detail_llm_retry(event: dict, palette: Palette) -> list[str]:
    return [f"attempt={event.get('attempt')} {event.get('error', '')}"]


def _detail_note(event: dict, palette: Palette) -> list[str]:
    return _wrap_text(event.get("note") or event.get("options") or "", palette, " " * 20)


def _detail_llm_response(event: dict, palette: Palette) -> list[str]:
    return [palette.paint(f"attempt={event.get('attempt')} {event.get('elapsed_s')}s "
                      f"finish={event.get('finish_reason')}", DIM)]


def _detail_failure(event: dict, palette: Palette) -> list[str]:
    return _wrap_text(event.get("error") or event.get("reason") or "", palette, " " * 14)


def _detail_budget_warning(event: dict, palette: Palette) -> list[str]:
    return [palette.paint(f"max_steps={event.get('max_steps')} left={event.get('left')}", DIM)]


def _detail_time_warning(event: dict, palette: Palette) -> list[str]:
    return [palette.paint(f"剩余 {event.get('left_s')}s / 预算 {event.get('max_seconds')}s", DIM)]


def _detail_stuck(event: dict, palette: Palette) -> list[str]:
    return [f"tool={event.get('tool')} repeats={event.get('repeats')}"]


def _detail_same_error(event: dict, palette: Palette) -> list[str]:
    return [palette.paint(
        f"tool={event.get('tool')} repeats={event.get('repeats')} "
        f"error={event.get('error', '')}", DIM)]


def _detail_skill_load(event: dict, palette: Palette) -> list[str]:
    return [palette.paint(
        f"requested={event.get('requested')} skill={event.get('skill')} "
        f"source={event.get('source')}", DIM)]


def _detail_skill_load_failed(event: dict, palette: Palette) -> list[str]:
    return _wrap_text(event.get("reason") or "", palette, " " * 20)


def _detail_mcp_loaded(event: dict, palette: Palette) -> list[str]:
    names = ", ".join(event.get("tools") or [])
    source = event.get("source") or "model"
    return [palette.paint(f"{event.get('server')} +{event.get('count')} 个工具"
                          f"（{source}）：{names}", DIM)]


def _detail_tool_intent(event: dict, palette: Palette) -> list[str]:
    before = event.get("before_sha256") or ("不存在" if event.get("before_absent") else "?")
    after = event.get("after_sha256") or "?"
    return [palette.paint(
        f"{event.get('name', '')} {event.get('path', '')} "
        f"{before[:8]}→{after[:8]}（{event.get('before_bytes', 0)}→"
        f"{event.get('after_bytes', 0)} 字节）", DIM)]


def _detail_tool_verify(event: dict, palette: Palette) -> list[str]:
    return [f"{event.get('verdict', '')} {event.get('content', '')}"]


def _detail_instructions(event: dict, palette: Palette) -> list[str]:
    files = ", ".join(event.get("files") or []) or "（无）"
    changed = event.get("changed")
    prefix = f"更新 {', '.join(changed)}；" if changed else ""
    extra = []
    if event.get("dropped"):
        extra.append(f"省略 {event.get('dropped')} 个")
    if event.get("truncated"):
        extra.append("已截断")
    tail = f"（{'，'.join(extra)}）" if extra else ""
    return [palette.paint(f"{prefix}{files} {event.get('bytes', 0)} 字节{tail}", DIM)]


def _detail_memory(event: dict, palette: Palette) -> list[str]:
    if event.get("kind") == "memory_write":
        return [palette.paint(str(event.get("text", "")), DIM)]
    extra = f"，省略 {event.get('dropped')} 条" if event.get("dropped") else ""
    return [palette.paint(
        f"{event.get('entries', 0)} 条 {event.get('bytes', 0)} 字节{extra}", DIM)]


def _detail_todo_write(event: dict, palette: Palette) -> list[str]:
    items = [item for item in (event.get("items") or [])
             if isinstance(item, dict)]
    counts = {"pending": 0, "in_progress": 0, "completed": 0}
    for item in items:
        status = item.get("status")
        if status in counts:
            counts[status] += 1
    head = (f"step={event.get('step')} 待办 {len(items)} 项 "
            f"待办 {counts['pending']} / 进行中 {counts['in_progress']} / "
            f"已完成 {counts['completed']}")
    if event.get("reason"):
        head += f" reason={event.get('reason')}"
    out = [palette.paint(head, DIM)]
    marks = {"completed": "[x]", "in_progress": "[~]", "pending": "[ ]"}
    for index, item in enumerate(items, 1):
        mark = marks.get(str(item.get("status")), "[?]")
        out.append(palette.paint(
            f"  {mark} {index}. {item.get('content', '')}", DIM))
    return out


def _detail_parallel_batch(event: dict, palette: Palette) -> list[str]:
    names = ", ".join(event.get("tools") or [])
    return [palette.paint(f"{event.get('size')} 个并发 {event.get('elapsed_s')}s: {names}", DIM)]


_DETAIL_RENDERERS = {
    "session/start": _detail_session,
    "turn/start": _detail_turn_start,
    "assistant": _detail_assistant,
    "tool/result": _detail_tool_result,
    "notice": _detail_notice,
    "step/start": _detail_step_start,
    "step_start": _detail_step_start,
    "step/end": _detail_step_end,
    "agent/created": _detail_agent,
    "tool/call": _detail_tool_call,
    "approval/asked": _detail_approval,
    "approval/decided": _detail_approval,
    "ask_user/asked": _detail_ask_user,
    "ask_user/answered": _detail_ask_user,
    "compaction": _detail_compaction,
    "compaction_skipped": _detail_compaction_skipped,
    "structured_output": _detail_structured_output,
    "final_answer": _detail_final_answer,
    "turn/end": _detail_turn_end,
    "resume": _detail_resume,
    "run_start": _detail_run_start,
    "llm_retry": _detail_llm_retry,
    "llm_response": _detail_llm_response,
    "breaker": _detail_note,
    "tool_args_invalid": _detail_note,
    "fatal": _detail_failure,
    "interrupted": _detail_failure,
    "give_up": _detail_failure,
    "budget_warning": _detail_budget_warning,
    "repeat_warning": _detail_stuck,
    "retry_warning": _detail_stuck,
    "invalid_args_warning": _detail_stuck,
    "same_error_warning": _detail_same_error,
    "turn_stuck": _detail_stuck,
    "turn_same_error": _detail_same_error,
    "skill_load": _detail_skill_load,
    "skill_load_failed": _detail_skill_load_failed,
    "time_warning": _detail_time_warning,
    "turn_timeout": _detail_time_warning,
    "parallel_batch": _detail_parallel_batch,
    "mcp_loaded": _detail_mcp_loaded,
    "instructions_baseline": _detail_instructions,
    "instructions_refresh": _detail_instructions,
    "memory_baseline": _detail_memory,
    "memory_refresh": _detail_memory,
    "memory_write": _detail_memory,
    "todo/write": _detail_todo_write,
    "tool/intent": _detail_tool_intent,
    "tool/verify": _detail_tool_verify,
}


def _render_detail(event: dict, palette: Palette) -> list[str]:
    handler = _DETAIL_RENDERERS.get(event.get("kind", ""))
    if handler is not None:
        return handler(event, palette)
    rest = {k: v for k, v in event.items() if k not in ("ts", "kind", "v")}
    return [palette.paint(" ".join(f"{k}={v}" for k, v in rest.items()), DIM)]


def render_event(event: dict, palette: Palette) -> str:
    ts = str(event.get("ts", "")).split("T")[-1]
    kind = event.get("kind", "?")
    stamp = palette.paint(ts, DIM)
    label = palette.paint(kind.ljust(20), _color_for_kind(event))
    detail = _render_detail(event, palette)
    if not detail:
        return f"{stamp}  {label}"
    head = f"{stamp}  {label} {detail[0]}"
    return head + ("\n" + "\n".join(detail[1:]) if len(detail) > 1 else "")
