"""系统提示词里的「当前时间」：格式、时区、注入位置（放在轮内末尾，保持前缀稳定）。

运行：python3 -m tests.test_time_context
"""

import unittest
import json
from datetime import datetime, timezone, timedelta

from bwrap_agent.llm import prompts
from bwrap_agent.core import tools
from bwrap_agent.core.isolation.policy import build_policy

ROOT_STUB = None


class TestTimeLine(unittest.TestCase):
    def test_formats_local_time(self):
        moment = datetime(2026, 12, 12, 21, 40, 5,
                          tzinfo=timezone(timedelta(hours=8)))
        line = prompts.time_line(moment)
        self.assertIn("2026-12-12 21:40:05", line)
        self.assertIn("+0800", line)          # 没有 tzname 时退回数字偏移
        self.assertIn("今天", line)

    def test_system_message_contains_policy_but_not_time(self):
        policy = build_policy("read-only", workdir=".")
        content = prompts.system_message(policy)["content"]
        self.assertIn("当前策略：", content)
        self.assertIn("read-only", content)
        self.assertNotIn("当前时间", content,
                         "时间随秒变化，不能进 system 前缀（否则跨轮 KV cache 全失效）")

    def test_time_message_is_separate_user_message(self):
        moment = datetime(2026, 1, 2, 3, 4, 5,
                          tzinfo=timezone(timedelta(hours=8)))
        message = prompts.time_message(moment)
        self.assertEqual(message["role"], "user")
        self.assertIn("当前时间：2026-01-02 03:04:05", message["content"])

    def test_time_line_with_elapsed(self):
        moment = datetime(2026, 1, 2, 3, 4, 5,
                          tzinfo=timezone(timedelta(hours=8)))
        line = prompts.time_line(moment, elapsed_s=75.2)
        self.assertIn("当前时间：2026-01-02 03:04:05", line)
        self.assertIn("距上一条模型可见消息：1 分 15 秒", line)

    def test_system_prompt_stable_across_turns(self):
        policy = build_policy("read-only", workdir=".")
        self.assertEqual(prompts.system_message(policy),
                         prompts.system_message(policy))

    def test_turn_appends_time_after_history(self):
        from bwrap_agent import llm, loop
        from bwrap_agent.session.runlog import RunLog
        from bwrap_agent.session.session import Session

        captured = []

        def fake(messages, specs=None, **kwargs):
            captured.append([dict(message) for message in messages])
            return {"role": "assistant", "content": "完成"}

        policy = build_policy("read-only", workdir=".")
        sess = Session(log=RunLog(None))
        sess.turn_start("问时间", mode="read-only", max_steps=2)
        history = sess.render()
        runner = loop.TurnRunner(sess, policy, verbose=False)
        old = llm.complete
        llm.complete = fake
        try:
            runner.run(history, task="问时间")
        finally:
            llm.complete = old
        messages = captured[0]
        self.assertEqual(messages[0]["role"], "system")
        self.assertNotIn("当前时间", messages[0]["content"])
        self.assertEqual(messages[-1]["role"], "user")
        self.assertIn("当前时间", messages[-1]["content"])

    def test_each_step_injects_fresh_time_at_tail(self):
        from bwrap_agent import llm, loop
        from bwrap_agent.session.runlog import RunLog
        from bwrap_agent.session.session import Session

        captured = []
        state = {"n": 0}

        def fake(messages, specs=None, **kwargs):
            captured.append([dict(message) for message in messages])
            state["n"] += 1
            if state["n"] == 1:
                return {
                    "role": "assistant", "content": "",
                    "tool_calls": [{
                        "id": "call-1", "type": "function",
                        "function": {
                            "name": "todo_write",
                            "arguments": json.dumps({"items": [
                                {"content": "查日志", "status": "in_progress"}]}),
                        },
                    }],
                }
            return {"role": "assistant", "content": "完成"}

        policy = build_policy("read-only", workdir=".")
        sess = Session(log=RunLog(None))
        sess.turn_start("分两步问时间", mode="read-only", max_steps=5)
        history = sess.render()
        runner = loop.TurnRunner(sess, policy, verbose=False)
        old = llm.complete
        llm.complete = fake
        try:
            runner.run(history, task="分两步问时间")
        finally:
            llm.complete = old
        self.assertEqual(len(captured), 2)
        for request in captured:
            self.assertEqual(request[-1]["role"], "user")
            self.assertIn("当前时间", request[-1]["content"])
        self.assertNotIn("距上一条模型可见消息", captured[0][-1]["content"])
        self.assertIn("距上一条模型可见消息", captured[1][-1]["content"])

    def test_todo_tool_documented(self):
        guidance = tools.TOOL_REGISTRY["todo_write"].guidance
        self.assertIn("todo_write", guidance)
        self.assertIn("最多 20 项", guidance)


if __name__ == "__main__":
    unittest.main(verbosity=2)
