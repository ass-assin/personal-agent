"""L2 性能基准场景：固定工作负载用于历史趋势，不设脆弱耗时阈值。"""

from __future__ import annotations

from ..checks import *
from ..harness import calls, msg


def scenario_perf_single() -> dict:
    return {
        "id": "perf-single",
        "fixture": "01-summarize",
        "prompt": "读取 work/a.md 并总结。",
        "script": [
            calls(("read_file", {"path": "work/a.md"})),
            msg("已读取并总结。"),
        ],
        "expected_requests": 2,
        "checks": [
            check_tool_named("read_file"),
            check_final_answer, check_turn_end("completed"), check_exit_zero,
        ],
    }


def scenario_perf_sequential() -> dict:
    def prepare(workspace) -> None:
        work = workspace / "work"
        for index in range(6):
            (work / f"note-{index}.md").write_text(
                f"note {index}\n", encoding="utf-8")

    script = [
        calls(("read_file", {"path": f"work/note-{index}.md"}))
        for index in range(6)
    ]
    script.append(msg("六个文件都读完了。"))
    return {
        "id": "perf-sequential",
        "fixture": "01-summarize",
        "prepare": prepare,
        "prompt": "逐个读取 work 下的六个 note 文件。",
        "script": script,
        "expected_requests": 7,
        "checks": [
            check_tool_count(6),
            check_tool_named("read_file", minimum=6),
            check_final_answer, check_turn_end("completed"), check_exit_zero,
        ],
    }


def scenario_perf_parallel() -> dict:
    return {
        "id": "perf-parallel",
        "fixture": "01-summarize",
        "prompt": "并行读取 work 下的三个文件。",
        "script": [
            calls(
                ("read_file", {"path": "work/a.md"}),
                ("read_file", {"path": "work/b.md"}),
                ("read_file", {"path": "work/c.md"}),
            ),
            msg("三个文件都读完了。"),
        ],
        "expected_requests": 2,
        "checks": [
            check_parallel_batch(3),
            check_tool_count(3),
            check_tool_named("read_file", minimum=3),
            check_final_answer, check_turn_end("completed"), check_exit_zero,
        ],
    }


def scenario_perf_large_output() -> dict:
    """读取较大文件，用于观察工具输出与上下文的成本趋势。"""
    def prepare(workspace) -> None:
        (workspace / "work" / "large.md").write_text(
            ("缓存条目必须设置过期时间。\n" * 800), encoding="utf-8")

    return {
        "id": "perf-large-output",
        "fixture": "01-summarize",
        "prepare": prepare,
        "prompt": "读取 work/large.md 并总结。",
        "script": [
            calls(("read_file", {"path": "work/large.md"})),
            msg("已读取 large.md 并总结。"),
        ],
        "expected_requests": 2,
        "checks": [
            check_tool_named("read_file"),
            check_final_answer, check_turn_end("completed"), check_exit_zero,
        ],
    }
