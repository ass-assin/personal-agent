"""Tests for the phase-1 fault-fix runner."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fault_fix import rdc, repair_state, runner, workflow


class TestRunner(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._env_patch = mock.patch.dict(
            os.environ,
            {"BWRAP_USAGE_LEDGER": str(Path(self._tmp.name) / "usage_ledger.jsonl")},
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self.case = Path(self._tmp.name) / "case"
        self.case.mkdir()
        self._case_patch = mock.patch.object(
            workflow, "case_dir", return_value=self.case
        )
        self._case_patch.start()
        self.addCleanup(self._case_patch.stop)
        repair_state.init_state(self.case, "TCF-1")

    def _fake_prepare(self, ticket: str, **kwargs) -> dict:
        return {
            "prepared": True,
            "evaluation": {"decision": "ready", "reason": "ok"},
        }

    def _append_turn(
        self,
        session_path: Path,
        reason: str,
    ) -> None:
        with session_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"kind": "turn/start"}) + "\n")
            fh.write(
                json.dumps({"kind": "turn/end", "reason": reason}) + "\n"
            )

    def test_resumes_budget_turn_then_returns_passed(self) -> None:
        calls: list[dict] = []

        def fake_invoke(
            directory: Path,
            session_path: Path,
            prompt: str,
            *,
            resume: bool,
            prompt_file: Path | None,
            mode: str,
            max_steps: int,
            max_seconds: float,
            task_mode: str,
            mcp_config: str | None,
            agent_entry: str | Path,
        ) -> int:
            calls.append(
                {
                    "resume": resume,
                    "prompt": prompt,
                    "prompt_file": prompt_file,
                }
            )
            if not resume:
                self._append_turn(session_path, "step_budget_exhausted")
            else:
                self._append_turn(session_path, "completed")
                repair_state.transition(
                    self.case, "passed", reason="verified", force=True
                )
            return 0

        with mock.patch.object(
            workflow, "prepare_ticket", side_effect=self._fake_prepare
        ), mock.patch.object(
            runner, "_invoke_agent", side_effect=fake_invoke
        ):
            result = runner.run_ticket("TCF-1")

        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["rounds"], 2)
        self.assertEqual(result["resume_rounds"], 1)
        self.assertEqual(len(calls), 2)
        self.assertFalse(calls[0]["resume"])
        self.assertTrue(calls[1]["resume"])
        self.assertIsNotNone(calls[1]["prompt_file"])
        prompt = calls[1]["prompt_file"].read_text(encoding="utf-8")
        self.assertIn("step_budget_exhausted", prompt)
        self.assertIn("next_action", prompt)
        saved = json.loads(
            (self.case / runner.RUNNER_STATE_FILE).read_text(encoding="utf-8")
        )
        self.assertEqual(saved["status"], "passed")
        self.assertEqual(saved["rounds"], 2)
        self.assertTrue((self.case / runner.RUNNER_LAST_FILE).is_file())

    def test_stops_with_blocked_at_max_resume_rounds(self) -> None:
        calls: list[bool] = []

        def fake_invoke(
            directory: Path,
            session_path: Path,
            prompt: str,
            *,
            resume: bool,
            prompt_file: Path | None,
            mode: str,
            max_steps: int,
            max_seconds: float,
            task_mode: str,
            mcp_config: str | None,
            agent_entry: str | Path,
        ) -> int:
            calls.append(resume)
            self._append_turn(session_path, "completed")
            return 0

        with mock.patch.object(
            workflow, "prepare_ticket", side_effect=self._fake_prepare
        ), mock.patch.object(
            runner, "_invoke_agent", side_effect=fake_invoke
        ):
            result = runner.run_ticket("TCF-1", max_resume_rounds=2)

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["rounds"], 3)
        self.assertEqual(result["resume_rounds"], 2)
        self.assertIn("最大续跑轮数 2", result["reason"])
        self.assertEqual(calls, [False, True, True])

    def test_tracks_task_mode_round_and_session_metadata(self) -> None:
        calls: list[tuple[bool, str]] = []

        def fake_invoke(
            directory: Path,
            session_path: Path,
            prompt: str,
            *,
            resume: bool,
            prompt_file: Path | None,
            mode: str,
            max_steps: int,
            max_seconds: float,
            task_mode: str,
            mcp_config: str | None,
            agent_entry: str | Path,
        ) -> int:
            calls.append((resume, task_mode))
            with session_path.open("a", encoding="utf-8") as fh:
                if len(calls) == 1:
                    fh.write(
                        json.dumps(
                            {"kind": "session/start", "session_id": "sess-run"}
                        )
                        + "\n"
                    )
            if len(calls) == 1:
                self._append_turn(session_path, "step_budget_exhausted")
            else:
                self._append_turn(session_path, "completed")
                repair_state.transition(
                    self.case, "passed", reason="verified", force=True
                )
            return 0

        with mock.patch.object(
            workflow, "prepare_ticket", side_effect=self._fake_prepare
        ), mock.patch.object(
            runner, "_invoke_agent", side_effect=fake_invoke
        ):
            result = runner.run_ticket(
                "TCF-1", max_rounds=2, task_mode="investigate"
            )

        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["rounds"], 2)
        self.assertEqual(result["session_id"], "sess-run")
        self.assertEqual(calls, [(False, "investigate"), (True, "investigate")])
        state = repair_state.load_state(self.case)
        self.assertEqual(state["session_id"], "sess-run")
        self.assertEqual(state["round"], 2)
        self.assertEqual(state["last_turn_reason"], "completed")

    def test_terminal_repair_state_skips_agent_and_prepare(self) -> None:
        repair_state.transition(
            self.case, "passed", reason="already done", force=True
        )
        with mock.patch.object(
            workflow, "prepare_ticket"
        ) as prepare, mock.patch.object(
            runner, "_invoke_agent"
        ) as invoke:
            result = runner.run_ticket("TCF-1")

        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["rounds"], 0)
        prepare.assert_not_called()
        invoke.assert_not_called()

    def test_not_prepared_maps_waiting_human_without_case_dir(self) -> None:
        missing = Path(self._tmp.name) / "not-created"
        with mock.patch.object(
            workflow, "case_dir", return_value=missing
        ), mock.patch.object(
            workflow,
            "prepare_ticket",
            return_value={
                "prepared": False,
                "evaluation": {
                    "decision": "manual_evidence_review",
                    "reason": "需要人工核对证据",
                },
            },
        ), mock.patch.object(runner, "_invoke_agent") as invoke:
            result = runner.run_ticket("TCF-1")

        self.assertEqual(result["status"], "waiting_human")
        self.assertFalse(result["prepared"])
        self.assertFalse(missing.exists())
        invoke.assert_not_called()

    def test_existing_final_runner_state_is_skipped_unless_forced(self) -> None:
        runner._write_json(
            self.case / runner.RUNNER_STATE_FILE,
            {
                "ticket": "TCF-1",
                "status": "passed",
                "reason": "old result",
            },
        )
        with mock.patch.object(
            workflow, "prepare_ticket"
        ) as prepare, mock.patch.object(
            runner, "_invoke_agent"
        ) as invoke:
            result = runner.run_ticket("TCF-1")

        self.assertTrue(result["skipped"])
        self.assertEqual(result["status"], "passed")
        self.assertIn("跳过", result["skip_reason"])
        prepare.assert_not_called()
        invoke.assert_not_called()

    def test_non_resumable_turn_reason_returns_failed(self) -> None:
        def fake_invoke(
            directory: Path,
            session_path: Path,
            prompt: str,
            *,
            resume: bool,
            prompt_file: Path | None,
            mode: str,
            max_steps: int,
            max_seconds: float,
            task_mode: str,
            mcp_config: str | None,
            agent_entry: str | Path,
        ) -> int:
            self._append_turn(session_path, "turn_stuck")
            return 0

        with mock.patch.object(
            workflow, "prepare_ticket", side_effect=self._fake_prepare
        ), mock.patch.object(
            runner, "_invoke_agent", side_effect=fake_invoke
        ):
            result = runner.run_ticket("TCF-1")

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["rounds"], 1)
        self.assertEqual(result["last_turn_reason"], "turn_stuck")
        self.assertIn("turn_stuck", result["reason"])

    def test_run_once_discovers_candidates_and_respects_limit(self) -> None:
        with mock.patch.object(
            rdc,
            "query_my_candidates",
            return_value=[{"id": "TCF-1"}, {"id": "TCF-2"}],
        ) as query, mock.patch.object(
            runner,
            "run_ticket",
            return_value={"ticket": "TCF-1", "status": "passed"},
        ) as run_ticket:
            result = runner.run_once(limit=1)

        self.assertTrue(result["ok"])
        self.assertTrue(result["once"])
        self.assertEqual(result["tickets"], ["TCF-1"])
        self.assertEqual(result["counts"]["passed"], 1)
        query.assert_called_once()
        run_ticket.assert_called_once()
        self.assertEqual(run_ticket.call_args.args[0], "TCF-1")

    def test_run_once_skips_final_tickets_before_limit(self) -> None:
        first = Path(self._tmp.name) / "TCF-1"
        second = Path(self._tmp.name) / "TCF-2"
        first.mkdir()
        second.mkdir()
        runner._write_json(
            first / runner.RUNNER_STATE_FILE,
            {"ticket": "TCF-1", "status": "passed"},
        )

        def case_dir(ticket: str) -> Path:
            return first if ticket == "TCF-1" else second

        with mock.patch.object(
            workflow, "case_dir", side_effect=case_dir
        ), mock.patch.object(
            rdc,
            "query_my_candidates",
            return_value=[{"id": "TCF-1"}, {"id": "TCF-2"}],
        ), mock.patch.object(
            runner,
            "run_ticket",
            side_effect=lambda ticket, **kwargs: {
                "ticket": ticket,
                "status": "passed",
            },
        ) as run_ticket:
            result = runner.run_once(limit=1)

        self.assertEqual(result["tickets"], ["TCF-2"])
        self.assertEqual(result["counts"]["passed"], 1)
        run_ticket.assert_called_once()
        self.assertEqual(run_ticket.call_args.args[0], "TCF-2")


if __name__ == "__main__":
    unittest.main()
