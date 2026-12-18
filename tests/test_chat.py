#!/usr/bin/env python3
"""交互模式（REPL）测试：多轮、Ctrl+C、审批路由、启动矩阵、EOF。

跑法：python3 -m tests.test_chat
"""

from __future__ import annotations

import io
import sys
import tempfile
import unittest
from pathlib import Path

from bwrap_agent.app import cli
from bwrap_agent import config, llm, loop
from bwrap_agent.app.chat import Chat
from bwrap_agent.core.isolation.policy import build_policy
from bwrap_agent.session.runlog import RunLog
from bwrap_agent.session.session import (
    Session,
    effective_mode,
    group_turns,
    render,
    validate_events,
)

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 桩件
# ---------------------------------------------------------------------------


def msg(content: str, calls: list[dict] | None = None) -> dict:
    message: dict = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = calls
    return message


class FakeReader:
    """按队列喂输入；队列空 → EOF（返回 None）。"""

    def __init__(self, lines: list[str]):
        self.lines = list(lines)
        self.prompts: list[str] = []

    def read_line(self, prompt: str) -> str | None:
        self.prompts.append(prompt)
        return self.lines.pop(0) if self.lines else None


class FakeTTY(io.StringIO):
    def __init__(self, tty: bool):
        super().__init__()
        self._tty = tty

    def isatty(self) -> bool:  # noqa: D102
        return self._tty


def make_session(tmp: str) -> Session:
    return Session(log=RunLog.create(Path(tmp)))


def run_chat(tmp: str, lines: list[str], replies: list[dict]) -> tuple[Chat, Session]:
    """喂一串输入、按序返回模型回复，跑完整个 REPL。"""
    sess = make_session(tmp)
    queue = list(replies)
    calls: list[list[dict]] = []

    def fake_chat(messages, tool_specs=None, *, log=None, usage_out=None,
                  finish_out=None):
        calls.append([dict(m) for m in messages])
        if not queue:
            raise AssertionError("模型回复被多调了一次")
        return queue.pop(0)

    old = llm.complete
    llm.complete = fake_chat
    try:
        chat = Chat(sess, build_policy("workspace-write"),
                    verbose=False, reader=FakeReader(lines))
        chat.serve_forever()
    finally:
        llm.complete = old
    chat.calls = calls  # type: ignore[attr-defined]
    return chat, sess


# ---------------------------------------------------------------------------
# 1~2：多轮对话与事件形状
# ---------------------------------------------------------------------------


class TestMultiTurn(unittest.TestCase):
    def test_two_turns_render_in_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            chat, sess = run_chat(tmp, ["第一个问题", "第二个问题"],
                                  [msg("答一"), msg("答二")])
            events = sess.events
            self.assertEqual([e["kind"] for e in events if e["kind"] in ("user", "assistant")],
                             ["user", "assistant", "user", "assistant"])
            rendered = render(events)
            self.assertEqual([m["role"] for m in rendered],
                             ["user", "assistant", "user", "assistant"])
            self.assertEqual([m["content"] for m in rendered],
                             ["第一个问题", "答一", "第二个问题", "答二"])
            # 第二轮请求里必须带着第一轮的内容（历史靠日志回放，不靠内存巧合）
            self.assertEqual(len(chat.calls), 2)
            second = "\n".join(str(m.get("content")) for m in chat.calls[1])
            self.assertIn("第一个问题", second)
            self.assertIn("答一", second)

    def test_turn_start_task_matches_user_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, sess = run_chat(tmp, ["甲", "乙"], [msg("1"), msg("2")])
            for turn in group_turns(sess.events):
                users = [e["content"] for e in turn["events"] if e["kind"] == "user"]
                self.assertEqual(users, [turn["task"]])
            self.assertEqual([t["turn"] for t in group_turns(sess.events)], [1, 2])
            self.assertEqual(group_turns(sess.events)[1]["resumed_from"], group_turns(sess.events)[0]["turn_id"])
            issues = [i for i in validate_events(sess.events) if i["severity"] == "error"]
            self.assertEqual(issues, [])


# ---------------------------------------------------------------------------
# 3：Ctrl+C 只打断当前轮
# ---------------------------------------------------------------------------


class TestInterrupt(unittest.TestCase):
    def test_ctrl_c_then_next_turn_still_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            sess = make_session(tmp)
            replies = [KeyboardInterrupt, msg("第二轮正常")]
            seen: list[list[dict]] = []

            def fake_chat(messages, tool_specs=None, *, log=None, usage_out=None,
                          finish_out=None):
                seen.append([dict(m) for m in messages])
                item = replies.pop(0)
                if item is KeyboardInterrupt:
                    raise KeyboardInterrupt
                return item

            old = llm.complete
            llm.complete = fake_chat
            try:
                chat = Chat(sess, build_policy("workspace-write"),
                            verbose=False, reader=FakeReader(["第一轮", "第二轮"]))
                chat.serve_forever()
            finally:
                llm.complete = old

            events = sess.events
            self.assertEqual([e["kind"] for e in events if e["kind"] in ("turn/end")],
                             ["turn/end", "turn/end"])
            self.assertEqual([e.get("reason") for e in events if e["kind"] == "turn/end"],
                             ["aborted", "completed"])
            self.assertEqual([e.get("outcome") for e in events if e["kind"] == "step/end"],
                             ["aborted", "completed"])
            # 中断后的第二轮：历史里保留第一轮的 user，但丢掉半截 assistant
            rendered = render(events)
            self.assertEqual(rendered[0]["content"], "第一轮")
            self.assertEqual(rendered[-1]["content"], "第二轮正常")
            self.assertEqual([i for i in validate_events(events) if i["severity"] == "error"], [])


class TestInterruptInsideBatch(unittest.TestCase):
    """Ctrl+C 落在并发批里：算完的读必须留在历史里，下一轮还能用上。"""

    def test_completed_reads_survive_and_are_replayed(self):
        from unittest import mock
        from bwrap_agent.core import tools

        with tempfile.TemporaryDirectory() as tmp:
            sess = make_session(tmp)
            reads = [
                {"id": "c1", "type": "function",
                 "function": {"name": "read_file", "arguments": '{"path": "/a.py"}'}},
                {"id": "c2", "type": "function",
                 "function": {"name": "read_file", "arguments": '{"path": "/b.py"}'}},
                {"id": "c3", "type": "function",
                 "function": {"name": "read_file", "arguments": '{"path": "/c.py"}'}},
            ]
            # 中断来自 tools.run_tool（不是模型调用），所以队列里只有两条正常回复
            replies = [msg("我先读三个文件", reads), msg("第二轮正常")]
            seen: list[list[dict]] = []

            def fake_chat(messages, tool_specs=None, *, log=None, usage_out=None,
                          finish_out=None):
                seen.append([dict(m) for m in messages])
                return replies.pop(0)

            def fake_call(name, args, policy, approve=None, **kwargs):
                if args["path"] == "/b.py":
                    raise KeyboardInterrupt          # 模拟中断落在这一个 body 上
                return f"{args['path']} 的正文"

            with mock.patch.object(llm, "complete", side_effect=fake_chat), \
                    mock.patch.object(tools, "run_tool", side_effect=fake_call):
                chat = Chat(sess, build_policy("workspace-write"), verbose=False,
                            reader=FakeReader(["读一下 a/b/c", "继续"]))
                chat.serve_forever()

            events = sess.events
            self.assertEqual([e["kind"] for e in events].count("tool/call"), 3)
            self.assertEqual([e["kind"] for e in events].count("tool/result"), 3,
                             "中断也要一一配对，不留孤立的 tool/call")
            contents = [e["content"] for e in events if e["kind"] == "tool/result"]
            self.assertEqual(contents[0], "/a.py 的正文")
            self.assertEqual(contents[2], "/c.py 的正文")
            self.assertEqual([e.get("reason") for e in events if e["kind"] == "turn/end"],
                             ["aborted", "completed"])
            # 关键：中断轮的两次成功读，被回放进第二轮的请求里
            second = "\n".join(str(m.get("content")) for m in seen[-1])
            self.assertIn("/a.py 的正文", second)
            self.assertIn("/c.py 的正文", second)
            self.assertEqual([i for i in validate_events(events) if i["severity"] == "error"], [])


# ---------------------------------------------------------------------------
# 4：升权审批走 REPL 自己的输入流
# ---------------------------------------------------------------------------


class TestApprovalRouting(unittest.TestCase):
    def test_approval_uses_repl_reader(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "out.txt").write_text("x", encoding="utf-8")
            sess = make_session(tmp + "/logs")
            calls = {"n": 0}

            def fake_chat(messages, tool_specs=None, *, log=None, usage_out=None,
                          finish_out=None):
                calls["n"] += 1
                if calls["n"] == 1:
                    return msg("", [{"id": "c1", "type": "function",
                                     "function": {
                                         "name": "write_file",
                                         "arguments": f'{{"path": "{work}/new.txt", "content": "hi", '
                                                      f'"sandbox_permissions": "workspace-write", '
                                                      f'"justification": "验证 REPL 审批路由"}}'}}])
                return msg("写好了")

            approval_requests: list[str] = []

            def approve(req, *, read_line=None):
                approval_requests.append(f"{req.tool}:{req.from_mode}->{req.to_mode}")
                self.assertIsNotNone(read_line, "审批必须拿到 REPL 的输入函数")
                return True

            old = llm.complete
            llm.complete = fake_chat
            try:
                chat = Chat(sess, build_policy("read-only", workdir=work),
                            verbose=False, reader=FakeReader(["写个文件"]), approve=approve)
                chat.serve_forever()
            finally:
                llm.complete = old
            self.assertEqual(approval_requests, ["write_file:read-only->workspace-write"])
            self.assertTrue((work / "new.txt").exists())


    def test_real_approve_through_reader(self):
        """escalation.ask_for_approval 拿到 read_line 时不再查 tty，直接问注入的输入流。"""
        from bwrap_agent.core.isolation import escalation

        req = escalation.EscalationRequest(
            "write_file", "x", "read-only", "workspace-write", "理由足够长的一段话")
        prompts: list[str] = []

        def reader(text):
            prompts.append(text)
            return "y\n"

        self.assertTrue(escalation.ask_for_approval(req, read_line=reader))
        self.assertEqual(len(prompts), 1)
        self.assertIn("批准这次调用", prompts[0])
        self.assertFalse(escalation.ask_for_approval(req, read_line=lambda _: "n\n"))
        self.assertFalse(escalation.ask_for_approval(req, read_line=lambda _: None))


# ---------------------------------------------------------------------------
# 5：启动矩阵
# ---------------------------------------------------------------------------


class TestDispatch(unittest.TestCase):
    def _dispatch(self, argv: list[str], tty: bool) -> tuple[str, object]:
        options = cli._parse_args(argv)
        calls: list[tuple[str, object]] = []

        def fake_once(_ns, task):
            calls.append(("once", task))
            return 0

        def fake_chat(_ns):
            calls.append(("chat", None))
            return 0

        old_once, old_chat, old_stdin = cli._run_once, cli._run_repl, sys.stdin
        cli._run_once, cli._run_repl = fake_once, fake_chat
        sys.stdin = FakeTTY(tty)
        try:
            code = cli._dispatch(options)
        finally:
            cli._run_once, cli._run_repl, sys.stdin = old_once, old_chat, old_stdin
        return ("none" if not calls else str(calls[0][0]), code)

    def test_task_goes_once(self):
        self.assertEqual(self._dispatch(["总结一下"], tty=True), ("once", 0))

    def test_no_task_tty_goes_chat(self):
        self.assertEqual(self._dispatch([], tty=True), ("chat", 0))

    def test_no_task_non_tty_exits_2(self):
        self.assertEqual(self._dispatch([], tty=False), ("none", 2))

    def test_once_flag_uses_demo_task(self):
        options = cli._parse_args(["--once"])
        captured: list[str] = []

        def fake_once(_ns, task):
            captured.append(task)
            return 0

        old, sys.stdin = cli._run_once, FakeTTY(False)
        cli._run_once = fake_once
        try:
            cli._dispatch(options)
        finally:
            cli._run_once, sys.stdin = old, sys.stdin
        self.assertEqual(captured, [cli.prompts.DEMO_TASK])

    def test_chat_with_no_log_exits_2(self):
        options = cli._parse_args(["--chat", "--no-log"])
        self.assertEqual(cli._run_repl(options), 2)

    def test_chat_on_pipe_exits_2(self):
        options = cli._parse_args(["--chat"])
        old, sys.stdin = sys.stdin, FakeTTY(False)
        try:
            self.assertEqual(cli._run_repl(options), 2)
        finally:
            sys.stdin = old


# ---------------------------------------------------------------------------
# 6~7：EOF 退出 / REPL 会话可 --resume
# ---------------------------------------------------------------------------


class TestSessionLifecycle(unittest.TestCase):
    def test_eof_exits_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            chat, sess = run_chat(tmp, [], [])
            self.assertEqual(sess.events, [])

    def test_repl_session_is_resumable(self):
        with tempfile.TemporaryDirectory() as tmp:
            chat, sess = run_chat(tmp, ["第一问", "第二问"], [msg("一"), msg("二")])
            path = sess.log.path
            sess.close()
            from bwrap_agent.session.session import load

            events = load(path)
            self.assertEqual([m["role"] for m in render(events)],
                             ["user", "assistant", "user", "assistant"])
            self.assertTrue(render(events)[-1]["content"] == "二")
            self.assertEqual(config.LOG_DIR.name, "logs")

    def test_mode_switch_persists_without_a_following_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, sess = run_chat(tmp, ["/mode read-only"], [])
            path = sess.log.path
            self.assertEqual([e for e in sess.events if e["kind"] == "assistant"], [])
            self.assertEqual([e["kind"] for e in sess.events if e["kind"] == "turn/start"], [])
            modes = [e for e in sess.events if e["kind"] == "sandbox/mode"]
            self.assertEqual(len(modes), 1)
            self.assertEqual(modes[0]["mode"], "read-only")
            self.assertEqual(modes[0]["from_mode"], "workspace-write")
            self.assertEqual(modes[0]["source"], "user")
            sess.close()

            from bwrap_agent.session.session import load

            events = load(path)
            self.assertEqual(effective_mode(events), "read-only")
            self.assertEqual([i for i in validate_events(events)
                              if i["severity"] == "error"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
