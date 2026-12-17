#!/usr/bin/env python3
"""运行中插话（steering/inbox）测试。"""

from __future__ import annotations

import queue
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from bwrap_agent import llm, loop
from bwrap_agent.app.chat import Chat
from bwrap_agent.core import tools
from bwrap_agent.core.isolation.policy import build_policy
from bwrap_agent.session.session import Session, export_markdown, render, validate_events


def msg(content: str = "", calls: list[dict] | None = None) -> dict:
    message: dict = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = calls
    return message


class BackgroundReader:
    """模拟真实 InputReader 的后台读行线程。"""

    supports_background = True

    def __init__(self) -> None:
        self._lines: queue.Queue[str | None] = queue.Queue()
        self.prompts: list[str] = []

    def feed(self, line: str | None) -> None:
        self._lines.put(line)

    def read_line(self, prompt: str) -> str | None:
        self.prompts.append(prompt)
        return self._lines.get()


class TestSessionSteeringEvents(unittest.TestCase):
    def test_user_inject_renders_and_validates(self) -> None:
        sess = Session()
        sess.turn_start("整理文件", mode="workspace-write", max_steps=2,
                        record_input=True)
        sess.step_start(1, n_messages=1)
        sess.step_end(1, outcome="completed")
        sess.user_inject("只读前两个文件", step=2)
        sess.step_start(2, n_messages=2)
        sess.assistant({"role": "assistant", "content": "完成"})
        sess.step_end(2, outcome="completed")
        sess.turn_end("completed", steps=2)

        rendered = render(sess.events)
        self.assertEqual(rendered, [
            {"role": "user", "content": "整理文件"},
            {"role": "user", "content": "只读前两个文件"},
            {"role": "assistant", "content": "完成"},
        ])
        self.assertEqual(
            [issue for issue in validate_events(sess.events)
             if issue["severity"] == "error"],
            [],
        )
        self.assertIn("### 用户补充", export_markdown(sess.events))

    def test_user_inject_inside_open_step_is_invalid(self) -> None:
        sess = Session()
        sess.turn_start("任务", mode="workspace-write", max_steps=1,
                        record_input=True)
        sess.step_start(1, n_messages=1)
        sess.user_inject("不合法", step=1)
        sess.step_end(1, outcome="aborted")
        sess.turn_end("aborted")

        messages = [issue["msg"] for issue in validate_events(sess.events)
                    if issue["severity"] == "error"]
        self.assertTrue(any("user/inject" in message and "step" in message
                            for message in messages), messages)


class TestTurnRunnerSteering(unittest.TestCase):
    def test_injects_queued_text_at_next_step_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            policy = build_policy("read-only", workdir=Path(tmp))
            sess = Session()
            pending: list[str] = []
            calls: list[list[dict]] = []

            def take_steering() -> list[str]:
                texts = list(pending)
                pending.clear()
                return texts

            def fake_chat(messages, tool_specs=None, **kwargs):
                calls.append([dict(message) for message in messages])
                if len(calls) == 1:
                    pending.append("只读前两个文件")
                    return msg("", [{
                        "id": "call_1", "type": "function",
                        "function": {"name": "read_file",
                                     "arguments": '{"path": "/a.py"}'},
                    }])
                return msg("完成")

            with mock.patch.object(llm, "complete", side_effect=fake_chat), \
                    mock.patch.object(tools, "run_tool", return_value="文件内容"):
                answer = loop.run_turn(
                    "整理文件", policy=policy, verbose=False, turn_session=sess,
                    max_steps=3, steering=take_steering)

            self.assertEqual(answer, "完成")
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][-1],
                             {"role": "user", "content": "只读前两个文件"})
            injections = [event for event in sess.events
                          if event.get("kind") == "user/inject"]
            self.assertEqual(len(injections), 1)
            self.assertEqual(injections[0]["content"], "只读前两个文件")
            self.assertEqual(injections[0]["step"], 2)
            self.assertEqual(
                [issue for issue in validate_events(sess.events)
                 if issue["severity"] == "error"],
                [],
            )

    def test_final_answer_steering_continues_same_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            policy = build_policy("read-only", workdir=Path(tmp))
            sess = Session()
            pending: list[str] = []
            calls: list[list[dict]] = []

            def take_steering() -> list[str]:
                texts = list(pending)
                pending.clear()
                return texts

            def fake_chat(messages, tool_specs=None, **kwargs):
                calls.append([dict(message) for message in messages])
                if len(calls) == 1:
                    pending.append("再补充一点")
                    return msg("初版回答")
                return msg("最终回答")

            with mock.patch.object(llm, "complete", side_effect=fake_chat):
                answer = loop.run_turn(
                    "整理文件", policy=policy, verbose=False, turn_session=sess,
                    max_steps=3, steering=take_steering)

            self.assertEqual(answer, "最终回答")
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][-1],
                             {"role": "user", "content": "再补充一点"})
            turn_starts = [event for event in sess.events
                           if event.get("kind") == "turn/start"]
            final_answers = [event for event in sess.events
                             if event.get("kind") == "final_answer"]
            turn_ends = [event for event in sess.events
                         if event.get("kind") == "turn/end"]
            injections = [event for event in sess.events
                          if event.get("kind") == "user/inject"]
            self.assertEqual(len(turn_starts), 1)
            self.assertEqual([(event["step"], event["answer"])
                              for event in final_answers],
                             [(2, "最终回答")])
            self.assertEqual(len(turn_ends), 1)
            self.assertEqual(turn_ends[0]["reason"], "completed")
            self.assertEqual(turn_ends[0]["steps"], 2)
            self.assertEqual([(event["content"], event["step"])
                              for event in injections],
                             [("再补充一点", 2)])
            self.assertEqual(
                [issue for issue in validate_events(sess.events)
                 if issue["severity"] == "error"],
                [],
            )


class TestChatBackgroundSteering(unittest.TestCase):
    def test_text_typed_during_turn_is_injected_before_next_model_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sess = Session()
            reader = BackgroundReader()
            reader.feed("开始任务")
            calls: list[list[dict]] = []
            chat: Chat | None = None

            def fake_chat(messages, tool_specs=None, **kwargs):
                calls.append([dict(message) for message in messages])
                if len(calls) == 1:
                    reader.feed("中途补充")
                    reader.feed(None)
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline:
                        with chat._input_cond:  # type: ignore[union-attr]
                            if chat._steering:  # type: ignore[union-attr]
                                break
                        time.sleep(0.01)
                    else:
                        raise AssertionError("运行中输入没有进入 steering 队列")
                    return msg("", [{
                        "id": "call_1", "type": "function",
                        "function": {"name": "read_file",
                                     "arguments": '{"path": "/a.py"}'},
                    }])
                return msg("完成")

            with mock.patch.object(llm, "complete", side_effect=fake_chat), \
                    mock.patch.object(tools, "run_tool", return_value="文件内容"):
                chat = Chat(sess, build_policy("read-only"), verbose=False,
                            reader=reader)
                chat.serve_forever()

            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][-1],
                             {"role": "user", "content": "中途补充"})
            injections = [event for event in sess.events
                          if event.get("kind") == "user/inject"]
            self.assertEqual([(event["content"], event["step"])
                              for event in injections],
                             [("中途补充", 2)])
            self.assertEqual(
                [issue for issue in validate_events(sess.events)
                 if issue["severity"] == "error"],
                [],
            )

    def test_steering_during_final_answer_continues_same_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sess = Session()
            reader = BackgroundReader()
            reader.feed("开始任务")
            calls: list[list[dict]] = []
            chat: Chat | None = None

            def fake_chat(messages, tool_specs=None, **kwargs):
                calls.append([dict(message) for message in messages])
                if len(calls) == 1:
                    reader.feed("最终回答后的补充")
                    reader.feed(None)
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline:
                        with chat._input_cond:  # type: ignore[union-attr]
                            if chat._steering:  # type: ignore[union-attr]
                                break
                        time.sleep(0.01)
                    else:
                        raise AssertionError("最终回答期间的补充没有进入 steering 队列")
                    return msg("初版回答")
                return msg("最终回答")

            with mock.patch.object(llm, "complete", side_effect=fake_chat):
                chat = Chat(sess, build_policy("read-only"), verbose=False,
                            reader=reader)
                chat.serve_forever()

            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][-1],
                             {"role": "user", "content": "最终回答后的补充"})
            turn_starts = [event for event in sess.events
                           if event.get("kind") == "turn/start"]
            final_answers = [event for event in sess.events
                             if event.get("kind") == "final_answer"]
            injections = [event for event in sess.events
                          if event.get("kind") == "user/inject"]
            self.assertEqual(len(turn_starts), 1)
            self.assertEqual([(event["step"], event["answer"])
                              for event in final_answers],
                             [(2, "最终回答")])
            self.assertEqual([(event["content"], event["step"])
                              for event in injections],
                             [("最终回答后的补充", 2)])
            self.assertEqual(
                [issue for issue in validate_events(sess.events)
                 if issue["severity"] == "error"],
                [],
            )


if __name__ == "__main__":
    unittest.main()
