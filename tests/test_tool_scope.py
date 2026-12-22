"""ToolScope 工具作用域的离线测试。

覆盖三层：
  1. scope 数据对象与 schema 过滤（默认 scope 等价旧权限过滤）；
  2. 调用时授权：受限 scope 对白名单外工具硬拒绝，且不产生副作用；
  3. Runner 接线：工具数组按 scope 下发，模型直接点名越界工具也会被拒。

运行：python3 -m tests.test_tool_scope
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bwrap_agent import loop
from bwrap_agent.core import tools
from bwrap_agent.core.isolation.policy import MODE_PERMISSIONS, build_policy
from bwrap_agent.session.session import Session

ROOT = Path(__file__).resolve().parents[1]


class TestToolScopeRegistry(unittest.TestCase):
    def test_default_scope_matches_granted_permissions(self):
        for mode in MODE_PERMISSIONS:
            with self.subTest(mode=mode):
                policy = build_policy(mode)
                scope = tools.ToolScope.from_policy(policy)
                self.assertEqual(
                    tools.specs_for_scope(scope),
                    tools.specs_for_granted(policy.permissions()),
                )

    def test_allow_list_filters_and_preserves_order(self):
        scope = tools.ToolScope(
            "workspace-write", frozenset({"write_file", "read_file"}))
        names = [spec["function"]["name"] for spec in tools.specs_for_scope(scope)]
        self.assertEqual(names, ["read_file", "write_file"])

    def test_permission_mode_and_name_both_required(self):
        scope = tools.ToolScope(
            "read-only", frozenset({"read_file", "write_file"}))
        names = [spec["function"]["name"] for spec in tools.specs_for_scope(scope)]
        self.assertEqual(names, ["read_file"])
        self.assertTrue(scope.allows("read_file", "read"))
        self.assertFalse(scope.allows("write_file", "write"))
        self.assertFalse(scope.allows("glob", "read"))

    def test_dynamic_registration_obeys_scope(self):
        scope = tools.ToolScope(
            "workspace-write", frozenset({"scope_probe_tool"}))
        tool = tools.Tool(
            name="scope_probe_tool",
            permission="read",
            impl=lambda _policy: "ok",
            spec={
                "type": "function",
                "function": {
                    "name": "scope_probe_tool",
                    "description": "probe",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        )
        tools.register_tool(tool)
        self.addCleanup(tools.unregister_tool, "scope_probe_tool")
        names = [spec["function"]["name"] for spec in tools.specs_for_scope(scope)]
        self.assertEqual(names, ["scope_probe_tool"])

    def test_invalid_scope_rejected(self):
        with self.assertRaises(ValueError):
            tools.ToolScope("no-such-mode")
        with self.assertRaises(TypeError):
            tools.ToolScope("read-only", frozenset({123}))


class TestToolScopeAuthorization(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        self.policy = build_policy(
            "workspace-write", workdir=self.work, ro=(ROOT,))

    def tearDown(self):
        self.tmp.cleanup()

    def test_restricted_scope_denies_unlisted_tool_without_side_effect(self):
        target = self.work / "blocked.txt"
        scope = tools.ToolScope("workspace-write", frozenset({"read_file"}))
        text = tools.run_tool(
            "write_file",
            {"path": str(target), "content": "x"},
            self.policy,
            approve=lambda _request: True,
            scope=scope,
        )
        self.assertTrue(text.startswith("[sandbox: tool not granted]"), text[:200])
        self.assertIn("ToolScope", text)
        self.assertFalse(target.exists())

    def test_restricted_scope_allows_listed_tool(self):
        target = self.work / "ok.txt"
        target.write_text("hello\n", encoding="utf-8")
        scope = tools.ToolScope("workspace-write", frozenset({"read_file"}))
        text = tools.run_tool(
            "read_file", {"path": str(target)}, self.policy, scope=scope)
        self.assertIn("hello", text)

    def test_default_scope_keeps_single_call_escalation(self):
        policy = build_policy(
            "read-only", workdir=self.work, ro=(ROOT,))
        scope = tools.ToolScope.from_policy(policy)
        target = self.work / "esc.txt"
        text = tools.run_tool(
            "write_file",
            {
                "path": str(target),
                "content": "x",
                "sandbox_permissions": "workspace-write",
                "justification": "只读模式下需要写一个结论文件",
            },
            policy,
            approve=lambda _request: True,
            scope=scope,
        )
        self.assertTrue(target.exists(), text[:300])
        self.assertEqual(loop._escalation_of(text), "granted")

    def test_restricted_name_cannot_be_added_by_escalation(self):
        policy = build_policy(
            "read-only", workdir=self.work, ro=(ROOT,))
        scope = tools.ToolScope("read-only", frozenset({"read_file"}))
        target = self.work / "blocked-esc.txt"
        text = tools.run_tool(
            "write_file",
            {
                "path": str(target),
                "content": "x",
                "sandbox_permissions": "workspace-write",
                "justification": "只读模式下需要写一个结论文件",
            },
            policy,
            approve=lambda _request: True,
            scope=scope,
        )
        self.assertTrue(text.startswith("[sandbox: tool not granted]"), text[:200])
        self.assertFalse(target.exists())


class TestToolScopeRunner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        self.policy = build_policy(
            "workspace-write", workdir=self.work, ro=(ROOT,))

    def tearDown(self):
        self.tmp.cleanup()

    def test_runner_default_specs_unchanged(self):
        runner = loop.TurnRunner(
            Session(), self.policy, verbose=False, approve=lambda _request: False)
        expected = [
            spec for spec in tools.specs_for_granted(self.policy.permissions())
            if spec["function"]["name"] != "structured_output"
        ]
        self.assertEqual(
            runner.specs,
            expected,
        )
        self.assertFalse(any(
            spec["function"]["name"] == "structured_output"
            for spec in runner.specs))
        self.assertEqual(runner.tool_scope.permission_mode, self.policy.mode)

    def test_runner_restricted_specs_and_call_denial(self):
        scope = tools.ToolScope(
            "workspace-write", frozenset({"read_file"}))
        target = self.work / "runner-blocked.txt"
        seen: list[list[str]] = []

        def fake_complete(messages, specs, **_kwargs):
            seen.append([spec["function"]["name"] for spec in specs])
            if len(seen) == 1:
                call = {
                    "id": "c1",
                    "type": "function",
                    "function": {
                        "name": "write_file",
                        "arguments": json.dumps({
                            "path": str(target),
                            "content": "x",
                        }),
                    },
                }
                return {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [call],
                }
            return {"role": "assistant", "content": "完成"}

        sess = Session()
        runner = loop.TurnRunner(
            sess,
            self.policy,
            verbose=False,
            approve=lambda _request: True,
            tool_scope=scope,
        )
        with mock.patch.object(loop.llm, "complete", side_effect=fake_complete):
            answer = runner.run([{"role": "user", "content": "写文件"}])
        self.assertEqual(answer, "完成")
        self.assertEqual(seen[0], ["read_file"])
        self.assertFalse(target.exists())
        results = [
            event.get("content")
            for event in sess.events
            if event.get("kind") == "tool/result"
        ]
        self.assertTrue(
            any("[sandbox: tool not granted]" in (text or "") for text in results),
            results,
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
