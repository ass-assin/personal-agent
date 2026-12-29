"""消耗台账与会话环境注入的测试。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from bwrap_agent.commands.consumption import (
    build_consumption_record,
    record_consumption,
    render_markdown,
)
from bwrap_agent.core.isolation.sandbox import _filtered_env
from bwrap_agent.core.tools.runtime import (
    ToolRuntime,
    _resolve_session_env_dependency,
)


def _event(kind: str, **extra):
    return {"kind": kind, "ts": "2026-12-29T10:00:00", **extra}


def _write_session(path: Path, *, session_id: str, agent_id: str,
                   root_id: str, name: str, depth: int,
                   budget_steps: int, budget_seconds: float,
                   steps: int, elapsed: float, reason: str = "completed",
                   tokens_in: int = 100, tokens_out: int = 20) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    events = [
        _event(
            "session/start",
            session_id=session_id,
            agent_id=agent_id,
            root_id=root_id,
            name=name,
            depth=depth,
            preset=name,
        ),
        _event("turn/start", turn=1, turn_id=f"{session_id}-t1",
               max_steps=budget_steps),
        _event("run_start", max_steps=budget_steps,
               max_seconds=budget_seconds),
    ]
    for step in range(1, steps + 1):
        events.extend([
            _event("step/start", step=step),
            _event("llm_response",
                   usage={"prompt_tokens": tokens_in,
                          "completion_tokens": tokens_out}),
            _event("tool/call", name="read_file"),
            _event("tool/result", name="read_file", ok=True),
            _event("step/end", step=step),
        ])
    events.append(
        _event("turn/end", turn=1, reason=reason, steps=steps,
               steps_run=steps, elapsed_s=elapsed)
    )
    path.write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n",
        encoding="utf-8",
    )


class TestConsumption(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.root_log = self.root / "logs" / "sessions" / "root-run.jsonl"
        _write_session(
            self.root_log,
            session_id="root-run", agent_id="root-agent", root_id="root-agent",
            name="root", depth=0, budget_steps=10, budget_seconds=100,
            steps=1, elapsed=12.5, tokens_in=1000, tokens_out=100,
        )
        child_log = (
            self.root / "logs" / "sessions" / "sessions" / "2026-12-29"
            / "child-run.jsonl"
        )
        _write_session(
            child_log,
            session_id="child-run", agent_id="child-agent",
            root_id="root-agent", name="log-worker", depth=1,
            budget_steps=5, budget_seconds=40, steps=2, elapsed=7.5,
            tokens_in=200, tokens_out=30,
        )
        self.child_log = child_log

    def tearDown(self):
        self.tmp.cleanup()

    def test_build_aggregates_root_and_children(self):
        record = build_consumption_record(
            self.root_log,
            kind="fault-localization",
            task_id="ISSUE-1",
            status="ok",
        )
        self.assertEqual(record["root_session_id"], "root-run")
        self.assertEqual(record["totals"]["sessions"], 2)
        self.assertEqual(record["totals"]["steps"], 3)
        self.assertEqual(record["totals"]["tool_calls"], 3)
        self.assertEqual(record["totals"]["tokens_in"], 1400)
        self.assertEqual(record["totals"]["tokens_out"], 160)
        self.assertEqual(record["totals"]["wall_elapsed_s"], 12.5)
        roles = {role["role"]: role for role in record["roles"]}
        self.assertEqual(roles["root"]["session_count"], 1)
        self.assertEqual(roles["log-worker"]["steps"], 2)
        self.assertEqual(roles["log-worker"]["budgets"][0]["max_seconds"], 40.0)
        markdown = render_markdown([record])
        self.assertIn("log-worker", markdown)
        self.assertIn("ISSUE-1", markdown)
        self.assertIn("总步数：3", markdown)

    def test_record_writes_task_file_and_ledger(self):
        out_dir = self.root / "work" / "ISSUE-1"
        ledger = self.root / "work" / "usage_ledger.jsonl"
        record = record_consumption(
            self.root_log,
            kind="fault-localization",
            task_id="ISSUE-1",
            title="example",
            status="ok",
            output_dir=out_dir,
            ledger_path=ledger,
        )
        self.assertTrue((out_dir / "consumption.json").is_file())
        self.assertTrue(ledger.is_file())
        self.assertTrue(ledger.with_suffix(".md").is_file())
        lines = ledger.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["totals"], record["totals"])
        self.assertIn("example", ledger.with_suffix(".md").read_text(encoding="utf-8"))

    def test_multi_turn_budget_is_summed(self):
        path = self.root / "logs" / "sessions" / "multi.jsonl"
        events = [
            _event("session/start", session_id="multi", agent_id="a",
                   root_id="a", name="root", depth=0, preset="root"),
            _event("turn/start", turn=1, turn_id="m-t1", max_steps=85),
            _event("run_start", max_steps=85, max_seconds=720),
            _event("turn/end", turn=1, reason="completed", steps=2,
                   steps_run=2, elapsed_s=100),
            _event("turn/start", turn=2, turn_id="m-t2", max_steps=100),
            _event("run_start", max_steps=100, max_seconds=2035.5),
            _event("turn/end", turn=2, reason="completed", steps=3,
                   steps_run=3, elapsed_s=200),
        ]
        path.write_text(
            "\n".join(json.dumps(e) for e in events) + "\n",
            encoding="utf-8",
        )
        record = build_consumption_record(
            path, kind="fault-localization", task_id="MULTI", status="ok"
        )
        budget = record["roles"][0]["budgets"][0]
        self.assertEqual(budget["max_steps"], 185)
        self.assertEqual(budget["max_seconds"], 2755.5)

    def test_session_log_env_is_injected_for_shell(self):
        self.assertEqual(
            _filtered_env({"BWRAP_SESSION_LOG": "/tmp/session.jsonl"}).get(
                "BWRAP_SESSION_LOG"
            ),
            "/tmp/session.jsonl",
        )
        runtime = ToolRuntime(
            session=SimpleNamespace(log=SimpleNamespace(path=self.root_log))
        )
        value, error = _resolve_session_env_dependency(runtime, None)
        self.assertEqual(error, "")
        self.assertEqual(
            value["BWRAP_SESSION_LOG"], str(self.root_log.resolve())
        )

    def test_fault_fix_write_final_records_consumption(self):
        from fault_fix import runner

        case_dir = self.root / "case"
        case_dir.mkdir()
        session_path = case_dir / runner.AGENT_SESSION_FILE
        _write_session(
            session_path,
            session_id="fix-run", agent_id="root-agent", root_id="root-agent",
            name="root", depth=0, budget_steps=10, budget_seconds=100,
            steps=1, elapsed=5.0,
        )
        ledger = self.root / "ledger.jsonl"
        with patch.dict(os.environ, {
            "BWRAP_USAGE_LEDGER": str(ledger),
            "BWRAP_REVIEW_ENABLED": "0",
        }):
            result = runner._write_final(
                case_dir,
                {"ticket": "TCF-1", "status": "passed", "reason": "ok",
                 "session_log": str(session_path)},
            )
        self.assertEqual(result["status"], "passed")
        self.assertTrue((case_dir / "consumption.json").is_file())
        self.assertTrue(ledger.is_file())
        record = json.loads(ledger.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(record["kind"], "fault-fix")
        self.assertEqual(record["task_id"], "TCF-1")

    def test_daisy_finalize_records_consumption(self):
        from daisy_fault_localization import cli

        out_dir = self.root / "daisy-out"
        task = SimpleNamespace(
            issue_id="ISSUE-2",
            issue_info={"issue_description": "demo"},
            output_dir=out_dir,
        )
        ledger = self.root / "daisy-ledger.jsonl"
        args = SimpleNamespace(
            task=str(self.root_log),
            component=None,
            allow_partial=False,
            input=None,
            report=None,
            strict_evidence=False,
            session_log=None,
            ledger=None,
        )
        with patch.object(cli.AnalysisTask, "load", return_value=task), \
                patch.object(
                    cli, "finalize_workflow",
                    return_value={"status": "ok", "report": "/tmp/report.json"},
                ), \
                patch.dict(os.environ, {
                    "BWRAP_SESSION_LOG": str(self.root_log),
                    "BWRAP_USAGE_LEDGER": str(ledger),
                    "BWRAP_REVIEW_ENABLED": "0",
                }):
            rc = cli._finalize(args)
        self.assertEqual(rc, 0)
        self.assertTrue((out_dir / "consumption.json").is_file())
        self.assertTrue(ledger.is_file())
        record = json.loads((out_dir / "consumption.json").read_text(
            encoding="utf-8"))
        self.assertEqual(record["kind"], "fault-localization")
        self.assertEqual(record["task_id"], "ISSUE-2")


if __name__ == "__main__":
    unittest.main()
