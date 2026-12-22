#!/usr/bin/env python3
"""Agent Inbox / 消息信封 / steering 统一测试。"""

from __future__ import annotations

import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from bwrap_agent import llm, loop
from bwrap_agent.app.chat import Chat
from bwrap_agent.core import tools
from bwrap_agent.core.interaction.inbox import AgentInbox, InboxMessage, render_inbox_content
from bwrap_agent.core.isolation.policy import build_policy
from bwrap_agent.session.session import (
    Session, export_markdown, validate_events,
)


def msg(content: str = "", calls: list[dict] | None = None) -> dict:
    message: dict = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = calls
    return message


def tool_call(name: str = "read_file", arguments: str = '{"path": "/a.py"}') -> list[dict]:
    return [{
        "id": "call_1", "type": "function",
        "function": {"name": name, "arguments": arguments},
    }]


class BackgroundReader:
    supports_background = True

    def __init__(self) -> None:
        self._lines: queue.Queue[str | None] = queue.Queue()

    def feed(self, line: str | None) -> None:
        self._lines.put(line)

    def read_line(self, prompt: str) -> str | None:
        return self._lines.get()


class TestInboxMessage(unittest.TestCase):
    def test_defaults_and_validation(self) -> None:
        message = InboxMessage("hello")
        self.assertEqual(message.kind, "user")
        self.assertEqual(message.sender, "user")
        self.assertTrue(message.message_id)
        self.assertGreater(message.created_at, 0)
        with self.assertRaises(ValueError):
            InboxMessage("x", kind="unknown")
        with self.assertRaises(ValueError):
            InboxMessage("   ")
        with self.assertRaises(ValueError):
            InboxMessage("x", sender="")
        with self.assertRaises(TypeError):
            InboxMessage("x", source_type=1)  # type: ignore[arg-type]

    def test_render_plain_user_unchanged_and_others_attributed(self) -> None:
        self.assertEqual(
            render_inbox_content(InboxMessage("原文", kind="user", sender="user")),
            "原文",
        )
        self.assertEqual(
            render_inbox_content(InboxMessage("补充", kind="steer", sender="user")),
            "补充",
        )
        self.assertEqual(
            render_inbox_content(InboxMessage(
                "请汇报", kind="agent", sender="agent:worker")),
            "[agent:agent:worker] 请汇报",
        )
        self.assertEqual(
            render_inbox_content(InboxMessage(
                "通知", kind="notice", sender="system")),
            "[notice:system] 通知",
        )

    def test_metadata_is_copied_validated_and_rendered(self) -> None:
        raw = {"status": "completed", "steps": 2}
        message = InboxMessage(
            "完成", kind="notice", sender="worker", metadata=raw)
        raw["status"] = "changed"
        self.assertEqual(message.metadata, {
            "status": "completed", "steps": 2})
        with self.assertRaises(TypeError):
            InboxMessage("x", metadata=[])  # type: ignore[arg-type]
        rendered = render_inbox_content(message)
        self.assertTrue(rendered.startswith("[notice:worker] 完成\n"))
        self.assertIn('"status": "completed"', rendered)
        self.assertIn('"steps": 2', rendered)


class TestAgentInbox(unittest.TestCase):
    def test_put_routes_steering_and_queue_fifo(self) -> None:
        inbox = AgentInbox()
        steer1 = inbox.put(InboxMessage("s1", kind="steer"))
        steer2 = inbox.put(InboxMessage("s2", kind="steer"))
        queued = [
            inbox.put(InboxMessage("u1", kind="user")),
            inbox.put(InboxMessage("a1", kind="agent", sender="worker")),
            inbox.put(InboxMessage("y1", kind="system", sender="system")),
            inbox.put(InboxMessage("n1", kind="notice", sender="jobs")),
        ]
        self.assertEqual(inbox.steering_count, 2)
        self.assertEqual(inbox.queued_count, 4)
        self.assertEqual(inbox.take_steering(), [steer1, steer2])
        self.assertEqual(inbox.steering_count, 0)
        self.assertEqual(inbox.take_queued(), queued)
        self.assertEqual(inbox.queued_count, 0)
        self.assertIsNone(inbox.pop_queued())
        with self.assertRaises(TypeError):
            inbox.put("not a message")  # type: ignore[arg-type]

    def test_peek_and_pop(self) -> None:
        inbox = AgentInbox()
        steer = inbox.put(InboxMessage("补充", kind="steer"))
        self.assertEqual(inbox.peek_steering(), [steer])
        self.assertEqual(inbox.peek_steering(), [steer])
        self.assertTrue(inbox.has_steering)

        first = inbox.put(InboxMessage("第一轮", kind="user"))
        second = inbox.put(InboxMessage("第二轮", kind="user"))
        self.assertEqual(inbox.pop_queued(), first)
        self.assertEqual(inbox.take_queued(), [second])
        self.assertEqual(len(inbox), 1)

    def test_requeue_steering_moves_to_front_and_downgrades_kind(self) -> None:
        inbox = AgentInbox()
        inbox.put(InboxMessage("旧队列", kind="user"))
        user_steer = inbox.put(InboxMessage(
            "用户补充", kind="steer", sender="user"))
        agent_steer = inbox.put(InboxMessage(
            "agent 补充", kind="steer", sender="worker"))
        moved = inbox.requeue_steering()
        self.assertEqual([message.message_id for message in moved],
                         [user_steer.message_id, agent_steer.message_id])
        self.assertEqual(inbox.steering_count, 0)
        queued = inbox.take_queued()
        self.assertEqual([message.text for message in queued],
                         ["用户补充", "agent 补充", "旧队列"])
        self.assertEqual(queued[0].kind, "user")
        self.assertEqual(queued[0].sender, "user")
        self.assertEqual(queued[0].message_id, user_steer.message_id)
        self.assertEqual(queued[1].kind, "agent")
        self.assertEqual(queued[1].sender, "worker")
        self.assertEqual(queued[1].message_id, agent_steer.message_id)

    def test_wait_queued_wakes_and_times_out(self) -> None:
        inbox = AgentInbox()
        self.assertIsNone(inbox.wait_queued(timeout=0.01))
        got: list[InboxMessage | None] = []
        waiter = threading.Thread(
            target=lambda: got.append(inbox.wait_queued(timeout=2.0)))
        waiter.start()
        time.sleep(0.02)
        sent = inbox.put(InboxMessage("唤醒", kind="user"))
        waiter.join(timeout=2.0)
        self.assertFalse(waiter.is_alive())
        self.assertEqual(got, [sent])

    def test_claim_commit_release_and_session_restore(self) -> None:
        sess = Session()
        inbox = AgentInbox(session=sess)
        first = inbox.put(InboxMessage(
            "第一条", kind="user", sender="user", source_type="chat",
            metadata={"k": "v"}))
        second = inbox.put(InboxMessage(
            "第二条", kind="notice", sender="jobs", source_type="job",
            metadata={"job_id": "j1"}))
        claimed = inbox.claim_queued()
        self.assertEqual(claimed.message_id, first.message_id)  # type: ignore[union-attr]
        inbox.commit([claimed])  # type: ignore[list-item]
        claimed2 = inbox.claim_queued()
        self.assertEqual(claimed2.message_id, second.message_id)  # type: ignore[union-attr]
        self.assertEqual(inbox.queued_count, 0)

        # 未 commit 的 claim 在重建时回到队列，不能静默丢失。
        restored = AgentInbox(session=sess)
        self.assertEqual(restored.queued_count, 1)
        message = restored.pop_queued()
        self.assertIsNotNone(message)
        self.assertEqual(message.text, "第二条")  # type: ignore[union-attr]
        self.assertEqual(message.kind, "notice")  # type: ignore[union-attr]
        self.assertEqual(message.source_type, "job")  # type: ignore[union-attr]
        self.assertEqual(message.metadata, {"job_id": "j1"})  # type: ignore[union-attr]
        kinds = [event.get("kind") for event in sess.events]
        self.assertIn("inbox/enqueued", kinds)
        self.assertIn("inbox/claimed", kinds)
        self.assertIn("inbox/committed", kinds)
        self.assertFalse([issue for issue in validate_events(sess.events)
                          if issue["severity"] == "error"])

        # release 把未成功的 claim 放回队首。
        restored.put(InboxMessage("第三条", kind="user"))
        released = restored.claim_queued()
        restored.release([released])  # type: ignore[list-item]
        again = restored.claim_queued()
        self.assertEqual(again.text, "第三条")  # type: ignore[union-attr]


class TestRunnerInbox(unittest.TestCase):
    def test_inbox_user_steering_injected_with_envelope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            policy = build_policy("read-only", workdir=Path(tmp))
            sess = Session()
            inbox = AgentInbox()
            calls: list[list[dict]] = []
            sent: list[InboxMessage] = []

            def fake_chat(messages, tool_specs=None, **kwargs):
                calls.append([dict(message) for message in messages])
                if len(calls) == 1:
                    message = inbox.put(InboxMessage(
                        "只读前两个文件", kind="steer", sender="user",
                        source_type="chat"))
                    sent.append(message)
                    return msg("", tool_call())
                return msg("完成")

            with mock.patch.object(llm, "complete", side_effect=fake_chat), \
                    mock.patch.object(tools, "run_tool", return_value="文件内容"):
                answer = loop.run_turn(
                    "整理文件", policy=policy, verbose=False, turn_session=sess,
                    max_steps=3, inbox=inbox)

            self.assertEqual(answer, "完成")
            self.assertEqual(calls[1][-1],
                             {"role": "user", "content": "只读前两个文件"})
            injections = [event for event in sess.events
                          if event.get("kind") == "user/inject"]
            self.assertEqual(len(injections), 1)
            event = injections[0]
            self.assertEqual(event["content"], "只读前两个文件")
            self.assertEqual(event["step"], 2)
            self.assertEqual(event["sender"], "user")
            self.assertEqual(event["message_kind"], "steer")
            self.assertEqual(event["source_type"], "chat")
            self.assertEqual(event["message_id"], sent[0].message_id)
            self.assertEqual(event["kind"], "user/inject")
            self.assertEqual(
                [issue for issue in validate_events(sess.events)
                 if issue["severity"] == "error"], [])
            self.assertEqual(inbox.steering_count, 0)

    def test_inbox_agent_steering_renders_source_and_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            policy = build_policy("read-only", workdir=Path(tmp))
            sess = Session()
            inbox = AgentInbox()
            calls: list[list[dict]] = []
            sent: InboxMessage | None = None

            def fake_chat(messages, tool_specs=None, **kwargs):
                nonlocal sent
                calls.append([dict(message) for message in messages])
                if len(calls) == 1:
                    sent = inbox.put(InboxMessage(
                        "请汇报进度", kind="steer", sender="agent:worker",
                        source_type="agent"))
                    return msg("", tool_call())
                return msg("完成")

            with mock.patch.object(llm, "complete", side_effect=fake_chat), \
                    mock.patch.object(tools, "run_tool", return_value="ok"):
                answer = loop.run_turn(
                    "整理文件", policy=policy, verbose=False, turn_session=sess,
                    max_steps=3, inbox=inbox)

            self.assertEqual(answer, "完成")
            rendered = "[steer:agent:worker] 请汇报进度"
            self.assertEqual(calls[1][-1], {"role": "user", "content": rendered})
            injection = [event for event in sess.events
                         if event.get("kind") == "user/inject"][0]
            self.assertEqual(injection["content"], rendered)
            self.assertEqual(injection["raw_content"], "请汇报进度")
            self.assertEqual(injection["sender"], "agent:worker")
            self.assertEqual(injection["message_kind"], "steer")
            self.assertEqual(injection["source_type"], "agent")
            self.assertEqual(injection["message_id"], sent.message_id)  # type: ignore[union-attr]
            markdown = export_markdown(sess.events)
            self.assertIn("### 消息（steer · agent:worker）", markdown)
            self.assertIn("请汇报进度", markdown)
            self.assertEqual(
                [issue for issue in validate_events(sess.events)
                 if issue["severity"] == "error"], [])

    def test_queued_message_not_injected_into_current_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            policy = build_policy("read-only", workdir=Path(tmp))
            sess = Session()
            inbox = AgentInbox()
            calls: list[list[dict]] = []

            def fake_chat(messages, tool_specs=None, **kwargs):
                calls.append([dict(message) for message in messages])
                if len(calls) == 1:
                    inbox.put(InboxMessage("下一轮再看", kind="user"))
                    inbox.put(InboxMessage("当前补充", kind="steer", sender="user"))
                    return msg("", tool_call())
                return msg("完成")

            with mock.patch.object(llm, "complete", side_effect=fake_chat), \
                    mock.patch.object(tools, "run_tool", return_value="ok"):
                loop.run_turn(
                    "整理文件", policy=policy, verbose=False, turn_session=sess,
                    max_steps=3, inbox=inbox)

            self.assertEqual(len(calls), 2)
            self.assertIn({"role": "user", "content": "当前补充"}, calls[1])
            self.assertNotIn({"role": "user", "content": "下一轮再看"}, calls[1])
            injection = [event for event in sess.events
                         if event.get("kind") == "user/inject"]
            self.assertEqual([event["content"] for event in injection], ["当前补充"])
            queued = inbox.pop_queued()
            self.assertIsNotNone(queued)
            self.assertEqual(queued.text, "下一轮再看")  # type: ignore[union-attr]
            self.assertIsNone(inbox.pop_queued())

    def test_inbox_final_answer_steering_continues_same_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            policy = build_policy("read-only", workdir=Path(tmp))
            sess = Session()
            inbox = AgentInbox()
            calls: list[list[dict]] = []

            def fake_chat(messages, tool_specs=None, **kwargs):
                calls.append([dict(message) for message in messages])
                if len(calls) == 1:
                    inbox.put(InboxMessage("再补充一点", kind="steer", sender="user"))
                    return msg("初版回答")
                return msg("最终回答")

            with mock.patch.object(llm, "complete", side_effect=fake_chat):
                answer = loop.run_turn(
                    "整理文件", policy=policy, verbose=False, turn_session=sess,
                    max_steps=3, inbox=inbox)

            self.assertEqual(answer, "最终回答")
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][-1],
                             {"role": "user", "content": "再补充一点"})
            turn_starts = [event for event in sess.events
                           if event.get("kind") == "turn/start"]
            self.assertEqual(len(turn_starts), 1)
            self.assertEqual(
                [issue for issue in validate_events(sess.events)
                 if issue["severity"] == "error"], [])


class TestChatInbox(unittest.TestCase):
    def test_chat_turn_input_goes_through_inbox_envelope(self) -> None:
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
                        if chat.inbox.has_steering:  # type: ignore[union-attr]
                            break
                        time.sleep(0.01)
                    else:
                        raise AssertionError("运行中输入没有进入 inbox steering 队列")
                    peeked = chat.inbox.peek_steering()  # type: ignore[union-attr]
                    self.assertEqual(len(peeked), 1)
                    self.assertEqual(peeked[0].kind, "steer")
                    self.assertEqual(peeked[0].sender, "user")
                    self.assertEqual(peeked[0].source_type, "chat")
                    return msg("", tool_call())
                return msg("完成")

            with mock.patch.object(llm, "complete", side_effect=fake_chat), \
                    mock.patch.object(tools, "run_tool", return_value="文件内容"):
                chat = Chat(sess, build_policy("read-only"), verbose=False,
                            reader=reader)
                chat.serve_forever()

            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][-1],
                             {"role": "user", "content": "中途补充"})
            injection = [event for event in sess.events
                         if event.get("kind") == "user/inject"]
            self.assertEqual(len(injection), 1)
            self.assertEqual(injection[0]["content"], "中途补充")
            self.assertEqual(injection[0]["sender"], "user")
            self.assertEqual(injection[0]["message_kind"], "steer")
            self.assertEqual(injection[0]["source_type"], "chat")
            self.assertTrue(injection[0]["message_id"])
            self.assertEqual(
                [issue for issue in validate_events(sess.events)
                 if issue["severity"] == "error"], [])

    def test_uninjected_steering_is_requeued_for_next_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sess = Session()
            reader = BackgroundReader()
            reader.feed("第一轮")
            calls: list[list[dict]] = []
            chat: Chat | None = None

            def fake_chat(messages, tool_specs=None, **kwargs):
                calls.append([dict(message) for message in messages])
                if len(calls) == 1:
                    reader.feed("补充下一轮")
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline:
                        if chat.inbox.has_steering:  # type: ignore[union-attr]
                            break
                        time.sleep(0.01)
                    else:
                        raise AssertionError("运行中输入没有进入 inbox steering 队列")
                    return msg("第一轮完成")
                reader.feed(None)
                return msg("第二轮完成")

            with mock.patch.object(llm, "complete", side_effect=fake_chat):
                chat = Chat(sess, build_policy("read-only"), verbose=False,
                            reader=reader, max_steps=1)
                chat.serve_forever()

            self.assertEqual(len(calls), 2)
            turn_starts = [event for event in sess.events
                           if event.get("kind") == "turn/start"]
            self.assertEqual([event["task"] for event in turn_starts],
                             ["第一轮", "补充下一轮"])
            self.assertEqual(
                [event for event in sess.events if event.get("kind") == "user/inject"],
                [])
            self.assertEqual(sess.events[-1].get("kind"), "turn/end")
            self.assertEqual(chat.inbox.steering_count, 0)  # type: ignore[union-attr]
            self.assertFalse(chat.inbox.has_queued)  # type: ignore[union-attr]


if __name__ == "__main__":
    unittest.main()
