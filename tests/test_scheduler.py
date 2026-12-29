"""定时任务：计划校验、存储、投递、工具与 CLI。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from bwrap_agent import config
from bwrap_agent.commands import schedule as schedule_cli
from bwrap_agent.core import tools
from bwrap_agent.core.interaction.inbox import AgentInbox, InboxMessage
from bwrap_agent.core.tools import schedule_tools
from bwrap_agent.scheduler.delivery import drain_for_session
from bwrap_agent.scheduler.runtime import SchedulerRuntime
from bwrap_agent.scheduler import runtime as scheduler_runtime
from bwrap_agent.scheduler.spool import Spool
from bwrap_agent.scheduler.store import SchedulerStore
from bwrap_agent.scheduler.timing import (
    first_run_at, normalize_schedule, parse_dt, to_iso, utc_now,
)
from bwrap_agent.session.session import Session


class TestTiming(unittest.TestCase):
    def test_normalize_and_first_run(self) -> None:
        now = parse_dt("2026-01-01T00:00:00Z")
        spec = normalize_schedule({"kind": "every", "every_seconds": 60}, now=now)
        self.assertEqual(spec, {"kind": "every", "every_seconds": 60})
        self.assertEqual(
            first_run_at(spec, created_at=now, now=now),
            to_iso(now + timedelta(seconds=60)),
        )
        daily = normalize_schedule(
            {"kind": "daily", "time": "09:00", "timezone": "Asia/Shanghai"},
            now=now,
        )
        self.assertEqual(
            first_run_at(daily, created_at=now, now=now),
            "2026-01-01T01:00:00.000000+00:00",
        )
        after = normalize_schedule({"kind": "after", "after_seconds": 5}, now=now)
        self.assertEqual(
            first_run_at(after, created_at=now, now=now),
            "2026-01-01T00:00:05.000000+00:00",
        )

    def test_rejects_bad_schedules(self) -> None:
        now = parse_dt("2026-01-01T00:00:00Z")
        for spec in (
            {"kind": "every", "every_seconds": 59},
            {"kind": "after", "after_seconds": 0},
            {"kind": "at", "at": "2025-12-31T00:00:00Z"},
            {"kind": "weekly", "weekday": 7, "time": "09:00"},
            {"kind": "daily", "time": "25:00"},
            {"kind": "daily", "time": "09:00", "timezone": "No/Such"},
            {"kind": "daily", "time": "09:00", "extra": 1},
        ):
            with self.assertRaises(ValueError):
                normalize_schedule(spec, now=now)


class TestStore(unittest.TestCase):
    def test_crud_cas_and_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SchedulerStore(tmp)
            now = parse_dt("2026-01-01T00:00:00Z")
            task = store.create(
                title="t", prompt="p",
                schedule={"kind": "every", "every_seconds": 60},
                session_id="sess-1",
                now=now,
            )
            self.assertEqual(task["next_run_at"], "2026-01-01T00:01:00.000000+00:00")
            self.assertEqual(store.get(task["schedule_id"])["title"], "t")
            stale = task["updated_at"]
            updated = store.update(
                task["schedule_id"], expected_updated_at=stale,
                title="t2", now=parse_dt("2026-01-01T00:00:01Z"),
            )
            self.assertEqual(updated["title"], "t2")
            with self.assertRaisesRegex(ValueError, "已被修改"):
                store.update(task["schedule_id"], expected_updated_at=stale, title="bad")
            store.update(
                task["schedule_id"], enabled=False,
                now=parse_dt("2026-01-01T00:00:02Z"),
            )
            self.assertIsNone(store.get(task["schedule_id"])["next_run_at"])
            self.assertEqual(store.due(now), [])
            store.update(
                task["schedule_id"], enabled=True,
                now=parse_dt("2026-01-01T00:00:03Z"),
            )
            due = store.due(parse_dt("2026-01-01T00:01:01Z"))
            self.assertEqual([t["schedule_id"] for t in due], [task["schedule_id"]])
            store.record_occurrence(
                task["schedule_id"], due[0]["next_run_at"], status="queued",
                session_id="s", now=parse_dt("2026-02-01T00:00:00Z"),
            )
            history = store.history()
            self.assertTrue(history)
            self.assertEqual(history[-1]["status"], "queued")
            store.delete(task["schedule_id"])
            self.assertIsNone(store.get(task["schedule_id"]))

    def test_runner_config_ticket_results_and_notification_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SchedulerStore(tmp)
            now = parse_dt("2026-01-01T00:00:00Z")
            task = store.create(
                title="修复", prompt="请修复 TCF-123",
                schedule={"kind": "every", "every_seconds": 60},
                target="new", runner="fault_fix", task_mode="fix",
                max_steps=17, max_rounds=4, now=now,
            )
            self.assertEqual(task["runner"], "fault_fix")
            self.assertEqual(task["task_mode"], "fix")
            self.assertEqual(task["max_steps"], 17)
            self.assertEqual(task["max_rounds"], 4)
            updated = store.update(
                task["schedule_id"], runner="agent",
                task_mode="investigate", max_steps=0, max_rounds=1,
                now=parse_dt("2026-01-01T00:00:01Z"),
            )
            self.assertEqual(updated["runner"], "agent")
            self.assertEqual(updated["task_mode"], "investigate")
            self.assertEqual(updated["max_steps"], 0)
            self.assertEqual(updated["max_rounds"], 1)
            for kwargs in (
                {"runner": "bad"},
                {"task_mode": "bad"},
                {"max_steps": -1},
                {"max_rounds": 0},
            ):
                with self.assertRaises(ValueError):
                    store.create(
                        title="bad", prompt="p",
                        schedule={"kind": "every", "every_seconds": 60},
                        target="new", now=now, **kwargs,
                    )
            store.record_occurrence(
                task["schedule_id"], task["next_run_at"], status="completed",
                session_id="sess-new",
                ticket_results=[
                    {
                        "ticket": "TCF-123",
                        "status": "waiting_human",
                        "notification_status": "pending",
                    }
                ],
                now=parse_dt("2026-01-01T00:01:00Z"),
            )
            history = store.history()[-1]
            self.assertEqual(history["runner"], "agent")
            self.assertEqual(history["notification_status"], "pending")
            self.assertEqual(history["ticket_results"][0]["status"], "waiting_human")


class TestSpoolAndDelivery(unittest.TestCase):
    def test_delivery_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            spool = Spool(Path(tmp) / "spool")
            session = Session(path=Path(tmp) / "session.jsonl")
            inbox = AgentInbox(session=session)
            message = InboxMessage(
                "到点了", sender="scheduler", source_type="scheduler",
                message_id="sched-1-1000",
            )
            spool.put(session.session_id, message)
            self.assertEqual(len(spool.list_pending(session.session_id)), 1)
            self.assertEqual(drain_for_session(session, inbox, spool=spool), 1)
            self.assertEqual(spool.list_pending(session.session_id), [])
            self.assertEqual(inbox.queued_count, 1)
            # 模拟“已入队但删除 spool 前崩溃”：再次出现同 message_id 时只补删，不重入队
            spool.put(session.session_id, message)
            self.assertEqual(drain_for_session(session, inbox, spool=spool), 0)
            self.assertEqual(spool.list_pending(session.session_id), [])
            self.assertEqual(inbox.queued_count, 1)

    def test_runtime_tick_queues_session_notice_and_reschedules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SchedulerStore(Path(tmp) / "scheduler")
            spool = Spool(Path(tmp) / "spool")
            now = parse_dt("2026-01-01T00:00:00Z")
            task = store.create(
                title="提醒", prompt="该巡检了",
                schedule={"kind": "every", "every_seconds": 60},
                session_id="sess-9", now=now,
            )
            runtime = SchedulerRuntime(
                store=store, spool=spool, verbose=False, no_mcp=True,
            )
            results = runtime.tick(now="2026-01-01T00:01:00Z")
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["outcome"]["status"], "queued")
            self.assertEqual(results[0]["outcome"]["session_id"], "sess-9")
            pending = spool.list_pending("sess-9")
            self.assertEqual(len(pending), 1)
            self.assertIn("[SCHEDULE REMINDER]", pending[0]["text"])
            updated = store.get(task["schedule_id"])
            self.assertEqual(updated["last_status"], "queued")
            self.assertEqual(updated["next_run_at"], "2026-01-01T00:02:00.000000+00:00")
            self.assertEqual(updated["run_count"], 1)

    def test_new_task_runs_fault_fix_runner_and_records_ticket_results(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SchedulerStore(Path(tmp) / "scheduler")
            spool = Spool(Path(tmp) / "spool")
            now = parse_dt("2026-01-01T00:00:00Z")
            task = store.create(
                title="修复", prompt="请修复 TCF-123 和 TCF-124",
                schedule={"kind": "every", "every_seconds": 60},
                target="new", runner="fault_fix", task_mode="fix",
                max_steps=7, max_rounds=2, now=now,
            )
            runtime = SchedulerRuntime(
                store=store, spool=spool, verbose=False, no_mcp=True,
            )
            report = {
                "ok": True,
                "tickets": ["TCF-123", "TCF-124"],
                "items": [
                    {
                        "ticket": "TCF-123",
                        "status": "passed",
                        "reason": "verified",
                        "rounds": 1,
                        "session_id": "sess-a",
                        "session_log": "/tmp/a.jsonl",
                    },
                    {
                        "ticket": "TCF-124",
                        "status": "waiting_human",
                        "reason": "需要人工核对证据",
                        "phase": "blocked",
                        "next_action": "wait_human",
                        "rounds": 1,
                        "last_turn_reason": "completed",
                        "session_id": "sess-b",
                    },
                ],
            }
            sent = {
                "status": "sent",
                "receivers": "person:10342595",
                "tickets": ["TCF-123", "TCF-124"],
                "message": "【故障自动修复】...",
                "error": "",
                "sent_at": "2026-01-01T00:01:00+00:00",
            }
            with mock.patch(
                "fault_fix.runner.run_once", return_value=report
            ) as run_once, mock.patch(
                "fault_fix.notify.send_results", return_value=sent
            ) as send_results:
                results = runtime.tick(now="2026-01-01T00:01:00Z")

            self.assertEqual(len(results), 1)
            outcome = results[0]["outcome"]
            self.assertEqual(outcome["status"], "completed")
            self.assertEqual(outcome["session_id"], "sess-a")
            self.assertEqual(outcome["notification_status"], "sent")
            self.assertEqual(outcome["notification"]["status"], "sent")
            self.assertEqual(
                [item["status"] for item in outcome["ticket_results"]],
                ["passed", "waiting_human"],
            )
            self.assertEqual(
                [item["notification_status"] for item in outcome["ticket_results"]],
                ["sent", "sent"],
            )
            send_results.assert_called_once()
            kwargs = run_once.call_args.kwargs
            self.assertEqual(kwargs["tickets"], ["TCF-123", "TCF-124"])
            self.assertEqual(kwargs["limit"], 1)
            self.assertEqual(kwargs["max_steps"], 7)
            self.assertEqual(kwargs["max_rounds"], 2)
            self.assertEqual(kwargs["task_mode"], "fix")
            self.assertEqual(kwargs["mode"], "workspace-write")
            self.assertIsNone(kwargs["mcp_config"])

            updated = store.get(task["schedule_id"])
            self.assertEqual(updated["last_status"], "completed")
            self.assertEqual(updated["last_session_id"], "sess-a")
            history = store.history()[-1]
            self.assertEqual(history["runner"], "fault_fix")
            self.assertEqual(history["notification_status"], "sent")
            self.assertEqual(history["notification"]["status"], "sent")
            self.assertEqual(updated["last_notification_status"], "sent")
            self.assertEqual(len(history["ticket_results"]), 2)

    def test_fault_fix_notification_failure_is_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SchedulerStore(Path(tmp) / "scheduler")
            spool = Spool(Path(tmp) / "spool")
            now = parse_dt("2026-01-01T00:00:00Z")
            task = store.create(
                title="修复", prompt="请修复 TCF-123",
                schedule={"kind": "every", "every_seconds": 60},
                target="new", runner="fault_fix",
                max_steps=7, max_rounds=2, now=now,
            )
            runtime = SchedulerRuntime(
                store=store, spool=spool, verbose=False, no_mcp=True,
            )
            report = {
                "ok": False,
                "tickets": ["TCF-123"],
                "items": [
                    {
                        "ticket": "TCF-123",
                        "status": "failed",
                        "reason": "测试失败",
                        "session_id": "sess-a",
                    }
                ],
            }
            failed = {
                "status": "failed",
                "receivers": "person:10342595",
                "tickets": ["TCF-123"],
                "message": "【故障自动修复】...",
                "error": "RuntimeError: edw 不可用",
                "sent_at": None,
            }
            with mock.patch(
                "fault_fix.runner.run_once", return_value=report
            ), mock.patch(
                "fault_fix.notify.send_results", return_value=failed
            ):
                results = runtime.tick(now="2026-01-01T00:01:00Z")

            outcome = results[0]["outcome"]
            self.assertEqual(outcome["status"], "failed")
            self.assertEqual(outcome["notification_status"], "failed")
            self.assertEqual(
                [item["notification_status"] for item in outcome["ticket_results"]],
                ["failed"],
            )
            history = store.history()[-1]
            self.assertEqual(history["notification_status"], "failed")
            self.assertEqual(history["notification"]["error"], "RuntimeError: edw 不可用")

    def test_fault_fix_without_items_does_not_send_notification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SchedulerStore(Path(tmp) / "scheduler")
            spool = Spool(Path(tmp) / "spool")
            now = parse_dt("2026-01-01T00:00:00Z")
            store.create(
                title="修复", prompt="自动发现",
                schedule={"kind": "every", "every_seconds": 60},
                target="new", runner="fault_fix", now=now,
            )
            runtime = SchedulerRuntime(
                store=store, spool=spool, verbose=False, no_mcp=True,
            )
            with mock.patch(
                "fault_fix.runner.run_once",
                return_value={"ok": True, "tickets": [], "items": []},
            ), mock.patch("fault_fix.notify.send_results") as send_results:
                results = runtime.tick(now="2026-01-01T00:01:00Z")

            outcome = results[0]["outcome"]
            self.assertEqual(outcome["status"], "skipped")
            self.assertEqual(outcome["notification_status"], "not_required")
            send_results.assert_not_called()

    def test_ticket_ids_extract_adjacent_and_deduplicate(self) -> None:
        self.assertEqual(
            SchedulerRuntime._ticket_ids("修复TCF-123，关联 tcf-456 和 TCF-123"),
            ["TCF-123", "TCF-456"],
        )
        self.assertEqual(SchedulerRuntime._ticket_ids("没有工单号"), [])


class TestAgentMultiRound(unittest.TestCase):
    def _run_agent_task(self, reasons: list[dict]):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = SchedulerRuntime(
                store=SchedulerStore(Path(tmp) / "scheduler"),
                verbose=False,
                no_mcp=True,
            )
            task = {
                "prompt": "每日进展任务",
                "target": "new",
                "runner": "agent",
                "task_mode": "generic",
                "max_steps": 12,
                "max_rounds": 3,
            }

            class FakeSession:
                session_id = "sess-agent"
                turn_id = "turn-1"
                events = []

                def render(self):
                    return [{"role": "user", "content": "每日进展任务"}]

                def close(self):
                    pass

            class FakeRoot:
                agent_id = "root"
                inbox = None
                cancel_event = None
                descriptor = SimpleNamespace(
                    prompt=None,
                    model=None,
                    tool_scope=None,
                    output_schema=None,
                    validators=None,
                )

                def active(self):
                    return mock.MagicMock(
                        __enter__=lambda _self: None,
                        __exit__=lambda _self, *args: False,
                    )

            class FakeAgents:
                def create_root(self, session):
                    return FakeRoot()

                def configure_dependencies(self, **kwargs):
                    pass

                def close(self):
                    pass

            calls = []

            def fake_run_turn(prompt, **kwargs):
                calls.append((prompt, kwargs))
                return f"answer-{len(calls)}"

            with mock.patch.object(
                runtime, "_open_mcp", return_value=None
            ), mock.patch.object(
                scheduler_runtime.runlog.RunLog, "create", return_value=object()
            ), mock.patch.object(
                scheduler_runtime.session_mod,
                "Session",
                return_value=FakeSession(),
            ), mock.patch.object(
                scheduler_runtime, "AgentRuntime", return_value=FakeAgents()
            ), mock.patch.object(
                scheduler_runtime.loop, "run_turn", side_effect=fake_run_turn
            ), mock.patch.object(
                scheduler_runtime.AgentDescriptor,
                "root",
                return_value=FakeRoot.descriptor,
            ), mock.patch.object(
                scheduler_runtime.session_mod,
                "last_turn_end",
                side_effect=reasons,
            ):
                result = runtime._run_new_session(task, "2026-01-01T00:00:00Z")
            return result, calls

    def test_agent_task_resumes_after_timeout_and_completes(self) -> None:
        result, calls = self._run_agent_task([
            {"reason": "turn_timeout"},
            {"reason": "completed"},
        ])

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["rounds"], 2)
        self.assertEqual(result["answer"], "answer-2")
        self.assertEqual(len(calls), 2)
        self.assertNotIn("messages", calls[0][1])
        self.assertEqual(calls[1][1]["resumed_from"], "turn-1")
        self.assertIn("turn_timeout", calls[1][1]["resume_prompt"])
        self.assertEqual(calls[1][1]["max_steps"], 12)

    def test_agent_task_fails_after_max_rounds(self) -> None:
        result, calls = self._run_agent_task([
            {"reason": "step_budget_exhausted"},
            {"reason": "step_budget_exhausted"},
            {"reason": "step_budget_exhausted"},
        ])

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["rounds"], 3)
        self.assertEqual(len(calls), 3)
        self.assertIn("step_budget_exhausted", result["error"])


class _FakeSession:
    def __init__(self, session_id: str = "sess-current") -> None:
        self.session_id = session_id


class TestScheduleTools(unittest.TestCase):
    def test_create_list_view_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SchedulerStore(tmp)
            session = _FakeSession()
            policy = mock.Mock()
            created = json.loads(schedule_tools.schedule_create(
                policy, store, session, "标题", "内容",
                {"kind": "every", "every_seconds": 120},
                runner="agent", task_mode="investigate",
                max_steps=9, max_rounds=4,
            ))
            task = created["task"]
            self.assertEqual(task["session_id"], "sess-current")
            self.assertEqual(task["target"], "session")
            self.assertEqual(task["runner"], "agent")
            self.assertEqual(task["task_mode"], "investigate")
            self.assertEqual(task["max_steps"], 9)
            self.assertEqual(task["max_rounds"], 4)
            listed = json.loads(schedule_tools.schedule_list(policy, store))
            self.assertEqual(listed["count"], 1)
            self.assertNotIn("prompt", listed["tasks"][0])
            self.assertEqual(listed["tasks"][0]["max_rounds"], 4)
            viewed = json.loads(schedule_tools.schedule_view(
                policy, store, task["schedule_id"]))
            self.assertEqual(viewed["task"]["prompt"], "内容")
            edited = json.loads(schedule_tools.schedule_edit(
                policy, store, session, task["schedule_id"],
                task["updated_at"], enabled=False,
                runner="fault_fix", task_mode="fix",
                max_steps=0, max_rounds=2,
            ))
            self.assertFalse(edited["task"]["enabled"])
            self.assertEqual(edited["task"]["runner"], "fault_fix")
            self.assertEqual(edited["task"]["task_mode"], "fix")
            self.assertEqual(edited["task"]["max_steps"], 0)
            self.assertEqual(edited["task"]["max_rounds"], 2)
            stale = schedule_tools.schedule_edit(
                policy, store, session, task["schedule_id"],
                task["updated_at"], title="x",
            )
            self.assertIn("错误：", stale)

    def test_tool_registered_visible_and_specs(self) -> None:
        for name in ("schedule_create", "schedule_list",
                     "schedule_view", "schedule_edit"):
            self.assertIn(name, tools.TOOL_REGISTRY)
        names = [s["function"]["name"] for s in tools.TOOL_SPECS]
        self.assertIn("schedule_view", names)

    def test_target_new_does_not_accept_session_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SchedulerStore(tmp)
            result = schedule_tools.schedule_create(
                mock.Mock(), store, _FakeSession(), "t", "p",
                {"kind": "every", "every_seconds": 60},
                target="new", session_id="x",
            )
            self.assertIn("错误：", result)


class TestScheduleCli(unittest.TestCase):
    def test_create_tick_list_view_toggle_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "logs"
            out = io.StringIO()
            with mock.patch.object(config, "LOG_DIR", log_dir), \
                    mock.patch.object(config, "load_env", lambda: None), \
                    redirect_stdout(out), redirect_stderr(io.StringIO()):
                self.assertEqual(schedule_cli.main([
                    "create", "--title", "t", "--prompt", "p",
                    "--schedule", '{"kind":"after","after_seconds":1}',
                    "--session-id", "sess-1", "--json",
                    "--runner", "agent", "--task-mode", "investigate",
                    "--max-steps", "9", "--max-rounds", "4",
                ]), 0)
                task = json.loads(out.getvalue())["task"]
                self.assertEqual(task["runner"], "agent")
                self.assertEqual(task["task_mode"], "investigate")
                self.assertEqual(task["max_steps"], 9)
                self.assertEqual(task["max_rounds"], 4)
                sid = task["schedule_id"]
                out.truncate(0)
                out.seek(0)
                self.assertEqual(schedule_cli.main([
                    "edit", sid, "--expected-updated-at", task["updated_at"],
                    "--disable", "--json",
                ]), 0)
                out.truncate(0)
                out.seek(0)
                self.assertEqual(schedule_cli.main(["list", "--json"]), 0)
                self.assertEqual(json.loads(out.getvalue())["count"], 1)
                self.assertEqual(schedule_cli.main(["delete", sid]), 0)


if __name__ == "__main__":
    unittest.main()
