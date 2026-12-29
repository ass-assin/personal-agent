"""todo_write 的离线测试：校验、渲染、状态传递、每步注入一次。

运行：python3 -m tests.test_todo
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bwrap_agent import config, loop
from bwrap_agent.llm import prompts
from bwrap_agent.core import tools
from bwrap_agent.core.isolation.policy import build_policy
from bwrap_agent.session.session import Session

ROOT = Path(__file__).resolve().parents[1]


def call(cid: str, items: list) -> dict:
    return {"id": cid, "type": "function",
            "function": {"name": "todo_write",
                         "arguments": json.dumps({"items": items}, ensure_ascii=False)}}


class TestTodoTool(unittest.TestCase):
    def setUp(self):
        self.state: dict = {}
        self.policy = build_policy("workspace-write", workdir=ROOT)

    def run_tool(self, items):
        runtime = tools.ToolRuntime(state=self.state)
        return tools.run_tool("todo_write", {"items": items}, self.policy,
                              runtime=runtime)

    def test_renders_marks_and_progress(self):
        text = self.run_tool([{"content": "读代码", "status": "completed"},
                              {"content": "改 fence", "status": "in_progress"},
                              {"content": "跑测试", "status": "pending"}])
        self.assertIn("[计划 1/3 完成]", text)
        self.assertIn("[x] 1. 读代码", text)
        self.assertIn("[~] 2. 改 fence", text)
        self.assertIn("[ ] 3. 跑测试", text)
        self.assertEqual(len(self.state["todos"]), 3)

    def test_replaces_whole_list(self):
        self.run_tool([{"content": "a", "status": "pending"}])
        self.run_tool([{"content": "b", "status": "completed"}])
        self.assertEqual([i["content"] for i in self.state["todos"]], ["b"])

    def test_rejects_empty_and_oversize(self):
        self.assertIn("非空", self.run_tool([]))
        too_many = [{"content": f"t{i}", "status": "pending"} for i in range(21)]
        self.assertIn("最多 20 项", self.run_tool(too_many))
        self.assertEqual(self.state.get("todos"), None)

    def test_rejects_bad_status_and_two_running(self):
        self.assertIn("status 只能是", self.run_tool([{"content": "a", "status": "done"}]))
        text = self.run_tool([{"content": "a", "status": "in_progress"},
                              {"content": "b", "status": "in_progress"}])
        self.assertIn("只能有一项", text)
        self.assertNotIn("todos", self.state)

    def test_counts_line_says_all_three_states(self):
        text = self.run_tool([{"content": "a", "status": "completed"},
                              {"content": "b", "status": "completed"},
                              {"content": "c", "status": "in_progress"},
                              {"content": "d", "status": "pending"}])
        self.assertIn("[计划 2/4 完成]", text)
        self.assertIn("待办 1 / 进行中 1 / 已完成 2", text)

    def test_rejects_duplicate_content(self):
        text = self.run_tool([{"content": "改 fence", "status": "pending"},
                              {"content": "  改 fence ", "status": "in_progress"}])
        self.assertIn("第 2 项与第 1 项内容相同", text)
        self.assertNotIn("todos", self.state)

    def test_parallel_switch_allows_two_running(self):
        two = [{"content": "a", "status": "in_progress"},
               {"content": "b", "status": "in_progress"}]
        with mock.patch.object(config, "TODO_ALLOW_PARALLEL", True):
            text = self.run_tool(two)
        self.assertIn("进行中 2", text)
        self.assertEqual(len(self.state["todos"]), 2)

    def test_rejects_missing_content_and_long_item(self):
        self.assertIn("没有 content", self.run_tool([{"content": "  ", "status": "pending"}]))
        self.assertIn("太长", self.run_tool([{"content": "x" * 201, "status": "pending"}]))

    def test_available_in_read_only(self):
        mode = build_policy("read-only", workdir=ROOT)
        names = [s["function"]["name"]
                 for s in tools.specs_for_granted(mode.permissions())]
        self.assertIn("todo_write", names)
        self.assertIn("todo_write", tools.TOOL_PERMISSIONS)


class TestTodoInLoop(unittest.TestCase):
    def _runner(self, tmp: Path) -> loop.TurnRunner:
        work = tmp / "work"
        work.mkdir(parents=True, exist_ok=True)
        policy = build_policy("workspace-write", workdir=work)
        return loop.TurnRunner(Session(), policy, verbose=False)

    def test_sync_injects_once_per_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(Path(tmp))
            runner.todos["todos"] = [{"content": "a", "status": "pending"}]
            runner._sync_todos(1)
            runner._sync_todos(2)          # 没变，不该再注入
            runner.todos["todos"] = [{"content": "a", "status": "completed"}]
            runner._sync_todos(3)          # 变了，再注入一次
            injected = [m for m in runner.messages
                        if m["role"] == "user" and m["content"].startswith(prompts.TODO_HEADER)]
            self.assertEqual(len(injected), 2)
            todos = [e for e in runner.sess.events
                     if e.get("kind") == "todo/write"]
            self.assertEqual([e["step"] for e in todos], [1, 3])
            self.assertEqual(todos[-1]["items"][0]["status"], "completed")

    def test_no_injection_without_todos(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(Path(tmp))
            runner._sync_todos(1)
            self.assertEqual(runner.messages, [])
            self.assertEqual([e for e in runner.sess.events
                              if e.get("kind") == "todo/write"], [])

    def test_tool_writes_state_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(Path(tmp))
            text = runner._invoke_tool("todo_write", {"items": [
                {"content": "第一步", "status": "in_progress"}]})
            self.assertIn("[~] 1. 第一步", text)
            self.assertEqual(len(runner.todos["todos"]), 1)
            runner._sync_todos(1)
            self.assertTrue(any(prompts.TODO_HEADER in m["content"]
                                for m in runner.messages if m["role"] == "user"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
