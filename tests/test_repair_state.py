"""P0 故障修复任务状态：阶段迁移、尝试记录、原子落盘与 prepare 集成。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fault_fix import ispace, repair_state, workflow


class TestRepairState(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_init_creates_state_and_attempts(self):
        state = repair_state.init_state(self.dir, "TCF-1")
        self.assertEqual(state["ticket"], "TCF-1")
        self.assertEqual(state["phase"], "prepared")
        self.assertEqual(state["attempt"], 0)
        self.assertEqual(state["max_attempts"], 3)
        self.assertEqual(state["next_action"], "analyze")
        self.assertTrue((self.dir / repair_state.STATE_FILE).exists())
        self.assertTrue((self.dir / repair_state.ATTEMPTS_FILE).exists())
        self.assertEqual(repair_state.load_state(self.dir)["phase"], "prepared")

    def test_init_keeps_existing_unless_reset(self):
        repair_state.init_state(self.dir, "TCF-1")
        repair_state.record_attempt(self.dir, outcome="note", note="first")
        state = repair_state.init_state(self.dir, "TCF-1")
        self.assertEqual(state["attempt"], 1)
        reset = repair_state.init_state(self.dir, "TCF-1", reset=True)
        self.assertEqual(reset["attempt"], 0)
        self.assertEqual(repair_state.load_attempts(self.dir), [])

    def test_transition_path_and_history(self):
        repair_state.init_state(self.dir, "TCF-1")
        with self.assertRaises(repair_state.RepairStateError):
            repair_state.transition(self.dir, "passed")
        path = [
            "analyzing", "impact", "patching", "testing", "repairing",
            "patching", "testing", "review", "passed", "submitting", "submitted",
        ]
        for phase in path:
            state = repair_state.transition(self.dir, phase)
        self.assertEqual(state["phase"], "submitted")
        self.assertEqual(len(state["phase_history"]), len(path))
        self.assertEqual(
            [item["to"] for item in state["phase_history"]],
            path,
        )
        with self.assertRaises(repair_state.RepairStateError):
            repair_state.transition(self.dir, "analyzing")

    def test_patch_step_requires_patching_phase(self):
        state = repair_state.init_state(self.dir, "TCF-1")
        self.assertEqual(state["patch_step"], "functional")
        repair_state.transition(self.dir, "analyzing")
        repair_state.transition(self.dir, "impact")
        repair_state.transition(self.dir, "patching")
        state = repair_state.set_patch_step(self.dir, "cleanup")
        self.assertEqual(state["patch_step"], "cleanup")
        with self.assertRaises(ValueError):
            repair_state.set_patch_step(self.dir, "invalid")
        repair_state.transition(self.dir, "testing")
        with self.assertRaises(repair_state.RepairStateError):
            repair_state.set_patch_step(self.dir, "functional")

    def test_blocked_requires_reason_and_resume_clears_it(self):
        repair_state.init_state(self.dir, "TCF-1")
        repair_state.transition(self.dir, "analyzing")
        with self.assertRaises(ValueError):
            repair_state.transition(self.dir, "blocked")
        state = repair_state.transition(self.dir, "blocked", reason="缺少运行日志")
        self.assertEqual(state["blocked_reason"], "缺少运行日志")
        state = repair_state.transition(self.dir, "testing")
        self.assertIsNone(state["blocked_reason"])

    def test_record_attempt_appends_and_updates_state(self):
        repair_state.init_state(self.dir, "TCF-1")
        repair_state.transition(self.dir, "analyzing")
        repair_state.transition(self.dir, "impact")
        repair_state.transition(self.dir, "patching")
        repair_state.transition(self.dir, "testing")
        first = repair_state.record_attempt(
            self.dir,
            outcome="failed",
            test={"command": "pytest -q", "exit_code": 1},
            patch_hash="abc",
            failure_signature="AssertionError",
            note="第一轮修复失败",
        )
        self.assertEqual(first["attempt"], 1)
        state = repair_state.load_state(self.dir)
        self.assertEqual(state["attempt"], 1)
        self.assertEqual(state["last_outcome"], "failed")
        self.assertEqual(state["patch_hash"], "abc")
        self.assertEqual(state["next_action"], "repair")
        self.assertEqual(state["last_test"]["exit_code"], 1)
        repair_state.record_attempt(
            self.dir, outcome="passed", test={"command": "pytest -q", "exit_code": 0}
        )
        attempts = repair_state.load_attempts(self.dir)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[1]["attempt"], 2)
        self.assertEqual(repair_state.load_state(self.dir)["attempt"], 2)

    def test_update_state_rejects_phase_and_sets_worktree(self):
        repair_state.init_state(self.dir, "TCF-1")
        state = repair_state.set_worktree(
            self.dir,
            {"worktree": "/tmp/wt", "branch": "fault/TCF-1", "base_commit": "abc123"},
        )
        self.assertEqual(state["worktree"]["worktree"], "/tmp/wt")
        self.assertEqual(state["base_commit"], "abc123")
        with self.assertRaises(ValueError):
            repair_state.update_state(self.dir, phase="passed")

    def test_tracks_runner_metadata(self):
        state = repair_state.init_state(self.dir, "TCF-1")
        self.assertIsNone(state["session_id"])
        self.assertEqual(state["round"], 0)
        self.assertIsNone(state["last_turn_reason"])
        self.assertIsNone(state["next_retry_at"])
        state = repair_state.update_state(
            self.dir,
            session_id="sess-1",
            round=2,
            last_turn_reason="completed",
            next_retry_at="2026-01-01T00:00:00+00:00",
        )
        self.assertEqual(state["session_id"], "sess-1")
        self.assertEqual(state["round"], 2)
        self.assertEqual(state["last_turn_reason"], "completed")
        self.assertEqual(state["next_retry_at"], "2026-01-01T00:00:00+00:00")
        with self.assertRaises(repair_state.RepairStateError):
            repair_state.update_state(self.dir, round=-1)
        with self.assertRaises(repair_state.RepairStateError):
            repair_state.update_state(self.dir, session_id=" ")
        with self.assertRaises(repair_state.RepairStateError):
            repair_state.update_state(self.dir, last_turn_reason=1)

    def test_prepare_initializes_state_and_context(self):
        item = {
            "id": "TCF-1",
            "title": "tecs登录非常慢",
            "state": "实施中",
            "major_type": "故障",
            "creator": "蔡佳慧00102651",
            "created": "2026-12-22T10:00:00+08:00",
        }
        page = {
            "id": "p1",
            "space_id": ispace.DEFAULT_SPACE_ID,
            "title": "第52周-蔡佳慧00102651",
            "url": "https://i.zte.com.cn/x",
            "fields": {"人工确认最终结论": "根因是连接池"},
            "human_conclusion": "根因是连接池",
            "has_human_conclusion": True,
            "human_conclusion_clear": True,
            "ai_localization_success": False,
            "ai_reference_allowed": False,
        }
        ready = {
            "decision": "ready",
            "eligible": True,
            "ticket": item,
            "evidence": {
                "state": "no_commit",
                "attempts": 1,
                "matched": [],
                "ignored": [],
                "related_ids": ["TCF-2"],
                "related_links": [
                    {"id": "TCF-2", "relation": "son", "type": "chgActivity"}
                ],
            },
            "ispace": {
                "space_id": ispace.DEFAULT_SPACE_ID,
                "page_id": "p1",
                "selected_page": page,
                "human_conclusion": "根因是连接池",
                "match": {"is_match": True},
            },
        }
        with mock.patch.object(workflow, "WORK_ROOT", self.dir), \
                mock.patch.object(workflow, "AUDIT_FILE", self.dir / "audit.jsonl"), \
                mock.patch.object(workflow, "evaluate_ticket", return_value=ready):
            out = workflow.prepare_ticket("TCF-1")
        self.assertTrue(out["prepared"])
        state = repair_state.load_state(self.dir / "TCF-1")
        self.assertEqual(state["phase"], "prepared")
        self.assertEqual(state["ticket"], "TCF-1")
        ctx = (self.dir / "TCF-1" / "context.md").read_text(encoding="utf-8")
        self.assertIn("## 任务状态（P0）", ctx)
        self.assertIn("repair_state.json", ctx)

    def test_submit_marks_state_submitted(self):
        case = {
            "decision": "ready",
            "ticket": {"id": "TCF-1", "title": "tecs登录非常慢"},
            "ispace": {
                "space_id": ispace.DEFAULT_SPACE_ID,
                "page_id": "p1",
                "human_conclusion": "根因是连接池",
            },
            "evidence": {
                "related_links": [
                    {"id": "TCF-2", "relation": "son", "type": "chgActivity"}
                ],
            },
        }
        repair_state.init_state(self.dir, "TCF-1")
        repair_state.update_state(
            self.dir,
            last_static_check={"ok": True, "patch_hash": "fresh"},
            last_impact={
                "ok": True,
                "mode": "review",
                "patch_hash": "fresh",
                "issues": [
                    {
                        "code": "SHELL002",
                        "severity": "warning",
                        "message": "Shell 变更新增行动态调用线索",
                    }
                ],
            },
        )
        for phase in (
            "analyzing", "impact", "patching", "testing", "review", "passed",
        ):
            repair_state.transition(self.dir, phase)
        (self.dir / "case.json").write_text(
            json.dumps(case, ensure_ascii=False), encoding="utf-8"
        )
        (self.dir / "known_issues.md").write_text(
            "- Shell 动态调用无法静态确认\n",
            encoding="utf-8",
        )
        with mock.patch.object(workflow, "case_dir", return_value=self.dir), \
                mock.patch.object(workflow, "AUDIT_FILE", self.dir / "audit.jsonl"), \
                mock.patch.object(workflow.rdc, "get_work_item",
                                  return_value={"id": "TCF-2", "title": "活动标题"}), \
                mock.patch.object(workflow.git_ops, "submit",
                                  return_value={"ok": True, "stage": "pushed"}) as submit:
            out = workflow.submit_ticket(
                "TCF-1", repo=str(self.dir), branch="dev",
                summary=["调整连接池回收条件"], confirm=True, recheck=False,
            )
        self.assertTrue(out["ok"])
        submit.assert_called_once()
        _, kwargs = submit.call_args
        self.assertEqual(
            kwargs["known_issues"],
            [
                "Shell 动态调用无法静态确认",
                "SHELL002: Shell 变更新增行动态调用线索",
            ],
        )
        state = repair_state.load_state(self.dir)
        self.assertEqual(state["phase"], "submitted")

    def test_submit_rejects_stale_static_check(self):
        case = {
            "decision": "ready",
            "ticket": {"id": "TCF-1", "title": "tecs登录非常慢"},
            "ispace": {
                "space_id": ispace.DEFAULT_SPACE_ID,
                "page_id": "p1",
                "human_conclusion": "根因是连接池",
            },
            "evidence": {
                "related_links": [
                    {"id": "TCF-2", "relation": "son", "type": "chgActivity"}
                ],
            },
        }
        repair_state.init_state(self.dir, "TCF-1")
        repair_state.update_state(
            self.dir,
            base_commit="base",
            last_static_check={
                "ok": True,
                "started_at": "2026-12-27T00:00:00",
                "patch_hash": "old",
            },
            last_impact={
                "ok": True,
                "mode": "review",
                "patch_hash": "old",
            },
        )
        (self.dir / "case.json").write_text(
            json.dumps(case, ensure_ascii=False), encoding="utf-8"
        )
        with mock.patch.object(workflow, "case_dir", return_value=self.dir), \
                mock.patch.object(workflow, "AUDIT_FILE", self.dir / "audit.jsonl"), \
                mock.patch.object(workflow.static_check, "patch_hash",
                                  return_value="new"), \
                mock.patch.object(workflow.rdc, "get_work_item",
                                  return_value={"id": "TCF-2", "title": "活动标题"}), \
                mock.patch.object(workflow.git_ops, "submit") as submit:
            with self.assertRaises(RuntimeError):
                workflow.submit_ticket(
                    "TCF-1", repo=str(self.dir), branch="dev",
                    summary=["调整连接池回收条件"], confirm=True, recheck=False,
                )
        submit.assert_not_called()

    def test_check_records_attempt_and_static_result(self):
        case = {
            "decision": "ready",
            "ticket": {"id": "TCF-1", "title": "tecs登录非常慢"},
            "worktree": {"worktree": str(self.dir), "base_commit": "base"},
        }
        repair_state.init_state(self.dir, "TCF-1")
        (self.dir / "case.json").write_text(
            json.dumps(case, ensure_ascii=False), encoding="utf-8"
        )
        result = {
            "ok": False,
            "patch_hash": "abc",
            "issues": [
                {"source": "ast", "code": "ANN001", "path": "a.py", "line": 3}
            ],
            "carried": [],
        }
        impact_result = {
            "ok": True,
            "mode": "review",
            "patch_hash": "abc",
            "issues": [],
            "summary": {"blocking": 0, "warnings": 0},
        }
        with mock.patch.object(workflow, "case_dir", return_value=self.dir), \
                mock.patch.object(workflow, "AUDIT_FILE", self.dir / "audit.jsonl"), \
                mock.patch.object(workflow.static_check, "run_checker",
                                  return_value=result), \
                mock.patch.object(workflow.impact, "run_impact",
                                  return_value=impact_result):
            out = workflow.check_ticket("TCF-1")
        state = repair_state.load_state(self.dir)
        self.assertFalse(out["ok"])
        self.assertEqual(state["attempt"], 1)
        self.assertEqual(state["patch_hash"], "abc")
        self.assertEqual(state["last_outcome"], "failed")
        self.assertEqual(state["next_action"], "repair")
        self.assertEqual(state["last_impact"]["mode"], "review")
        attempts = repair_state.load_attempts(self.dir)
        self.assertEqual(attempts[0]["failure_signature"], "ast:ANN001@a.py:3")
        self.assertEqual(attempts[0]["impact"]["ok"], True)

    def test_check_warning_keeps_passed_state(self):
        case = {
            "decision": "ready",
            "ticket": {"id": "TCF-1", "title": "tecs登录非常慢"},
            "worktree": {"worktree": str(self.dir), "base_commit": "base"},
        }
        repair_state.init_state(self.dir, "TCF-1")
        (self.dir / "case.json").write_text(
            json.dumps(case, ensure_ascii=False), encoding="utf-8"
        )
        static_result = {
            "ok": True,
            "patch_hash": "abc",
            "issues": [],
            "carried": [],
        }
        impact_result = {
            "ok": True,
            "mode": "review",
            "patch_hash": "abc",
            "issues": [
                {
                    "code": "SHELL002",
                    "severity": "warning",
                    "message": "Shell 变更新增行动态调用线索",
                }
            ],
            "summary": {"blocking": 0, "warnings": 1},
        }
        with mock.patch.object(workflow, "case_dir", return_value=self.dir), \
                mock.patch.object(workflow, "AUDIT_FILE", self.dir / "audit.jsonl"), \
                mock.patch.object(workflow.static_check, "run_checker",
                                  return_value=static_result), \
                mock.patch.object(workflow.impact, "run_impact",
                                  return_value=impact_result):
            out = workflow.check_ticket("TCF-1")
        state = repair_state.load_state(self.dir)
        self.assertTrue(out["ok"])
        self.assertEqual(state["last_outcome"], "passed")
        self.assertEqual(state["next_action"], "submit")

    def test_check_rejects_shell_syntax_failure(self):
        case = {
            "decision": "ready",
            "ticket": {"id": "TCF-1", "title": "tecs登录非常慢"},
            "worktree": {"worktree": str(self.dir), "base_commit": "base"},
        }
        repair_state.init_state(self.dir, "TCF-1")
        (self.dir / "case.json").write_text(
            json.dumps(case, ensure_ascii=False), encoding="utf-8"
        )
        static_result = {
            "ok": True,
            "patch_hash": "abc",
            "issues": [],
            "carried": [],
        }
        impact_result = {
            "ok": False,
            "mode": "review",
            "patch_hash": "abc",
            "issues": [
                {
                    "code": "SHELL001",
                    "severity": "blocking",
                    "message": "Shell 变更未通过语法检查",
                }
            ],
            "shell_check": {"ok": False, "files": []},
            "summary": {"blocking": 1, "warnings": 0},
        }
        with mock.patch.object(workflow, "case_dir", return_value=self.dir), \
                mock.patch.object(workflow, "AUDIT_FILE", self.dir / "audit.jsonl"), \
                mock.patch.object(workflow.static_check, "run_checker",
                                  return_value=static_result), \
                mock.patch.object(workflow.impact, "run_impact",
                                  return_value=impact_result):
            out = workflow.check_ticket("TCF-1")
        state = repair_state.load_state(self.dir)
        self.assertFalse(out["ok"])
        self.assertFalse(out["shell_check"]["ok"])
        self.assertEqual(state["last_outcome"], "failed")
        self.assertEqual(state["next_action"], "repair")


if __name__ == "__main__":
    unittest.main()
