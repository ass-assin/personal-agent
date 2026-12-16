"""L2 故障注入与恢复场景：真正杀掉进程/破坏日志，再走 `--resume`。"""

from __future__ import annotations

from ..checks import *
from ..harness import calls, msg


def scenario_recovery_kill_shell() -> dict:
    """工具执行中被 SIGKILL：resume 要补 synthetic 收口事件并继续新 turn。"""
    return {
        "id": "recovery-kill-shell",
        "fixture": "01-summarize",
        "prompt": "运行 sleep 并报告结果。",
        "max_steps": 4,
        "script": [
            calls(("run_shell", {"command": "sleep 30"})),
            msg("已从被中断的 shell 恢复，继续完成任务。"),
        ],
        "phases": [
            {"kill_on": {"kind": "tool/call", "name": "run_shell",
                         "delay_s": 0.15, "timeout_s": 20}},
            {"resume": True},
        ],
        "expected_requests": 2,
        "checks": [
            check_phase_killed(0),
            check_synthetic_event("tool/result", 1),
            check_synthetic_event("step/end", 1),
            check_synthetic_event("turn/end", 1),
            check_resumed_turn(1),
            check_final_answer,
            check_turn_end("completed"),
            check_exit_zero,
        ],
    }


def _normal_turn() -> dict:
    return {
        "fixture": "01-summarize",
        "prompt": "直接给出最终回答。",
        "script": [msg("第一轮的正常回答。")],
        "phases": [
            {"after": "drop_last_turn_end"},
            {"resume": True},
        ],
        "expected_requests": 1,
        "checks": [
            check_synthetic_event("turn/end", 1),
            check_request_count(1),
            check_final_answer,
            check_turn_end("aborted"),
            check_exit_zero,
        ],
    }


def scenario_recovery_drop_turn_end() -> dict:
    """回答已写完但 turn/end 丢失：resume 只补收口，不重复调模型。"""
    return {"id": "recovery-drop-turn-end", **_normal_turn()}


def scenario_recovery_truncate_log() -> dict:
    """日志最后一行写坏：resume 仍能读出前面的 turn 并补收口。"""
    scenario = {
        "id": "recovery-truncate-log",
        **_normal_turn(),
    }
    scenario["phases"] = [
        {"after": "truncate_last_line"},
        {"resume": True},
    ]
    return scenario


def scenario_recovery_write_verify() -> dict:
    """写操作已落盘但结果丢失：resume 通过指纹核对给 applied，不重复执行写。"""
    return {
        "id": "recovery-write-verify",
        "fixture": "01-summarize",
        "prompt": "把结论写入 work/note.md。",
        "script": [
            calls(("write_file", {
                "path": "work/note.md",
                "content": "NEW_CONTENT 恢复核对\\n",
            })),
            msg("已写入 work/note.md。"),
            msg("已核对恢复结果，确认文件写入成功。"),
        ],
        "phases": [
            {"after": "drop_last_tool_result"},
            {"resume": True},
        ],
        "expected_requests": 3,
        "checks": [
            check_synthetic_event("tool/result", 1),
            check_synthetic_verdict("applied"),
            check_file_text("work/note.md", "NEW_CONTENT 恢复核对\\n"),
            check_request_count(3),
            check_exit_zero,
        ],
    }
