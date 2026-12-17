"""L2 场景：交互模式下的多轮对话。"""

from __future__ import annotations

from ..checks import *
from ..harness import calls, msg


def _slow(entry: dict, seconds: float = 0.8) -> dict:
    """让假模型响应延迟返回，给 turn 中的输入留出注入窗口。"""
    return {**entry, "__delay__": seconds}


def scenario_interactive_multiturn() -> dict:
    """两条用户消息走同一个 REPL，第二轮模型要看见第一轮的问答。"""
    return {
        "id": "interactive-multiturn",
        "fixture": "01-summarize",
        "interactive": [
            "记住一句话：缓存条目必须设置过期时间。",
            "再读一下 work/a.md，然后确认你记得第一轮。",
            "/exit",
        ],
        "script": [
            msg("TURN_ONE_ANSWER 第一轮记住了。"),
            calls(("read_file", {"path": "work/a.md"})),
            msg("TURN_TWO_ANSWER 已读完文件，也记得第一轮。"),
        ],
        "expected_requests": 3,
        "checks": [
            check_event_min("user", 2),
            check_event_exact("turn/end", 2),
            check_tool_named("read_file"),
            check_payload_contains("TURN_ONE_ANSWER"),
            check_payload_contains("缓存条目必须设置过期时间"),
            check_final_contains("TURN_TWO_ANSWER"),
            check_stdout_contains("交互模式"),
            check_turn_end("completed"),
            check_exit_zero,
        ],
    }


def scenario_interactive_steer() -> dict:
    """运行中的用户输入进入 steer 队列，在下一步以信封字段注入同一 turn。"""
    return {
        "id": "interactive-steer",
        "fixture": "01-summarize",
        "interactive": ["第一轮任务", "/exit"],
        "interactive_extra": [
            {"after_calls": 1, "line": "中途补充"},
        ],
        "script": [
            _slow(calls(("read_file", {"path": "work/a.md"}))),
            msg("TURN_ONE_FINAL 已结合中途补充完成。"),
        ],
        "expected_requests": 2,
        "checks": [
            check_event_exact("turn/start", 1),
            check_event_exact("turn/end", 1),
            check_event_exact("user/inject", 1),
            check_event_value("user/inject", "content", "中途补充"),
            check_event_value("user/inject", "sender", "user"),
            check_event_value("user/inject", "message_kind", "steer"),
            check_event_value("user/inject", "source_type", "chat"),
            check_event_min("user", 1),
            check_payload_contains("中途补充"),
            check_tool_named("read_file"),
            check_final_contains("TURN_ONE_FINAL"),
            check_turn_end("completed"),
            check_exit_zero,
        ],
    }


def scenario_interactive_steer_final_answer() -> dict:
    """最终回答前到达的 steer 会让同一 turn 继续下一个 step，而不是直接收口。"""
    return {
        "id": "interactive-steer-final-answer",
        "fixture": "01-summarize",
        "interactive": ["第一轮任务", "/exit"],
        "interactive_extra": [
            {"after_calls": 1, "line": "再补充一点"},
        ],
        "script": [
            _slow(msg("初版回答")),
            msg("最终回答"),
        ],
        "expected_requests": 2,
        "checks": [
            check_event_exact("turn/start", 1),
            check_event_exact("turn/end", 1),
            check_event_exact("user/inject", 1),
            check_event_value("user/inject", "content", "再补充一点"),
            check_event_value("user/inject", "message_kind", "steer"),
            check_event_value("user/inject", "step", 2),
            check_payload_contains("初版回答"),
            check_payload_contains("再补充一点"),
            check_final_contains("最终回答"),
            check_turn_end("completed"),
            check_exit_zero,
        ],
    }


def scenario_interactive_steer_requeue() -> dict:
    """本轮步数用尽后未注入的 steer 转入下一轮，不能丢失或被塞进已收口历史。"""
    return {
        "id": "interactive-steer-requeue",
        "fixture": "01-summarize",
        "max_steps": 1,
        "interactive": ["第一轮任务", "/exit"],
        "interactive_extra": [
            {"after_calls": 1, "line": "补充下一轮"},
        ],
        "script": [
            _slow(msg("第一轮完成")),
            msg("第二轮完成"),
        ],
        "expected_requests": 2,
        "checks": [
            check_event_exact("user", 2),
            check_event_exact("turn/start", 2),
            check_event_value("turn/start", "task", "补充下一轮"),
            check_event_exact("user/inject", 0),
            check_payload_contains("第一轮完成"),
            check_payload_contains("补充下一轮"),
            check_final_contains("第二轮完成"),
            check_turn_end("completed"),
            check_exit_zero,
        ],
    }
