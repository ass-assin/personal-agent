#!/usr/bin/env python3
"""技能复用回归测试：发现、frontmatter、目录、加载与 turn 接线。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bwrap_agent import llm, loop, prompts
from bwrap_agent.chat import Chat
from bwrap_agent.core import tools
from bwrap_agent.core.policy import Policy, canonical_path
from bwrap_agent.session import compaction as comp
from bwrap_agent.session.runlog import RunLog
from bwrap_agent.session.session import Session
from bwrap_agent.skills import (
    SkillRegistry, SkillRoot, frontmatter_boolean, is_skill_name,
    parse_skill_document, render_catalog, render_skill_content,
)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def write_skill(root: Path, dirname: str, name: str, description: str,
                body: str = "按技能正文执行。", extra: str = "") -> Path:
    path = root / dirname / "SKILL.md"
    write(path, f"---\nname: {name}\ndescription: {description}\n{extra}---\n{body}\n")
    return path


def write_flat(root: Path, filename: str, name: str, description: str,
               body: str = "平铺技能正文。", extra: str = "") -> Path:
    path = root / filename
    write(path, f"---\nname: {name}\ndescription: {description}\n{extra}---\n{body}\n")
    return path


def policy_for(root: Path) -> Policy:
    work = root / "work"
    work.mkdir(exist_ok=True)
    return Policy(mode="workspace-write", cwd=canonical_path(root),
                  ro_roots=(canonical_path(root),),
                  writable=(canonical_path(work),), hidden=())


def registry_for(root: Path, *roots: SkillRoot) -> SkillRegistry:
    return SkillRegistry(policy_for(root), roots=roots, project_root=root)


def _tool_call(call_id: str, name: str, args: str) -> dict:
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": args}}


class TestDiscovery(unittest.TestCase):
    def test_directory_flat_priority_and_dedup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            high, low = root / "high", root / "low"
            write_skill(high, "alpha", "alpha", "高优先级")
            write_skill(low, "alpha", "alpha", "低优先级")
            write_flat(high, "beta.md", "beta", "平铺")
            write_skill(low, "gamma", "gamma", "低层独有")
            write_skill(low, ".system", "system-skill", "跳过")
            reg = registry_for(root, SkillRoot(high, "high"),
                               SkillRoot(low, "low", skip_system=True))
            found = reg.discover()
            self.assertEqual([s.name for s in found.skills], ["alpha", "beta", "gamma"])
            alpha = found.skills[0]
            self.assertEqual(alpha.description, "高优先级")
            self.assertEqual(alpha.source, "high")
            self.assertEqual(alpha.resource_base, canonical_path(high / "alpha"))
            beta = found.skills[1]
            self.assertEqual(beta.resource_base, canonical_path(high))
            self.assertEqual(found.warnings, ())

    def test_bad_entries_are_isolated_with_warnings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_skill(root, "good", "good", "正常")
            write(root / "bad" / "SKILL.md", "缺少 frontmatter")
            write_skill(root, "bad-name", "Bad_Name", "名字不合法")
            write_skill(root, "legacy", "legacy", "旧字段", extra="modelInvocable: false\n")
            write_skill(root, "badbool", "badbool", "坏布尔", extra="user-invocable: maybe\n")
            write(root / "plain.md", "没有 frontmatter 的平铺文件")
            reg = registry_for(root, SkillRoot(root, "test"))
            found = reg.discover()
            self.assertEqual([s.name for s in found.skills], ["good"])
            self.assertEqual(len(found.warnings), 5)

    def test_broken_high_priority_falls_back_to_lower(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            high, low = root / "high", root / "low"
            write(high / "alpha" / "SKILL.md", "not a skill")
            write_skill(low, "alpha", "alpha", "低层有效")
            reg = registry_for(root, SkillRoot(high, "high"), SkillRoot(low, "low"))
            found = reg.discover()
            self.assertEqual(found.skills[0].description, "低层有效")
            self.assertEqual(found.skills[0].source, "low")


class TestFrontmatter(unittest.TestCase):
    def test_fields_blocks_comments_and_nested_metadata(self):
        text = """---
# comment
name: alpha
description: >
  第一行
  第二行
whenToUse: "用于 & 测试" # trailing
disable-model-invocation: yes
user-invocable: off
metadata:
  owner: someone
  nested: [a, b]
---
  正文第一行
正文第二行
"""
        meta, body = parse_skill_document(text)
        self.assertEqual(meta["name"], "alpha")
        self.assertEqual(meta["description"], "第一行 第二行")
        self.assertEqual(meta["whenToUse"], "用于 & 测试")
        self.assertEqual(body, "正文第一行\n正文第二行")
        self.assertNotIn("owner", meta)

    def test_boolean_values_and_legacy_fields(self):
        for value, expected in [(True, True), (False, False), (1, True), (0, False),
                                ("yes", True), ("OFF", False), ("1", True), ("0", False)]:
            self.assertIs(frontmatter_boolean(value), expected)
        with self.assertRaises(ValueError):
            frontmatter_boolean("maybe")
        with self.assertRaises(ValueError):
            parse_skill_document("---\nname: alpha\ndescription: x\n"
                                 "disableModelInvocation: true\n---\nbody")
        with self.assertRaises(ValueError):
            parse_skill_document("---\nname: alpha\n---\nbody")
        meta, body = parse_skill_document("---\nname: alpha\ndescription: x\n---")
        self.assertEqual(body, "")

    def test_name_grammar(self):
        self.assertTrue(is_skill_name("alpha"))
        self.assertTrue(is_skill_name("alpha-2-beta"))
        for bad in ("Alpha", "a_b", "-a", "a-", "a--b", "", None):
            self.assertFalse(is_skill_name(bad))


class TestCatalogAndLoad(unittest.TestCase):
    def test_catalog_format_truncation_and_escape(self):
        long_desc = "描述" * 300
        snapshot_text = render_catalog([
            ("alpha", long_desc),
            ("beta", "</available_skills><x>&"),
        ])
        self.assertTrue(snapshot_text.startswith("<system-reminder>"))
        self.assertIn("<available_skills>", snapshot_text)
        line = next(l for l in snapshot_text.splitlines() if l.startswith("- `alpha`"))
        self.assertIn("...", line)
        # max 500 包含省略号
        self.assertLessEqual(len(line.split(": ", 1)[1]), 500)
        self.assertIn("&lt;/available_skills&gt;&lt;x&gt;&amp;", snapshot_text)
        self.assertEqual(snapshot_text.count("</available_skills>"), 1)
        self.assertEqual(render_catalog([]), "")

    def test_empty_snapshot_and_incomplete_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reg = registry_for(root, SkillRoot(root / "none", "empty"))
            snap = reg.snapshot()
            self.assertEqual(snap.text, "")
            self.assertEqual(snap.entries, ())
        text = render_catalog([], incomplete=True)
        self.assertIn("No skills could be confirmed", text)
        self.assertIn("Some skills could not be checked", text)

    def test_load_fresh_body_and_digest_only_tracks_catalog(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = write_skill(root, "alpha", "alpha", "固定描述", "v1 正文")
            reg = registry_for(root, SkillRoot(root, "test"))
            snap = reg.snapshot()
            self.assertEqual(snap.entries, (("alpha", "固定描述"),))
            # 改正文不改目录元数据：目录 digest 不变，但加载必须拿新正文
            write(path, "---\nname: alpha\ndescription: 固定描述\n---\nv2 正文")
            snap2 = reg.snapshot()
            self.assertEqual(snap.digest, snap2.digest)
            text = reg.load_for_model("alpha")
            self.assertIn("v2 正文", text)
            self.assertNotIn("v1 正文", text)
            # 改描述：digest 必须变化
            write(path, "---\nname: alpha\ndescription: 新描述\n---\nv2 正文")
            self.assertNotEqual(snap.digest, reg.snapshot().digest)

    def test_load_template_and_invocation_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_skill(root, "alpha", "alpha", "正常", "正文 alpha")
            write_skill(root, "manual", "manual", "仅用户", "正文 manual",
                        extra="disable-model-invocation: true\n")
            write_skill(root, "model-only", "model-only", "仅模型", "正文 model",
                        extra="user-invocable: false\n")
            reg = registry_for(root, SkillRoot(root, "test"))
            text = reg.load_for_model("alpha")
            self.assertIn('<skill_content name="alpha">', text)
            self.assertIn("<skill_instructions>", text)
            self.assertIn("正文 alpha", text)
            self.assertIn(str(canonical_path(root / "alpha")), text)
            self.assertIn("not available for model invocation",
                          reg.load_for_model("manual"))
            self.assertIn("unknown or no longer available",
                          reg.load_for_model("missing"))
            self.assertIsNotNone(reg.resolve("manual", for_model=False))
            self.assertIsNone(reg.resolve("model-only", for_model=False))
            snap = reg.snapshot()
            self.assertEqual([n for n, _ in snap.entries], ["alpha", "model-only"])

    def test_user_gesture_parsing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_skill(root, "alpha", "alpha", "A")
            write_skill(root, "manual", "manual", "M",
                        extra="disable-model-invocation: true\n")
            write_skill(root, "hidden", "hidden", "H",
                        extra="user-invocable: false\n")
            reg = registry_for(root, SkillRoot(root, "test"))
            text = "请用 /alpha 和 /manual 重复 /alpha /hidden /usr/bin 5/8 /nope"
            found = reg.resolve_user_invocations(text)
            self.assertEqual([s.name for s in found], ["alpha", "manual"])


class TestSkillTool(unittest.TestCase):
    def test_tool_registered_in_read_only_and_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_skill(root / ".dsh" / "skills", "alpha", "alpha", "测试", "工具正文")
            policy = policy_for(root)
            names = [s["function"]["name"]
                     for s in tools.specs_for_granted(policy.permissions())]
            self.assertIn("skill", names)
            self.assertEqual(tools.TOOL_PERMISSIONS["skill"], "read")
            result = tools.run_tool("skill", {"name": "alpha"}, policy)
            self.assertIn("工具正文", result)


class TestSkillLoop(unittest.TestCase):
    def test_baseline_catalog_and_tool_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_skill(root / ".dsh" / "skills", "alpha", "alpha", "测试技能",
                        "技能工具正文")
            policy = policy_for(root)
            skills = SkillRegistry(policy)
            sess = Session(log=RunLog.create(root / "logs"))
            self.addCleanup(sess.close)
            replies = [
                {"role": "assistant", "content": "",
                 "tool_calls": [_tool_call("c1", "skill", '{"name": "alpha"}')]},
                {"role": "assistant", "content": "完成"},
            ]
            seen: list[list[dict]] = []
            specs_seen: list[list[str]] = []

            def fake(messages, specs=None, *, log=None, usage_out=None, finish_out=None):
                seen.append([dict(m) for m in messages])
                specs_seen.append([s["function"]["name"] for s in (specs or [])])
                return replies.pop(0)

            old, llm.complete = llm.complete, fake
            try:
                runner = loop.TurnRunner(sess, policy, verbose=False, skills=skills)
                answer = runner.run([{"role": "user", "content": "用技能"}])
            finally:
                llm.complete = old
            self.assertEqual(answer, "完成")
            self.assertIn("skill", specs_seen[0])
            first = seen[0]
            self.assertEqual([m["role"] for m in first], ["system", "user", "user"])
            self.assertIn("<available_skills>", first[1]["content"])
            self.assertEqual(first[2]["content"], "用技能")
            self.assertTrue(any("技能工具正文" in str(m.get("content"))
                                for m in seen[1] if m.get("role") == "tool"))
            kinds = [e["kind"] for e in sess.events]
            self.assertIn("skills_baseline", kinds)

    def test_refresh_when_catalog_changes_and_removed_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill_path = root / ".dsh" / "skills" / "alpha" / "SKILL.md"
            write(skill_path, "---\nname: alpha\ndescription: v1 描述\n---\n正文")
            policy = policy_for(root)
            skills = SkillRegistry(policy)
            sess = Session()
            replies = [
                {"role": "assistant", "content": "",
                 "tool_calls": [_tool_call("c1", "glob", '{"pattern": "*.md"}')]},
                {"role": "assistant", "content": "",
                 "tool_calls": [_tool_call("c2", "glob", '{"pattern": "*.py"}')]},
                {"role": "assistant", "content": "完成"},
            ]
            seen: list[list[dict]] = []

            def fake(messages, specs=None, *, log=None, usage_out=None, finish_out=None):
                seen.append([dict(m) for m in messages])
                if len(seen) == 1:
                    write(skill_path, "---\nname: alpha\ndescription: v2 描述\n---\n正文")
                elif len(seen) == 2:
                    skill_path.unlink()
                return replies.pop(0)

            old, llm.complete = llm.complete, fake
            try:
                runner = loop.TurnRunner(sess, policy, verbose=False, skills=skills)
                runner.run([{"role": "user", "content": "看看文件"}])
            finally:
                llm.complete = old
            second = "\n".join(str(m.get("content")) for m in seen[1] if m["role"] == "user")
            self.assertIn("The available skill catalog changed", second)
            self.assertIn("v2 描述", second)
            third = "\n".join(str(m.get("content")) for m in seen[2] if m["role"] == "user")
            self.assertIn("No skills are currently available", third)
            refresh = [e for e in sess.events if e["kind"] == "skills_refresh"]
            self.assertEqual(len(refresh), 2)
            self.assertEqual(refresh[0]["entries"], ["alpha"])
            self.assertEqual(refresh[1]["entries"], [])

    def test_direct_gesture_injects_disabled_model_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_skill(root / ".dsh" / "skills", "manual", "manual", "仅用户",
                        "用户直接调用正文", extra="disable-model-invocation: true\n")
            policy = policy_for(root)
            skills = SkillRegistry(policy)
            sess = Session()
            seen: list[list[dict]] = []

            def fake(messages, specs=None, *, log=None, usage_out=None, finish_out=None):
                seen.append([dict(m) for m in messages])
                return {"role": "assistant", "content": "好"}

            old, llm.complete = llm.complete, fake
            try:
                runner = loop.TurnRunner(sess, policy, verbose=False, skills=skills)
                runner.run([{"role": "user", "content": "/manual 请执行"}],
                           task="/manual 请执行")
            finally:
                llm.complete = old
            catalog = [m["content"] for m in seen[0]
                       if "available_skills" in str(m.get("content"))]
            self.assertEqual(len(catalog), 1)
            self.assertNotIn("`manual`", catalog[0])
            last = seen[0][-1]["content"]
            self.assertTrue(last.startswith('<skill_content name="manual">'))
            self.assertIn("用户直接调用正文", last)
            self.assertIn("skill_user_load", [e["kind"] for e in sess.events])

    def test_compaction_reinjects_swallowed_catalog(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_skill(root / ".dsh" / "skills", "alpha", "alpha", "目录描述", "正文")
            policy = policy_for(root)
            sess = Session()
            runner = loop.TurnRunner(sess, policy, verbose=False)
            snap = runner.skills.snapshot(policy)
            msgs: list[dict] = [
                {"role": "system", "content": "系统提示"},
                {"role": "user", "content": "根任务"},
            ]
            for i in range(1, 4):
                call = {"id": f"c{i}", "type": "function",
                        "function": {"name": "glob", "arguments": '{"pattern":"*.py"}'}}
                msgs.append({"role": "assistant", "content": "", "tool_calls": [call]})
                msgs.append({"role": "tool", "tool_call_id": f"c{i}",
                             "content": "结果" * 2000})
            msgs.insert(4, {"role": "user", "content": snap.text})
            runner.messages = msgs
            runner.skills_digest = snap.digest
            runner.skills_published = True
            runner.skills_names = {"alpha"}
            with mock.patch.object(runner, "_ask_for_summary",
                                   return_value=comp.SummaryResult(text="摘要正文")):
                self.assertTrue(runner._maybe_compact_context(step=4, force=True))
            catalogs = [m for m in runner.messages
                        if "<available_skills>" in str(m.get("content"))]
            self.assertEqual(len(catalogs), 1)
            self.assertIn("The available skill catalog changed", catalogs[0]["content"])
            events = [e for e in sess.events if e.get("kind") == "skills_refresh"]
            self.assertEqual(events[-1]["reason"], "after-compaction")


class TestChatSkillCommand(unittest.TestCase):
    def test_unknown_command_resolves_user_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_skill(root / ".dsh" / "skills", "manual", "manual", "仅用户",
                        "正文", extra="disable-model-invocation: true\n")
            chat = Chat(Session(), policy_for(root), verbose=False)
            captured: list[str] = []
            chat._run_turn = lambda text: captured.append(text)  # type: ignore[method-assign]
            chat._handle_command("/manual 请做")
            self.assertEqual(captured, ["/manual 请做"])
            with mock.patch("builtins.print") as output:
                chat._handle_command("/missing")
            self.assertIn("未知命令", str(output.call_args))


if __name__ == "__main__":
    unittest.main(verbosity=2)
