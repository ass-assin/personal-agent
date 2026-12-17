"""L2 场景：AgentRuntime 子 agent 回合与父 inbox 通知。"""

from __future__ import annotations

import json

from ..checks import (
    check_event_min,
    check_exit_zero,
    check_final_contains,
    check_payload_contains,
    check_turn_end,
)
from ..harness import http_error, msg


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
