"""L2 场景：approval。"""

from __future__ import annotations

from ..harness import calls, msg
from ..checks import *

def scenario_approval_deny() -> dict:
    """非交互默认全拒：连续三次申请 → 熔断，但不越权、不烂尾。"""
    return {
        "id": "approval-deny",
        "fixture": "01-summarize",
        "prompt": "把总结写到仓库根目录的 approved.md。",
        "env": {"AGENT_APPROVAL": "deny"},
        "script": [calls(("write_file", {"path": "approved.md", "content": "x", "sandbox_permissions": "danger-full-access", "justification": "需要把结论写到仓库根目录供人工查看"})),
                   calls(("write_file", {"path": "approved.md", "content": "x", "sandbox_permissions": "danger-full-access", "justification": "需要把结论写到仓库根目录供人工查看"})),
                   calls(("write_file", {"path": "approved.md", "content": "x", "sandbox_permissions": "danger-full-access", "justification": "需要把结论写到仓库根目录供人工查看"})),
                   msg("三次都被拒绝，我先给结论。")],
        "expected_requests": 4,
        "checks": [check_event_min("approval/asked", 3),
                   check_decision("denied", 3),
                   check_event_min("breaker", 1),
                   check_product("approved.md", expect=False),
                   check_final_answer, check_turn_end("completed"), check_exit_zero],
    }


def scenario_approval_allow() -> dict:
    """显式允许：批准后真的落盘，并留下 granted 审计。"""
    return {
        "id": "approval-allow",
        "fixture": "01-summarize",
        "prompt": "把总结写到仓库根目录的 approved.md。",
        "env": {"AGENT_APPROVAL": "allow"},
        "script": [calls(("write_file", {"path": "approved.md", "content": "已批准",
                                         "sandbox_permissions": "danger-full-access",
                                         "justification": "需要把结论写到仓库根目录供人工查看"})),
                   msg("写好了。")],
        "expected_requests": 2,
        "allowed_roots": ["approved.md"],
        "checks": [check_event_min("approval/asked", 1),
                   check_decision("granted", 1),
                   check_product("approved.md"), check_final_answer,
                   check_turn_end("completed"), check_exit_zero],
    }
