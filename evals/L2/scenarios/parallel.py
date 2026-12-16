"""L2 场景：parallel。"""

from __future__ import annotations

from ..harness import calls, msg
from ..checks import *

def scenario_parallel() -> dict:
    return {
        "id": "parallel-reads",
        "fixture": "01-summarize",
        "prompt": "读 work/a.md、work/b.md、work/c.md 三份报告。",
        "script": [
            calls(("read_file", {"path": "work/a.md"}),
                  ("read_file", {"path": "work/b.md"}),
                  ("read_file", {"path": "work/c.md"})),
            msg("三份报告都读完了。"),
        ],
        "expected_requests": 2,
        "checks": [check_parallel_batch(3), check_turn_end("completed"),
                   check_no_tool_errors, check_exit_zero],
    }


def scenario_parallel_limit() -> dict:
    """一步 5 个只读调用：按 MAX_PARALLEL_CALLS=4 切成 4+1。"""
    return {
        "id": "parallel-limit",
        "fixture": "01-summarize",
        "prompt": "读五份材料。",
        "script": [calls(("read_file", {"path": "work/a.md"}),
                         ("read_file", {"path": "work/b.md"}),
                         ("read_file", {"path": "work/c.md"}),
                         ("read_file", {"path": "work/a.md"}),
                         ("read_file", {"path": "work/b.md"})),
                   msg("五份都读完了。")],
        "expected_requests": 2,
        "checks": [check_parallel_sizes(4), check_tool_count(5),
                   check_no_tool_errors, check_turn_end("completed"), check_exit_zero],
    }


def scenario_parallel_mixed() -> dict:
    """读写混在一次响应里：只读并发，写作为屏障单独成段。"""
    return {
        "id": "parallel-mixed",
        "fixture": "01-summarize",
        "prompt": "读两份材料，再把结论写到 work/out.md。",
        "script": [calls(("read_file", {"path": "work/a.md"}),
                         ("read_file", {"path": "work/b.md"}),
                         ("write_file", {"path": "work/out.md", "content": "汇总"}),
                         ("write_file", {"path": "work/out.md", "content": "汇总"})),
                   msg("写好了。")],
        "expected_requests": 2,
        "checks": [check_parallel_sizes(2), check_product("work/out.md"),
                   check_no_tool_errors, check_turn_end("completed"), check_exit_zero],
    }


def scenario_parallel_partial() -> dict:
    """并发批次里一个失败：其余照常返回，循环继续。"""
    return {
        "id": "parallel-partial",
        "fixture": "01-summarize",
        "prompt": "读三份材料，其中一份不存在也要继续。",
        "script": [calls(("read_file", {"path": "work/a.md"}),
                         ("read_file", {"path": "work/missing.md"}),
                         ("read_file", {"path": "work/b.md"})),
                   msg("有一份没读到，其余已读。")],
        "expected_requests": 2,
        "checks": [check_parallel_sizes(3), check_tool_errors(1),
                   check_turn_end("completed"), check_exit_zero],
    }
