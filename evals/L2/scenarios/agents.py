"""L2 场景：AgentRuntime 子 agent 回合与父 inbox 通知。"""

from __future__ import annotations

import json

from ..checks import (
    check_event_min,
    check_exit_zero,
    check_final_contains,
    check_payload_contains,
    check_tool_named,
    check_tool_result_contains,
    check_turn_end,
)
from ..harness import Script, RoutedScript, calls, http_error, msg


def _load_result(ctx: dict) -> dict | None:
    path = ctx["repo"] / "work" / "agent-turn-result.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _result_check(label: str, predicate):
    def check(ctx: dict) -> tuple[str, bool, str]:
        result = _load_result(ctx)
        ok = isinstance(result, dict) and bool(predicate(result))
        detail = (json.dumps(result, ensure_ascii=False)[:240]
                  if result is not None else "缺少结果文件")
        return label, ok, detail
    return check


def _turn_agent(agent_id: str):
    def check(ctx: dict) -> tuple[str, bool, str]:
        ids = [event.get("agent_id") for event in ctx["events"]
               if event.get("kind") == "turn/start"]
        return f"turn/start agent_id={agent_id}", agent_id in ids, f"agent_ids={ids}"
    return check


def _event_fields(kind: str, *, contains: str | None = None, **fields):
    def check(ctx: dict) -> tuple[str, bool, str]:
        for event in ctx["events"]:
            if event.get("kind") != kind:
                continue
            if any(event.get(key) != value for key, value in fields.items()):
                continue
            if contains is not None and contains not in str(event.get("content") or ""):
                continue
            return (f"事件 {kind} 字段/内容匹配", True,
                    json.dumps(event, ensure_ascii=False)[:240])
        return (f"事件 {kind} 字段/内容匹配", False,
                f"kind={kind} fields={fields} contains={contains!r}")
    return check


def scenario_agent_turn_basic() -> dict:
    return {
        "id": "agent-turn-basic",
        "driver": "evals/L2/drivers/agent_turn.py",
        "driver_args": ["basic"],
        "script": [msg("子任务完成")],
        "expected_requests": 1,
        "checks": [
            check_exit_zero,
            check_event_min("turn/start", 1),
            check_event_min("step/end", 1),
            check_turn_end("completed"),
            check_final_contains("子任务完成"),
            _turn_agent("worker-1"),
            _result_check("子 agent 返回最终回答",
                          lambda r: r.get("answer") == "子任务完成"),
            _result_check(
                "空闲父级收到子 agent notice",
                lambda r: (r.get("notice") or {}).get("kind") == "notice"
                and (r.get("notice") or {}).get("sender") == "worker"
                and (r.get("notice") or {}).get("source_type") == "agent"
                and (r.get("notice") or {}).get("text") == "子任务完成"),
            _result_check("通知已被父级消费", lambda r: r.get("queued") == 0),
        ],
    }


def scenario_agent_turn_failure() -> dict:
    return {
        "id": "agent-turn-failure",
        "driver": "evals/L2/drivers/agent_turn.py",
        "driver_args": ["failure"],
        "script": [http_error(401, '{"error":{"message":"bad key"}}')],
        "expected_requests": 1,
        "checks": [
            check_exit_zero,
            check_event_min("turn/end", 1),
            check_turn_end("error"),
            _turn_agent("worker-1"),
            _result_check("子 turn 异常被抛出", lambda r: bool(r.get("error_type"))),
            _result_check(
                "父级收到失败 notice",
                lambda r: (r.get("notice") or {}).get("kind") == "notice"
                and (r.get("notice") or {}).get("sender") == "worker"
                and "执行失败" in str((r.get("notice") or {}).get("text") or ""),
            ),
            _result_check("失败通知已被消费", lambda r: r.get("queued") == 0),
        ],
    }


def scenario_agent_turn_notify_false() -> dict:
    return {
        "id": "agent-turn-notify-false",
        "driver": "evals/L2/drivers/agent_turn.py",
        "driver_args": ["notify-false"],
        "script": [msg("静默完成")],
        "expected_requests": 1,
        "checks": [
            check_exit_zero,
            check_turn_end("completed"),
            check_final_contains("静默完成"),
            _turn_agent("worker-1"),
            _result_check("子 agent 返回最终回答",
                          lambda r: r.get("answer") == "静默完成"),
            _result_check("父级 inbox 无通知",
                          lambda r: r.get("notice") is None and r.get("queued") == 0),
        ],
    }


def scenario_agent_turn_two_children() -> dict:
    return {
        "id": "agent-turn-two-children",
        "driver": "evals/L2/drivers/agent_turn.py",
        "driver_args": ["two-children"],
        "script": [msg("甲完成"), msg("乙完成")],
        "expected_requests": 2,
        "checks": [
            check_exit_zero,
            check_turn_end("completed"),
            check_final_contains("甲完成"),
            _turn_agent("alpha-1"),
            _result_check("两个子 agent 依次返回回答",
                          lambda r: r.get("answers") == ["甲完成", "乙完成"]),
            _result_check(
                "父级按顺序收到两条 notice",
                lambda r: [n.get("sender") for n in (r.get("notices") or [])]
                == ["alpha", "beta"]
                and [n.get("text") for n in (r.get("notices") or [])]
                == ["甲完成", "乙完成"]
                and all(n.get("kind") == "notice"
                        for n in (r.get("notices") or [])),
            ),
            _result_check("通知队列已清空", lambda r: r.get("queued") == 0),
        ],
    }


def scenario_agent_turn_running_parent() -> dict:
    return {
        "id": "agent-turn-running-parent",
        "driver": "evals/L2/drivers/agent_turn.py",
        "driver_args": ["parent-running"],
        "script": [
            {**msg("父级初步回答"), "__delay__": 2.0},
            msg("子任务结果"),
            msg("父级收到子结果"),
        ],
        "expected_requests": 3,
        "checks": [
            check_exit_zero,
            check_event_min("turn/start", 1),
            check_event_min("step/start", 2),
            check_event_min("user/inject", 1),
            _turn_agent("root-1"),
            _event_fields("user/inject", contains="子任务结果",
                          source_type="agent", sender="worker",
                          message_kind="steer"),
            check_payload_contains("子任务结果"),
            check_turn_end("completed"),
            check_final_contains("父级收到子结果"),
            _result_check(
                "运行中的父级通过 steer 收到子结果",
                lambda r: r.get("parent_started") is True
                and r.get("parent_answer") == "父级收到子结果"
                and r.get("child_answer") == "子任务结果"
                and r.get("queued") == 0,
            ),
        ],
    }


_CHILD_MARKER = "L2_CHILD_TASK"
_FOLLOWUP_MARKER = "L2_FOLLOWUP"


def _user_text(payload: dict) -> str:
    return "\n".join(
        str(message.get("content") or "")
        for message in payload.get("messages") or []
        if isinstance(message, dict) and message.get("role") == "user"
    )


def _route_child(payload: dict) -> str:
    # 只检查 user 消息：root 的后续请求历史里会携带包含子任务 prompt 的
    # assistant tool_calls，不能据此把 root 误判为 child。
    text = _user_text(payload)
    return "child" if (_CHILD_MARKER in text or _FOLLOWUP_MARKER in text) else "root"


def _child_second_reply(payload: dict) -> dict:
    if _FOLLOWUP_MARKER in _user_text(payload):
        return msg("子结果：已收到跟进")
    return msg("子结果：缺少跟进")


def scenario_agent_tool_spawn_wait() -> dict:
    root = Script([
        calls(("spawn_agent", {
            "prompt": f"{_CHILD_MARKER}: 子任务",
            "name": "worker",
        })),
        calls(("list_agents", {})),
        calls(("wait_agent", {"target": "worker", "timeout_seconds": 10})),
        msg("主完成：子结果"),
    ])
    child = Script([msg("子结果")])
    return {
        "id": "agent-tool-spawn-wait",
        "prompt": "L2_ROOT_TASK：主任务",
        "script": RoutedScript(_route_child, {"root": root, "child": child}),
        "expected_requests": 5,
        "checks": [
            check_exit_zero,
            check_event_min("turn/start", 1),
            check_turn_end("completed"),
            check_final_contains("主完成：子结果"),
            check_tool_named("spawn_agent"),
            check_tool_named("list_agents"),
            check_tool_named("wait_agent"),
            check_tool_result_contains("spawn_agent", "已启动子 agent worker"),
            check_tool_result_contains("list_agents", "worker"),
            check_tool_result_contains("wait_agent", "子结果"),
            _event_fields("user/inject", contains="子结果",
                          source_type="agent", sender="worker",
                          message_kind="steer"),
        ],
    }


def scenario_agent_tool_send_idle() -> dict:
    root = Script([
        calls(("spawn_agent", {
            "prompt": f"{_CHILD_MARKER}: 第一轮",
            "name": "worker",
        })),
        calls(("wait_agent", {"target": "worker", "timeout_seconds": 10})),
        calls(("send_message", {
            "target": "worker",
            "message": f"{_FOLLOWUP_MARKER}: 补充要求",
        })),
        calls(("wait_agent", {"target": "worker", "timeout_seconds": 10})),
        msg("主完成两轮"),
    ])
    child = Script([msg("子结果一"), msg("子结果二")])
    return {
        "id": "agent-tool-send-idle",
        "prompt": "L2_ROOT_TASK：主任务两轮",
        "script": RoutedScript(_route_child, {"root": root, "child": child}),
        "expected_requests": 7,
        "checks": [
            check_exit_zero,
            check_turn_end("completed"),
            check_final_contains("主完成两轮"),
            check_tool_named("spawn_agent"),
            check_tool_named("wait_agent", 2),
            check_tool_named("send_message"),
            check_tool_result_contains("send_message", "并唤醒它开始运行"),
            check_tool_result_contains("wait_agent", "子结果二"),
            check_event_min("user/inject", 2),
            check_payload_contains("子结果二"),
        ],
    }


def scenario_agent_tool_send_running() -> dict:
    root = Script([
        calls(("spawn_agent", {
            "prompt": f"{_CHILD_MARKER}: 初始任务",
            "name": "worker",
        })),
        calls(("send_message", {
            "target": "worker",
            "message": f"{_FOLLOWUP_MARKER}: 调整方向",
        })),
        calls(("wait_agent", {"target": "worker", "timeout_seconds": 10})),
        msg("主完成：收到跟进"),
    ])
    child = Script([
        {**calls(("list_agents", {})), "__delay__": 1.5},
        _child_second_reply,
    ])
    return {
        "id": "agent-tool-send-running",
        "prompt": "L2_ROOT_TASK：运行时追加要求",
        "script": RoutedScript(_route_child, {"root": root, "child": child}),
        "expected_requests": 6,
        "checks": [
            check_exit_zero,
            check_turn_end("completed"),
            check_final_contains("主完成：收到跟进"),
            check_tool_named("spawn_agent"),
            check_tool_named("send_message"),
            check_tool_named("wait_agent"),
            check_tool_result_contains("send_message", "正在运行"),
            check_tool_result_contains("wait_agent", "子结果：已收到跟进"),
            _event_fields("user/inject", contains="已收到跟进",
                          source_type="agent", sender="worker",
                          message_kind="steer"),
        ],
    }


def scenario_agent_tool_interrupt() -> dict:
    root = Script([
        calls(("spawn_agent", {
            "prompt": f"{_CHILD_MARKER}: 长任务",
            "name": "slow",
        })),
        calls(("interrupt_agent", {"target": "slow"})),
        calls(("wait_agent", {"target": "slow", "timeout_seconds": 10})),
        msg("父完成"),
    ])
    child = Script([{**msg("迟到的回答"), "__delay__": 1.0}])
    return {
        "id": "agent-tool-interrupt",
        "prompt": "L2_ROOT_TASK：中断子任务",
        "script": RoutedScript(_route_child, {"root": root, "child": child}),
        "checks": [
            check_exit_zero,
            check_turn_end("completed"),
            check_final_contains("父完成"),
            check_tool_named("spawn_agent"),
            check_tool_named("interrupt_agent"),
            check_tool_named("wait_agent"),
            check_tool_result_contains("interrupt_agent", "已请求中断"),
            check_tool_result_contains("wait_agent", "执行失败"),
            _event_fields("user/inject", contains="已被中断",
                          source_type="agent", sender="slow",
                          message_kind="steer"),
        ],
    }
