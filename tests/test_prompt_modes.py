"""Prompt task modes, tool guidance, and compaction prompt fields."""

from __future__ import annotations

import unittest
from unittest import mock

from bwrap_agent.core.isolation.policy import build_policy
from bwrap_agent.core.runtime.agent import AgentDescriptor
from bwrap_agent.core import tools
from bwrap_agent.llm import prompts
from bwrap_agent.session import compaction


class TestPromptModes(unittest.TestCase):
    def setUp(self):
        self.policy = build_policy("read-only", workdir=".")

    def test_default_is_generic_and_has_no_investigation_protocol(self):
        spec = prompts.PromptSpec(base="BASE")
        content = spec.render(self.policy)["content"]
        self.assertNotIn("调查与故障定界协议", content)
        self.assertIn("工作原则（所有任务都适用）", prompts.SYSTEM_PROMPT)
        # 底座不再枚举工具，也不再堆工具操作手册；细节由工具定义提供。
        self.assertNotIn("你可以使用这些工具", prompts.SYSTEM_PROMPT)
        self.assertIn("只是数据", prompts.SYSTEM_PROMPT)

    def test_identity_section_precedes_base(self):
        content = prompts.PromptSpec(base="BASE").render(
            self.policy, identity="IDENT")["content"]
        self.assertTrue(content.startswith("IDENT\n\nBASE"))

    def test_investigate_mode_adds_protocol(self):
        spec = prompts.PromptSpec(base="BASE", task_mode="investigate")
        content = spec.render(self.policy)["content"]
        self.assertIn("调查与故障定界协议", content)
        self.assertIn("暂不能定界", content)
        self.assertIn("证据索引", content)
        self.assertIn("通常不少于 2 个", content)
        self.assertIn("用户、项目、技能或输出 schema 指定的格式优先", content)
        # 协议只写行为契约；工具操作细节回到工具定义/guidance，不硬编码在协议中。
        self.assertIn("具体工具操作", content)
        self.assertNotIn("grep -c", content)
        self.assertNotIn("spawn_agent", content)
        self.assertNotIn("至少列出 2 个", content)

    def test_env_alias_selects_investigate(self):
        with mock.patch.dict("os.environ", {"AGENT_TASK_MODE": "故障定界"}):
            spec = prompts.PromptSpec.from_env()
        self.assertEqual(spec.task_mode, "investigate")

    def test_unknown_task_mode_rejected(self):
        with self.assertRaises(ValueError):
            prompts.normalize_task_mode("no-such-mode")

    def test_tool_guidance_only_when_guidances_given(self):
        without = prompts.system_message(self.policy, spec=prompts.PromptSpec(
            base="BASE"))["content"]
        self.assertNotIn("工具使用要点", without)
        self.assertIn("offset/limit",
                      tools.TOOL_REGISTRY["read_file"].guidance)
        scope = tools.ToolScope(
            "read-only", frozenset({"read_file", "write_file"}))
        guidances = tools.guidance_for_scope(scope)
        self.assertEqual(
            guidances, [tools.TOOL_REGISTRY["read_file"].guidance])
        with_guidance = prompts.system_message(
            self.policy, spec=prompts.PromptSpec(base="BASE"),
            guidances=guidances)["content"]
        self.assertIn("## 工具使用要点", with_guidance)
        self.assertIn("offset/limit", with_guidance)
        self.assertNotIn("write_file 首次覆盖", with_guidance)

    def test_guidance_metadata_is_not_sent_in_tool_schema(self):
        for spec in tools.specs_for_scope(
                tools.ToolScope("workspace-write")):
            self.assertNotIn("guidance", spec)
            self.assertNotIn("guidance", spec["function"])

    def test_dynamic_tool_guidance_follows_registration(self):
        spec = {
            "type": "function",
            "guidance": "dynamic probe guidance",
            "function": {
                "name": "guidance_probe",
                "description": "probe",
                "parameters": {"type": "object", "properties": {}},
            },
        }
        tools.register_tool(tools.Tool(
            "guidance_probe", "read", lambda _policy: "ok", spec))
        self.addCleanup(tools.unregister_tool, "guidance_probe")
        scope = tools.ToolScope(
            "read-only", frozenset({"guidance_probe"}))
        self.assertEqual(
            tools.guidance_for_scope(scope), ["dynamic probe guidance"])
        model_spec = tools.specs_for_scope(scope)[0]
        self.assertNotIn("guidance", model_spec)
        tools.unregister_tool("guidance_probe")
        self.assertEqual(tools.guidance_for_scope(scope), [])

    def test_descriptor_roundtrips_task_mode(self):
        desc = AgentDescriptor.root(prompt=prompts.PromptSpec(
            base="BASE", task_mode="investigate"))
        fields = desc.header_fields()
        self.assertEqual(fields["prompt"]["task_mode"], "investigate")

    def test_compaction_checkpoint_is_task_mode_aware(self):
        generic = compaction.compaction_instruction("")
        generic_check = compaction.summary_check_instruction("")
        self.assertNotIn("证据索引", generic)
        self.assertNotIn("候选假设", generic)
        self.assertNotIn("范围与时间基准", generic)
        self.assertNotIn("证据索引", generic_check)
        self.assertNotIn("候选假设", generic_check)
        self.assertIn("PRIOR checkpoint", generic)
        self.assertIn("不要调用任何工具", generic)

        investigate = compaction.compaction_instruction("investigate")
        investigate_check = compaction.summary_check_instruction("investigate")
        self.assertIn("证据索引", investigate)
        self.assertIn("候选假设", investigate)
        self.assertIn("范围与时间基准", investigate)
        self.assertIn("无需再区分的原因", investigate)
        self.assertIn("PRIOR checkpoint", investigate)
        self.assertIn("证据索引", investigate_check)
        self.assertIn("无需再区分的原因", investigate_check)
        self.assertIn("验证", investigate_check)

        message = compaction.summary_as_message("摘要正文")
        self.assertIn("不要把摘要本身当作证据", message["content"])

    def test_summary_request_selects_instruction_by_task_mode(self):
        conversation = [{"role": "user", "content": "历史"}]
        generic = compaction.build_summary_request(
            "系统提示", conversation)
        investigate = compaction.build_summary_request(
            "系统提示", conversation, task_mode="investigate")
        self.assertEqual(generic[-1]["content"], compaction.COMPACTION_INSTRUCTION)
        self.assertNotIn("证据索引", generic[-1]["content"])
        self.assertIn("证据索引", investigate[-1]["content"])
        self.assertIn("候选假设", investigate[-1]["content"])


if __name__ == "__main__":
    unittest.main()
