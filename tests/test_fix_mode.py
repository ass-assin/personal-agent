"""fix task mode 的 prompt 与 compaction 协议。"""
from __future__ import annotations

import unittest

from bwrap_agent.core.isolation.policy import build_policy
from bwrap_agent.llm import prompts
from bwrap_agent.session import compaction
from bwrap_agent.task_modes import is_fix_mode, normalize_task_mode


class TestFixMode(unittest.TestCase):
    def test_normalize_aliases(self):
        for alias in ("fix", "fault-fix", "fault_fix", "故障修改"):
            self.assertEqual(normalize_task_mode(alias), "fix")
            self.assertTrue(is_fix_mode(alias))
        self.assertFalse(is_fix_mode("investigate"))

    def test_fix_prompt_has_gates_and_gerrit_boundary(self):
        policy = build_policy("workspace-write", workdir=".")
        content = prompts.PromptSpec(
            base="BASE", task_mode="fix"
        ).render(policy)["content"]
        self.assertIn("故障修改协议", content)
        self.assertIn("人工确认最终结论", content)
        self.assertIn("refs/for/", content)
        self.assertIn("不自动合并", content)
        self.assertIn("禁止直接复用已有修复提交", content)
        self.assertIn("fix_notes.md", content)
        self.assertIn("自主定位与设计", content)
        self.assertIn("functional", content)
        self.assertIn("cleanup", content)
        self.assertIn("static_check.json", content)
        self.assertIn("state step", content)
        self.assertIn("--mode plan", content)
        self.assertIn("--mode review", content)
        self.assertIn("impact.json", content)
        self.assertIn("CodeGraph", content)
        self.assertIn("test-waiver", content)
        self.assertIn("known_issues.md", content)
        self.assertIn("不等待人工确认", content)
        self.assertNotIn("调查与故障定界协议", content)

    def test_compaction_includes_fix_fields(self):
        add = compaction.compaction_instruction("fix")
        self.assertIn("门禁状态", add)
        self.assertIn("人工确认最终结论", add)
        check = compaction.summary_check_instruction("故障修改")
        self.assertIn("门禁状态与人工确认结论", check)
        generic = compaction.compaction_instruction("")
        self.assertNotIn("门禁状态", generic)


if __name__ == "__main__":
    unittest.main()
