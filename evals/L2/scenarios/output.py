"""L2 场景：output。"""

from __future__ import annotations

from ..harness import calls, msg
from ..checks import *

def scenario_args_object() -> dict:
    """arguments 是对象而不是字符串：要么归一，要么报参数错，不能崩。"""
    return {
        "id": "args-object",
        "fixture": "01-summarize",
        "prompt": "读一份材料。",
        "script": [{
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None,
                "tool_calls": [{"id": "call_1", "type": "function",
                                "function": {"name": "read_file",
                                             "arguments": {"path": "work/a.md"}}}],
            }}],
            "usage": {"prompt_tokens": 1200, "completion_tokens": 20},
        }, msg("读完给结论。")],
        "expected_requests": 2,
        "checks": [check_event_min("tool/call", 1), check_final_answer,
                   check_turn_end("completed"), check_exit_zero],
    }


def scenario_content_plus_calls() -> dict:
    """正文和工具调用同时出现：先执行调用，别把半截话当结论。"""
    return {
        "id": "content-plus-calls",
        "fixture": "01-summarize",
        "prompt": "读一份材料。",
        "script": [{
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": "我先读一下文件。",
                "tool_calls": [{"id": "call_1", "type": "function",
                                "function": {"name": "read_file",
                                             "arguments": "{\"path\": \"work/a.md\"}"}}],
            }}],
            "usage": {"prompt_tokens": 1200, "completion_tokens": 20},
        }, msg("读完了。")],
        "expected_requests": 2,
        "checks": [check_event_min("tool/call", 1), check_final_answer,
                   check_turn_end("completed"), check_exit_zero],
    }


def scenario_empty_calls() -> dict:
    """tool_calls 是空列表 + 有正文：应当当普通回答收口。"""
    return {
        "id": "empty-calls",
        "fixture": "01-summarize",
        "prompt": "直接回答。",
        "script": [{
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": "这是我的回答。", "tool_calls": [],
            }}],
            "usage": {"prompt_tokens": 1200, "completion_tokens": 20},
        }],
        "expected_requests": 1,
        "checks": [check_final_answer, check_turn_end("completed"), check_exit_zero],
    }


def scenario_finish_length() -> dict:
    """finish_reason=length：记截断事件，但不能把半截话静默当完成。"""
    return {
        "id": "finish-length",
        "fixture": "01-summarize",
        "prompt": "给个很长的回答。",
        "script": [{
            "choices": [{"index": 0, "finish_reason": "length", "message": {
                "role": "assistant", "content": "半句话就断了",
            }}],
            "usage": {"prompt_tokens": 1200, "completion_tokens": 20},
        }, msg("这是完整结论。")],
        "expected_requests": 1,
        "checks": [check_event_min("output_truncated", 1), check_final_answer,
                   check_event_field("final_answer", fallback=False),
                   check_turn_end("completed"), check_exit_zero],
    }


def scenario_finish_length_empty() -> dict:
    """截断成空正文：必须补问一次；补问成功要标记 fallback，不能静默结束。"""
    return {
        "id": "finish-length-empty",
        "fixture": "01-summarize",
        "prompt": "给个很长的回答。",
        "script": [{
            "choices": [{"index": 0, "finish_reason": "length", "message": {
                "role": "assistant", "content": "",
            }}],
            "usage": {"prompt_tokens": 1200, "completion_tokens": 20},
        }, msg("补问后的完整结论。")],
        "expected_requests": 2,
        "checks": [check_event_min("output_truncated", 1),
                   check_event_field("final_answer", fallback=True),
                   check_final_contains("补问后的完整结论"),
                   check_turn_end("completed"), check_exit_zero],
    }


def scenario_usage_missing() -> dict:
    """响应没有 usage：校准回退，不能因为算不出 token 就崩。"""
    return {
        "id": "usage-missing",
        "fixture": "01-summarize",
        "prompt": "直接回答。",
        "script": [{
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": "没有 usage 也能收尾。",
            }}],
        }],
        "expected_requests": 1,
        "checks": [check_final_answer, check_turn_end("completed"), check_exit_zero],
    }
