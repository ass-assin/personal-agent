"""后台任务（job_start / job_poll / job_kill）的离线测试。

真起 bwrap 子进程，但只跑 `echo`/`sleep` 这类确定性的短命令：
  · 进程组：kill 时整组收掉；
  · 日志文件：输出落在 logs/jobs/<日期>/ 下，poll 增量读；
  · 生命周期：close() 之后没有活着的 job（不留孤儿）。

运行：python3 -m tests.test_jobs
"""

import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from bwrap_agent import config
from bwrap_agent.core import jobs, sandbox, tools
from bwrap_agent.core.policy import build_policy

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


class TestRunnerOwnsJobs(unittest.TestCase):
    def test_run_closes_jobs(self):
        from bwrap_agent import loop
        from bwrap_agent.session.session import Session

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir(parents=True)
            policy = build_policy("workspace-write", workdir=work)
            runner = loop.TurnRunner(Session(), policy, verbose=False)
            job = runner.jobs.start(policy, "sleep 30")
            self.assertTrue(job.running)
            answer = {"role": "assistant", "content": "完", "tool_calls": None}
            with mock.patch.object(loop.llm, "complete", return_value=answer):
                runner.run([{"role": "user", "content": "随便"}])
            self.assertFalse(job.running, "一轮结束要收掉后台任务")


if __name__ == "__main__":
    unittest.main(verbosity=2)
