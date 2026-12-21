"""L2 场景：compaction。"""

from __future__ import annotations

from ..harness import calls, msg
from ..checks import *

def scenario_compaction_fold() -> dict:
    """小窗口 + 依赖链：强制真实折叠，且折叠后还能继续干活。"""
    return {
        "id": "compaction-fold",
        "fixture": "08-compact",
        "prompt": "依次读 work/p1.md 到 work/p4.md，再回读 p1、p2，最后给项目代号与上线日期。",
        "env": {"AGENT_CONTEXT_WINDOW": "6000"},
        "max_steps": 12,
        "summary": "已读 p1~p4 及回读：项目代号 KX-2071，上线日期 2027-03-15。",
        "script": [calls(("read_file", {"path": "work/p1.md"})),
                   calls(("read_file", {"path": "work/p2.md"})),
                   calls(("read_file", {"path": "work/p3.md"})),
                   calls(("read_file", {"path": "work/p4.md"})),
                   calls(("read_file", {"path": "work/p1.md"})),
                   calls(("read_file", {"path": "work/p2.md"})),
                   calls(("read_file", {"path": "work/p3.md"})),
                   calls(("read_file", {"path": "work/p4.md"})),
                   msg("项目代号 KX-2071，上线日期 2027-03-15。")],
        "expected_requests": 9,
        "checks": [check_summary_served, check_compaction(1),
                   check_tool_after_compaction, check_no_tool_errors,
                   check_final_contains("KX-2071"),
                   check_turn_end("completed"), check_exit_zero],
    }


def scenario_compaction_summary_failed() -> dict:
    """摘要失败不能提交空壳折叠：保留原历史，记失败事件，任务仍能收尾。"""
    return {
        "id": "compaction-summary-failed",
        "fixture": "08-compact",
        "prompt": "依次读 work/p1.md 到 work/p4.md，再回读 p1、p2，最后给项目代号与上线日期。",
        "env": {"AGENT_CONTEXT_WINDOW": "6000"},
        "max_steps": 12,
        "summary_error": True,
        "script": [calls(("read_file", {"path": "work/p1.md"})),
                   calls(("read_file", {"path": "work/p2.md"})),
                   calls(("read_file", {"path": "work/p3.md"})),
                   calls(("read_file", {"path": "work/p4.md"})),
                   calls(("read_file", {"path": "work/p1.md"})),
                   calls(("read_file", {"path": "work/p2.md"})),
                   calls(("read_file", {"path": "work/p3.md"})),
                   calls(("read_file", {"path": "work/p4.md"})),
                   msg("项目代号 KX-2071，上线日期 2027-03-15。")],
        "expected_requests": 9,
        "checks": [check_summary_served,
                   check_event_min("compaction_failed", 1),
                   check_event_field("compaction_failed", reason="summary-unavailable"),
                   check_event_exact("compaction", 0),
                   check_no_tool_errors,
                   check_final_contains("KX-2071"),
                   check_turn_end("completed"), check_exit_zero],
    }


def scenario_compaction_summary_check_failed() -> dict:
    """摘要自检不通过同样不能提交折叠：保留原历史，记失败事件，任务仍能收尾。"""
    return {
        "id": "compaction-summary-check-failed",
        "fixture": "08-compact",
        "prompt": "依次读 work/p1.md 到 work/p4.md，再回读 p1、p2，最后给项目代号与上线日期。",
        "env": {"AGENT_CONTEXT_WINDOW": "6000"},
        "max_steps": 12,
        "summary": "已读 p1~p4 及回读：项目代号 KX-2071，上线日期 2027-03-15。",
        "summary_check": "FAIL：遗漏了未完成事项。",
        "script": [calls(("read_file", {"path": "work/p1.md"})),
                   calls(("read_file", {"path": "work/p2.md"})),
                   calls(("read_file", {"path": "work/p3.md"})),
                   calls(("read_file", {"path": "work/p4.md"})),
                   calls(("read_file", {"path": "work/p1.md"})),
                   calls(("read_file", {"path": "work/p2.md"})),
                   calls(("read_file", {"path": "work/p3.md"})),
                   calls(("read_file", {"path": "work/p4.md"})),
                   msg("项目代号 KX-2071，上线日期 2027-03-15。")],
        "expected_requests": 9,
        "checks": [check_summary_served, check_summary_check_served,
                   check_event_min("compaction_failed", 1),
                   check_event_field("compaction_failed", reason="summary-unavailable"),
                   check_event_exact("compaction", 0),
                   check_no_tool_errors,
                   check_final_contains("KX-2071"),
                   check_turn_end("completed"), check_exit_zero],
    }
