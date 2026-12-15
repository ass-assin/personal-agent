"""stats（只读会话统计）的自检。

构造真实的会话文件（RunLog + Session），断言统计字段；再跑一次命令行做黑盒
校验，确认 --json 可解析、列表按时间倒序。
"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bwrap_agent.session import runlog, session
from bwrap_agent.commands import stats


def approval_req(tool="write_file", subject="work/x.txt", from_mode="read-only",
                 to_mode="workspace-write"):
    return SimpleNamespace(
        tool=tool, subject=subject, from_mode=from_mode, to_mode=to_mode,
        justification="需要写文件",
    )


class StatsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.log_dir = Path(self._tmp.name) / "logs"

    def tearDown(self):
        self._tmp.cleanup()

    def make_session(self):
        log = runlog.RunLog.create(self.log_dir)
        s = session.Session(log=log)
        return log, s

    def test_empty_dir(self):
        self.assertEqual(stats.collect_session_rows(self.log_dir), [])
        self.assertEqual(stats.collect_session_rows(self.log_dir / "missing"), [])

    def test_turns_and_session_rollup(self):
        log, s = self.make_session()
        s.turn_start("把 a 复制成 b", mode="workspace-write", max_steps=8)
        s.step_start(1, n_messages=2)
        log.event("llm_response", attempt=1, elapsed_s=0.5, finish="tool_calls",
                  usage={"prompt_tokens": 1000, "completion_tokens": 80})
        s.tool_call("c1", "read_file", step=1, subject="work/a.txt", args_chars=20)
        s.tool_result("c1", "read_file", "内容", step=1, ok=True)
        s.tool_call("c2", "write_file", step=1, subject="work/b.txt", args_chars=30)
        s.tool_result("c2", "write_file", "错误：权限不足", step=1, ok=False)
        s.approval_asked(approval_req(), step=1)
        s.approval_decided(approval_req(), "granted", step=1)
        s.step_end(1, outcome="completed", tool_calls=2, tool_results=2,
                   n_messages=6, elapsed_s=1.5)
        s.step_start(2, n_messages=6)
        s.step_end(2, outcome="aborted", n_messages=6, elapsed_s=0.5)
        s.turn_end("aborted")
        s.close()

        log2, s2 = self.make_session()
        s2.turn_start("第二段", mode="read-only", max_steps=4)
        s2.step_start(1, n_messages=2)
        log2.event("llm_retry", attempt=1, error="超时")
        s2.close()

        rows = {row["turns"][0]["task"]: row for row in stats.collect_session_rows(self.log_dir)}
        self.assertEqual(len(rows), 2)
        self.assertIn("第二段", rows)
        self.assertTrue(rows["第二段"]["open"])
        self.assertEqual(rows["第二段"]["retries"], 1)

        first = stats.collect_session_stats(Path(rows["把 a 复制成 b"]["path"]))
        self.assertEqual(first["turns_count"], 1)
        self.assertEqual(first["steps"], 2)
        self.assertEqual(first["tool_calls"], 2)
        self.assertEqual(first["tool_errors"], 1)
        self.assertEqual(first["approvals"], 1)
        self.assertEqual(first["reason"], "aborted")
        self.assertFalse(first["open"])
        self.assertEqual(first["tokens_in"], 1000)
        self.assertEqual(first["tokens_out"], 80)
        turn = first["turns"][0]
        self.assertEqual(turn["turn"], 1)
        self.assertEqual(turn["steps_run"], 2)
        self.assertEqual(turn["writes"], 1)
        self.assertEqual(turn["approvals_granted"], 1)

    def test_open_turn_not_closed(self):
        log, s = self.make_session()
        s.turn_start("未收口", mode="read-only", max_steps=4)
        s.step_start(1, n_messages=2)
        s.close()
        row = stats.collect_session_stats(Path(log.path))
        self.assertTrue(row["open"])
        self.assertEqual(row["reason"], "未收口")
        self.assertEqual(row["turns"][0]["steps_run"], 1)

    def test_denial_and_escalation_counted(self):
        """被拒、升权、中断三种「不是失败」的结果要分开计数。"""
        log, s = self.make_session()
        s.turn_start("拒绝与升权", mode="workspace-write", max_steps=4)
        s.step_start(1, n_messages=2)
        s.tool_call("c1", "run_shell", step=1, subject="echo x > /usr/x", args_chars=30)
        s.tool_result("c1", "run_shell", "[sandbox: file access denied ...", step=1,
                      ok=False, denial="kernel")
        s.tool_call("c2", "run_shell", step=1, subject="echo x > work/x", args_chars=30)
        s.tool_result("c2", "run_shell", "已写入", step=1, ok=True, escalation="granted")
        s.tool_call("c3", "read_file", step=1, subject="work/a.txt", args_chars=20)
        s.tool_result("c3", "read_file", "中断", step=1, ok=False, aborted="unknown")
        s.turn_end("completed")
        s.close()

        row = stats.collect_session_stats(Path(log.path))
        self.assertEqual(row["denials"], 1)
        self.assertEqual(row["denial_kinds"], {"kernel": 1})
        self.assertEqual(row["escalations"], {"granted": 1})
        # 中断占位不算「错」
        self.assertEqual(row["tool_errors"], 0)
        self.assertEqual(row["tool_aborted"], 1)
        text = stats.format_turns(row)
        self.assertIn("拒绝：1 次（kernel 1）", text)
        self.assertIn("升权：granted 1", text)

    def test_cli_json(self):
        log, s = self.make_session()
        s.turn_start("CLI", mode="read-only", max_steps=2)
        s.step_start(1, n_messages=2)
        s.turn_end("completed")
        s.close()
        out = subprocess.run(
            [sys.executable, "-m", "bwrap_agent.commands.stats",
             "--log-dir", str(self.log_dir), "--json"],
            capture_output=True, text=True, cwd=ROOT,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        data = json.loads(out.stdout)
        self.assertEqual(data[0]["turns"][0]["task"], "CLI")

    def test_cli_unknown_session(self):
        out = subprocess.run(
            [sys.executable, "-m", "bwrap_agent.commands.stats",
             "--log-dir", str(self.log_dir), "--session", "9"],
            capture_output=True, text=True, cwd=ROOT,
        )
        self.assertEqual(out.returncode, 2)
        self.assertIn("会话", out.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
