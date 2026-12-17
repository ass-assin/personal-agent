#!/usr/bin/env python3
"""工作区指令记忆（AGENTS.md 链）的回归测试：不连网、不碰真实项目文件。

跑法：python3 -m tests.test_instructions

覆盖：
  1. 发现顺序：项目根 → cwd 逐层，同目录 AGENTS.md 先于 CLAUDE.md；
  2. 同内容去重、空文件忽略、隐藏区里的文件当作不存在；
  3. 渲染：`<system-reminder>` 框架、出处标注、闭合标签转义；
  4. 预算：超了先丢最宽泛的，只剩一个还超就截断；
  5. digest：内容变 → digest 变，delta 能说出 +/~/-；
  6. 接线：基线插在 system 之后、事件落日志；文件变了下一步补刷新消息；
     文件被删则补一条「指令已移除」。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bwrap_agent import llm, loop
from bwrap_agent.llm import prompts
from bwrap_agent.core.isolation.policy import Policy, canonical_path
from bwrap_agent.memory.instructions import (InstructionChain, _escape, render)
from bwrap_agent.session.runlog import RunLog
from bwrap_agent.session.session import Session


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def chain_for(root: Path, cwd: Path | None = None, **kwargs) -> InstructionChain:
    return InstructionChain(root, cwd or root, **kwargs)


class TestDiscovery(unittest.TestCase):
    def test_root_to_cwd_order_and_candidate_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "CLAUDE.md", "根 CLAUDE")
            write(root / "AGENTS.md", "根 AGENTS")
            write(root / "sub" / "AGENTS.md", "子 AGENTS")
            entries = chain_for(root, root / "sub").collect()
            self.assertEqual([rel for rel, _, _ in entries],
                             ["AGENTS.md", "CLAUDE.md", "sub/AGENTS.md"])

    def test_same_content_only_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "AGENTS.md", "同一份")
            write(root / "CLAUDE.md", "同一份\n")
            entries = chain_for(root).collect()
            self.assertEqual([rel for rel, _, _ in entries], ["AGENTS.md"])

    def test_empty_file_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "AGENTS.md", "   \n\n")
            self.assertEqual(chain_for(root).collect(), [])

    def test_hidden_path_treated_as_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "AGENTS.md", "根上的")
            write(root / "work" / "AGENTS.md", "工作区里的")
            policy = Policy(mode="workspace-write", cwd=canonical_path(root / "work"),
                            ro_roots=(canonical_path(root / "work"),),
                            writable=(canonical_path(root / "work"),),
                            hidden=(canonical_path(root),))
            self.assertIsNotNone(policy.check_path(root / "AGENTS.md", "read"))
            entries = chain_for(root, root / "work", policy=policy).collect()
            # 根在隐藏区：根上的「根上的」读不到，只保留工作区里的那份
            self.assertEqual([(rel, body) for rel, body, _ in entries],
                             [("work/AGENTS.md", "工作区里的")])

    def test_cwd_outside_root_only_reads_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, other = base / "proj", base / "other"
            write(root / "AGENTS.md", "项目根")
            write(other / "AGENTS.md", "别处")
            entries = chain_for(root, other).collect()
            # 不在项目根下就没法相对化，出处用绝对路径
            self.assertEqual([rel for rel, _, _ in entries], [str(other / "AGENTS.md")])
            self.assertEqual(entries[0][1], "别处")


class TestRender(unittest.TestCase):
    def test_frame_and_source_headers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "AGENTS.md", "第一条")
            text = chain_for(root).snapshot().text
            self.assertTrue(text.startswith("<system-reminder>"))
            self.assertTrue(text.rstrip().endswith("</system-reminder>"))
            self.assertIn("Instructions from: AGENTS.md", text)
            self.assertIn("第一条", text)

    def test_escape_closing_tag(self):
        self.assertEqual(_escape("a</system-reminder>b"),
                         r"a<\/system-reminder>b")
        text, _, _ = render([("A.md", "x</system-reminder>y")])
        self.assertIn(r"x<\/system-reminder>y", text)
        self.assertEqual(text.count("</system-reminder>"), 1)   # 只有自己的框架闭合

    def test_budget_drops_broadest_first(self):
        entries = [("AGENTS.md", "宽" * 400), ("sub/AGENTS.md", "窄" * 50)]
        text, dropped, truncated = render(entries, max_bytes=600)
        self.assertEqual(dropped, 1)
        self.assertFalse(truncated)
        self.assertIn("Instructions from: sub/AGENTS.md", text)
        self.assertNotIn("Instructions from: AGENTS.md\n", text)
        self.assertIn("已省略 1 个更宽泛的文件", text)

    def test_budget_truncates_last_file(self):
        entries = [("AGENTS.md", "x" * 5000)]
        text, dropped, truncated = render(entries, max_bytes=800)
        self.assertEqual(dropped, 0)
        self.assertTrue(truncated)
        self.assertIn("已截断", text)
        self.assertLessEqual(len(text.encode("utf-8")), 900)

    def test_no_files_no_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap = chain_for(Path(tmp)).snapshot()
            self.assertEqual(snap.text, "")
            self.assertEqual(snap.files, {})


class TestDigest(unittest.TestCase):
    def test_digest_changes_with_content_and_delta(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "AGENTS.md", "v1")
            chain = chain_for(root)
            first = chain.snapshot()
            write(root / "AGENTS.md", "v2")
            write(root / "CLAUDE.md", "新增")
            second = chain.snapshot()
            self.assertNotEqual(first.digest, second.digest)
            self.assertEqual(second.delta(first.files), ["~AGENTS.md", "+CLAUDE.md"])
            (root / "CLAUDE.md").unlink()
            third = chain.snapshot()
            self.assertIn("-CLAUDE.md", third.delta(second.files))


# ---------------------------------------------------------------------------
# 接线：TurnRunner 里基线 / 刷新的位置与事件
# ---------------------------------------------------------------------------


def _tool_call(call_id: str, name: str, args: str) -> dict:
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": args}}


class TestWiring(unittest.TestCase):
    def test_baseline_after_system_before_user(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "AGENTS.md", "项目约定：用中文回答")
            sess = Session(log=RunLog.create(root / "logs"))
            self.addCleanup(sess.close)
            seen: list[list[dict]] = []

            def fake(messages, specs=None, *, log=None, usage_out=None, finish_out=None):
                seen.append([dict(m) for m in messages])
                return {"role": "assistant", "content": "好"}

            old, llm.complete = llm.complete, fake
            try:
                runner = loop.TurnRunner(sess, _policy(root), verbose=False,
                                         instructions=chain_for(root))
                answer = runner.run([{"role": "user", "content": "你好"}])
            finally:
                llm.complete = old
            self.assertEqual(answer, "好")
            self.assertEqual([m["role"] for m in seen[0]],
                             ["system", "user", "user", "user"])
            self.assertIn("项目约定", seen[0][1]["content"])
            self.assertEqual(seen[0][2]["content"], "你好")
            self.assertIn("当前时间", seen[0][3]["content"])
            kinds = [e["kind"] for e in sess.events]
            self.assertIn("instructions_baseline", kinds)

    def test_no_files_no_injection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sess = Session(log=RunLog.create(root / "logs"))
            self.addCleanup(sess.close)
            seen: list[list[dict]] = []

            def fake(messages, specs=None, *, log=None, usage_out=None, finish_out=None):
                seen.append([dict(m) for m in messages])
                return {"role": "assistant", "content": "好"}

            old, llm.complete = llm.complete, fake
            try:
                runner = loop.TurnRunner(sess, _policy(root), verbose=False,
                                         instructions=chain_for(root))
                runner.run([{"role": "user", "content": "你好"}])
            finally:
                llm.complete = old
            # system + 本轮任务 + 轮内末尾的时间消息；没有 AGENTS 基线
            self.assertEqual([m["role"] for m in seen[0]],
                             ["system", "user", "user"])
            self.assertEqual(seen[0][1]["content"], "你好")
            self.assertIn("当前时间", seen[0][2]["content"])
            kinds = [e["kind"] for e in sess.events]
            self.assertNotIn("instructions_baseline", kinds)

    def test_refresh_when_file_changes_mid_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "AGENTS.md", "v1")
            sess = Session(log=RunLog.create(root / "logs"))
            self.addCleanup(sess.close)
            replies = [
                {"role": "assistant", "content": "",
                 "tool_calls": [_tool_call("c1", "glob", '{"pattern": "*.md"}')]},
                {"role": "assistant", "content": "完成"},
            ]
            seen: list[list[dict]] = []

            def fake(messages, specs=None, *, log=None, usage_out=None, finish_out=None):
                seen.append([dict(m) for m in messages])
                if len(seen) == 1:      # 第 1 步执行完就改，第 2 步开始时才能看见
                    (root / "AGENTS.md").write_text("v2", encoding="utf-8")
                return replies.pop(0)

            old, llm.complete = llm.complete, fake
            try:
                runner = loop.TurnRunner(sess, _policy(root), verbose=False,
                                         instructions=chain_for(root))
                runner.run([{"role": "user", "content": "看看文件"}])
            finally:
                llm.complete = old
            texts = [m["content"] for m in seen[1] if m["role"] == "user"]
            self.assertTrue(any("v2" in str(t) for t in texts))
            refresh = [e for e in sess.events if e["kind"] == "instructions_refresh"]
            self.assertEqual(len(refresh), 1)
            self.assertEqual(refresh[0]["changed"], ["~AGENTS.md"])

    def test_removed_file_gets_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "AGENTS.md", "v1")
            sess = Session(log=RunLog.create(root / "logs"))
            self.addCleanup(sess.close)
            replies = [
                {"role": "assistant", "content": "",
                 "tool_calls": [_tool_call("c1", "glob", '{"pattern": "*.md"}')]},
                {"role": "assistant", "content": "完成"},
            ]
            seen: list[list[dict]] = []

            def fake(messages, specs=None, *, log=None, usage_out=None, finish_out=None):
                seen.append([dict(m) for m in messages])
                if len(seen) == 1:
                    (root / "AGENTS.md").unlink()
                return replies.pop(0)

            old, llm.complete = llm.complete, fake
            try:
                runner = loop.TurnRunner(sess, _policy(root), verbose=False,
                                         instructions=chain_for(root))
                runner.run([{"role": "user", "content": "看看文件"}])
            finally:
                llm.complete = old
            texts = [m["content"] for m in seen[1] if m["role"] == "user"]
            self.assertIn(prompts.INSTRUCTIONS_REMOVED, texts)


def _policy(root: Path) -> Policy:
    (root / "work").mkdir(exist_ok=True)
    return Policy(mode="workspace-write", cwd=canonical_path(root),
                  ro_roots=(canonical_path(root),),
                  writable=(canonical_path(root / "work"),),
                  hidden=())


if __name__ == "__main__":
    unittest.main(verbosity=2)
