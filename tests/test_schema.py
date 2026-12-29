"""参数校验回归测试：模型给的 arguments 是自由 JSON，进工具前必须核一遍。

测 `tools.run_tool()` 的入口顺序：schema 校验 → 签名兜底 → 判定/升权 → 执行。
重点不是「报了什么错」，而是错在**哪一步**：类型不对不许写盘、不许问人、
不许让空路径跳过 fence。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bwrap_agent.core.runtime import schema  # noqa: E402
from bwrap_agent.core import tools
from bwrap_agent.core.isolation.policy import build_policy  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="schema-"))
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.policy = build_policy("workspace-write", workdir=self.work, ro=(ROOT,))

    def call(self, name: str, args: dict, policy=None) -> str:
        return tools.run_tool(name, args, policy or self.policy)


class TestTypes(Base):
    def test_number_content_is_rejected_before_writing(self):
        target = self.work / "typed.txt"
        out = self.call("write_file", {"path": str(target), "content": 42})
        self.assertIn("参数不合法", out)
        self.assertIn('"content" 应该是字符串，收到 整数', out)
        self.assertFalse(target.exists(), "类型不对时不该落盘")

    def test_command_must_be_a_string(self):
        out = self.call("run_shell", {"command": 5})
        self.assertIn("参数不合法", out)
        self.assertIn('"command" 应该是字符串', out)

    def test_limit_must_be_an_integer(self):
        (self.work / "a.txt").write_text("x\n", encoding="utf-8")
        out = self.call("read_file", {"path": str(self.work / "a.txt"), "limit": "abc"})
        self.assertIn('"limit" 应该是整数，收到 字符串', out)
        self.assertNotIn("ValueError", out, "不许把 Python 异常原文回给模型")

    def test_limit_has_a_minimum(self):
        (self.work / "a.txt").write_text("x\n", encoding="utf-8")
        out = self.call("read_file", {"path": str(self.work / "a.txt"), "limit": -5})
        self.assertIn('"limit" 不能小于 1', out)

    def test_array_items_are_checked(self):
        out = self.call("web_search", {"queries": ["ok", 3]})
        self.assertIn('"queries"[1] 应该是字符串', out)


class TestStructure(Base):
    def test_required_argument_missing(self):
        out = self.call("write_file", {"path": str(self.work / "x.txt")})
        self.assertIn('"content" 是必填参数', out)

    def test_unknown_argument(self):
        out = self.call("read_file", {"path": "README.md", "bogus": 1})
        self.assertIn('"bogus" 不是这个工具接受的参数', out)

    def test_arguments_must_be_an_object(self):
        problems = schema.find_argument_violations({"type": "object"}, ["path"])
        self.assertTrue(problems)
        self.assertIn("JSON 对象", problems[0])


class TestEmptyPath(Base):
    def test_empty_path_is_rejected(self):
        out = self.call("read_file", {"path": ""})
        self.assertIn("参数不合法", out)
        self.assertIn('"path" 不能是空字符串', out)
        self.assertNotIn(str(ROOT), out, "空路径不该把 cwd 泄给模型")

    def test_blank_path_falls_through_to_the_second_guard(self):
        out = self.call("read_file", {"path": "   "})
        self.assertIn("参数不合法", out)
        self.assertIn('参数 "path" 必须是非空字符串', out)


class TestOrder(Base):
    def test_bad_arguments_never_reach_approval(self):
        asked = []
        read_only = build_policy("read-only", workdir=self.work, ro=(ROOT,))
        out = tools.run_tool(
            "write_file",
            {"path": str(self.work / "x.txt"), "content": 42,
             "sandbox_permissions": "workspace-write", "justification": "测试用"},
            read_only,
            approve=lambda req: asked.append(req) or True,
        )
        self.assertIn("参数不合法", out)
        self.assertEqual(asked, [], "参数错时不许打扰真人")
        self.assertFalse((self.work / "x.txt").exists())

    def test_bad_arguments_are_not_concurrent(self):
        self.assertFalse(tools.may_run_concurrently("read_file", {"path": 5}, self.policy))
        self.assertTrue(tools.may_run_concurrently("read_file", {"path": "README.md"}, self.policy))


class TestStillWorks(Base):
    def test_valid_call_writes_and_reads(self):
        target = self.work / "ok.txt"
        self.assertIn("已写入", self.call("write_file", {"path": str(target), "content": "你好"}))
        out = self.call("read_file", {"path": str(target)})
        self.assertIn("你好", out)

    def test_empty_content_is_allowed(self):
        target = self.work / "empty.txt"
        self.assertIn("已写入 0 字节", self.call("write_file", {"path": str(target), "content": ""}))

    def test_append_argument_via_tool(self):
        target = self.work / "append.txt"
        self.assertIn("已写入", self.call("write_file", {
            "path": str(target), "content": "a"}))
        out = self.call("write_file", {
            "path": str(target), "content": "b", "append": True})
        self.assertIn("已追加", out)
        self.assertEqual(target.read_text(encoding="utf-8"), "ab")

        new_target = self.work / "append-new.txt"
        out = self.call("write_file", {
            "path": str(new_target), "content": "c", "append": True})
        self.assertIn("已追加", out)
        self.assertEqual(new_target.read_text(encoding="utf-8"), "c")

        bad = self.call("write_file", {
            "path": str(target), "content": "x", "append": "yes"})
        self.assertIn("参数不合法", bad)
        self.assertIn("应该是布尔值", bad)
        self.assertEqual(target.read_text(encoding="utf-8"), "ab")


class TestBounds(Base):
    def test_array_min_and_max_items(self):
        out = self.call("ask_user", {
            "question": "q", "options": [{"label": "A"}]})
        self.assertIn('"options" 至少需要 2 项（允许 2-6 项）', out)
        too_many = {"question": "q", "options": [
            {"label": f"选项{i}"} for i in range(7)]}
        out = self.call("ask_user", too_many)
        self.assertIn('"options" 最多 6 项', out)

    def test_ask_user_option_bounds_share_definition(self):
        from bwrap_agent.core.interaction import ask_user as ask_user_mod

        options = (tools.TOOL_REGISTRY["ask_user"].spec["function"]["parameters"]
                   ["properties"]["options"])
        self.assertEqual(options["minItems"], ask_user_mod.MIN_OPTIONS)
        self.assertEqual(options["maxItems"], ask_user_mod.MAX_OPTIONS)

    def test_string_max_length(self):
        out = self.call("ask_user", {
            "question": "q",
            "options": [{"label": "A" * 61}, {"label": "B"}]})
        self.assertIn("太长", out)
        self.assertIn("最多 60 个字符", out)
        self.assertIn('"question" 太长', self.call("ask_user", {
            "question": "问" * 501,
            "options": [{"label": "A"}, {"label": "B"}]}))


class TestOutputContract(Base):
    def _register(self, name: str, impl, dependencies: tuple[str, ...] = ()):
        spec = {
            "type": "function",
            "function": {
                "name": name,
                "description": "测试工具",
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "value": {"type": "string"},
                    },
                },
            },
        }
        tools.register_tool(tools.Tool(name, "read", impl, spec,
                                       dependencies=dependencies))
        self.addCleanup(tools.unregister_tool, name)

    def test_non_string_output_is_reported(self):
        self._register("test_returns_none", lambda policy: None)
        out = tools.run_tool("test_returns_none", {}, self.policy)
        self.assertIn("test_returns_none", out)
        self.assertIn("NoneType", out)
        self.assertIn("必须返回字符串", out)

        self._register("test_returns_dict", lambda policy: {"ok": True})
        out = tools.run_tool("test_returns_dict", {}, self.policy)
        self.assertIn("dict", out)
        self.assertIn("必须返回字符串", out)

    def test_argument_errors_carry_structured_metadata(self):
        bad = tools.run_tool(
            "write_file",
            {"path": str(self.work / "typed.txt"), "content": 42},
            self.policy,
        )
        self.assertIsInstance(bad, str)
        self.assertTrue(bad.metadata.get("invalid_arguments"))
        self.assertFalse((self.work / "typed.txt").exists())

        ok = tools.run_tool(
            "write_file",
            {"path": str(self.work / "ok.txt"), "content": "ok"},
            self.policy,
        )
        self.assertFalse(ok.metadata.get("invalid_arguments"))

    def test_declared_dependencies_are_injected_and_validated(self):
        seen = {}

        def impl(policy, state, jobs, skills, ask_handler, value="x"):
            seen.update({"state": state, "jobs": jobs, "skills": skills,
                         "ask_handler": ask_handler, "value": value})
            return "ok"

        self._register("test_deps", impl,
                       dependencies=("state", "jobs", "skills", "ask_handler"))
        state = {"todos": []}
        jobs, skills, handler = object(), object(), object()
        runtime = tools.ToolRuntime(
            state=state, jobs=jobs, skills=skills, ask_handler=handler)
        out = tools.run_tool("test_deps", {"value": "v"}, self.policy,
                             runtime=runtime)
        self.assertEqual(out, "ok")
        self.assertIs(seen["state"], state)
        self.assertIs(seen["jobs"], jobs)
        self.assertIs(seen["skills"], skills)
        self.assertIs(seen["ask_handler"], handler)
        self.assertEqual(seen["value"], "v")

    def test_unknown_dependency_is_rejected_at_registration(self):
        spec = {"function": {"name": "bad_dep",
                             "parameters": {"type": "object", "properties": {}}}}
        with self.assertRaises(ValueError) as caught:
            tools.Tool("bad_dep", "read", lambda policy: "x", spec,
                       dependencies=("unknown_dep",))
        self.assertIn("unknown_dep", str(caught.exception))

    def test_dependency_declarations_are_strict_at_registration(self):
        spec = {"function": {"name": "bad_dep",
                             "parameters": {"type": "object", "properties": {}}}}
        with self.assertRaises(TypeError) as caught:
            tools.Tool("bad_dep", "read", lambda policy: "x", spec,
                       dependencies=["state"])
        self.assertIn("tuple", str(caught.exception))

        with self.assertRaises(ValueError) as caught:
            tools.Tool("bad_dep", "read", lambda policy: "x", spec,
                       dependencies=("state", "state"))
        self.assertIn("重复依赖", str(caught.exception))

        with self.assertRaises(ValueError) as caught:
            tools.Tool("bad_dep", "read", lambda policy: "x", spec,
                       dependencies=("jobs",))
        self.assertIn("实现签名与声明不匹配", str(caught.exception))

    def test_runtime_default_ask_handler_vs_explicit_disable(self):
        self.assertIs(tools.ToolRuntime().ask_handler, tools.prompt_user)
        self.assertIsNone(tools.ToolRuntime(ask_handler=None).ask_handler)

    def test_runtime_dependencies_are_resolved_and_conflicts_rejected(self):
        seen = {}

        def impl(policy, state, jobs, value="x"):
            seen.update({"state": state, "jobs": jobs, "value": value})
            return "ok"

        self._register("test_runtime", impl, dependencies=("state", "jobs"))
        runtime = tools.ToolRuntime(state={"todos": []}, jobs=object())
        out = tools.run_tool("test_runtime", {"value": "v"}, self.policy,
                             runtime=runtime)
        self.assertEqual(out, "ok")
        self.assertIs(seen["state"], runtime.state)
        self.assertIs(seen["jobs"], runtime.jobs)
        self.assertEqual(seen["value"], "v")

        with self.assertRaises(TypeError):
            tools.run_tool("test_runtime", {}, self.policy,
                           runtime=runtime, state={})

    def test_internal_type_error_is_not_reported_as_argument_mismatch(self):
        def impl(policy, value="x"):
            raise TypeError("实现内部错误")

        self._register("test_internal_type_error", impl)
        out = tools.run_tool("test_internal_type_error", {"value": "v"},
                             self.policy)
        self.assertIn("工具内部异常", out)
        self.assertIn("TypeError", out)
        self.assertNotIn("参数不匹配", out)

    def test_builtin_tools_declare_expected_dependencies(self):
        self.assertEqual(tools.TOOL_REGISTRY["todo_write"].dependencies, ("state",))
        self.assertEqual(tools.TOOL_REGISTRY["ask_user"].dependencies,
                         ("ask_handler",))
        self.assertEqual(tools.TOOL_REGISTRY["skill"].dependencies, ("skills",))
        self.assertEqual(tools.TOOL_REGISTRY["job_start"].dependencies, ("jobs",))


if __name__ == "__main__":
    unittest.main(verbosity=2)
