"""墙钟预算的离线测试：计时器本身、策略上的剩余时间、超时收口。

运行：python3 -m tests.test_budget
"""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("COMPLETION_BASE_URL", "https://example.invalid/v1")
os.environ.setdefault("COMPLETION_API_KEY", "sk-offline")
os.environ.setdefault("COMPLETION_MODEL", "offline-model")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bwrap_agent import config, loop
from bwrap_agent.llm import prompts
from bwrap_agent.core.isolation import sandbox
from bwrap_agent.core import tools
from bwrap_agent.core.runtime.budget import TimeBudget
from bwrap_agent.core.isolation.policy import Policy, build_policy
from bwrap_agent.session import session


def _answer(text: str = "做完了") -> dict:
    return {"role": "assistant", "content": text, "tool_calls": None}


class TestTimeBudget(unittest.TestCase):
    def test_unlimited(self):
        tb = TimeBudget(0)
        self.assertFalse(tb.limited)
        self.assertIsNone(tb.remaining())
        self.assertIsNone(tb.deadline)
        self.assertFalse(tb.expired())

    def test_remaining_counts_down(self):
        tb = TimeBudget(5.0)
        self.assertTrue(tb.limited)
        self.assertGreater(tb.remaining(), 4.0)
        self.assertLessEqual(tb.remaining(), 5.0)
        self.assertFalse(tb.expired())

    def test_expired(self):
        tb = TimeBudget(0.01)
        time.sleep(0.03)
        self.assertTrue(tb.expired())
        self.assertEqual(tb.remaining(), 0.0)

    def test_warn_at_is_min_of_30_and_20pct(self):
        self.assertEqual(TimeBudget(100).warn_at(), 20.0)
        self.assertEqual(TimeBudget(600).warn_at(), 30.0)
        self.assertEqual(TimeBudget(2).warn_at(), 0.4)


class TestPolicyDeadline(unittest.TestCase):
    def test_no_deadline(self):
        self.assertIsNone(Policy().time_left())

    def test_time_left(self):
        policy = Policy(deadline=time.monotonic() + 5)
        self.assertGreater(policy.time_left(), 4.0)
        self.assertLessEqual(policy.time_left(), 5.0)

    def test_expired_deadline_clamps_to_zero(self):
        policy = Policy(deadline=time.monotonic() - 5)
        self.assertEqual(policy.time_left(), 0.0)

    def test_runner_attaches_deadline_to_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            policy = build_policy("workspace-write", workdir=work)
            sess = session.Session()
            runner = loop.TurnRunner(sess, policy, verbose=False, max_seconds=60)
            self.assertIsNotNone(runner.policy.time_left())
            self.assertIsNone(policy.time_left(), "原策略不该被就地修改")

    def test_resolve_policy_preserves_deadline_and_memory_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            sub = work / "sub"
            sub.mkdir()
            memory = Path(tmp) / "memory"
            memory.mkdir()
            deadline = time.monotonic() + 30
            policy = Policy(writable=(work,), cwd=work, ro_roots=(work,),
                            deadline=deadline, memory_dir=memory)
            resolved = sandbox._resolve_policy(policy, sub)
            self.assertEqual(resolved.cwd, sub.resolve())
            self.assertEqual(resolved.deadline, deadline)
            self.assertEqual(resolved.memory_dir, memory.resolve())


class TestShellTimeoutClamp(unittest.TestCase):
    def _fake_run(self):
        return mock.patch.object(
            sandbox, "run_command",
            return_value=sandbox.CommandResult(command="true", exit_code=0,
                                               output="ok", elapsed=0.0))

    def test_no_budget_keeps_default(self):
        with self._fake_run() as run:
            tools.run_shell(Policy(cwd=ROOT), "true")
            self.assertIsNone(run.call_args.kwargs["timeout"])

    def test_remaining_time_caps_timeout(self):
        with self._fake_run() as run:
            tools.run_shell(Policy(cwd=ROOT, deadline=time.monotonic() + 3), "true")
            timeout = run.call_args.kwargs["timeout"]
            self.assertIsNotNone(timeout)
            self.assertLessEqual(timeout, 3.0)
            self.assertGreater(timeout, 1.0)

    def test_timeout_has_floor_of_one_second(self):
        with self._fake_run() as run:
            tools.run_shell(Policy(cwd=ROOT, deadline=time.monotonic() - 5), "true")
            self.assertEqual(run.call_args.kwargs["timeout"], 1.0)


class TestRunnerBudget(unittest.TestCase):
    def _runner(self, tmp: Path, **kwargs) -> loop.TurnRunner:
        work = tmp / "work"
        work.mkdir(parents=True, exist_ok=True)
        policy = build_policy("workspace-write", workdir=work)
        return loop.TurnRunner(session.Session(), policy, verbose=False, **kwargs)

    def test_default_wall_clock_is_thirty_minutes(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(Path(tmp))
            self.assertTrue(runner.time_budget.limited)
            self.assertEqual(runner.time_budget.max_seconds, config.MAX_SECONDS)
            self.assertEqual(config.MAX_SECONDS, 1800)

    def test_zero_disables_wall_clock(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(Path(tmp), max_seconds=0)
            self.assertFalse(runner.time_budget.limited)

    def test_expired_before_first_step_closes_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(Path(tmp), max_seconds=0.01)
            time.sleep(0.05)
            with mock.patch.object(loop.llm, "complete", return_value=_answer()) as fake:
                out = runner.run([{"role": "user", "content": "随便做点"}])
            self.assertEqual(out, "做完了")
            self.assertEqual(fake.call_count, 1, "到点后只允许一次收口请求")
            self.assertIsNone(fake.call_args.args[1], "收口请求不能带工具")
            kinds = [e.get("kind") for e in runner.sess.events]
            self.assertIn("turn_timeout", kinds)
            ends = [e for e in runner.sess.events if e.get("kind") == "turn/end"]
            self.assertEqual(ends[-1]["reason"], "completed")
            self.assertTrue(ends[-1].get("fallback"), "收口来自兜底请求")

    def test_no_answer_at_deadline_ends_as_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(Path(tmp), max_seconds=0.01)
            time.sleep(0.05)
            with mock.patch.object(loop.llm, "complete",
                                   return_value=_answer("")):
                out = runner.run([{"role": "user", "content": "随便做点"}])
            self.assertEqual(out, "")
            ends = [e for e in runner.sess.events if e.get("kind") == "turn/end"]
            self.assertEqual(ends[-1]["reason"], "timeout")

    def test_warning_is_emitted_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(Path(tmp), max_seconds=1)
            runner.time_budget.started = time.monotonic() - 0.95   # 只剩 0.05s
            runner._maybe_warn_time(1)
            runner._maybe_warn_time(2)
            warnings = [e for e in runner.sess.events if e.get("kind") == "time_warning"]
            self.assertEqual(len(warnings), 1)
            self.assertEqual(warnings[0]["step"], 1)
            notes = [m for m in runner.messages if m["role"] == "user"
                     and "墙钟只剩" in (m.get("content") or "")]
            self.assertEqual(len(notes), 1, "提醒要真的进上下文，不只是写日志")

    def test_request_timeout_never_below_one_second(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(Path(tmp), max_seconds=0.5)
            runner.time_budget.started = time.monotonic() - 10
            self.assertEqual(runner._request_timeout(), 1.0)
            self.assertIsNone(
                self._runner(Path(tmp) / "b", max_seconds=0)._request_timeout())
            self.assertEqual(self._runner(Path(tmp) / "c")._request_timeout(),
                             float(config.REQUEST_TIMEOUT))

    def test_time_note_mentions_seconds(self):
        self.assertIn("30", prompts.time_budget_note(30))

    def test_checkpoint_reminder_injected_once_at_fraction(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(
                Path(tmp), max_steps=10,
                checkpoint_fraction=0.7,
                checkpoint_artifact="artifacts/code_explore.json",
            )
            runner._maybe_checkpoint(6)
            self.assertFalse(
                [e for e in runner.sess.events
                 if e.get("kind") == "checkpoint_reminder"]
            )
            runner._maybe_checkpoint(7)
            runner._maybe_checkpoint(8)
            hits = [e for e in runner.sess.events
                    if e.get("kind") == "checkpoint_reminder"]
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["step"], 7)
            notes = [m for m in runner.messages
                     if m["role"] == "user"
                     and "checkpoint 硬提醒" in (m.get("content") or "")]
            self.assertEqual(len(notes), 1)
            self.assertIn("artifacts/code_explore.json", notes[0]["content"])


class TestSameErrorBreaker(unittest.TestCase):
    def test_success_clears_same_error_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            policy = build_policy("workspace-write", workdir=work)
            runner = loop.TurnRunner(session.Session(), policy, verbose=False)
            for _ in range(config.SAME_ERROR_STOP):
                runner._track_error("glob", '{"error":"同一个错误"}')
            self.assertIsNotNone(runner.error_sig)
            self.assertTrue(runner.error_signatures)

            runner._track_error("glob", "成功结果")
            self.assertIsNone(runner.error_sig)
            self.assertEqual(runner.error_signatures, {})
            self.assertEqual(runner.error_display, "")
            self.assertEqual(runner.error_tool, "")
            self.assertFalse(runner.same_error_noted)

            runner._track_error("glob", '{"error":"同一个错误"}')
            self.assertEqual(list(runner.error_signatures.values()), [1])

    def test_same_error_stops_even_when_args_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            policy = build_policy("workspace-write", workdir=work)
            sess = session.Session()
            rounds = {"n": 0}

            def fake_complete(messages, tool_specs=None, **kwargs):
                if tool_specs is None:
                    return {"role": "assistant", "content": ""}
                rounds["n"] += 1
                call = {"id": f"c{rounds['n']}", "type": "function",
                        "function": {"name": "glob",
                                     "arguments": json.dumps(
                                         {"pattern": f"*.py{rounds['n']}"})}}
                return {"role": "assistant", "content": "", "tool_calls": [call]}

            error = '{"error":"未知错误: Failed to pass the token check."}'
            with mock.patch.object(loop.llm, "complete", side_effect=fake_complete), \
                 mock.patch.object(loop.tools, "run_tool", return_value=error):
                runner = loop.TurnRunner(sess, policy, verbose=False, max_steps=20)
                runner.run([{"role": "user", "content": "测试"}])

            kinds = [e["kind"] for e in sess.events]
            self.assertEqual(rounds["n"], config.SAME_ERROR_STOP)
            self.assertIn("same_error_warning", kinds)
            self.assertIn("turn_same_error", kinds)
            ends = [e for e in sess.events if e["kind"] == "turn/end"]
            self.assertEqual(ends[-1]["reason"], "stuck")
            self.assertEqual(ends[-1]["repeats"], config.SAME_ERROR_STOP)
            # JSON error payload 也要记为失败，而不是 ok=true
            results = [e for e in sess.events if e["kind"] == "tool/result"]
            self.assertTrue(all(e.get("ok") is False for e in results))

    def test_different_errors_do_not_accumulate(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            policy = build_policy("workspace-write", workdir=work)
            sess = session.Session()
            rounds = {"n": 0}

            def fake_complete(messages, tool_specs=None, **kwargs):
                if tool_specs is None:
                    return {"role": "assistant", "content": "完成"}
                rounds["n"] += 1
                call = {"id": f"c{rounds['n']}", "type": "function",
                        "function": {"name": "glob",
                                     "arguments": json.dumps(
                                         {"pattern": f"*.x{rounds['n']}"})}}
                return {"role": "assistant", "content": "", "tool_calls": [call]}

            errors = [f'{{"error":"错误类型{index}"}}' for index in range(20)]

            def run_tool(name, args, policy, **kwargs):
                return errors.pop(0)

            with mock.patch.object(loop.llm, "complete", side_effect=fake_complete), \
                 mock.patch.object(loop.tools, "run_tool", side_effect=run_tool):
                runner = loop.TurnRunner(sess, policy, verbose=False, max_steps=4)
                runner.run([{"role": "user", "content": "测试"}])
            kinds = [e["kind"] for e in sess.events]
            self.assertNotIn("same_error_warning", kinds)
            self.assertNotIn("turn_same_error", kinds)


if __name__ == "__main__":
    unittest.main(verbosity=2)
