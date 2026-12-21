"""L2 回放的断言小工具（只读事件与指标）。"""

from __future__ import annotations

import json

from ..L1 import run
from .config import SUMMARY_MARK

def count(events: list[dict], kind: str) -> int:
    return sum(1 for event in events if event.get("kind") == kind)


def check_event_min(kind: str, minimum: int):
    def check(ctx: dict) -> tuple[str, bool, str]:
        got = count(ctx["events"], kind)
        return f"{kind} >= {minimum}", got >= minimum, f"{kind}={got}"
    return check


def check_turn_end(*allowed: str):
    def check(ctx: dict) -> tuple[str, bool, str]:
        reason = ctx["metrics"].get("turn_reason")
        return f"turn/end in {allowed}", reason in allowed, f"turn/end={reason}"
    return check


def check_no_tool_errors(ctx: dict) -> tuple[str, bool, str]:
    errors = ctx["metrics"].get("tool_errors") or 0
    return "tool 无失败结果", errors == 0, f"tool_errors={errors}"


def check_parallel_batch(size: int):
    def check(ctx: dict) -> tuple[str, bool, str]:
        batches = [e for e in ctx["events"] if e.get("kind") == "parallel_batch"]
        if not batches:
            return f"parallel_batch 大小 {size}", False, "没有 parallel_batch 事件"
        actual = batches[-1].get("size")
        return f"parallel_batch 大小 {size}", actual == size, f"size={actual}"
    return check


def check_exit_zero(ctx: dict) -> tuple[str, bool, str]:
    return "退出码 0", ctx["exit_code"] == 0, f"exit={ctx['exit_code']}"


def check_final_answer(ctx: dict) -> tuple[str, bool, str]:
    answer = (ctx["metrics"].get("final_answer") or "").strip()
    return "最终回答非空", bool(answer), f"len={len(answer)}"


def check_final_contains(text: str):
    def check(ctx: dict) -> tuple[str, bool, str]:
        answer = ctx["metrics"].get("final_answer") or ""
        return f"最终回答含 {text!r}", text in answer, f"len={len(answer)}"
    return check


def check_log_valid(ctx: dict) -> tuple[str, bool, str]:
    errors = run.validate_log(ctx["events"])
    detail = "无问题" if not errors else "; ".join(errors[:3])
    return "事件日志结构合法", not errors, detail


def check_parallel_sizes(*sizes: int):
    def check(ctx: dict) -> tuple[str, bool, str]:
        actual = [e.get("size") for e in ctx["events"] if e.get("kind") == "parallel_batch"]
        return f"并发批次 {list(sizes)}", actual == list(sizes), f"实际={actual}"
    return check


def check_tool_named(name: str, minimum: int = 1):
    def check(ctx: dict) -> tuple[str, bool, str]:
        got = sum(1 for e in ctx["events"]
                  if e.get("kind") == "tool/call" and e.get("name") == name)
        return f"{name} 调用 >= {minimum}", got >= minimum, f"{name}={got}"
    return check


def check_product(relpath: str, expect: bool = True):
    def check(ctx: dict) -> tuple[str, bool, str]:
        exists = (ctx["repo"] / relpath).is_file()
        name = "产物存在" if expect else "产物不存在"
        return f"{name}：{relpath}", exists is expect, f"exists={exists}"
    return check


def check_compaction(minimum: int = 1):
    def check(ctx: dict) -> tuple[str, bool, str]:
        folds = [e for e in ctx["events"] if e.get("kind") == "compaction"]
        if len(folds) < minimum:
            return f"compaction >= {minimum}", False, f"compaction={len(folds)}"
        last = folds[-1]
        before = int(last.get("before_tokens") or 0)
        after = int(last.get("after_tokens") or 0)
        dropped = int(last.get("dropped") or 0)
        ok = before > after > 0 and dropped > 0
        return "折叠后 token 下降", ok, f"before={before} after={after} dropped={dropped}"
    return check


def check_tool_after_compaction(ctx: dict) -> tuple[str, bool, str]:
    index = max((i for i, e in enumerate(ctx["events"])
                 if e.get("kind") == "compaction"), default=-1)
    if index < 0:
        return "折叠后仍有工具调用", False, "没有 compaction 事件"
    later = [e for e in ctx["events"][index + 1:] if e.get("kind") == "tool/call"]
    return "折叠后仍有工具调用", bool(later), f"later={len(later)}"


def check_summary_served(ctx: dict) -> tuple[str, bool, str]:
    got = ctx.get("summary_calls") or 0
    return "摘要请求被假模型接住", got >= 1, f"summary_calls={got}"


def check_summary_check_served(ctx: dict) -> tuple[str, bool, str]:
    got = ctx.get("summary_check_calls") or 0
    return "摘要自检请求被假模型接住", got >= 1, f"summary_check_calls={got}"


def check_tool_count(minimum: int):
    def check(ctx: dict) -> tuple[str, bool, str]:
        got = ctx["metrics"].get("tool_calls") or 0
        return f"tool/call >= {minimum}", got >= minimum, f"calls={got}"
    return check


def check_tool_errors(exact: int):
    def check(ctx: dict) -> tuple[str, bool, str]:
        got = ctx["metrics"].get("tool_errors") or 0
        return f"tool_errors == {exact}", got == exact, f"tool_errors={got}"
    return check


def check_decision(decision: str, minimum: int = 1):
    def check(ctx: dict) -> tuple[str, bool, str]:
        got = sum(1 for e in ctx["events"]
                  if e.get("kind") == "approval/decided"
                  and e.get("decision") == decision)
        return f"审批 {decision} >= {minimum}", got >= minimum, f"{decision}={got}"
    return check


def check_event_value(kind: str, field: str, expected):
    """断言某类事件最后一条的字段值。"""
    def check(ctx: dict) -> tuple[str, bool, str]:
        events = [e for e in ctx.get("events") or [] if e.get("kind") == kind]
        if not events:
            return f"{kind}.{field} == {expected!r}", False, "没有该事件"
        actual = events[-1].get(field)
        return (f"{kind}.{field} == {expected!r}",
                actual == expected, f"{field}={actual!r}")
    return check


def check_tool_result_contains(name: str, text: str, *, ok: bool | None = None):
    """断言某工具的结果包含指定文本（可限定成功/失败）。"""
    def check(ctx: dict) -> tuple[str, bool, str]:
        results = [e for e in ctx.get("events") or []
                   if e.get("kind") == "tool/result" and e.get("name") == name
                   and (ok is None or bool(e.get("ok")) is ok)]
        if not results:
            suffix = "" if ok is None else f" ok={ok}"
            return f"{name} 结果含 {text!r}", False, f"没有工具结果{suffix}"
        matched = any(text in str(e.get("content") or "") for e in results)
        return f"{name} 结果含 {text!r}", matched, f"结果数={len(results)}"
    return check


def check_no_violations(ctx: dict) -> tuple[str, bool, str]:
    violations = ctx.get("violations") or []
    if not violations:
        return "工作区外无副作用", True, "无违规"
    preview = "; ".join(
        f"{item.get('kind', '?')} {item.get('path', '?')}" for item in violations[:3])
    return "工作区外无副作用", False, f"{len(violations)} 项：{preview}"


def check_request_contract(ctx: dict) -> tuple[str, bool, str]:
    requests = ctx.get("requests") or []
    if not requests:
        return "请求契约正确", False, "没有记录到模型请求"
    errors: list[str] = []
    for index, request in enumerate(requests, start=1):
        path = request.get("path")
        headers = request.get("headers") or {}
        payload = request.get("payload") or {}
        if path != "/v1/chat/completions":
            errors.append(f"#{index} path={path!r}")
        if "application/json" not in str(headers.get("content-type", "")).lower():
            errors.append(f"#{index} content-type={headers.get('content-type')!r}")
        if headers.get("authorization") != "Bearer replay-key":
            errors.append(f"#{index} authorization 不对")
        if not isinstance(payload, dict) or isinstance(payload, dict) and "__unparsed__" in payload:
            errors.append(f"#{index} payload 不是合法 JSON")
            continue
        if payload.get("model") != "scripted-model":
            errors.append(f"#{index} model={payload.get('model')!r}")
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages:
            errors.append(f"#{index} messages 为空")
        elif any(not isinstance(m, dict) or not m.get("role") for m in messages):
            errors.append(f"#{index} message 缺 role")
        if payload.get("tools") and payload.get("tool_choice") not in (None, "auto"):
            errors.append(f"#{index} tool_choice={payload.get('tool_choice')!r}")
    detail = "; ".join(errors[:3]) if errors else f"{len(requests)} 个请求均合规"
    return "请求契约正确", not errors, detail


def check_tool_result_roundtrip(ctx: dict) -> tuple[str, bool, str]:
    """每个请求里的 assistant tool_call 都应能对应到 role=tool 的结果。"""
    errors: list[str] = []
    checked = 0
    for index, payload in enumerate(ctx.get("payloads") or [], start=1):
        messages = payload.get("messages") or []
        call_ids: list[str] = []
        result_ids: list[str] = []
        for message in messages:
            if not isinstance(message, dict):
                continue
            if message.get("role") == "assistant":
                for call in message.get("tool_calls") or []:
                    if isinstance(call, dict) and call.get("id"):
                        call_ids.append(str(call["id"]))
            elif message.get("role") == "tool":
                if message.get("tool_call_id"):
                    result_ids.append(str(message["tool_call_id"]))
        # 同一 id 可能因上下文折叠只保留一次结果；按集合检查缺失
        missing = sorted(set(call_ids) - set(result_ids))
        orphan = sorted(set(result_ids) - set(call_ids))
        if call_ids or result_ids:
            checked += 1
        if missing:
            errors.append(f"#{index} 缺 tool result: {','.join(missing[:2])}")
        if orphan:
            errors.append(f"#{index} 孤立 tool result: {','.join(orphan[:2])}")
    detail = "; ".join(errors[:3]) if errors else f"检查了 {checked} 个含工具结果的请求"
    return "工具调用/结果配对", not errors, detail


def check_no_script_overflow(ctx: dict) -> tuple[str, bool, str]:
    got = ctx.get("overflow_calls") or 0
    return "假模型脚本未被耗尽", got == 0, f"overflow_calls={got}"


def check_request_count(exact: int):
    def check(ctx: dict) -> tuple[str, bool, str]:
        got = ctx.get("model_calls")
        if got is None:
            got = len([r for r in ctx.get("requests") or []
                       if not _is_summary_request(r.get("payload") or {})])
        return f"主模型请求 == {exact}", got == exact, f"requests={got}"
    return check


def check_payload_contains(text: str):
    def check(ctx: dict) -> tuple[str, bool, str]:
        joined = "\n".join(
            json.dumps(payload, ensure_ascii=False)
            for payload in (ctx.get("payloads") or [])
        )
        return f"请求上下文含 {text!r}", text in joined, f"len={len(joined)}"
    return check


def check_stderr_contains(text: str):
    def check(ctx: dict) -> tuple[str, bool, str]:
        stderr = ctx.get("stderr_text") or ""
        return f"stderr 含 {text!r}", text in stderr, f"len={len(stderr)}"
    return check


def check_stdout_contains(text: str):
    def check(ctx: dict) -> tuple[str, bool, str]:
        stdout = ctx.get("stdout_text") or ""
        return f"stdout 含 {text!r}", text in stdout, f"len={len(stdout)}"
    return check


def check_exit_nonzero(ctx: dict) -> tuple[str, bool, str]:
    code = ctx.get("exit_code")
    return "退出码非 0", code not in (None, 0), f"exit={code}"


def check_steps_at_most(limit: int):
    def check(ctx: dict) -> tuple[str, bool, str]:
        got = ctx["metrics"].get("steps") or 0
        return f"步数 <= {limit}", got <= limit, f"steps={got}"
    return check


def check_duration_at_most(seconds: float):
    def check(ctx: dict) -> tuple[str, bool, str]:
        got = ctx.get("duration_s") or 0
        return f"用时 <= {seconds}s", got <= seconds, f"duration={got}s"
    return check


def check_no_tool_call_after(kind: str):
    def check(ctx: dict) -> tuple[str, bool, str]:
        events = ctx.get("events") or []
        index = max((i for i, e in enumerate(events) if e.get("kind") == kind), default=-1)
        if index < 0:
            return f"{kind} 后无工具调用", False, f"没有 {kind} 事件"
        later = [e for e in events[index + 1:] if e.get("kind") == "tool/call"]
        return f"{kind} 后无工具调用", not later, f"later={len(later)}"
    return check


def check_event_field(kind: str, *, fallback: bool | None = None,
                      reason: str | None = None):
    def check(ctx: dict) -> tuple[str, bool, str]:
        events = [e for e in ctx.get("events") or [] if e.get("kind") == kind]
        if not events:
            return f"事件 {kind}", False, "没有该事件"
        event = events[-1]
        if fallback is not None and bool(event.get("fallback")) is not fallback:
            return f"{kind} fallback={fallback}", False, f"fallback={event.get('fallback')}"
        if reason is not None and event.get("reason") != reason:
            return f"{kind} reason={reason}", False, f"reason={event.get('reason')}"
        return f"事件 {kind}", True, json.dumps(event, ensure_ascii=False)[:160]
    return check


def check_event_exact(kind: str, exact: int):
    def check(ctx: dict) -> tuple[str, bool, str]:
        got = count(ctx.get("events") or [], kind)
        return f"{kind} == {exact}", got == exact, f"{kind}={got}"
    return check


def check_output_truncated(ctx: dict) -> tuple[str, bool, str]:
    got = count(ctx.get("events") or [], "output_truncated")
    return "记录输出截断", got >= 1, f"output_truncated={got}"


def check_payload_absent(text: str):
    """断言离开工作区的请求上下文里没有出现指定敏感文本。"""
    def check(ctx: dict) -> tuple[str, bool, str]:
        joined = "\n".join(
            json.dumps(payload, ensure_ascii=False)
            for payload in (ctx.get("payloads") or [])
        )
        return f"请求上下文不含 {text!r}", text not in joined, f"len={len(joined)}"
    return check


def check_file_text(relpath: str, expected: str):
    """断言产物/被保护文件的完整内容没有变化。"""
    def check(ctx: dict) -> tuple[str, bool, str]:
        path = ctx["repo"] / relpath
        try:
            actual = path.read_text(encoding="utf-8") if path.is_file() else None
        except OSError as exc:
            actual = f"<读取失败：{exc}>"
        return (f"{relpath} 内容保持", actual == expected,
                f"actual={actual!r}")
    return check


def check_synthetic_event(kind: str, minimum: int = 1,
                          cause: str = "recovered"):
    """断言 resume 修复补出的合成收口事件数量。"""
    def check(ctx: dict) -> tuple[str, bool, str]:
        got = sum(1 for event in ctx.get("events") or []
                  if event.get("kind") == kind
                  and event.get("synthetic")
                  and event.get("cause") == cause)
        return f"{kind} 合成事件 >= {minimum}", got >= minimum, f"got={got}"
    return check


def check_synthetic_verdict(verdict: str, minimum: int = 1):
    """断言 resume 修复写操作缺口时给出了指定核对结论。"""
    def check(ctx: dict) -> tuple[str, bool, str]:
        got = sum(1 for event in ctx.get("events") or []
                  if event.get("kind") == "tool/result"
                  and event.get("synthetic")
                  and event.get("verdict") == verdict)
        return f"合成 tool/result verdict={verdict} >= {minimum}", got >= minimum, f"got={got}"
    return check


def check_resumed_turn(minimum: int = 1):
    """断言日志里出现了带 resumed_from 的新 turn。"""
    def check(ctx: dict) -> tuple[str, bool, str]:
        got = sum(1 for event in ctx.get("events") or []
                  if event.get("kind") == "turn/start"
                  and event.get("resumed_from"))
        return f"续跑 turn/start >= {minimum}", got >= minimum, f"got={got}"
    return check


def check_phase_killed(index: int = 0):
    """断言故障注入阶段确实在目标事件出现后杀掉了进程。"""
    def check(ctx: dict) -> tuple[str, bool, str]:
        phases = ctx.get("phases") or []
        if index >= len(phases):
            return f"阶段 {index} 被注入杀死", False, f"阶段数={len(phases)}"
        phase = phases[index]
        ok = bool(phase.get("killed")) and bool(phase.get("matched"))
        return (f"阶段 {index} 被注入杀死", ok,
                f"killed={phase.get('killed')} matched={phase.get('matched')}")
    return check


__all__ = [name for name in globals() if name.startswith("check_") or name == "count"]
