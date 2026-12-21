"""通用工具流水线测试：中间件顺序、短接、改写、异常与运行时接入。"""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from bwrap_agent import loop
from bwrap_agent.core import tools
from bwrap_agent.core.isolation.policy import build_policy
from bwrap_agent.core.runtime.tool_pipeline import (
    ToolCall,
    ToolPipeline,
    ToolResult,
)
from bwrap_agent.session.session import Session

ROOT = Path(__file__).resolve().parents[1]


def _call(**overrides) -> ToolCall:
    values = {
        "name": "demo",
        "args": {},
        "policy": object(),
        "runtime": None,
        "approve": lambda request: True,
    }
    values.update(overrides)
    return ToolCall(**values)


class TestToolPipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name).resolve() / "work"
        self.work.mkdir()
        (self.work / "a.txt").write_text("pip\n", encoding="utf-8")
        self.policy = build_policy(
            "workspace-write", workdir=self.work, ro=(ROOT,))

    def test_onion_order_and_metadata(self):
        events: list[str] = []

        def outer(call: ToolCall, next):
            events.append("outer:before")
            call.metadata["outer"] = True
            result = next(call)
            events.append("outer:after")
            return replace(result, metadata={**result.metadata, "outer_out": True})

        def inner(call: ToolCall, next):
            events.append("inner:before")
            result = next(call)
            events.append("inner:after")
            return replace(result, text=result.text + ":inner")

        def executor(call: ToolCall) -> ToolResult:
            events.append("execute")
            self.assertTrue(call.metadata["outer"])
            return ToolResult("ok", {"executed": True})

        pipeline = ToolPipeline(executor, (outer, inner))
        result = pipeline.run(_call())

        self.assertEqual(
            events,
            ["outer:before", "inner:before", "execute",
             "inner:after", "outer:after"])
        self.assertEqual(result.text, "ok:inner")
        self.assertTrue(result.metadata["executed"])
        self.assertTrue(result.metadata["outer_out"])

    def test_use_defaults_to_outer_and_supports_inner(self):
        events: list[str] = []

        def outer(call, next):
            events.append("outer-in")
            result = next(call)
            events.append("outer-out")
            return result

        def inner(call, next):
            events.append("inner-in")
            result = next(call)
            events.append("inner-out")
            return result

        pipeline = ToolPipeline(lambda call: ToolResult("ok"))
        pipeline.use(outer)
        pipeline.use(inner, outer=False)
        self.assertEqual(pipeline.run(_call()).text, "ok")
        self.assertEqual(
            events, ["outer-in", "inner-in", "inner-out", "outer-out"])

    def test_short_circuit_skips_executor(self):
        executed = []

        def blocker(call, next):
            return ToolResult("blocked")

        pipeline = ToolPipeline(
            lambda call: executed.append(call) or ToolResult("ok"),
            (blocker,),
        )
        self.assertEqual(pipeline.run(_call()).text, "blocked")
        self.assertEqual(executed, [])

    def test_middleware_can_rewrite_call_before_validation(self):
        self.assertIsNotNone(tools.TOOL_REGISTRY.get("read_file"))

        def fixer(call, next):
            return next(replace(call, name="read_file",
                                args={"path": str(self.work / "a.txt")}))

        pipeline = tools.build_tool_pipeline()
        pipeline.use(fixer)
        out = tools.run_tool("unknown", {"value": "x"}, self.policy,
                             pipeline=pipeline)
        self.assertIn("pip", out)

    def test_middleware_can_rewrite_result(self):
        def decorate(call, next):
            result = next(call)
            return replace(result, text="<<" + result.text + ">>")

        pipeline = tools.build_tool_pipeline()
        pipeline.use(decorate)
        out = tools.run_tool(
            "read_file", {"path": str(self.work / "a.txt")}, self.policy,
            pipeline=pipeline)
        self.assertTrue(out.startswith("<<[file:"))
        self.assertTrue(out.endswith(">>"))

    def test_middleware_exception_is_captured(self):
        def broken(call, next):
            raise RuntimeError("boom")

        result = ToolPipeline(lambda call: ToolResult("ok"), (broken,)).run(_call())
        self.assertIsInstance(result, ToolResult)
        self.assertIn("错误：工具流水线中间件 broken 异常", result.text)
        self.assertIn("RuntimeError: boom", result.text)

    def test_executor_exception_is_captured(self):
        def executor(call):
            raise ValueError("bad")

        result = ToolPipeline(executor).run(_call())
        self.assertIn("错误：工具流水线执行异常", result.text)
        self.assertIn("ValueError: bad", result.text)

    def test_invalid_return_values_are_reported(self):
        result = ToolPipeline(lambda call: "not a result").run(_call())
        self.assertIn("必须返回 ToolResult", result.text)

        result = ToolPipeline(
            lambda call: ToolResult("ok"),
            (lambda call, next: "not a result",),
        ).run(_call())
        self.assertIn("必须返回 ToolResult", result.text)

    def test_invalid_result_text_and_metadata_are_reported(self):
        result = ToolPipeline(lambda call: ToolResult(42)).run(_call())
        self.assertIn("必须返回字符串", result.text)
        self.assertIn("int", result.text)

        result = ToolPipeline(
            lambda call: ToolResult("ok", metadata=[]),
        ).run(_call())
        self.assertIn("metadata 必须是字典", result.text)

    def test_authorization_argument_error_carries_structured_metadata(self):
        pipeline = tools.build_tool_pipeline()
        with mock.patch(
            "bwrap_agent.core.tools.pipeline._authorize_tool_call",
            side_effect=ValueError("bad escalation args"),
        ):
            result = pipeline.run(_call(
                name="read_file", args={"path": "README.md"}))
        self.assertIn("参数不合法", result.text)
        self.assertTrue(result.metadata.get("invalid_arguments"))

    def test_non_callable_middleware_and_duplicate_next_are_rejected(self):
        with self.assertRaises(TypeError):
            ToolPipeline(lambda call: ToolResult("ok")).use("bad")
        with self.assertRaises(TypeError):
            ToolPipeline("bad")

        calls = []

        def duplicate(call, next):
            first = next(call)
            second = next(call)
            self.assertIn("重复调用 next()", second.text)
            return first

        result = ToolPipeline(
            lambda call: calls.append(call) or ToolResult("ok"),
            (duplicate,),
        ).run(_call())
        self.assertEqual(result.text, "ok")
        self.assertEqual(len(calls), 1)

    def test_invalid_next_value_is_rejected(self):
        def bad_next(call, next):
            return next("bad")

        result = ToolPipeline(
            lambda call: ToolResult("ok"), (bad_next,)).run(_call())
        self.assertIn("传给 next() 的值无效", result.text)

    def test_invalid_call_and_use_returns_self(self):
        pipeline = ToolPipeline(lambda call: ToolResult("ok"))

        def passthrough(call, next):
            return next(call)

        self.assertIs(pipeline.use(passthrough), pipeline)
        result = pipeline.run({"name": "not-a-tool-call"})
        self.assertIn("无效的 ToolCall", result.text)

    def test_default_pipeline_order(self):
        self.assertEqual(
            tuple(middleware.name for middleware in tools.TOOL_PIPELINE.middlewares),
            ("schema", "authorize", "spill"),
        )


class TestRunToolPipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name).resolve() / "work"
        self.work.mkdir()
        (self.work / "a.txt").write_text("pip\n", encoding="utf-8")
        self.policy = build_policy(
            "workspace-write", workdir=self.work, ro=(ROOT,))

    def _register(self, name: str, impl, *,
                  dependencies: tuple[str, ...] = ()):
        spec = {
            "type": "function",
            "function": {
                "name": name,
                "description": "流水线测试工具",
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {"value": {"type": "string"}},
                    "required": ["value"],
                },
            },
        }
        tools.register_tool(
            tools.Tool(name, "read", impl, spec, dependencies=dependencies))
        self.addCleanup(tools.unregister_tool, name)

    def test_run_tool_uses_supplied_pipeline(self):
        executed = []
        self._register("test_pipeline_impl",
                       lambda policy, value="": executed.append(value) or "ok")
        pipeline = ToolPipeline(
            lambda call: ToolResult("from-pipeline"))

        out = tools.run_tool(
            "test_pipeline_impl", {"value": "x"}, self.policy,
            pipeline=pipeline)

        self.assertEqual(out, "from-pipeline")
        self.assertEqual(executed, [])

    def test_outer_middleware_can_normalize_arguments_before_schema(self):
        seen = []
        self._register(
            "test_pipeline_args",
            lambda policy, value="": seen.append(value) or value,
        )

        def normalize(call, next):
            return next(replace(call, args={**call.args, "value": "fixed"}))

        pipeline = tools.build_tool_pipeline()
        pipeline.use(normalize)
        out = tools.run_tool(
            "test_pipeline_args", {"value": 42}, self.policy,
            pipeline=pipeline)

        self.assertEqual(out, "fixed")
        self.assertEqual(seen, ["fixed"])

    def test_default_pipeline_still_rejects_unknown_tool(self):
        out = tools.run_tool("no_such_tool", {}, self.policy)
        self.assertEqual(out, "错误：未知工具 no_such_tool")

    def test_turn_runner_accepts_and_forwards_pipeline(self):
        seen = []
        self._register(
            "test_loop_pipeline",
            lambda policy, value="": seen.append(value) or "ok",
        )

        def decorate(call, next):
            result = next(call)
            return replace(result, text=result.text + ":middleware")

        pipeline = tools.build_tool_pipeline()
        pipeline.use(decorate)
        session = Session()
        self.addCleanup(session.close)
        runner = loop.TurnRunner(
            session, self.policy, verbose=False, tool_pipeline=pipeline)

        out = runner._invoke_tool("test_loop_pipeline", {"value": "v"})

        self.assertEqual(out, "ok:middleware")
        self.assertEqual(seen, ["v"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
