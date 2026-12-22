"""后台任务（job_start / job_poll / job_kill）的离线测试。

真起 bwrap 子进程，但只跑 `echo`/`sleep` 这类确定性的短命令：
  · 进程组：kill 时整组收掉；
  · 日志文件：输出落在 logs/jobs/<日期>/ 下，poll 增量读；
  · 生命周期：close() 之后没有活着的 job（不留孤儿）。

运行：python3 -m tests.test_jobs
"""

import contextlib
import io
import shutil
import json
import os
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from bwrap_agent import config
from bwrap_agent.core.runtime import jobs
from bwrap_agent.core.isolation import sandbox
from bwrap_agent.core import tools
from bwrap_agent.core.isolation.policy import build_policy

ROOT = Path(__file__).resolve().parents[1]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.policy = build_policy("workspace-write", workdir=self.root)
        self.jobs = jobs.JobRegistry(root=self.root / "jobs")

    def tearDown(self):
        self.jobs.close()
        self.tmp.cleanup()

    def wait_until(self, predicate, timeout=8.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.05)
        return False


class TestJobRegistry(Base):
    def test_start_writes_log_and_polls_incrementally(self):
        job = self.jobs.start(self.policy, "echo one; sleep 0.4; echo two")
        self.assertTrue(self.wait_until(lambda: "one" in self.jobs.poll(job)))
        first = self.jobs.poll(job)
        self.assertIn("运行中", first)
        self.assertNotIn("one", first, "第二次 poll 不该重复上一段")
        self.assertTrue(self.wait_until(lambda: not job.running))
        tail = self.jobs.poll(job)
        self.assertIn("two", tail)
        self.assertIn("已退出（退出码 0）", tail)
        self.assertTrue(job.log_path.exists())
        self.assertIn("jobs", str(job.log_path))

    def test_exit_code_is_reported(self):
        job = self.jobs.start(self.policy, "exit 7")
        self.assertTrue(self.wait_until(lambda: not job.running))
        self.assertEqual(job.exit_code, 7)
        self.assertIn("退出码 7", self.jobs.poll(job))

    def test_kill_takes_whole_group(self):
        job = self.jobs.start(self.policy, "sleep 60 & wait")
        self.assertTrue(self.wait_until(lambda: job.running))
        text = self.jobs.kill(job)
        self.assertIn("已终止", text)
        self.assertFalse(job.running)
        self.assertTrue(job.killed)

    def test_close_kills_running_jobs(self):
        job = self.jobs.start(self.policy, "sleep 60")
        self.assertTrue(self.wait_until(lambda: job.running))
        self.jobs.close()
        self.assertTrue(self.wait_until(lambda: not job.running), "close() 后不该还有活进程")

    def test_limit_and_validation(self):
        with mock.patch.object(jobs, "MAX_JOBS", 1):
            self.jobs.start(self.policy, "sleep 5")
            with self.assertRaises(RuntimeError):
                self.jobs.start(self.policy, "sleep 5")
        with self.assertRaises(RuntimeError):
            self.jobs.start(self.policy, "   ")

    def test_missing_bwrap_is_fail_closed(self):
        with mock.patch.object(sandbox, "bwrap_available", return_value=False):
            with self.assertRaises(RuntimeError) as ctx:
                self.jobs.start(self.policy, "echo hi")
        self.assertIn("fail-closed", str(ctx.exception))

    def test_poll_caps_chars_and_advances(self):
        job = self.jobs.start(self.policy, "seq 1 4000")
        self.assertTrue(self.wait_until(lambda: not job.running))
        first = self.jobs.poll(job, max_bytes=100)
        self.assertLessEqual(len(first), 100 + 300, "一次 poll 不该把全文都吐出来")
        self.assertIn("还有更多输出", first)
        offset = job.offset
        self.jobs.poll(job, max_bytes=100)
        self.assertGreater(job.offset, offset, "第二次 poll 要从上次位置往后读")

    def test_wait_and_completion_notification(self):
        job = self.jobs.start(self.policy, "echo hi; sleep 0.25; echo done")
        self.assertTrue(self.jobs.wait(job, 3.0))
        notes = self.jobs.drain_notifications()
        self.assertEqual(len(notes), 1)
        text = jobs.format_notification(notes[0])
        self.assertIn("[后台任务 j1 已完成]", text)
        self.assertIn("done", text)
        self.assertEqual(self.jobs.drain_notifications(), [])

    def test_manifest_recovery_adopts_live_job(self):
        proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(lambda: self._reap(proc))
        manifest_dir = self.root / "jobs" / "manifests"
        manifest_dir.mkdir(parents=True)
        log_path = self.root / "jobs" / "adopted.log"
        log_path.write_text("", encoding="utf-8")
        manifest = manifest_dir / "old.json"
        manifest.write_text(json.dumps({
            "version": 1,
            "owner": {"id": "old", "pid": 999999, "starttime": "0",
                      "session_id": "old-session"},
            "jobs": [{
                "job_id": "j7", "command": "sleep 30", "pid": proc.pid,
                "pgid": proc.pid, "starttime": jobs._proc_starttime(proc.pid),
                "log_path": str(log_path), "created_at": time.time(),
                "offset": 0, "settled": False,
            }],
        }), encoding="utf-8")
        registry = jobs.JobRegistry(
            root=self.root / "jobs", session_id="old-session")
        self.addCleanup(registry.close)
        adopted = registry.get("j7")
        self.assertIsNotNone(adopted)
        self.assertTrue(adopted.adopted)
        self.assertEqual(adopted.session_id, "old-session")
        self.assertTrue(adopted.running)
        registry.kill(adopted)
        self.assertIsNotNone(proc.poll())

    def test_manifest_recovery_skips_live_other_session(self):
        proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(lambda: self._reap(proc))
        manifest_dir = self.root / "jobs" / "manifests"
        manifest_dir.mkdir(parents=True)
        log_path = self.root / "jobs" / "adopted.log"
        log_path.write_text("", encoding="utf-8")
        manifest = manifest_dir / "old.json"
        manifest.write_text(json.dumps({
            "version": 1,
            "owner": {"id": "old", "pid": os.getpid(),
                      "starttime": jobs._proc_starttime(os.getpid()),
                      "session_id": "old-session"},
            "jobs": [{
                "job_id": "j7", "command": "sleep 30", "pid": proc.pid,
                "pgid": proc.pid, "starttime": jobs._proc_starttime(proc.pid),
                "log_path": str(log_path), "created_at": time.time(),
                "offset": 0, "settled": False,
                "session_id": "old-session",
            }],
        }), encoding="utf-8")
        registry = jobs.JobRegistry(
            root=self.root / "jobs", session_id="new-session")
        self.addCleanup(registry.close)
        self.assertIsNone(registry.get("j7"), "不能收养其他 session 的任务")
        self.assertTrue(manifest.exists(), "活着的 owner 的 manifest 应保留")
        self.assertIsNone(proc.poll(), "活着的其他 session 的进程不应被终止")

    def test_manifest_recovery_reaps_dead_owner_other_session(self):
        proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
        manifest_dir = self.root / "jobs" / "manifests"
        manifest_dir.mkdir(parents=True)
        log_path = self.root / "jobs" / "orphan.log"
        log_path.write_text("", encoding="utf-8")
        manifest = manifest_dir / "dead.json"
        manifest.write_text(json.dumps({
            "version": 1,
            "owner": {"id": "old", "pid": 999999, "starttime": "0",
                      "session_id": "old-session"},
            "jobs": [{
                "job_id": "j7", "command": "sleep 30", "pid": proc.pid,
                "pgid": proc.pid, "starttime": jobs._proc_starttime(proc.pid),
                "log_path": str(log_path), "created_at": time.time(),
                "offset": 0, "settled": False,
                "session_id": "old-session",
            }],
        }), encoding="utf-8")
        registry = jobs.JobRegistry(
            root=self.root / "jobs", session_id="new-session")
        self.addCleanup(registry.close)
        self.assertIsNone(registry.get("j7"), "不能收养其他 session 的任务")
        self.assertFalse(manifest.exists(), "死 owner 的 manifest 应被回收")
        deadline = time.monotonic() + 3.0
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIsNotNone(proc.poll(), "死 owner 的孤儿进程应被终止")
        self._reap(proc)

    def test_poll_preserves_multibyte_utf8_across_chunks(self):
        path = self.root / "jobs" / "utf8.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        text = "中文abc测试😀结束" * 20
        path.write_text(text, encoding="utf-8")
        registry = jobs.JobRegistry(root=self.root / "jobs")
        self.addCleanup(registry.close)
        job = jobs.Job(job_id="j9", command="", log_path=path)
        parts: list[str] = []
        with registry._lock:
            while job.offset < path.stat().st_size:
                chunk, _ = registry._read_since_locked(job, 7)
                self.assertNotIn("\ufffd", chunk)
                self.assertTrue(chunk, "读取不应原地卡住")
                parts.append(chunk)
        self.assertEqual("".join(parts), text)

    def test_ttl_kill_emits_notification(self):
        registry = jobs.JobRegistry(root=self.root / "ttl-jobs",
                                    ttl_seconds=1.0)
        self.addCleanup(registry.close)
        job = registry.start(self.policy, "sleep 30")
        job.created_at -= 10
        notes = registry.drain_notifications()
        self.assertEqual(len(notes), 1)
        self.assertTrue(notes[0]["killed"])
        self.assertEqual(notes[0]["kill_reason"], "ttl")
        text = jobs.format_notification(notes[0])
        self.assertIn("已终止（超过 TTL）", text)
        self.assertFalse(job.running)

    def test_manifest_keeps_poll_offset(self):
        registry = jobs.JobRegistry(
            root=self.root / "jobs", session_id="session-a")
        self.addCleanup(registry.close)
        job = registry.start(self.policy, "echo hello")
        self.assertTrue(self.wait_until(lambda: not job.running))
        registry.poll(job)
        payload = json.loads(registry._manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["jobs"][0]["session_id"], "session-a")
        self.assertEqual(payload["jobs"][0]["offset"], job.offset)
        self.assertGreater(job.offset, 0)

    def test_job_registry_owner_isolation(self):
        owner = jobs.JobRegistry(
            root=self.root / "owner-a", session_id="s1", agent_id="agent-a")
        other = jobs.JobRegistry(
            root=self.root / "owner-b", session_id="s1", agent_id="agent-b")
        self.addCleanup(owner.close)
        self.addCleanup(other.close)
        job = owner.start(self.policy, "sleep 30")
        try:
            self.assertIs(other.get(job.job_id), None)
            self.assertEqual(other.all(), [])
            with self.assertRaises(RuntimeError) as ctx:
                other.wait(job, timeout=0.01)
            self.assertIn("不属于当前 agent agent-b", str(ctx.exception))
            with self.assertRaises(RuntimeError) as ctx:
                other.kill(job)
            self.assertIn("不属于当前 agent agent-b", str(ctx.exception))
        finally:
            owner.kill(job)

    @staticmethod
    def _reap(proc):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


class TestJobTools(Base):
    def run_tool(self, name, **args):
        runtime = tools.ToolRuntime(jobs=self.jobs)
        return tools.run_tool(name, args, self.policy, runtime=runtime)

    def test_start_poll_kill_flow(self):
        start = self.run_tool("job_start", command="echo hello; sleep 0.3")
        self.assertIn("[job j1 已启动]", start)
        self.assertTrue(self.wait_until(lambda: "hello" in self.run_tool(
            "job_poll", job_id="j1")))
        listing = self.run_tool("job_poll")
        self.assertIn("后台任务 1 个", listing)
        killed = self.run_tool("job_kill", job_id="j1")
        self.assertTrue("已终止" in killed or "无需清理" in killed)

    def test_unknown_job_and_bad_args(self):
        self.assertIn("没有 job j9", self.run_tool("job_poll", job_id="j9"))
        self.assertIn("没有 job j9", self.run_tool("job_kill", job_id="j9"))
        self.assertIn("不能是空字符串", self.run_tool("job_start", command=""))

    def test_job_tools_hidden_without_registry(self):
        text = tools.run_tool("job_start", {"command": "echo hi"}, self.policy)
        self.assertIn("没有任务表", text)

    def test_job_tools_need_exec_permission(self):
        # read-only 也授予 exec（能跑 ls），所以这里直接测「没有 exec 时不暴露」
        names = [s["function"]["name"] for s in tools.specs_for_granted(frozenset({"read"}))]
        self.assertNotIn("job_start", names)
        self.assertNotIn("job_poll", names)
        self.assertEqual(tools.TOOL_PERMISSIONS["job_start"], "exec")

    def test_poll_wait_seconds_and_validation(self):
        self.run_tool("job_start", command="sleep 0.2; echo waited")
        text = self.run_tool("job_poll", job_id="j1", wait_seconds=2)
        self.assertIn("waited", text)
        self.assertIn("已退出（退出码 0）", text)
        self.assertIn("不能小于 0",
                      self.run_tool("job_poll", job_id="j1", wait_seconds=-1))
        self.assertIn("wait_seconds",
                      self.run_tool("job_poll", job_id="j1", wait_seconds="x"))


class TestSessionOwnsJobs(unittest.TestCase):
    def test_turn_keeps_jobs_and_session_close_reaps(self):
        from bwrap_agent import loop
        from bwrap_agent import llm
        from bwrap_agent.session.session import Session

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir(parents=True)
            policy = build_policy("workspace-write", workdir=work)
            registry = jobs.JobRegistry(root=Path(tmp) / "jobs")
            sess = Session()
            sess._jobs = registry
            runner = loop.TurnRunner(sess, policy, verbose=False)
            job = runner.jobs.start(policy, "sleep 30")
            self.assertTrue(job.running)
            answer = {"role": "assistant", "content": "完", "tool_calls": None}
            with mock.patch.object(llm, "complete", return_value=answer):
                runner.run([{"role": "user", "content": "随便"}])
            self.assertTrue(job.running, "turn 结束不能杀 session 的后台任务")
            sess.close()
            self.assertFalse(job.running, "session 关闭才统一回收")

    def test_turn_injects_job_finished_notification(self):
        from bwrap_agent import loop, llm
        from bwrap_agent.session.session import Session

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir(parents=True)
            policy = build_policy("workspace-write", workdir=work)
            sess = Session()
            sess._jobs = jobs.JobRegistry(root=Path(tmp) / "jobs")
            calls = []

            def fake_chat(messages, tool_specs=None, **kwargs):
                calls.append([dict(message) for message in messages])
                if len(calls) == 1:
                    return {
                        "role": "assistant", "content": "",
                        "tool_calls": [{
                            "id": "call_job", "type": "function",
                            "function": {
                                "name": "job_start",
                                "arguments": '{"command": "echo hi; sleep 0.2"}',
                            },
                        }],
                    }
                if len(calls) == 2:
                    time.sleep(0.6)
                    return {
                        "role": "assistant", "content": "",
                        "tool_calls": [{
                            "id": "call_shell", "type": "function",
                            "function": {"name": "run_shell",
                                         "arguments": '{"command": "echo x"}'},
                        }],
                    }
                return {"role": "assistant", "content": "完成", "tool_calls": None}

            try:
                with mock.patch.object(llm, "complete", side_effect=fake_chat):
                    answer = loop.run_turn(
                        "启动后台任务", policy=policy, verbose=False,
                        turn_session=sess, max_steps=4,
                    )
                self.assertEqual(answer, "完成")
                self.assertTrue(any(
                    "[后台任务 j1 已完成]" in (message.get("content") or "")
                    for message in calls[-1]
                ))
                self.assertEqual(
                    len([event for event in sess.events
                         if event.get("kind") == "job/finished"]), 1,
                )
            finally:
                sess.close()


class TestShellTimeoutPromotion(Base):
    def test_run_shell_timeout_promotes_to_session_job(self):
        runtime = tools.ToolRuntime(jobs=self.jobs)
        with mock.patch.object(sandbox, "DEFAULT_TIMEOUT", 0.3):
            first = tools.run_tool(
                "run_shell",
                {"command": "echo before; sleep 1.2; echo after"},
                self.policy,
                runtime=runtime,
            )
        self.assertIn("[job j1 已在后台继续]", first)
        self.assertNotIn("错误：命令超时", first)
        self.assertIn("pid=", first)
        self.assertIsNotNone(self.jobs.get("j1"))
        second = tools.run_tool(
            "job_poll", {"job_id": "j1", "wait_seconds": 5},
            self.policy, runtime=runtime)
        self.assertIn("退出码 0", second)
        self.assertIn("before", second)
        self.assertIn("after", second)

    def test_fast_run_shell_does_not_leave_job_or_log(self):
        runtime = tools.ToolRuntime(jobs=self.jobs)
        out = tools.run_tool(
            "run_shell", {"command": "echo quick"}, self.policy, runtime=runtime)
        self.assertIn("quick", out)
        self.assertEqual(self.jobs.all(), [])
        self.assertEqual(list((self.root / "jobs").rglob("*.log")), [])


class TestChatJobs(unittest.TestCase):
    def test_chat_jobs_and_kill_commands(self):
        from bwrap_agent.app.chat import Chat
        from bwrap_agent.session.session import Session

        class Reader:
            def read_line(self, prompt: str):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            policy = build_policy("workspace-write", workdir=work)
            registry = jobs.JobRegistry(root=root / "jobs")
            sess = Session()
            sess._jobs = registry
            chat = Chat(sess, policy, verbose=False, reader=Reader())
            try:
                job = registry.start(policy, "sleep 30")
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    chat._handle_command("/jobs")
                self.assertIn(job.job_id, out.getvalue())
                self.assertIn("运行中", out.getvalue())
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    chat._handle_command(f"/kill {job.job_id}")
                self.assertIn("已终止", out.getvalue())
                self.assertFalse(job.running)
                self.assertTrue(any(
                    event.get("kind") == "job/kill" and
                    event.get("job_id") == job.job_id
                    for event in sess.events
                ))
            finally:
                sess.close()

    def test_chat_consumes_finished_job_notification(self):
        from bwrap_agent.app.chat import Chat
        from bwrap_agent.session.session import Session

        class BackgroundReader:
            supports_background = True

            def read_line(self, prompt: str):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            policy = build_policy("workspace-write", workdir=work)
            registry = jobs.JobRegistry(root=root / "jobs")
            sess = Session()
            sess._jobs = registry
            chat = Chat(sess, policy, verbose=False, reader=BackgroundReader())
            try:
                job = registry.start(policy, "echo finished")
                self.assertTrue(registry.wait(job, timeout=5.0))
                out = io.StringIO()
                with mock.patch.object(chat, "_run_turn") as run_turn:
                    with contextlib.redirect_stdout(out):
                        chat._handle_one_input()
                run_turn.assert_called_once()
                text = run_turn.call_args.args[0]
                self.assertIn("[notice:jobs]", text)
                self.assertIn("\"job_id\": \"j1\"", text)
                self.assertIn("finished", text)
                message = run_turn.call_args.kwargs["inbox_message"]
                self.assertEqual(message.kind, "notice")
                self.assertEqual(message.source_type, "job")
                self.assertEqual(message.metadata["job_id"], job.job_id)
                self.assertEqual(chat.inbox.queued_count, 0)
                kinds = [event.get("kind") for event in sess.events]
                self.assertIn("inbox/enqueued", kinds)
                self.assertNotIn("job/notify", kinds)
            finally:
                sess.close()


    def test_chat_job_wake_not_recorded_as_user_and_user_input_has_priority(self):
        from bwrap_agent.app.chat import Chat
        from bwrap_agent.session.session import Session

        class Reader:
            supports_background = True

            def read_line(self, prompt: str):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            policy = build_policy("workspace-write", workdir=work)
            registry = jobs.JobRegistry(root=root / "jobs")
            sess = Session()
            sess._jobs = registry
            chat = Chat(sess, policy, verbose=False, reader=Reader())
            try:
                note = {
                    "job_id": "j1", "command": "echo hi", "exit_code": 0,
                    "killed": False, "elapsed_s": 0.1,
                    "display_log": "logs/jobs/x.log", "output": "hi",
                    "more": False,
                }
                with mock.patch.object(registry, "drain_notifications",
                                       return_value=[note]), \
                        mock.patch.object(chat, "_run_turn") as run_turn:
                    chat._handle_one_input()
                run_turn.assert_called_once()
                message = run_turn.call_args.kwargs["inbox_message"]
                self.assertEqual(message.kind, "notice")
                self.assertEqual(message.source_type, "job")
                self.assertEqual(message.metadata["job_id"], "j1")
                self.assertIn("[notice:jobs]", run_turn.call_args.args[0])
                kinds = [e.get("kind") for e in sess.events]
                self.assertIn("inbox/enqueued", kinds)
                self.assertNotIn("job/notify", kinds)

                # 用户排在队列里的输入优先于后台通知自动唤醒。
                chat._route_input("用户先问的问题")
                with mock.patch.object(registry, "drain_notifications",
                                       return_value=[note]) as drain, \
                        mock.patch.object(chat, "_run_turn") as run_turn:
                    chat._handle_one_input()
                run_turn.assert_called_once()
                self.assertEqual(run_turn.call_args.args[0], "用户先问的问题")
                self.assertIsNotNone(run_turn.call_args.kwargs.get("inbox_message"))
                drain.assert_not_called()
            finally:
                sess.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
