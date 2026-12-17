"""ask_user 的离线测试：解析、校验、循环事件、Chat 路由、非交互退化。"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from bwrap_agent import config, llm, loop
from bwrap_agent.app.chat import Chat
from bwrap_agent.commands import logview
from bwrap_agent.core.interaction import ask_user as ask_user_mod, user_prompt
from bwrap_agent.core.isolation import escalation
from bwrap_agent.core import tools
from bwrap_agent.core.interaction.ask_user import (
    AskOption, AskRequest, AskResult, prompt_user,
)
from bwrap_agent.core.runtime.budget import TimeBudget
from bwrap_agent.core.isolation.policy import build_policy
from bwrap_agent.session.runlog import RunLog
from bwrap_agent.session.session import Session, validate_events
from bwrap_agent.ui.color import Palette

ROOT = Path(__file__).resolve().parents[1]


class FakeTTY(io.StringIO):
    def __init__(self, tty: bool):
        super().__init__()
        self._tty = tty

    def isatty(self) -> bool:  # noqa: D102
        return self._tty


def ask_user_args(question="选哪个？", multi_select=False):
    return {
        "question": question,
        "options": [
            {"label": "A", "description": "方案 A"},
            {"label": "B", "description": "方案 B"},
            {"label": "C"},
        ],
        "multi_select": multi_select,
    }


def scripted_reader(replies):
    prompts: list[str] = []

    def read(prompt: str):
        prompts.append(prompt)
        item = replies.pop(0) if replies else None
        if isinstance(item, BaseException):
            raise item
        return item

    return read, prompts


def tool_call(call_id: str, args: dict) -> dict:
    return {"id": call_id, "type": "function",
            "function": {"name": "ask_user",
                         "arguments": json.dumps(args, ensure_ascii=False)}}


class TestAskUserCore(unittest.TestCase):
    def setUp(self):
        self.req = AskRequest(
            question="选哪个？",
            options=(AskOption("A", "方案 A"),
                     AskOption("B", "方案 B"),
                     AskOption("C")),
        )

    def test_single_selection_by_index_and_label(self):
        for raw, expected in (("2", "B"), ("B", "B"), (" b ", "B")):
            read, _ = scripted_reader([raw])
            result = prompt_user(self.req, read_line=read)
            self.assertEqual(result.status, "answered")
            self.assertEqual(result.answer, expected)
            self.assertEqual(result.source, "selection")

    def test_free_text_and_multi_select(self):
        read, _ = scripted_reader(["自定义答案"])
        result = prompt_user(self.req, read_line=read)
        self.assertEqual((result.answer, result.source), ("自定义答案", "text"))

        multi_req = AskRequest(
            question="多选", options=self.req.options, multi_select=True)
        read, _ = scripted_reader(["1, 3"])
        result = prompt_user(multi_req, read_line=read)
        self.assertEqual(result.status, "answered")
        self.assertEqual(result.answer, "A, C")
        self.assertEqual(result.source, "multi_selection")

    def test_invalid_input_reprompts_then_fails(self):
        read, prompts = scripted_reader(["9", "1"])
        result = prompt_user(self.req, read_line=read)
        self.assertEqual(result.answer, "A")
        self.assertEqual(len(prompts), 2)

        read, prompts = scripted_reader(["9", "8", "7"])
        result = prompt_user(self.req, read_line=read)
        self.assertEqual(result.status, "unavailable")
        self.assertIn("连续输入不合法", result.reason)
        self.assertEqual(len(prompts), 3)

    def test_eof_and_timeout(self):
        read, _ = scripted_reader([None])
        self.assertEqual(prompt_user(self.req, read_line=read).status, "eof")
        read, _ = scripted_reader([TimeoutError("超时")])
        self.assertEqual(prompt_user(self.req, read_line=read).status, "timeout")

    def test_non_interactive_returns_unavailable_without_reading(self):
        with mock.patch.object(sys, "stdin", FakeTTY(False)):
            result = prompt_user(self.req)
        self.assertEqual(result.status, "unavailable")
        self.assertIn("非交互", result.reason)


class TestUserPromptShared(unittest.TestCase):
    def test_stream_is_tty_handles_missing_or_failing_method(self):
        self.assertTrue(user_prompt.stream_is_tty(FakeTTY(True)))
        self.assertFalse(user_prompt.stream_is_tty(FakeTTY(False)))
        self.assertFalse(user_prompt.stream_is_tty(object()))

    def test_timeout_and_eof(self):
        import os
        r, w = os.pipe()
        stream = os.fdopen(r)
        try:
            text, status = user_prompt.read_line_with_timeout(
                "? ", timeout=0.05, stream=stream)
            self.assertEqual((text, status), (None, "timeout"))
        finally:
            os.close(w)
            stream.close()

        r2, w2 = os.pipe()
        os.close(w2)
        stream2 = os.fdopen(r2)
        try:
            text, status = user_prompt.read_line_with_timeout(
                "? ", timeout=0.5, stream=stream2)
            self.assertEqual((text, status), (None, "eof"))
        finally:
            stream2.close()

    def test_answered_strips_newline(self):
        import os
        r, w = os.pipe()
        os.write(w, b"2\n")
        os.close(w)
        stream = os.fdopen(r)
        try:
            text, status = user_prompt.read_line_with_timeout(
                "? ", timeout=0.5, stream=stream)
        finally:
            stream.close()
        self.assertEqual((text, status), ("2", "answered"))


class TestAskUserTool(unittest.TestCase):
    def setUp(self):
        self.policy = build_policy("read-only", workdir=ROOT)

    def test_registered_read_permission_and_not_concurrent(self):
        names = [spec["function"]["name"]
                 for spec in tools.specs_for_granted(self.policy.permissions())]
        self.assertIn("ask_user", names)
        self.assertEqual(tools.TOOL_PERMISSIONS["ask_user"], "read")
        self.assertFalse(tools.may_run_concurrently(
            "ask_user", ask_user_args(), self.policy))

    def test_selection_result_reaches_model(self):
        def answer_with_b(request):
            return AskResult("answered", "B", "selection")

        runtime = tools.ToolRuntime(ask_handler=answer_with_b)
        reply = tools.run_tool("ask_user", ask_user_args(), self.policy,
                               runtime=runtime)
        self.assertEqual(reply, "用户选择：B")

    def test_multi_select_and_free_text_result(self):
        def answer_multi(request):
            return AskResult("answered", "A, C", "multi_selection")

        runtime = tools.ToolRuntime(ask_handler=answer_multi)
        reply = tools.run_tool("ask_user", ask_user_args(multi_select=True),
                               self.policy, runtime=runtime)
        self.assertEqual(reply, "用户多选：A, C")

        def answer_free_text(request):
            return AskResult("answered", "都没关系", "text")

        runtime = tools.ToolRuntime(ask_handler=answer_free_text)
        reply = tools.run_tool("ask_user", ask_user_args(), self.policy,
                               runtime=runtime)
        self.assertEqual(reply, "用户回答：都没关系")

    def test_unavailable_result_is_actionable(self):
        def unavailable(request):
            return AskResult("unavailable", reason="非交互环境")

        runtime = tools.ToolRuntime(ask_handler=unavailable)
        reply = tools.run_tool("ask_user", ask_user_args(), self.policy,
                               runtime=runtime)
        self.assertIn("unavailable", reply)
        self.assertIn("非交互环境", reply)
        self.assertIn("最终回答", reply)

    def test_non_tty_without_ask_handler_returns_unavailable(self):
        with mock.patch.object(sys, "stdin", FakeTTY(False)):
            reply = tools.run_tool("ask_user", ask_user_args(), self.policy)
        self.assertIn("unavailable", reply)

    def test_explicit_none_ask_handler_disables_asking(self):
        with mock.patch.object(tools, "prompt_user",
                               side_effect=AssertionError("不应回退终端")):
            runtime = tools.ToolRuntime(ask_handler=None)
            reply = tools.run_tool("ask_user", ask_user_args(), self.policy,
                                   runtime=runtime)
        self.assertIn("unavailable", reply)
        self.assertIn("禁用了提问", reply)

        with mock.patch.object(tools, "prompt_user",
                               side_effect=AssertionError("不应回退终端")):
            runtime = tools.ToolRuntime(ask_handler=None)
            reply = tools.run_tool("ask_user", ask_user_args(), self.policy,
                                   runtime=runtime)
        self.assertIn("unavailable", reply)
        self.assertIn("禁用了提问", reply)

    def test_validation_rejects_bad_options(self):
        unused_handler = mock.Mock(return_value=AskResult("answered", "A"))
        one_option = {"question": "q", "options": [{"label": "A"}]}
        runtime = tools.ToolRuntime(ask_handler=unused_handler)
        reply = tools.run_tool("ask_user", one_option, self.policy,
                               runtime=runtime)
        self.assertIn("2-6", reply)
        self.assertFalse(unused_handler.called)

        dup = {"question": "q", "options": [{"label": "A"}, {"label": "a"}]}
        reply = tools.run_tool("ask_user", dup, self.policy,
                               runtime=runtime)
        self.assertIn("重复", reply)
        self.assertFalse(unused_handler.called)

        too_long = {"question": "q", "options": [
            {"label": "x" * 61}, {"label": "B"}]}
        reply = tools.run_tool("ask_user", too_long, self.policy,
                               runtime=runtime)
        self.assertIn("太长", reply)
        self.assertFalse(unused_handler.called)


class TestAskUserLoop(unittest.TestCase):
    def _policy(self, tmp: Path):
        work = tmp / "work"
        work.mkdir(parents=True, exist_ok=True)
        return build_policy("workspace-write", workdir=work)

    def test_events_and_tool_result_in_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            policy = self._policy(root)
            sess = Session(log=RunLog.create(root / "logs"))
            self.addCleanup(sess.close)
            replies = [
                {"role": "assistant", "content": "",
                 "tool_calls": [tool_call("c1", ask_user_args())]},
                {"role": "assistant", "content": "按你的选择继续"},
            ]
            questions_seen = []

            def fake_ask_handler(request):
                questions_seen.append(request)
                return AskResult("answered", "A", "selection")

            def fake_complete(messages, tool_specs=None, **kwargs):
                return replies.pop(0)

            with mock.patch.object(llm, "complete", side_effect=fake_complete):
                answer = loop.run_turn(
                    "需要确认", policy=policy, verbose=False,
                    turn_session=sess, ask_handler=fake_ask_handler)
            self.assertEqual(answer, "按你的选择继续")
            self.assertEqual(len(questions_seen), 1)
            self.assertEqual(questions_seen[0].question, "选哪个？")
            results = [e for e in sess.events if e.get("kind") == "tool/result"]
            self.assertTrue(any("用户选择：A" in str(e.get("content"))
                                for e in results), results)
            asked = [e for e in sess.events if e.get("kind") == "ask_user/asked"]
            answered = [e for e in sess.events if e.get("kind") == "ask_user/answered"]
            self.assertEqual(len(asked), 1)
            self.assertEqual(asked[0].get("multi_select"), False)
            self.assertEqual(len(answered), 1)
            self.assertEqual(answered[0].get("status"), "answered")
            self.assertEqual(answered[0].get("answer"), "A")
            issues = [i for i in validate_events(sess.events)
                      if i["severity"] == "error"]
            self.assertEqual(issues, [])

    def test_waiting_for_user_does_not_consume_wall_clock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            policy = self._policy(root)
            runner = loop.TurnRunner(Session(), policy, verbose=False, max_seconds=30)
            old_deadline = runner.time_budget.deadline

            def slow_ask_handler(request):
                time.sleep(0.05)
                return AskResult("answered", "A", "selection")

            runner.ask_handler = slow_ask_handler
            req = AskRequest(
                question="q", options=(AskOption("A"),
                                       AskOption("B")))
            runner._ask_user(req)
            self.assertGreater(runner.time_budget.deadline, old_deadline + 0.04)
            self.assertEqual(runner.policy.deadline, runner.time_budget.deadline)

    def test_approval_wait_does_not_consume_wall_clock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            policy = self._policy(root)
            runner = loop.TurnRunner(Session(), policy, verbose=False, max_seconds=30)
            old_deadline = runner.time_budget.deadline

            def slow_approve(request):
                time.sleep(0.05)
                return True

            runner.approve = slow_approve
            req = escalation.EscalationRequest(
                "write_file", "work/x.txt", "read-only", "workspace-write",
                "验证审批等待期间暂停墙钟预算")
            self.assertTrue(runner._ask_for_approval(req))
            self.assertGreater(runner.time_budget.deadline, old_deadline + 0.04)
            self.assertEqual(runner.policy.deadline, runner.time_budget.deadline)
            decided = [e for e in runner.sess.events
                       if e.get("kind") == "approval/decided"]
            self.assertEqual(len(decided), 1)
            self.assertIn("elapsed_s", decided[0])
            self.assertEqual(decided[0]["decision"], "granted")

    def test_time_budget_extend(self):
        budget = TimeBudget(10.0)
        deadline = budget.deadline
        budget.extend(4.0)
        self.assertAlmostEqual(budget.deadline, deadline + 4.0, places=5)
        self.assertLess(budget.spent(), 1.0)


class FakeReader:
    def __init__(self, lines):
        self.lines = list(lines)
        self.prompts: list[str] = []

    def read_line(self, prompt: str):
        self.prompts.append(prompt)
        return self.lines.pop(0) if self.lines else None


class TestAskUserChat(unittest.TestCase):
    def test_chat_routes_question_through_reader(self):
        with tempfile.TemporaryDirectory() as tmp:
            sess = Session(log=RunLog.create(Path(tmp)))
            replies = [
                {"role": "assistant", "content": "",
                 "tool_calls": [tool_call("c1", ask_user_args())]},
                {"role": "assistant", "content": "已完成"},
            ]

            def fake_complete(messages, tool_specs=None, **kwargs):
                return replies.pop(0)

            reader = FakeReader(["请帮我确认", "2"])
            old = llm.complete
            llm.complete = fake_complete
            try:
                chat = Chat(sess, build_policy("workspace-write", workdir=ROOT),
                            verbose=False, reader=reader)
                chat.serve_forever()
            finally:
                llm.complete = old
            tool_results = [e for e in sess.events if e.get("kind") == "tool/result"]
            self.assertTrue(any("用户选择：B" in str(e.get("content"))
                                for e in tool_results), tool_results)
            self.assertTrue(any("请选择" in prompt for prompt in reader.prompts),
                            reader.prompts)


class TestAskUserLogview(unittest.TestCase):
    def test_events_render(self):
        palette = Palette(None, "never")
        asked = logview.render_event(
            {"ts": "2026-12-16T10:00:00", "kind": "ask_user/asked",
             "question": "选哪个？",
             "options": [{"label": "A"}, {"label": "B"}],
             "multi_select": False}, palette)
        answered = logview.render_event(
            {"ts": "2026-12-16T10:00:01", "kind": "ask_user/answered",
             "status": "answered", "answer": "A", "source": "selection"},
            palette)
        self.assertIn("选哪个", asked)
        self.assertIn("A | B", asked)
        self.assertIn("answered", answered)
        self.assertIn("answer=A", answered)


class TestAskUserEdges(unittest.TestCase):
    def _request(self, multi_select=False):
        return AskRequest(
            "选哪个？",
            (AskOption("A", "方案 A"), AskOption("B"), AskOption("C")),
            multi_select=multi_select)

    def test_timeout_environment(self):
        with mock.patch.dict(os.environ, {"AGENT_ASK_TIMEOUT": "30"}):
            self.assertEqual(ask_user_mod._ask_timeout(), 30.0)
        for raw in ("", "abc", "-1", "0"):
            with mock.patch.dict(os.environ, {"AGENT_ASK_TIMEOUT": raw}):
                self.assertEqual(ask_user_mod._ask_timeout(),
                                 ask_user_mod.ASK_TIMEOUT)

    def test_parse_choice_boundaries(self):
        req = self._request()
        self.assertIsNone(ask_user_mod._parse_choice(req, "   "))
        too_long = "x" * (ask_user_mod.MAX_ANSWER_CHARS + 1)
        self.assertIsNone(ask_user_mod._parse_choice(req, too_long))
        self.assertEqual(ask_user_mod._parse_choice(req, "2"),
                         AskResult("answered", "B", "selection"))
        self.assertEqual(ask_user_mod._parse_choice(req, "9"), None)
        self.assertEqual(ask_user_mod._parse_choice(req, "自由回答"),
                         AskResult("answered", "自由回答", "text"))

        multi = self._request(multi_select=True)
        self.assertEqual(ask_user_mod._parse_choice(multi, "1, 3, 1, A"),
                         AskResult("answered", "A, C", "multi_selection"))
        self.assertEqual(ask_user_mod._parse_choice(multi, "A，C"),
                         AskResult("answered", "A, C", "multi_selection"))
        self.assertIsNone(ask_user_mod._parse_choice(multi, "1,9"))
        self.assertIsNone(ask_user_mod._parse_choice(multi, "9"))
        self.assertEqual(ask_user_mod._parse_choice(multi, " 1 "),
                         AskResult("answered", "A", "multi_selection"))
        self.assertEqual(ask_user_mod._parse_choice(multi, "其他"),
                         AskResult("answered", "其他", "text"))

    def test_builtin_reader_statuses(self):
        req = self._request()
        cases = [
            (("A", "answered"), "answered"),
            ((None, "timeout"), "timeout"),
            ((None, "eof"), "eof"),
            ((None, "error"), "unavailable"),
        ]
        for returned, expected in cases:
            with mock.patch.object(user_prompt, "stream_is_tty", return_value=True), \
                 mock.patch.object(user_prompt, "read_line_with_timeout",
                                   return_value=returned), \
                 mock.patch("builtins.print"):
                result = prompt_user(req)
            self.assertEqual(result.status, expected, returned)

    def test_reader_callback_errors_and_exhaustion(self):
        req = self._request()
        for exc, expected in ((EOFError("closed"), "eof"),
                              (TimeoutError("slow"), "timeout")):
            with mock.patch("builtins.print"):
                result = prompt_user(req, read_line=mock.Mock(side_effect=exc))
            self.assertEqual(result.status, expected)
        for raw in (None, ""):
            with mock.patch("builtins.print"):
                result = prompt_user(req, read_line=mock.Mock(return_value=raw))
            self.assertEqual(result.status, "eof")

        invalid = mock.Mock(return_value="9")
        with mock.patch("builtins.print"):
            result = prompt_user(req, read_line=invalid)
        self.assertEqual(result.status, "unavailable")
        self.assertEqual(result.reason, "连续输入不合法")
        self.assertEqual(invalid.call_count, ask_user_mod.MAX_ATTEMPTS)

    def test_tool_validation_edges(self):
        policy = build_policy("read-only", workdir=ROOT)
        handler = mock.Mock()
        cases = [
            ("   ", [{"label": "A"}, {"label": "B"}], "问题不能为空"),
            ("q" * 501, [{"label": "A"}, {"label": "B"}], "问题太长"),
            ("q", "bad", "2-6"),
            ("q", [1, 2], "第 1 个选项应该是对象"),
            ("q", [{"label": " "}, {"label": "B"}], "缺少 label"),
            ("q", [{"label": "A", "description": "x" * 201},
                   {"label": "B"}], "description 太长"),
        ]
        for question, options, expected in cases:
            reply = tools.ask_user(policy, handler, question, options)
            self.assertIn(expected, reply)
        self.assertFalse(handler.called)

        def refused(request):
            return AskResult("timeout")

        reply = tools.ask_user(policy, refused, "q",
                               [{"label": "A"}, {"label": "B"}])
        self.assertIn("timeout", reply)
        self.assertIn("最终回答", reply)

    def test_loop_audits_handler_errors(self):
        policy = build_policy("read-only", workdir=ROOT)
        runner = loop.TurnRunner(Session(), policy, verbose=False, max_seconds=30)

        def broken_ask(request):
            raise ValueError("提问失败")

        runner.ask_handler = broken_ask
        with self.assertRaisesRegex(ValueError, "提问失败"):
            runner._ask_user(self._request())
        asked = [e for e in runner.sess.events if e.get("kind") == "ask_user/asked"]
        answered = [e for e in runner.sess.events if e.get("kind") == "ask_user/answered"]
        self.assertEqual(len(asked), 1)
        self.assertEqual(len(answered), 1)
        self.assertEqual(answered[0]["status"], "error")
        self.assertEqual(answered[0]["error"], "ValueError: 提问失败")
        self.assertIn("elapsed_s", answered[0])

        req = escalation.EscalationRequest(
            "write_file", "work/x.txt", "read-only", "workspace-write",
            "验证审批异常审计")

        def broken_approve(request):
            raise RuntimeError("审批失败")

        runner.approve = broken_approve
        with self.assertRaisesRegex(RuntimeError, "审批失败"):
            runner._ask_for_approval(req)
        decided = [e for e in runner.sess.events
                   if e.get("kind") == "approval/decided"]
        self.assertEqual(decided[-1]["decision"], "error")
        self.assertEqual(decided[-1]["error"], "RuntimeError: 审批失败")
        self.assertIn("elapsed_s", decided[-1])

    def test_logview_timeout_error_and_multi_rendering(self):
        palette = Palette(None, "never")
        answered = logview.render_event(
            {"ts": "2026-12-16T10:00:01", "kind": "ask_user/answered",
             "status": "timeout", "answer": "", "reason": "等待用户回答超时",
             "error": "TimeoutError: boom"}, palette)
        self.assertIn("timeout", answered)
        self.assertIn("reason=等待用户回答超时", answered)
        self.assertIn("error=TimeoutError: boom", answered)
        asked = logview.render_event(
            {"ts": "2026-12-16T10:00:00", "kind": "ask_user/asked",
             "question": "怎么选？", "options": [{"label": "A"}, "B"],
             "multi_select": True}, palette)
        self.assertIn("A | B", asked)
        self.assertIn("multi", asked)


if __name__ == "__main__":
    unittest.main(verbosity=2)
