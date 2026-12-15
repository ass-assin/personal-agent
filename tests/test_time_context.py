"""系统提示词里的「当前时间」：格式、时区、注入位置。

运行：python3 -m tests.test_time_context
"""

import unittest
from datetime import datetime, timezone, timedelta

from bwrap_agent import prompts
from bwrap_agent.core.policy import build_policy

ROOT_STUB = None


class TestTimeLine(unittest.TestCase):
    def test_formats_local_time(self):
        moment = datetime(2026, 12, 12, 21, 40, 5,
                          tzinfo=timezone(timedelta(hours=8)))
        line = prompts.time_line(moment)
        self.assertIn("2026-12-12 21:40:05", line)
        self.assertIn("+0800", line)          # 没有 tzname 时退回数字偏移
        self.assertIn("今天", line)

    def test_system_message_contains_time_and_policy(self):
        policy = build_policy("read-only", workdir=".")
        content = prompts.system_message(
            policy, now=datetime(2026, 1, 2, 3, 4, 5,
                                 tzinfo=timezone(timedelta(hours=8))))["content"]
        self.assertIn("当前时间：2026-01-02 03:04:05", content)
        self.assertIn("当前策略：", content)
        self.assertIn("read-only", content)
        self.assertLess(content.index("当前策略"), content.index("当前时间"),
                        "时间放在策略后面：附加信息统一追加在末尾")

    def test_todo_tool_documented(self):
        self.assertIn("todo_write", prompts.SYSTEM_PROMPT)
        self.assertIn("最多 20 项", prompts.SYSTEM_PROMPT)


if __name__ == "__main__":
    unittest.main(verbosity=2)
