"""会话检索与导出：session.find_text / export_markdown + logview --grep/--export。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bwrap_agent.session import session
from bwrap_agent.session.runlog import RunLog

LOGVIEW = ROOT / "logview.py"


def write_session(log_dir: Path, task: str, reply: str, *, mtime: float | None = None):
    log = RunLog.create(log_dir)
    s = session.Session(log=log)
    s.turn_start(task, mode="workspace-write", max_steps=5)
    s.step_start(1, n_messages=2)
    s.assistant({"role": "assistant", "content": "",
                 "tool_calls": [{"id": "c1", "type": "function",
                                 "function": {"name": "read_file",
                                              "arguments": '{"path":"a.txt"}'}}]}, step=1)
    s.tool_call("c1", "read_file", step=1, subject="a.txt", args_chars=16)
    s.tool_result("c1", "read_file", f"工具输出：{reply}", step=1)
    s.step_end(1, outcome="completed", tool_calls=1, tool_results=1, n_messages=5)
    s.step_start(2, n_messages=5)
    s.assistant({"role": "assistant", "content": reply}, step=2)
    s.event("final_answer", step=2, answer=reply)
    s.step_end(2, outcome="completed", tool_calls=0, tool_results=0, n_messages=6)
    s.turn_end("completed", steps=2)
    path = log.path
    s.close()
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


class TestSessionSearch(unittest.TestCase):
    def test_find_text_matches_assistant_and_tool_content(self):
        events = [
            {"kind": "turn/start", "turn": 1, "task": "排查沙箱问题"},
            {"kind": "assistant", "turn": 1, "step": 1,
             "message": {"role": "assistant", "content": "沙箱策略是 workspace-write"}},
            {"kind": "tool/result", "turn": 1, "step": 1, "kind_note": "x",
             "name": "read_file", "content": "bwrap 沙箱输出"},
        ]
        hits = session.find_text(events, "沙箱")
        self.assertEqual(len(hits), 3)
        self.assertEqual([hit["kind"] for hit in hits],
                         ["turn/start", "assistant", "tool/result"])
        self.assertIn("沙箱", hits[0]["snippet"])
        self.assertEqual(session.find_text(events, ""), [])
        self.assertEqual(session.find_text(events, "SANDBOX"), [])
        self.assertEqual(len(session.find_text(events, "沙箱", case_sensitive=True)), 3)

    def test_export_markdown_contains_turns_and_tools(self):
        log = RunLog(None)
        s = session.Session(log=log)
        s.turn_start("排查问题", mode="workspace-write", max_steps=3)
        s.assistant({"role": "assistant", "content": "",
                     "tool_calls": [{"id": "c1", "type": "function",
                                     "function": {"name": "read_file",
                                                  "arguments": '{"path":"a.txt"}'}}]}, step=1)
        s.tool_result("c1", "read_file", "文件内容", step=1)
        s.assistant({"role": "assistant", "content": "结论是好的"}, step=2)
        s.turn_end("completed", steps=2)
        md = session.export_markdown(s.events, title="demo")
        self.assertIn("# demo", md)
        self.assertIn("## Turn 1 · 排查问题", md)
        self.assertIn("### 用户", md)
        self.assertIn("### 助手", md)
        self.assertIn("调用工具 `read_file`", md)
        self.assertIn("### 工具结果 `read_file`", md)
        self.assertIn("文件内容", md)
        self.assertIn("结论是好的", md)
        self.assertIn("turn 1 结束：completed", md)

    def test_find_text_skips_metadata_and_recurses_nested_sequences(self):
        events = [
            {"kind": "assistant", "step": 7, "turn": 1,
             "content": "needle needle"},
            {"kind": "tool/result",
             "content": ("prefix", ["x", "a needle b"])},
        ]
        self.assertEqual(session.find_text(events, "assistant"), [])
        hits = session.find_text(events, "needle")
        self.assertEqual([hit["kind"] for hit in hits],
                         ["assistant", "tool/result"])
        self.assertEqual(hits[0]["step"], 7)
        self.assertEqual(hits[0]["turn"], 1)

    def test_find_text_snippet_truncates_and_normalizes(self):
        text = "x" * 80 + "  needle \n tail " + "y" * 80
        hits = session.find_text(
            [{"kind": "content", "content": text}], "needle",
            snippet_chars=20)
        self.assertEqual(len(hits), 1)
        snippet = hits[0]["snippet"]
        self.assertTrue(snippet.startswith("…"))
        self.assertTrue(snippet.endswith("…"))
        self.assertIn("needle", snippet)
        self.assertNotIn("\n", snippet)
        self.assertNotIn("  ", snippet)

    def test_export_markdown_edges(self):
        events = [
            {"kind": "turn/start", "turn": 1, "task": ""},
            {"kind": "assistant", "turn": 1, "step": 1,
             "message": {
                 "role": "assistant", "content": "",
                 "tool_calls": [{"function": {
                     "name": "read_file",
                     "arguments": '{"path":"a.txt"}'}}],
             }},
            {"kind": "tool/result", "turn": 1, "step": 1,
             "name": "read_file", "content": "```py\nprint(1)\n```"},
            {"kind": "turn/end", "turn": 1, "reason": "completed"},
        ]
        md = session.export_markdown(events)
        self.assertFalse(md.startswith("# "))
        self.assertIn("## Turn 1 · （无任务）", md)
        self.assertIn('- 调用工具 `read_file`：`{"path":"a.txt"}`', md)
        self.assertIn("````text\n```py", md)
        self.assertIn("_turn 1 结束：completed_", md)
        self.assertNotIn("steps=", md)
        self.assertTrue(md.endswith("\n"))
        self.assertFalse(md.endswith("\n\n"))


class TestLogviewSearchExport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log_dir = Path(self.tmp.name) / "logs"
        old = time.mktime((2026, 12, 1, 12, 0, 0, 0, 0, -1))
        new = time.mktime((2026, 12, 10, 12, 0, 0, 0, 0, -1))
        self.old_file = write_session(self.log_dir, "旧会话", "旧会话里有沙箱和旧词", mtime=old)
        self.new_file = write_session(self.log_dir, "新会话", "新会话里有沙箱", mtime=new)

    def _run(self, *args):
        env = dict(os.environ)
        env.pop("NO_COLOR", None)
        return subprocess.run(
            [sys.executable, str(LOGVIEW), *args, "--color=never"],
            capture_output=True, text=True, env=env, cwd=ROOT,
        )

    def test_grep_across_sessions_with_date_filter(self):
        r = self._run(str(self.log_dir), "--grep", "沙箱", "--since", "2026-12-05")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("沙箱", r.stdout)
        self.assertIn(self.new_file.name, r.stdout)
        self.assertIn("--session", r.stdout)
        self.assertNotIn(self.old_file.name, r.stdout)

        r2 = self._run(str(self.log_dir), "--grep", "沙箱")
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertIn(self.old_file.name, r2.stdout)
        self.assertIn(self.new_file.name, r2.stdout)

        r3 = self._run(str(self.log_dir), "--grep", "不存在的词")
        self.assertEqual(r3.returncode, 1)
        self.assertIn("没有匹配", r3.stderr)

    def test_export_to_file_and_stdout(self):
        out = Path(self.tmp.name) / "out.md"
        r = self._run(str(self.old_file), "--export", str(out))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        text = out.read_text(encoding="utf-8")
        self.assertIn("## Turn 1 · 旧会话", text)
        self.assertIn("旧会话里有沙箱和旧词", text)

        r2 = self._run(str(self.old_file), "--export", "-")
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertIn("# ", r2.stdout)
        self.assertIn("旧会话", r2.stdout)

    def test_invalid_date_is_rejected(self):
        r = self._run(str(self.log_dir), "--grep", "沙箱", "--since", "2026/12/01")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("YYYY-MM-DD", r.stderr)

    def test_grep_until_and_session_scope(self):
        r = self._run(str(self.log_dir), "--grep", "沙箱",
                      "--until", "2026-12-05")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(self.old_file.name, r.stdout)
        self.assertNotIn(self.new_file.name, r.stdout)

        r2 = self._run(str(self.log_dir), "--grep", "沙箱", "--session", "2")
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertIn(self.old_file.name, r2.stdout)
        self.assertNotIn(self.new_file.name, r2.stdout)

        r3 = self._run(str(self.log_dir), "--grep", "沙箱",
                       "--until", "2026/12/05")
        self.assertNotEqual(r3.returncode, 0)
        self.assertIn("--until", r3.stderr)
        self.assertIn("YYYY-MM-DD", r3.stderr)

    def test_export_from_directory_and_selected_session(self):
        r = self._run(str(self.log_dir), "--export", "-")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("新会话里有沙箱", r.stdout)
        self.assertNotIn("旧会话里有沙箱和旧词", r.stdout)

        r2 = self._run(str(self.log_dir), "--session", "2", "--export", "-")
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertIn("旧会话里有沙箱和旧词", r2.stdout)
        self.assertNotIn("新会话里有沙箱", r2.stdout)

    def test_stdin_is_rejected_for_search_and_export(self):
        r = subprocess.run(
            [sys.executable, str(LOGVIEW), "-", "--grep", "x", "--color=never"],
            input="", capture_output=True, text=True, cwd=ROOT,
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("stdin", r.stderr)
        r2 = subprocess.run(
            [sys.executable, str(LOGVIEW), "-", "--export", "-", "--color=never"],
            input="", capture_output=True, text=True, cwd=ROOT,
        )
        self.assertNotEqual(r2.returncode, 0)
        self.assertIn("stdin", r2.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
