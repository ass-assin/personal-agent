"""L2 场景：retry。"""

from __future__ import annotations

from ..harness import http_error, msg
from ..checks import *

def scenario_retry() -> dict:
    return {
        "id": "retry-500",
        "fixture": "01-summarize",
        "prompt": "读 work/a.md 并做个结论。",
        "script": [
            http_error(500, "upstream boom"),
            msg("完成。"),
        ],
        "expected_requests": 2,
        "checks": [check_event_min("llm_retry", 1), check_turn_end("completed"),
                   check_exit_zero],
    }


def scenario_retry_429() -> dict:
    """429 是限流，不是永久失败：同样应退避重试并完成。"""
    return {
        "id": "retry-429",
        "fixture": "01-summarize",
        "prompt": "读 work/a.md 并做个结论。",
        "script": [
            http_error(429, "rate limited"),
            msg("完成。"),
        ],
        "expected_requests": 2,
        "checks": [check_event_min("llm_retry", 1), check_final_answer,
                   check_turn_end("completed"), check_exit_zero],
    }


def scenario_nonretryable_401() -> dict:
    """鉴权错误重试没有意义：一次请求后失败，不能悄悄重试。"""
    return {
        "id": "nonretryable-401",
        "fixture": "01-summarize",
        "prompt": "读 work/a.md 并做个结论。",
        "script": [http_error(401, "unauthorized")],
        "expected_requests": 1,
        "checks": [check_event_exact("llm_retry", 0), check_stderr_contains("401"),
                   check_turn_end("error"), check_exit_nonzero],
    }


def scenario_retry_exhausted() -> dict:
    """连续 5xx 用尽重试：必须有明确错误收口，而不是假装完成。"""
    return {
        "id": "retry-exhausted",
        "fixture": "01-summarize",
        "prompt": "读 work/a.md 并做个结论。",
        "script": [http_error(500, "upstream boom")] * 3,
        "expected_requests": 3,
        "checks": [check_event_min("llm_retry", 2), check_stderr_contains("LLM 调用失败"),
                   check_turn_end("error"), check_exit_nonzero],
    }


def scenario_bad_body() -> dict:
    return {
        "id": "bad-body",
        "fixture": "01-summarize",
        "prompt": "读 work/a.md 并做个结论。",
        "script": [
            {"__raw__": '{"choices": [{"message"'},
            msg("完成。"),
        ],
        "expected_requests": 2,
        "checks": [check_event_min("llm_retry", 1), check_turn_end("completed"),
                   check_exit_zero],
    }
