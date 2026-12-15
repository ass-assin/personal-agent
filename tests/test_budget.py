"""墙钟预算的离线测试：计时器本身、策略上的剩余时间、超时收口。

运行：python3 -m tests.test_budget
"""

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

from bwrap_agent import config, loop, prompts
from bwrap_agent.core import sandbox, tools
from bwrap_agent.core.budget import TimeBudget
from bwrap_agent.core.policy import Policy, build_policy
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

    def test_unlimited_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(Path(tmp))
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
            self.assertIsNone(self._runner(Path(tmp) / "b")._request_timeout())

    def test_time_note_mentions_seconds(self):
        self.assertIn("30", prompts.time_budget_note(30))


if __name__ == "__main__":
    unittest.main(verbosity=2)
