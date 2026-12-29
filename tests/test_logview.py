"""logview（彩色事件查看器）与 color 的自检。

都是黑盒测试：直接起子进程跑 logview 入口，对着固定事件的临时日志断言输出。
"""

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

LOGVIEW = ROOT / "logview.py"

EVENTS = [
    {"ts": "2026-12-09T10:00:00.000", "kind": "turn/start",
     "task": "把 a 复制成 b", "mode": "workspace-write", "max_steps": 12},
    {"ts": "2026-12-09T10:00:00.001", "kind": "step_start", "step": 1, "n_messages": 2},
    {"ts": "2026-12-09T10:00:01.000", "kind": "assistant",
     "message": {"role": "assistant", "content": "我来复制",
                 "tool_calls": [{"id": "c1", "type": "function",
                                 "function": {"name": "copy_file", "arguments": "{}"}}]}},
    {"ts": "2026-12-09T10:00:01.100", "kind": "tool/result", "step": 1,
     "tool_call_id": "c1", "name": "copy_file", "ok": True, "elapsed_s": 0.0,
     "content": "[copy_file: ok] work/a.txt -> work/b.txt"},
    {"ts": "2026-12-09T10:00:02.000", "kind": "step_start", "step": 2, "n_messages": 4},
    {"ts": "2026-12-09T10:00:03.000", "kind": "assistant",
     "message": {"role": "assistant", "content": "好了", "tool_calls": []}},
    {"ts": "2026-12-09T10:00:03.100", "kind": "final_answer", "answer": "搞定"},
    {"ts": "2026-12-09T10:00:03.200", "kind": "turn/end", "reason": "completed", "steps": 2},
]

EVIL_ESCAPE = "\x1b["


def write_log(path: Path) -> None:
    with path.open("w", encoding="utf-8") as fh:
        for event in EVENTS:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")


def run_logview(*args, stdin_data=None, env=None):
    full_env = dict(os.environ)
    full_env.pop("NO_COLOR", None)
    if env:
        full_env.update(env)
    return subprocess.run(
        [sys.executable, str(LOGVIEW), *args],
        capture_output=True, text=True, env=full_env, input=stdin_data, cwd=ROOT,
    )


from bwrap_agent.ui.color import Palette
from bwrap_agent.commands.logview import highlight_json, render_event
from bwrap_agent.session.runlog import RunLog
from bwrap_agent.session.session import Session


class HighlightTest(unittest.TestCase):
    def setUp(self):
        self.palette = Palette(None, "always")

    def test_content_value_is_plain(self):
        out = highlight_json('{"content": "hello", "name": "x"}', self.palette)
        self.assertIn('"hello"', out)
        self.assertNotIn('\x1b[32m"hello"', out)   # 正文不用绿色
        self.assertIn('\x1b[32m"x"', out)           # 其它字符串仍是绿

    def test_structure_preserved(self):
        out = highlight_json('{"a": 1, "b": true, "c": null}', self.palette)
        plain = re.sub(r"\x1b\[[0-9;]*m", "", out)
        self.assertEqual(plain, '{"a": 1, "b": true, "c": null}')


class LogViewTest(unittest.TestCase):
    def test_todo_row_is_readable(self):
        palette = Palette(None, "never")
        todo = render_event(
            {"ts": "2026-12-16T10:00:00", "kind": "todo/write", "step": 2,
             "reason": "after-compaction",
             "items": [
                 {"content": "查日志", "status": "in_progress"},
                 {"content": "定界", "status": "completed"}]},
            palette)
        self.assertIn("待办 2 项", todo)
        self.assertIn("[~] 1. 查日志", todo)
        self.assertIn("[x] 2. 定界", todo)
        self.assertIn("reason=after-compaction", todo)

    def test_structured_output_is_rendered(self):
        palette = Palette(None, "never")
        out = render_event(
            {"ts": "2026-12-16T10:00:00", "kind": "structured_output",
             "step": 2, "value": {"answer": "子结果", "score": 3}},
            palette)
        self.assertIn("structured_output", out)
        self.assertIn("step=2", out)
        self.assertIn("子结果", out)
        self.assertIn('"score": 3', out)

    def test_tool_result_shows_denial_and_escalation(self):
        """被拒与升权要在结果行上标出来：看日志的人不该去翻 content。"""
        from bwrap_agent.commands.logview import _detail_tool_result
        palette = Palette(None, "always")
        head = _detail_tool_result(
            {"name": "run_shell", "ok": False, "content": "x",
             "denial": "kernel", "escalation": "denied"}, palette)[0]
        plain = re.sub(r"\x1b\[[0-9;]*m", "", head)
        self.assertIn("被拒(kernel)", plain)
        self.assertIn("升权(denied)", plain)

    def test_check_reports_error(self):
        modern = [{**event, "v": 2} for event in EVENTS]
        for event in modern:
            if event["kind"] == "turn/start":
                event["turn_id"] = "t1"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "agent.log"
            with path.open("w", encoding="utf-8") as fh:
                for event in modern:
                    fh.write(json.dumps(event, ensure_ascii=False) + "\n")
                fh.write(json.dumps(modern[-1], ensure_ascii=False) + "\n")
            r = run_logview(str(path), "--check")
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn("出现 2 次", r.stdout)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = Path(self.tmp.name) / "agent.log"
        write_log(self.log)

    def test_always_color_emits_ansi(self):
        r = run_logview(str(self.log), "--color=always", "--all")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(EVIL_ESCAPE, r.stdout)
        self.assertIn("turn/start", r.stdout)
        self.assertIn("tool/result", r.stdout)

    def test_never_color_is_plain(self):
        r = run_logview(str(self.log), "--color=never", "--all")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(EVIL_ESCAPE, r.stdout)

    def test_auto_plain_without_terminal(self):
        # 不是终端、也没有 COLORTERM：保持纯文本（NO_COLOR 对查看器不生效）
        r = run_logview(str(self.log), "--all",
                        env={"NO_COLOR": "1", "COLORTERM": ""})
        self.assertNotIn(EVIL_ESCAPE, r.stdout)

    def test_auto_colors_with_colorterm(self):
        # GUI 终端一般带 COLORTERM；查看器默认在这种情况下上色
        r = run_logview(str(self.log), "--all", env={"COLORTERM": "truecolor"})
        self.assertIn(EVIL_ESCAPE, r.stdout)

    def test_force_color_env_beats_no_color(self):
        # 本机环境全局 NO_COLOR=1；显式 FORCE_COLOR=1 要能覆盖它
        r = run_logview(str(self.log), "--all", env={"FORCE_COLOR": "1"})
        self.assertIn(EVIL_ESCAPE, r.stdout)

    def test_default_shows_last_turn_only(self):
        # 把上一轮插到文件开头：最后一个 turn/start 仍是 EVENTS 的
        self.log.write_text(
            json.dumps({"ts": "2026-12-09T09:00:00.000", "kind": "turn/start",
                        "task": "旧的"}, ensure_ascii=False) + "\n"
            + self.log.read_text(encoding="utf-8"),
            encoding="utf-8")
        r = run_logview(str(self.log), "--color=never")
        self.assertNotIn("旧的", r.stdout)
        r2 = run_logview(str(self.log), "--color=never", "--all")
        self.assertIn("旧的", r2.stdout)

    def test_step_filter(self):
        r = run_logview(str(self.log), "--color=never", "--all", "--step", "2")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("step=2", r.stdout)      # step_start 的 detail
        self.assertNotIn("step=1 ", r.stdout)  # 第 1 步的 step_start 被过滤

    def test_kind_filter(self):
        r = run_logview(str(self.log), "--color=never", "--all",
                        "--kind", "tool/result,turn/end")
        self.assertIn("tool/result", r.stdout)
        self.assertIn("turn/end", r.stdout)
        self.assertNotIn("turn/start", r.stdout)
        self.assertNotIn("step_start", r.stdout)

    def test_stdin_path(self):
        data = self.log.read_text(encoding="utf-8")
        r = run_logview("-", "--color=never", stdin_data=data)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("turn/end", r.stdout)

    def test_tail(self):
        r = run_logview(str(self.log), "--color=never", "--all",
                        "--kind", "step_start", "--tail", "1")
        self.assertEqual(r.stdout.count("step_start"), 1)

    def test_json_mode_keeps_json_bytes(self):
        # --json 只加转义、不改内容：去掉 ANSI 后必须和文件里的原始行逐字节相同
        r = run_logview(str(self.log), "--json", "--all", "--color=never")
        self.assertEqual(r.stdout.strip(), self.log.read_text(encoding="utf-8").strip())

    def test_json_mode_highlights(self):
        r = run_logview(str(self.log), "--json", "--all", "--color=always")
        self.assertIn(EVIL_ESCAPE, r.stdout)
        stripped = re.sub(r"\x1b\[[0-9;]*m", "", r.stdout)
        for got in stripped.strip().splitlines():
            self.assertIsInstance(json.loads(got), dict)  # 每行仍是合法 JSON

    def test_json_mode_with_filter(self):
        r = run_logview(str(self.log), "--json", "--all", "--color=never",
                        "--kind", "turn/end")
        self.assertEqual(len(r.stdout.strip().splitlines()), 1)
        self.assertIn('"turn/end"', r.stdout)

    def test_denial_red(self):
        with self.log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": "2026-12-09T10:00:04.000", "step": 2,
                                 "kind": "tool/result", "tool_call_id": "c2",
                                 "name": "write_file", "ok": False,
                                 "content": "[sandbox: file access denied]"},
                                ensure_ascii=False) + "\n")
        r = run_logview(str(self.log), "--color=always", "--all")
        red = "\x1b[31m"
        # denial 那一行前后出现红色（内容或 ✓/✗ 标记至少一处）
        self.assertIn(red, r.stdout)
        self.assertIn("✗", r.stdout)


class SessionFileTest(unittest.TestCase):
    """新布局：logview 默认以会话目录为参数时，读最新的 sessions/*.jsonl。"""

    def _make_session(self, tmp: str):
        from bwrap_agent.session.runlog import RunLog
        from bwrap_agent.session.session import Session

        log = RunLog.create(Path(tmp) / "logs")
        s = Session(log=log)
        s.turn_start("会话任务", mode="read-only", max_steps=2)
        s.step_start(1)
        s.assistant({"role": "assistant", "content": "答"}, step=1)
        s.step_end(1, outcome="completed")
        s.turn_end("completed", steps=1)
        s.close()
        return Path(tmp) / "logs", log.path

    def test_dir_reads_latest_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, _ = self._make_session(tmp)
            r = run_logview(str(base), "--color=never")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("会话任务", r.stdout)
            self.assertIn("turn=1", r.stdout)

    def test_check_passes_on_session_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, session_file = self._make_session(tmp)
            r = run_logview(str(session_file), "--check")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("校验通过", r.stdout)

    def test_compaction_rows_show_range_and_skip(self):
        from bwrap_agent.session.runlog import RunLog
        from bwrap_agent.session.session import Session
        with tempfile.TemporaryDirectory() as tmp:
            log = RunLog.create(Path(tmp) / "logs")
            s = Session(log=log)
            s.turn_start("压缩任务", mode="read-only", max_steps=4)
            s.step_start(1)
            s.assistant({"role": "assistant", "content": "答", "tool_calls": []}, step=1)
            s.step_end(1, outcome="completed")
            s.compaction(at_step=2, dropped=2, summary="[上下文压缩摘要] x",
                         before_tokens=900, after_tokens=600, source="usage",
                         start_index=1, end_index=2)
            s.compaction_skipped(at_step=3, dropped=2, before_tokens=500,
                                 after_tokens=520, net_gain=-20,
                                 reason="net-gain-below-minimum", summary_chars=600)
            s.turn_end("aborted", steps=2)
            s.close()
            r = run_logview(str(log.path), "--all", "--color=never")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("msgs=1..2", r.stdout)
            self.assertIn("dropped=2", r.stdout)
            self.assertIn("net_gain=-20", r.stdout)
            self.assertIn("compaction_skipped", r.stdout)

    def test_header_shown_in_all_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, session_file = self._make_session(tmp)
            r = run_logview(str(session_file), "--all", "--color=never")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("session/start", r.stdout)


class SessionPickTest(unittest.TestCase):
    """--session / --list 与「最近写入 = 当前会话」的语义。"""

    def _make_session(self, base: Path, task: str) -> Path:
        from bwrap_agent.session.runlog import RunLog
        from bwrap_agent.session.session import Session

        log = RunLog.create(base)
        s = Session(log=log)
        s.turn_start(task, mode="read-only", max_steps=2)
        s.step_start(1)
        s.assistant({"role": "assistant", "content": "答"}, step=1)
        s.step_end(1, outcome="completed")
        s.turn_end("completed", steps=1)
        s.close()
        return log.path

    def _two_sessions(self, tmp: str):
        """造 A、B 两个会话，然后让 A 变成「最近写入」（模拟 --resume 往旧文件追加）。"""
        base = Path(tmp) / "logs"
        a = self._make_session(base, "任务A-旧会话")
        b = self._make_session(base, "任务B-新会话")
        newer = time.time() + 5          # 明确晚于 B：同一秒内追加也能被选出来
        os.utime(a, (newer, newer))
        return base, a, b

    def test_session_index_by_mtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, a, b = self._two_sessions(tmp)
            r = run_logview(str(base), "--session", "1", "--all", "--color=never")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("任务A-旧会话", r.stdout)
            r = run_logview(str(base), "--session", "2", "--all", "--color=never")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("任务B-新会话", r.stdout)

    def test_session_index_out_of_range(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, _, _ = self._two_sessions(tmp)
            r = run_logview(str(base), "--session", "9")
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("超出范围", r.stderr)

    def test_list_marks_and_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, a, b = self._two_sessions(tmp)
            r = run_logview(str(base), "--list", "--color=never")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn(a.name, r.stdout)
            self.assertIn(b.name, r.stdout)
            lines = [ln for ln in r.stdout.splitlines() if ".jsonl" in ln]
            self.assertIn(a.name, lines[0])      # 最近写入的排第一
            self.assertTrue(lines[1].lstrip().startswith("*"))  # 软链仍指向 B

    def test_default_dir_uses_newest_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, a, b = self._two_sessions(tmp)
            r = run_logview(str(base), "--color=never")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("任务A-旧会话", r.stdout)
            self.assertNotIn("任务B-新会话", r.stdout)
            # 读一次之后，latest.jsonl 被修正到「最近写入」的那个
            from bwrap_agent.session import runlog

            self.assertEqual(runlog.latest_link_target(base), a.resolve())


    def test_default_dir_ignores_subagent_session(self):
        from bwrap_agent.core.runtime.agent import AgentDescriptor
        from bwrap_agent.session.runlog import RunLog
        from bwrap_agent.session.session import Session
        from bwrap_agent.session import runlog

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "logs"
            parent_path = self._make_session(base, "任务A-父会话")
            parent_desc = AgentDescriptor.root(session_id=parent_path.stem)
            child_log = RunLog.create(
                base, session_id="20261212T000002-bbbb",
                agent=AgentDescriptor.child(parent_desc, name="worker"))
            child_session = Session(log=child_log)
            child_session.turn_start("子任务-不要自动切", mode="read-only", max_steps=2)
            child_session.step_start(1)
            child_session.assistant({"role": "assistant", "content": "答"}, step=1)
            child_session.step_end(1, outcome="completed")
            child_session.turn_end("completed", steps=1)
            child_session.close()
            newer = time.time() + 5
            os.utime(child_log.path, (newer, newer))

            r = run_logview(str(base), "--color=never")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("任务A-父会话", r.stdout)
            self.assertNotIn("子任务-不要自动切", r.stdout)
            self.assertEqual(runlog.latest_link_target(base), parent_path.resolve())


class FollowTest(unittest.TestCase):
    """logview -f：跟随 latest.jsonl，新会话出现时自动切换。"""

    def _make_session(self, base: Path, task: str) -> Path:
        log = RunLog.create(base)
        s = Session(log=log)
        s.turn_start(task, mode="read-only", max_steps=4)
        s.step_start(1, n_messages=2)
        s.assistant({"role": "assistant", "content": "hi", "tool_calls": []}, step=1)
        s.turn_end("completed")
        s.close()
        return log.path

    def test_follow_switches_to_new_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "logs"
            self._make_session(base, "任务A-跟随")
            out = Path(tmp) / "out.txt"
            env = dict(os.environ)
            env.pop("NO_COLOR", None)
            with out.open("w", encoding="utf-8") as fh:
                proc = subprocess.Popen(
                    [sys.executable, str(LOGVIEW), str(base), "-f", "--all", "--color=never"],
                    stdout=fh, stderr=subprocess.STDOUT, env=env, cwd=ROOT)
                try:
                    time.sleep(1.0)
                    self._make_session(base, "任务B-切换")
                    deadline = time.time() + 6
                    while time.time() < deadline:
                        text = out.read_text(encoding="utf-8")
                        if "任务B-切换" in text and "新会话" in text:
                            break
                        time.sleep(0.2)
                finally:
                    proc.send_signal(signal.SIGINT)
                    proc.wait(timeout=5)
            text = out.read_text(encoding="utf-8")
            self.assertIn("任务A-跟随", text)
            self.assertIn("新会话", text)
            self.assertIn("任务B-切换", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
