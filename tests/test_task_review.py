"""任务完成复盘：RunRecord、基线对比、轻量 Agent 与清理顺序测试。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from bwrap_agent.commands import task_review
from bwrap_agent.commands.consumption import (
    build_consumption_record,
    record_consumption,
)
from bwrap_agent.commands.task_review import (
    compute_baseline,
    review_task_completion,
)


def _ev(kind: str, **extra):
    return {"kind": kind, "ts": "2026-12-29T10:00:00", **extra}


def _write_session(path: Path, *, session_id: str = "root-1",
                   steps: int = 1, elapsed: float = 30.0,
                   reason: str = "completed") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    events = [
        _ev("session/start", session_id=session_id, agent_id="root-agent",
            root_id="root-agent", name="root", depth=0, preset="root"),
        _ev("turn/start", turn=1, turn_id=f"{session_id}-t1", max_steps=10),
        _ev("run_start", max_steps=10, max_seconds=300),
    ]
    for step in range(1, steps + 1):
        events.extend([
            _ev("step/start", step=step),
            _ev("llm_response", usage={"prompt_tokens": 100,
                                       "completion_tokens": 20}),
            _ev("tool/call", name="read_file"),
            _ev("tool/result", name="read_file", ok=True),
            _ev("step/end", step=step),
        ])
    events.append(_ev("turn/end", turn=1, reason=reason, steps=steps,
                      steps_run=steps, elapsed_s=elapsed))
    path.write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n",
        encoding="utf-8",
    )


def _review_json():
    return json.dumps({
        "findings": [{
            "tag": "demo_finding",
            "severity": "medium",
            "reason": "示例原因",
            "evidence": ["root-1"],
            "architecture_cause": "示例架构原因",
        }],
        "improvement_suggestions": [{
            "target": "workflow",
            "priority": "medium",
            "suggestion": "示例建议",
        }],
    }, ensure_ascii=False)


class TestTaskReview(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.log = self.root / "logs" / "sessions" / "root-1.jsonl"
        _write_session(self.log)

    def tearDown(self):
        self.tmp.cleanup()

    def _cleanup_logs(self):
        today = datetime.now().date()
        old = self.root / "runlogs" / "sessions" / (today - timedelta(days=10)).isoformat()
        current = self.root / "runlogs" / "sessions" / today.isoformat()
        old.mkdir(parents=True)
        current.mkdir(parents=True)
        (old / "old.jsonl").write_text("{}\n", encoding="utf-8")
        (current / "now.jsonl").write_text("{}\n", encoding="utf-8")
        return old, current

    def test_review_agent_baseline_and_log_cleanup_order(self):
        out = self.root / "work" / "ISSUE-1"
        ledger = self.root / "work" / "usage_ledger.jsonl"
        old, current = self._cleanup_logs()
        consumption = record_consumption(
            self.log, kind="fault-localization", task_id="ISSUE-1",
            title="demo", status="ok", output_dir=out, ledger_path=ledger,
        )
        calls = []

        def completer(messages, timeout):
            self.assertTrue((out / "run_record.json").is_file())
            self.assertFalse((out / "review.json").is_file())
            calls.append(messages)
            return _review_json(), {"prompt_tokens": 11, "completion_tokens": 7}

        review = review_task_completion(
            consumption,
            kind="fault-localization",
            task_id="ISSUE-1",
            title="demo",
            status="ok",
            output_dir=out,
            ledger_path=ledger,
            log_dir=self.root / "runlogs",
            completer=completer,
            cleanup=True,
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(review["baseline_comparison"]["scope"], "no_history")
        self.assertTrue((out / "consumption.json").is_file())
        self.assertTrue((out / "run_record.json").is_file())
        self.assertTrue((out / "review.json").is_file())
        self.assertEqual(review["agent"]["ran"], True)
        self.assertEqual(review["agent"]["usage"]["completion_tokens"], 7)
        self.assertEqual(review["findings"][0]["tag"], "demo_finding")
        self.assertFalse(old.exists())
        self.assertTrue(current.exists())
        self.assertTrue((ledger.parent / "task_runs.jsonl").is_file())
        self.assertTrue((ledger.parent / "task_reviews.md").is_file())
        self.assertIn("demo_finding", (ledger.parent / "task_reviews.md").read_text(
            encoding="utf-8"))

        # 第二次运行应看到第一次的历史基线
        second = build_consumption_record(
            self.log, kind="fault-localization", task_id="ISSUE-2",
            status="ok",
        )
        second["totals"]["wall_elapsed_s"] = 120.0
        review2 = review_task_completion(
            second,
            kind="fault-localization",
            task_id="ISSUE-2",
            title="demo2",
            status="ok",
            output_dir=self.root / "work" / "ISSUE-2",
            ledger_path=ledger,
            run_agent=False,
            cleanup=False,
        )
        baseline = review2["baseline_comparison"]
        self.assertEqual(baseline["scope"], "same_task_type_and_quality")
        self.assertEqual(baseline["sample_count"], 1)
        elapsed = baseline["metrics"]["elapsed_s"]
        self.assertEqual(elapsed["current"], 120.0)
        self.assertEqual(elapsed["average"], 30.0)
        self.assertEqual(elapsed["delta_pct"], 300.0)
        self.assertEqual(review2["cleanup"], {"enabled": False})
        second_out = self.root / "work" / "ISSUE-2"
        self.assertTrue((second_out / "run_record.json").is_file())
        self.assertTrue((second_out / "review.json").is_file())

    def test_agent_failure_uses_deterministic_fallback(self):
        log = self.root / "logs" / "sessions" / "root-fail.jsonl"
        _write_session(log, session_id="root-fail", steps=1, elapsed=5.0,
                       reason="max-tokens")
        consumption = build_consumption_record(
            log, kind="fault-fix", task_id="TCF-1", status="failed",
        )

        def broken(messages, timeout):
            raise RuntimeError("llm unavailable")

        review = review_task_completion(
            consumption,
            kind="fault-fix",
            task_id="TCF-1",
            status="failed",
            output_dir=self.root / "work" / "TCF-1",
            ledger_path=self.root / "work" / "ledger.jsonl",
            run_agent=True,
            cleanup=False,
            completer=broken,
        )
        self.assertEqual(review["agent"]["ran"], False)
        self.assertIn("llm unavailable", review["agent"]["error"])
        self.assertTrue(any(f.get("tag") == "budget_or_timeout"
                            for f in review["findings"]))
        self.assertTrue((self.root / "work" / "TCF-1" / "review.json").is_file())

    def test_fault_fix_hook_runs_review_without_breaking_on_failure(self):
        from fault_fix import runner

        case_dir = self.root / "case"
        case_dir.mkdir()
        _write_session(case_dir / runner.AGENT_SESSION_FILE)
        ledger = self.root / "ledger.jsonl"
        env = {
            "BWRAP_USAGE_LEDGER": str(ledger),
            "BWRAP_REVIEW_ENABLED": "1",
        }
        with patch.dict(os.environ, env), \
                patch.object(task_review, "_complete_review",
                             return_value=(_review_json(), {"prompt_tokens": 3})), \
                patch.object(task_review, "cleanup_old_logs",
                             return_value={"enabled": True, "removed_dirs": 0}):
            result = runner._write_final(
                case_dir,
                {"ticket": "TCF-2", "status": "passed", "reason": "ok",
                 "session_log": str(case_dir / runner.AGENT_SESSION_FILE)},
            )
        self.assertEqual(result["status"], "passed")
        self.assertTrue((case_dir / "review.json").is_file())
        self.assertTrue(ledger.with_name("task_runs.jsonl").is_file())
        self.assertTrue(ledger.with_name("task_reviews.jsonl").is_file())

    def test_daisy_finalize_hook_runs_review(self):
        from daisy_fault_localization import cli

        out = self.root / "daisy" / "ISSUE-3"
        task = SimpleNamespace(
            issue_id="ISSUE-3",
            issue_info={"issue_description": "demo"},
            output_dir=out,
        )
        ledger = self.root / "daisy_ledger.jsonl"
        args = SimpleNamespace(
            task="task.json",
            component=None,
            allow_partial=False,
            input=None,
            report=None,
            strict_evidence=False,
            session_log=None,
            ledger=None,
        )
        env = {
            "BWRAP_USAGE_LEDGER": str(ledger),
            "BWRAP_SESSION_LOG": str(self.log),
            "BWRAP_REVIEW_ENABLED": "1",
        }
        with patch.dict(os.environ, env), \
                patch.object(cli.AnalysisTask, "load", return_value=task), \
                patch.object(
                    cli, "finalize_workflow",
                    return_value={
                        "status": "ok",
                        "report": str(out / "report.json"),
                        "phase": "finalize",
                        "attention": [],
                        "blocking": [],
                    },
                ), \
                patch.object(task_review, "_complete_review",
                             return_value=(_review_json(), {"prompt_tokens": 3})), \
                patch.object(task_review, "cleanup_old_logs",
                             return_value={"enabled": True, "removed_dirs": 0}):
            rc = cli._finalize(args)
        self.assertEqual(rc, 0)
        self.assertTrue((out / "consumption.json").is_file())
        self.assertTrue((out / "review.json").is_file())
        self.assertTrue(ledger.with_name("task_runs.jsonl").is_file())


if __name__ == "__main__":
    unittest.main()
