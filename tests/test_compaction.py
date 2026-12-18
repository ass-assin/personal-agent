"""compaction 的离线回归：预算估算、折叠边界、render 回放、agent 触发。"""

from __future__ import annotations

import json
import os
import unittest
from unittest import mock

from bwrap_agent import llm, loop
from bwrap_agent.llm import prompts
from bwrap_agent.core import tools
from bwrap_agent.session import compaction as comp
from bwrap_agent.session import session


def _msgs_steps(n_steps: int, result_chars: int = 40) -> list[dict]:
    """[system, task, (assistant tool_calls, tool result)×n]。"""
    msgs: list[dict] = [
        {"role": "system", "content": "系统提示"},
        {"role": "user", "content": "根任务"},
    ]
    for i in range(1, n_steps + 1):
        call = {"id": f"c{i}", "type": "function",
                "function": {"name": "glob", "arguments": '{"pattern":"*.py"}'}}
        msgs.append({"role": "assistant", "content": "", "tool_calls": [call]})
        msgs.append({"role": "tool", "tool_call_id": f"c{i}",
                     "content": "结果" * (result_chars // 2)})
    return msgs


class TestEstimate(unittest.TestCase):
    def test_estimate_text(self):
        self.assertGreater(comp.estimate_text("hello world"), 0)
        zh = comp.estimate_text("你好世界，上下文压缩")
        self.assertTrue(0.4 <= zh / len("你好世界，上下文压缩") <= 1.8)

    def test_budget_calibrates_with_usage(self):
        b = comp.Budget(window=1000)
        msgs = _msgs_steps(2)
        raw = b.estimate_raw(msgs)
        self.assertGreaterEqual(b.estimate_context(msgs), raw)
        b.observe_usage(raw * 2, msgs)
        self.assertAlmostEqual(b.factor, 1.3, places=3)   # 0.7*1 + 0.3*2
        self.assertGreater(b.estimate_context(msgs), raw)
        # 离谱的 usage 被夹在 [0.4, 2.5]
        b2 = comp.Budget(window=1000)
        b2.observe_usage(raw * 100, msgs)
        self.assertLessEqual(b2.factor, 2.5 * 0.3 + 1 * 0.7 + 1e-9)

    def test_budget_windows(self):
        b = comp.Budget(window=200_000)
        self.assertEqual(b.high, 140_000)
        self.assertEqual(b.low, 90_000)
        self.assertEqual(b.min_reclaim, 16_000)

    def test_gate_follows_window(self):
        # 字符预筛跟着窗口走：W=200k → 100k 字符，W=1500 → 750 字符
        self.assertEqual(comp.Budget(window=200_000).gate_chars, 100_000)
        self.assertEqual(comp.Budget(window=1_500).gate_chars, 750)
        # 不变量：按最坏 1.3 token/字符折算，chars < gate 时到不了触发水位
        b = comp.Budget(window=200_000)
        self.assertLessEqual(b.gate_chars * 1.3, b.high)

    def test_gate_env_override(self):
        old = dict(os.environ)
        try:
            os.environ["AGENT_CONTEXT_WINDOW"] = "1500"
            os.environ["AGENT_COMPACTION_CHAR_GATE"] = "500"
            self.assertEqual(comp.Budget.from_env().gate_chars, 500)
            os.environ.pop("AGENT_COMPACTION_CHAR_GATE")
            self.assertEqual(comp.Budget.from_env().gate_chars, 750)  # 0.5 * window
            os.environ["AGENT_COMPACTION_CHAR_GATE"] = "abc"          # 非法值 → 退回推导
            self.assertEqual(comp.Budget.from_env().gate_chars, 750)
        finally:
            os.environ.clear()
            os.environ.update(old)

    def test_estimate_uses_usage_anchor(self):
        b = comp.Budget(window=100_000)
        msgs = _msgs_steps(3)
        raw = b.estimate_raw(msgs)
        b.observe_usage(int(raw * 1.2), msgs)          # 真实 usage 比 tiktoken 高 20%
        self.assertTrue(b.has_anchor)
        self.assertEqual(b.estimate_context(msgs), int(raw * 1.2))
        # 锚点之后只估增量：新增的那条消息按 tiktoken 计，不再整体乘因子
        grown = msgs + [{"role": "tool", "tool_call_id": "c9", "content": "新结果" * 100}]
        delta = b.estimate_raw(grown) - raw
        self.assertEqual(b.estimate_context(grown), int(raw * 1.2) + delta)
        # 子区间不走锚点（前缀假设对它不成立）
        self.assertEqual(b.estimate_subrange(grown), int(b.estimate_raw(grown) * b.factor))

    def test_fold_invalidates_anchor(self):
        b = comp.Budget(window=100_000)
        msgs = _msgs_steps(2)
        raw = b.estimate_raw(msgs)
        b.observe_usage(raw * 2, msgs)
        b.clear_anchor()
        self.assertFalse(b.has_anchor)
        self.assertEqual(b.estimate_context(msgs), max(1, int(raw * b.factor)))

    def test_restore_anchor_from_events(self):
        s = session.Session()
        s.turn_start("根任务", mode="read-only")
        s.event("budget/observed", step=1, tokens=5_300, est_raw=4_000, factor=1.325)
        b = comp.Budget(window=100_000)
        self.assertTrue(b.restore_anchor(s.events))
        self.assertEqual((b.anchor_tokens, b.anchor_raw), (5_300, 4_000))
        self.assertAlmostEqual(b.factor, 1.325)
        # 旧日志（没有 budget/observed）保持改造前的行为
        self.assertFalse(comp.Budget(window=100_000).restore_anchor([]))
        self.assertFalse(b.restore_anchor([{"kind": "llm_response",
                                     "usage": {"prompt_tokens": 700}}]))


class TestPlanFold(unittest.TestCase):
    def setUp(self):
        os.environ.setdefault("AGENT_CONTEXT_WINDOW", "200000")
        self.budget = comp.Budget(window=200_000)

    def test_keeps_last_steps_and_pairs(self):
        msgs = _msgs_steps(6, result_chars=4000)
        plan = comp.plan_compaction(msgs, self.budget, min_reclaim=100)
        self.assertIsNotNone(plan)
        # 保留最后 3 个 step：fold_to 应是第 4 个 assistant 的下标 8
        self.assertEqual(plan["fold_to"], 8)
        self.assertEqual(plan["dropped"], 6)
        self.assertEqual(msgs[plan["fold_to"]]["role"], "assistant")
        self.assertEqual(msgs[plan["fold_to"] - 1]["role"], "tool")
        # 前缀里每组 tool_calls 都有配对的 tool 结果
        prefix = msgs[2:plan["fold_to"]]
        ids = [c["id"] for m in prefix if m.get("tool_calls") for c in m["tool_calls"]]
        self.assertEqual(ids, [f"c{i}" for i in range(1, 4)])

    def test_retain_quota_can_fold_more_than_three_steps(self):
        # 尾部保留量改成「窗口 16%」后：配额大的时候仍折到只剩 3 步，
        # 配额小的时候允许折得更深（keep_steps 只是下限）。
        msgs = _msgs_steps(6, result_chars=4000)
        wide = comp.Budget(window=200_000)
        self.assertGreater(wide.retain_tokens, 3000)
        wide_plan = comp.plan_compaction(msgs, wide, min_reclaim=100)
        self.assertIsNotNone(wide_plan)
        self.assertEqual(wide_plan["fold_to"], 8)        # 配额远大于尾部 → 只留 3 步
        self.assertEqual(wide_plan["retain_tokens"], wide.retain_tokens)
        tight = comp.Budget(window=20_000)
        self.assertLess(tight.retain_tokens, wide.retain_tokens)
        tight_plan = comp.plan_compaction(msgs, tight, keep_steps=1, min_reclaim=100)
        self.assertIsNotNone(tight_plan)
        self.assertGreater(tight_plan["dropped"], wide_plan["dropped"])
        self.assertEqual(msgs[tight_plan["fold_to"]]["role"], "assistant")
        self.assertEqual(msgs[tight_plan["fold_to"] - 1]["role"], "tool")

    def test_head_baselines_are_never_folded(self):
        # 有 AGENTS.md 与长期记忆时，固定开头必须保留：折叠从「第一条带 tool_calls 的
        # assistant」开始，任务与两条基线都不进摘要。
        msgs = _msgs_steps(6, result_chars=4000)
        instr = {"role": "user",
                 "content": "<system-reminder>\nInstructions from: AGENTS.md\n约定\n</system-reminder>"}
        mem = {"role": "user",
               "content": "<system-reminder>\nmemory/MEMORY.md\n- 一条笔记\n</system-reminder>"}
        msgs = [msgs[0], instr, mem, *msgs[1:]]
        plan = comp.plan_compaction(msgs, self.budget, min_reclaim=100)
        self.assertIsNotNone(plan)
        self.assertEqual(plan["fold_from"], 4)          # system/指令/记忆/任务之后
        self.assertEqual(plan["history_offset"], 3)     # render 坐标偏移 = 1 + 基线数
        self.assertEqual(plan["dropped"], plan["fold_to"] - 4)
        self.assertEqual(msgs[plan["fold_from"]]["role"], "assistant")
        self.assertEqual(plan["fold_from"] - plan["history_offset"], 1)   # render 里第 1 条 assistant
        folded = comp.apply_compaction(msgs, plan, "[摘要]")
        self.assertEqual(folded[:4], [msgs[0], instr, mem, msgs[3]])

    def test_too_few_steps(self):
        self.assertIsNone(comp.plan_compaction(_msgs_steps(3), self.budget, min_reclaim=1))

    def test_summary_cost_can_block_fold(self):
        # 前缀太小，扣掉「摘要预留 800 tokens」后净回收为负 → 不折
        self.assertIsNone(comp.plan_compaction(_msgs_steps(6), self.budget, min_reclaim=0))
        # 同样的边界，前缀够大就允许
        plan = comp.plan_compaction(_msgs_steps(6, result_chars=4000), self.budget,
                              min_reclaim=0)
        self.assertIsNotNone(plan)
        self.assertGreater(plan["reclaim"], 0)

    def test_min_reclaim_blocks_tiny_fold(self):
        budget = comp.Budget(window=10_000_000)     # 8% = 800K tokens
        self.assertIsNone(comp.plan_compaction(_msgs_steps(6), budget))


class TestRenderReplay(unittest.TestCase):
    def _turn_events(self, n_steps=5):
        s = session.Session()
        s.turn_start("根任务", mode="read-only", max_steps=12)
        for i in range(1, n_steps + 1):
            s.step_start(i, n_messages=2 * i)
            call = {"id": f"c{i}", "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"a.txt"}'}}
            s.assistant({"role": "assistant", "content": "",
                         "tool_calls": [call]}, step=i)
            s.tool_call(f"c{i}", "read_file", step=i, subject="a.txt", args_chars=18)
            s.tool_result(f"c{i}", "read_file", f"内容{i}", step=i, ok=True)
            s.step_end(i, outcome="completed", tool_calls=1, tool_results=1,
                       n_messages=2 * i)
            if i == 2:
                s.compaction(at_step=3, dropped=4,
                             summary="[上下文压缩摘要]\n旧步骤摘要",
                             before_tokens=9000, after_tokens=3000,
                             source="usage", keep_steps=3,
                             start_index=1, end_index=4)
        s.turn_end("aborted", steps=n_steps)
        return s.events

    def test_render_folds_prefix(self):
        events = self._turn_events()
        msgs = session.render(events)
        self.assertEqual(msgs[0], {"role": "user", "content": "根任务"})
        self.assertEqual(msgs[1]["role"], "user")
        self.assertTrue(msgs[1]["content"].startswith("[上下文压缩摘要]"))
        # 折叠后第 2 组之后的事件还在；tool 配对完整
        pending = set()
        for m in msgs:
            for call in m.get("tool_calls") or []:
                pending.add(call["id"])
            if m.get("role") == "tool":
                pending.discard(m["tool_call_id"])
        self.assertEqual(pending, set())

    def test_two_sequential_folds(self):
        s = session.Session()
        s.turn_start("任务", mode="read-only", max_steps=12)
        for i in range(1, 5):
            s.step_start(i, n_messages=0)
            s.assistant({"role": "assistant", "content": "", "tool_calls": [
                {"id": f"c{i}", "type": "function",
                 "function": {"name": "glob", "arguments": "{}"}}]}, step=i)
            s.tool_result(f"c{i}", "glob", f"r{i}", step=i, ok=True)
            s.step_end(i, outcome="completed", tool_calls=1, tool_results=1,
                       n_messages=2 * i)
            if i == 3:
                s.compaction(at_step=4, dropped=6, summary="[S1] 第一段",
                             before_tokens=1, after_tokens=1, source="usage",
                             start_index=1, end_index=6)
            if i == 4:
                s.compaction(at_step=5, dropped=1, summary="[S2] 第二段",
                             before_tokens=1, after_tokens=1, source="usage",
                             start_index=1, end_index=1)
        s.turn_end("completed", steps=4)
        msgs = session.render(s.events)
        contents = [m.get("content") or "" for m in msgs]
        self.assertIn("[S2] 第二段", contents)
        self.assertNotIn("[S1] 第一段", contents)     # 第二次折叠把第一段也折了
        self.assertNotIn("r1", contents)              # 最早的 step 已被丢弃

    def test_explicit_range_render(self):
        # start_index/end_index 显式给出时，render 按区间回放（等价于 dropped）
        s = session.Session()
        s.turn_start("任务", mode="read-only", max_steps=12)
        for i in range(1, 4):
            s.step_start(i, n_messages=0)
            s.assistant({"role": "assistant", "content": "", "tool_calls": [
                {"id": f"c{i}", "type": "function",
                 "function": {"name": "glob", "arguments": "{}"}}]}, step=i)
            s.tool_result(f"c{i}", "glob", f"r{i}", step=i, ok=True)
            s.step_end(i, outcome="completed", tool_calls=1, tool_results=1,
                       n_messages=2 * i)
        s.compaction(at_step=3, dropped=2, summary="[R] 区间摘要",
                     before_tokens=100, after_tokens=50, source="estimate",
                     start_index=1, end_index=2)
        s.turn_end("aborted", steps=3)
        msgs = session.render(s.events)
        self.assertEqual(msgs[1]["content"], "[R] 区间摘要")
        # 折掉的是第一组 a1+t1；之后应直接是第 2 组
        self.assertEqual(msgs[2]["tool_calls"][0]["id"], "c2")
        self.assertEqual(msgs[3].get("tool_call_id"), "c2")

    def test_missing_range_is_error(self):
        # 旧日志已不兼容：compaction 缺 start_index/end_index 时 render 必须报错
        s = session.Session()
        s.turn_start("任务", mode="read-only", max_steps=4)
        s.step_start(1)
        s.assistant({"role": "assistant", "content": "答", "tool_calls": []}, step=1)
        s.step_end(1, outcome="completed")
        s.event("compaction", at_step=2, dropped=2, summary="[旧] 无区间",
                before_tokens=1, after_tokens=1, source="estimate")
        s.turn_end("aborted", steps=1)
        with self.assertRaises(ValueError):
            session.render(s.events)

    def test_invalid_and_out_of_bounds_range_are_errors(self):
        def events_with(start, end):
            s = session.Session()
            s.turn_start("任务", mode="read-only", max_steps=4)
            s.step_start(1)
            s.assistant({"role": "assistant", "content": "答", "tool_calls": []},
                        step=1)
            s.step_end(1, outcome="completed")
            s.event("compaction", at_step=2, dropped=1, summary="[S]",
                    before_tokens=1, after_tokens=1, source="estimate",
                    start_index=start, end_index=end)
            s.turn_end("aborted", steps=1)
            return s.events

        with self.assertRaisesRegex(ValueError, "区间非法"):
            session.render(events_with(-1, 0))
        with self.assertRaisesRegex(ValueError, "区间非法"):
            session.render(events_with(1, 0))
        with self.assertRaisesRegex(ValueError, "区间越界"):
            session.render(events_with(0, 99))

    def test_validate_ignores_compaction(self):
        events = self._turn_events()
        self.assertEqual(session.validate_events(events), [])


class TestToolResultPrune(unittest.TestCase):
    def test_config_validation(self):
        with self.assertRaises(ValueError):
            comp.ToolResultPruneConfig(threshold_chars=0)
        with self.assertRaises(ValueError):
            comp.ToolResultPruneConfig(head_chars=-1)
        with self.assertRaises(ValueError):
            comp.ToolResultPruneConfig(tail_chars=-1)
        with self.assertRaises(ValueError):
            comp.ToolResultPruneConfig(
                threshold_chars=100, head_chars=60, tail_chars=40)

    def test_config_from_env_and_fallback(self):
        old = dict(os.environ)
        try:
            os.environ["AGENT_PRUNE_THRESHOLD_CHARS"] = "100"
            os.environ["AGENT_PRUNE_HEAD_CHARS"] = "20"
            os.environ["AGENT_PRUNE_TAIL_CHARS"] = "10"
            cfg = comp.ToolResultPruneConfig.from_env()
            self.assertEqual((cfg.threshold_chars, cfg.head_chars,
                              cfg.tail_chars), (100, 20, 10))
            os.environ["AGENT_PRUNE_HEAD_CHARS"] = "abc"
            cfg = comp.ToolResultPruneConfig.from_env()
            # 非法 head 保留默认 4096，与 threshold=100 组合不成立 → 整份回退默认
            self.assertEqual(cfg, comp.ToolResultPruneConfig())
            os.environ["AGENT_PRUNE_HEAD_CHARS"] = "20"
            os.environ["AGENT_PRUNE_THRESHOLD_CHARS"] = "abc"
            cfg = comp.ToolResultPruneConfig.from_env()
            self.assertEqual((cfg.threshold_chars, cfg.head_chars,
                              cfg.tail_chars), (comp.PRUNE_THRESHOLD_CHARS, 20, 10))
            os.environ["AGENT_PRUNE_THRESHOLD_CHARS"] = "50"
            # head + marker + tail > threshold → 整份配置回退默认
            cfg = comp.ToolResultPruneConfig.from_env()
            self.assertEqual(cfg, comp.ToolResultPruneConfig())
        finally:
            os.environ.clear()
            os.environ.update(old)

    def test_prune_tool_content_boundaries(self):
        cfg = comp.ToolResultPruneConfig(
            threshold_chars=100, head_chars=40, tail_chars=20)
        self.assertIsNone(comp.prune_tool_content("x" * 100, cfg))
        out = comp.prune_tool_content("x" * 101, cfg)
        self.assertEqual(out, "x" * 40 + comp.PRUNE_MARKER + "x" * 20)
        self.assertLess(len(out), 101)
        # tail_chars=0 时不能因为 Python 的 [-0:] 把整段又拼回来
        cfg_no_tail = comp.ToolResultPruneConfig(
            threshold_chars=100, head_chars=40, tail_chars=0)
        out = comp.prune_tool_content("y" * 101, cfg_no_tail)
        self.assertEqual(out, "y" * 40 + comp.PRUNE_MARKER)
        self.assertEqual(out.count("y"), 40)
        # 长度按字符（不是字节）计算，中文也能正确裁剪
        cfg_unicode = comp.ToolResultPruneConfig(
            threshold_chars=50, head_chars=2, tail_chars=2)
        out = comp.prune_tool_content("中" * 51, cfg_unicode)
        self.assertEqual(out, "中" * 2 + comp.PRUNE_MARKER + "中" * 2)

    def test_surface_index_skips_system_and_ephemeral(self):
        msgs = [
            comp.ephemeral_message({"role": "system", "content": "sys"}),
            comp.ephemeral_user("instructions"),
            {"role": "user", "content": "task"},
            comp.ephemeral_user("todo"),
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "glob", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "r"},
        ]
        self.assertEqual(comp.surface_index(msgs, 2), 0)
        self.assertEqual(comp.surface_index(msgs, 4), 1)
        self.assertEqual(comp.surface_index(msgs, 5), 2)
        self.assertEqual(comp.surface_count(msgs), 3)
        with self.assertRaises(ValueError):
            comp.surface_index(msgs, -1)
        with self.assertRaises(ValueError):
            comp.surface_index(msgs, 7)

    def test_tool_pairing_balance_and_cuts(self):
        msgs = _msgs_steps(2)
        self.assertEqual(comp.tool_pairing_balance(msgs), 0)
        comp.require_tool_pairing_at(msgs, 4)  # system + task + 完整第 1 组
        with self.assertRaisesRegex(ValueError, "not tool-pairing balanced"):
            comp.require_tool_pairing_at(msgs, 3)  # 只包括 assistant 的 tool_call
        with self.assertRaisesRegex(ValueError, "not tool-pairing balanced"):
            comp.require_tool_pairing_at(msgs, 5)
        with self.assertRaisesRegex(ValueError, "out of range"):
            comp.require_tool_pairing_at(msgs, 99)
        corrupt = [{"role": "user", "content": "task"},
                   {"role": "tool", "tool_call_id": "c1", "content": "r"}]
        with self.assertRaisesRegex(ValueError, "has no matching tool-call"):
            comp.tool_pairing_balance(corrupt)


class TestRenderPruneAndPairing(unittest.TestCase):
    def _session_with_call(self, content="原始工具结果"):
        s = session.Session()
        s.turn_start("任务", mode="read-only", max_steps=12)
        s.step_start(1, n_messages=0)
        call = {"id": "c1", "type": "function",
                "function": {"name": "read_file", "arguments": '{"path":"a.txt"}'}}
        s.assistant({"role": "assistant", "content": "",
                     "tool_calls": [call]}, step=1)
        s.tool_call("c1", "read_file", step=1, subject="a.txt", args_chars=18)
        s.tool_result("c1", "read_file", content, step=1, ok=True)
        s.step_end(1, outcome="completed", tool_calls=1, tool_results=1,
                   n_messages=3)
        return s

    def test_prune_replay(self):
        s = self._session_with_call("原始内容" * 100)
        # surface: task=0, assistant=1, tool=2
        s.compaction_prune(at_step=2, tool_call_id="c1", content="裁剪后",
                           chars_before=400, chars_after=3,
                           start_index=2, end_index=2, shadowed_tokens=99)
        s.turn_end("completed", steps=1)
        msgs = session.render(s.events)
        self.assertEqual(msgs[2]["role"], "tool")
        self.assertEqual(msgs[2]["tool_call_id"], "c1")
        self.assertEqual(msgs[2]["content"], "裁剪后")
        self.assertEqual(session.validate_events(s.events), [])

    def test_invalid_prune_ranges_are_errors(self):
        def events_with(**fields):
            s = self._session_with_call()
            payload = dict(
                at_step=2, tool_call_id="c1", content="x",
                chars_before=10, chars_after=1,
                start_index=2, end_index=2, shadowed_tokens=1)
            payload.update(fields)
            s.compaction_prune(**payload)
            s.turn_end("completed", steps=1)
            return s.events

        with self.assertRaisesRegex(ValueError, "区间非法"):
            session.render(events_with(start_index=-1, end_index=-1))
        with self.assertRaisesRegex(ValueError, "区间非法"):
            session.render(events_with(start_index=2, end_index=3))
        with self.assertRaisesRegex(ValueError, "区间越界"):
            session.render(events_with(start_index=99, end_index=99))
        with self.assertRaisesRegex(ValueError, "目标不是 tool 消息"):
            session.render(events_with(start_index=1, end_index=1))
        with self.assertRaisesRegex(ValueError, "tool_call_id 不匹配"):
            session.render(events_with(tool_call_id="wrong"))
        with self.assertRaisesRegex(ValueError, "缺少 start_index/end_index"):
            events = events_with()
            for event in events:
                if event.get("kind") == "compaction/prune":
                    event.pop("start_index")
            session.render(events)

    def test_compaction_must_not_split_tool_pair(self):
        s = session.Session()
        s.turn_start("任务", mode="read-only", max_steps=12)
        for i in (1, 2):
            s.step_start(i)
            s.assistant({"role": "assistant", "content": "", "tool_calls": [
                {"id": f"c{i}", "type": "function",
                 "function": {"name": "glob", "arguments": "{}"}}]}, step=i)
            s.tool_result(f"c{i}", "glob", f"r{i}", step=i, ok=True)
            s.step_end(i, outcome="completed", tool_calls=1, tool_results=1,
                       n_messages=2 * i)
        # 只折掉 assistant（start=1,end=1），留下无主的 tool result
        s.compaction(at_step=3, dropped=1, summary="[S] 拆对",
                     before_tokens=1, after_tokens=1, source="estimate",
                     start_index=1, end_index=1)
        s.turn_end("aborted", steps=2)
        with self.assertRaisesRegex(ValueError, "tool-pairing balanced"):
            session.render(s.events)
        issues = session.validate_events(s.events)
        self.assertTrue(any(
            issue["severity"] == "error" and "render 校验失败" in issue["msg"]
            for issue in issues), issues)


class TestCompactionLifecycle(unittest.TestCase):
    def _session(self):
        s = session.Session()
        s.turn_start("任务", mode="read-only", max_steps=12)
        s.step_start(1)
        s.assistant({"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "glob", "arguments": "{}"}}]}, step=1)
        s.tool_result("c1", "glob", "r1", step=1, ok=True)
        s.step_end(1, outcome="completed", tool_calls=1, tool_results=1,
                   n_messages=3)
        return s

    def test_start_compaction_end_and_checkpoint(self):
        s = self._session()
        cid = session.new_compaction_id()
        s.compaction_start(compaction_id=cid, at_step=2, dropped=2)
        s.compaction(at_step=2, dropped=2, summary="[S] 摘要",
                     before_tokens=10, after_tokens=5, source="estimate",
                     start_index=1, end_index=2, compaction_id=cid)
        s.compaction_end(compaction_id=cid, at_step=2)
        s.turn_end("completed", steps=1)
        events = [e for e in s.events if e.get("kind") == "compaction"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["compaction_id"], cid)
        self.assertEqual(events[0]["checkpoint"],
                         {"kind": "compact-checkpoint", "compaction_id": cid})
        self.assertEqual(session.validate_events(s.events), [])
        self.assertEqual(session.render(s.events)[1]["content"], "[S] 摘要")

    def test_failed_attempt_has_start_end_without_compaction(self):
        s = self._session()
        cid = session.new_compaction_id()
        s.compaction_start(compaction_id=cid, at_step=2, dropped=2)
        s.compaction_end(compaction_id=cid, at_step=2,
                         error="summary-unavailable")
        s.turn_end("completed", steps=1)
        kinds = [e.get("kind") for e in s.events]
        self.assertIn("compaction/start", kinds)
        self.assertIn("compaction/end", kinds)
        self.assertNotIn("compaction", kinds)
        self.assertEqual(session.validate_events(s.events), [])

    def test_unclosed_or_unmatched_lifecycle_is_invalid(self):
        s = self._session()
        cid = session.new_compaction_id()
        s.compaction_start(compaction_id=cid, at_step=2, dropped=2)
        s.turn_end("completed", steps=1)
        issues = session.validate_events(s.events)
        self.assertTrue(any("未闭合" in i["msg"] for i in issues), issues)

        s2 = self._session()
        s2.compaction_end(compaction_id="cmp-missing", at_step=2)
        s2.turn_end("completed", steps=1)
        issues = session.validate_events(s2.events)
        self.assertTrue(any("没有对应的 start" in i["msg"] for i in issues),
                        issues)

        s3 = self._session()
        s3.compaction_end(compaction_id="", at_step=2)
        s3.turn_end("completed", steps=1)
        issues = session.validate_events(s3.events)
        self.assertTrue(any("缺少 compaction_id" in i["msg"] for i in issues),
                        issues)


class TestAgentIntegration(unittest.TestCase):
    def setUp(self):
        self._old = dict(os.environ)
        os.environ["AGENT_CONTEXT_WINDOW"] = "1500"
        os.environ["AGENT_COMPACTION_CHAR_GATE"] = "500"

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old)

    def _fake_chat(self, max_calls, overflow_at=None, summary_text=None):
        state = {"n": 0, "summaries": 0, "overflowed": False}

        def fake(messages, tool_specs=None, *, log=None, usage_out=None,
                 finish_out=None):
            if finish_out is not None:
                finish_out["reason"] = "stop"
            last = str((messages[-1] if messages else {}).get("content") or "")
            # 摘要请求靠**最后一条消息里的压缩指令**识别：摘要请求现在复用会话
            # 的 system 提示词（为了前缀缓存），系统提示词里没有「压缩器」字样了。
            if comp.COMPACTION_MARK in last:
                state["summaries"] += 1
                if usage_out is not None:
                    usage_out.update({"prompt_tokens": 900, "completion_tokens": 60})
                if summary_text is not None:
                    return {"role": "assistant", "content": summary_text}
                return {"role": "assistant", "content": f"第{state['summaries']}段摘要"}
            state["n"] += 1
            n = state["n"]
            if usage_out is not None:
                usage_out.update({"prompt_tokens": 600 + 100 * n,
                                  "completion_tokens": 20})
            if overflow_at and n == overflow_at and not state["overflowed"]:
                state["overflowed"] = True
                raise comp.ContextOverflowError("HTTP 400: maximum context length")
            if n >= max_calls:
                return {"role": "assistant", "content": "完成"}
            # 每次参数都不同：相同参数连续出现会被「无进展检测」判成原地打转
            return {"role": "assistant", "content": "继续", "tool_calls": [
                {"id": f"c{n}", "type": "function",
                 "function": {"name": "glob",
                              "arguments": json.dumps({"pattern": f"*.p{n}"})}}]}

        return fake, state

    def _run(self, fake, max_steps=8, tool_content="结果" * 800):
        sess = session.Session()
        with mock.patch.object(llm, "complete", side_effect=fake), \
             mock.patch.object(tools, "run_tool",
                               side_effect=lambda *a, **k: tool_content):
            answer = loop.run_turn("只跑测试", verbose=False,
                               turn_session=sess, max_steps=max_steps)
        return answer, sess

    def test_triggers_compaction_and_caps_per_turn(self):
        fake, state = self._fake_chat(max_calls=8)
        answer, sess = self._run(fake, tool_content="结果" * 2000)
        self.assertEqual(answer, "完成")
        kinds = [e.get("kind") for e in sess.events]
        self.assertGreaterEqual(kinds.count("compaction"), 1)
        self.assertLessEqual(kinds.count("compaction"), comp.MAX_PER_TURN)
        self.assertGreaterEqual(state["summaries"], 1)
        # 日志里折过之后仍能 render 回完整对话（最后一条是最终回答）
        rendered = session.render(sess.events)
        self.assertEqual(rendered[-1].get("content"), "完成")
        self.assertTrue(any((m.get("content") or "").startswith("[上下文压缩摘要]")
                            for m in rendered))
        comps = [e for e in sess.events if e.get("kind") == "compaction"]
        self.assertTrue(comps)
        for e in comps:
            self.assertIsInstance(e.get("start_index"), int)
            self.assertIsInstance(e.get("end_index"), int)
            self.assertEqual(e["end_index"] - e["start_index"] + 1,
                             e["dropped"])
        # 每次真实调用都留一条校准事件：--resume 靠它恢复锚点
        obs = [e for e in sess.events if e.get("kind") == "budget/observed"]
        self.assertTrue(obs)
        self.assertTrue(all(e["tokens"] > 0 and e["est_raw"] > 0 for e in obs))
        # est 是调用前的估算值（有锚点时 = 锚点 + 增量），四个数都要落下来
        self.assertTrue(all(e["est"] > 0 and e["factor"] > 0 for e in obs))
        self.assertEqual(session.validate_events(sess.events), [])

    def test_gate_derived_from_window_when_not_overridden(self):
        # 回归：W=1500 时 gate 必须跟着缩到 750，否则旧的 120k 常数让折叠永远不触发
        os.environ.pop("AGENT_COMPACTION_CHAR_GATE", None)
        fake, state = self._fake_chat(max_calls=8)
        answer, sess = self._run(fake, tool_content="结果" * 2000)
        self.assertEqual(answer, "完成")
        kinds = [e.get("kind") for e in sess.events]
        self.assertGreaterEqual(kinds.count("compaction"), 1)
        self.assertEqual(session.validate_events(sess.events), [])

    def test_runner_restores_anchor_for_resume(self):
        # --resume 冷启动：新 TurnRunner 必须从上一条 budget/observed 取回锚点
        fake, state = self._fake_chat(max_calls=3)
        _, sess = self._run(fake)
        last = [e for e in sess.events if e.get("kind") == "budget/observed"][-1]
        runner = loop.TurnRunner(sess, loop.build_policy("read-only"), verbose=False)
        self.assertTrue(runner.budget.has_anchor)
        self.assertEqual(runner.budget.anchor_tokens, last["tokens"])
        self.assertEqual(runner.budget.anchor_raw, last["est_raw"])

    def test_skips_fold_when_summary_outweighs(self):
        # 窗口很小、摘要内容比被折消息还长 → 应放弃折叠并记 compaction_skipped
        os.environ["AGENT_CONTEXT_WINDOW"] = "800"
        # 摘要比任何前缀都长：无论折哪一段都是负收益，必须一直走 skipped
        fake, state = self._fake_chat(max_calls=8, summary_text="摘" * 20000)
        answer, sess = self._run(fake, tool_content="结果" * 2000)
        self.assertEqual(answer, "完成")
        kinds = [e.get("kind") for e in sess.events]
        self.assertIn("compaction_skipped", kinds)
        self.assertNotIn("compaction", kinds)
        # 消息没有被摘要替换：render 里没有任何摘要消息
        rendered = session.render(sess.events)
        self.assertFalse(any((m.get("content") or "").startswith("[上下文压缩摘要]")
                             for m in rendered))
        self.assertEqual(session.validate_events(sess.events), [])

    def test_forced_compaction_on_overflow(self):
        fake, state = self._fake_chat(max_calls=8, overflow_at=5)
        answer, sess = self._run(fake)
        self.assertEqual(answer, "完成")
        kinds = [e.get("kind") for e in sess.events]
        self.assertIn("compaction_forced", kinds)
        self.assertGreaterEqual(kinds.count("compaction"), 1)
        rendered = session.render(sess.events)
        self.assertEqual(rendered[-1].get("content"), "完成")

    def test_compaction_records_summary_cost(self):
        # 摘要成本要落进事件：否则「折一次到底省了多少」永远只能靠估
        fake, state = self._fake_chat(max_calls=8)
        answer, sess = self._run(fake, tool_content="结果" * 2000)
        self.assertEqual(answer, "完成")
        comps = [e for e in sess.events if e.get("kind") == "compaction"]
        self.assertTrue(comps)
        for event in comps:
            self.assertEqual(event["summary_tokens"], 960)   # 900 + 60（fake 记账）
            self.assertFalse(event["forced"])
            self.assertEqual(event["keep_steps"], comp.KEEP_STEPS)

    def test_fold_that_swallows_todo_reinjects_it(self):
        # 折叠区间吞掉注入的清单后，digest 没变会让 _sync_todos 不再注入；
        # 提交后必须补一条当前清单，否则模型再也没有读清单的通道。
        sess = session.Session()
        runner = loop.TurnRunner(sess, loop.build_policy("read-only"), verbose=False)
        items = [{"content": "读代码", "status": "in_progress"},
                 {"content": "改 fence", "status": "pending"}]
        msgs = _msgs_steps(3, result_chars=4000)
        msgs.insert(4, {"role": "user",
                        "content": f"{prompts.TODO_HEADER}\n"
                                   f"{tools.render_todos(items)}"})
        runner.messages = msgs
        runner.todos = {"todos": items}
        runner.todos_digest = json.dumps(items, ensure_ascii=False, sort_keys=True)
        with mock.patch.object(runner, "_ask_for_summary",
                               return_value=comp.SummaryResult(text="摘要正文")):
            self.assertTrue(runner._maybe_compact_context(step=4, force=True))
        heads = [m for m in runner.messages
                 if str(m.get("content") or "").startswith(prompts.TODO_HEADER)]
        self.assertEqual(len(heads), 1)
        self.assertIn("读代码", heads[0]["content"])
        todos = [e for e in sess.events if e.get("kind") == "todo"]
        self.assertEqual(len(todos), 1)
        self.assertEqual(todos[0]["reason"], "after-compaction")
        self.assertEqual(todos[0]["step"], 4)

    def test_fold_without_todo_does_not_duplicate(self):
        # 反例：清单在折叠区间之外时不能再补一条，否则上下文里会有两份。
        sess = session.Session()
        runner = loop.TurnRunner(sess, loop.build_policy("read-only"), verbose=False)
        items = [{"content": "读代码", "status": "in_progress"}]
        msgs = _msgs_steps(3, result_chars=4000)
        msgs.append({"role": "user",
                     "content": f"{prompts.TODO_HEADER}\n"
                                f"{tools.render_todos(items)}"})
        runner.messages = msgs
        runner.todos = {"todos": items}
        runner.todos_digest = json.dumps(items, ensure_ascii=False, sort_keys=True)
        with mock.patch.object(runner, "_ask_for_summary",
                               return_value=comp.SummaryResult(text="摘要正文")):
            self.assertTrue(runner._maybe_compact_context(step=4, force=True))
        heads = [m for m in runner.messages
                 if str(m.get("content") or "").startswith(prompts.TODO_HEADER)]
        self.assertEqual(len(heads), 1)
        self.assertFalse([e for e in sess.events if e.get("kind") == "todo"])

    def test_summary_failure_does_not_commit(self):
        # 摘要生成失败时**不折叠**：宁可让上下文继续涨（交给溢出强折/报错收口），
        # 也不要用一句「摘要失败」把真实历史换掉。
        state = {"n": 0}

        def fake(messages, tool_specs=None, *, log=None, usage_out=None,
                 finish_out=None):
            last = str((messages[-1] if messages else {}).get("content") or "")
            if comp.COMPACTION_MARK in last:
                return {"role": "assistant", "content": "   "}   # 空摘要
            state["n"] += 1
            n = state["n"]
            if usage_out is not None:
                usage_out.update({"prompt_tokens": 600 + 100 * n,
                                  "completion_tokens": 20})
            if n >= 8:
                return {"role": "assistant", "content": "完成"}
            return {"role": "assistant", "content": "继续", "tool_calls": [
                {"id": f"c{n}", "type": "function",
                 "function": {"name": "glob",
                              "arguments": json.dumps({"pattern": f"*.s{n}"})}}]}

        answer, sess = self._run(fake, tool_content="结果" * 2000)
        self.assertEqual(answer, "完成")
        kinds = [e.get("kind") for e in sess.events]
        self.assertIn("compaction_failed", kinds)
        self.assertNotIn("compaction", kinds)
        rendered = session.render(sess.events)
        self.assertFalse(any((m.get("content") or "").startswith("[上下文压缩摘要]")
                             for m in rendered))
        self.assertEqual(session.validate_events(sess.events), [])

    def test_forced_compaction_is_capped_per_turn(self):
        # provider 一直报溢出：本轮只能强折一次，第二次就直接报错收口，
        # 不能「折一次 → 再试 → 再折」无限循环。
        # 窗口调大、字符闸门抬高：让这次只走「溢出强折」这条路，不掺预算触发。
        os.environ["AGENT_CONTEXT_WINDOW"] = "200000"
        os.environ["AGENT_COMPACTION_CHAR_GATE"] = "1000000"
        state = {"n": 0}

        def fake(messages, tool_specs=None, *, log=None, usage_out=None,
                 finish_out=None):
            last = str((messages[-1] if messages else {}).get("content") or "")
            if comp.COMPACTION_MARK in last:
                return {"role": "assistant", "content": "摘要"}
            state["n"] += 1
            n = state["n"]
            if usage_out is not None:
                usage_out.update({"prompt_tokens": 700, "completion_tokens": 30})
            if n <= 4:
                return {"role": "assistant", "content": "继续", "tool_calls": [
                    {"id": f"c{n}", "type": "function",
                     "function": {"name": "glob",
                                  "arguments": json.dumps({"pattern": f"*.q{n}"})}}]}
            raise comp.ContextOverflowError("HTTP 400: maximum context length")

        sess = session.Session()
        with mock.patch.object(llm, "complete", side_effect=fake), \
             mock.patch.object(tools, "run_tool",
                               side_effect=lambda *a, **k: "结果" * 3000):
            with self.assertRaises(RuntimeError) as ctx:
                loop.run_turn("只跑测试", verbose=False, turn_session=sess,
                              max_steps=8)
        self.assertIn("上下文仍然超限", str(ctx.exception))
        sess.turn_end("error", error=str(ctx.exception))   # cli 的收口动作
        kinds = [e.get("kind") for e in sess.events]
        self.assertEqual(kinds.count("compaction_forced"), 2)
        self.assertEqual(kinds.count("compaction"), 1)      # 只强折一次
        forced = [e for e in sess.events if e.get("kind") == "compaction_forced"]
        self.assertEqual(forced[0]["limit"], comp.MAX_FORCED_PER_TURN)
        self.assertEqual(forced[1]["attempt"], 2)
        self.assertEqual(sess.events[-1].get("reason"), "error")
        self.assertEqual(session.validate_events(sess.events), [])

    def test_prune_runs_and_replays(self):
        os.environ["AGENT_CONTEXT_WINDOW"] = "200000"
        os.environ["AGENT_COMPACTION_CHAR_GATE"] = "1000000"
        os.environ["AGENT_PRUNE_THRESHOLD_CHARS"] = "100"
        os.environ["AGENT_PRUNE_HEAD_CHARS"] = "20"
        os.environ["AGENT_PRUNE_TAIL_CHARS"] = "10"
        fake, _ = self._fake_chat(max_calls=4)
        answer, sess = self._run(fake, tool_content="abcdefghij" * 100)
        self.assertEqual(answer, "完成")
        kinds = [e.get("kind") for e in sess.events]
        self.assertGreaterEqual(kinds.count("compaction/prune"), 1)
        self.assertNotIn("compaction", kinds)
        rendered = session.render(sess.events)
        tool_messages = [m for m in rendered if m.get("role") == "tool"]
        self.assertTrue(tool_messages)
        self.assertTrue(all(comp.PRUNE_MARKER in str(m.get("content") or "")
                            for m in tool_messages))
        self.assertEqual(session.validate_events(sess.events), [])
        prunes = [e for e in sess.events
                  if e.get("kind") == "compaction/prune"]
        self.assertTrue(all(e["start_index"] == e["end_index"] for e in prunes))

    def test_prune_clears_budget_anchor(self):
        sess = session.Session()
        runner = loop.TurnRunner(sess, loop.build_policy("read-only"),
                                 verbose=False)
        big = "内容" * 100
        msgs = [
            comp.ephemeral_message({"role": "system", "content": "sys"}),
            {"role": "user", "content": "task"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "glob", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": big},
        ]
        runner.messages = msgs
        runner.prune_config = comp.ToolResultPruneConfig(
            threshold_chars=100, head_chars=20, tail_chars=10)
        runner.budget.observe_usage(1000, msgs)
        self.assertTrue(runner.budget.has_anchor)
        touched = runner._maybe_prune_tool_results(step=2)
        self.assertEqual(touched, 1)
        self.assertFalse(runner.budget.has_anchor)
        self.assertIn(comp.PRUNE_MARKER, runner.messages[-1]["content"])
        self.assertEqual(runner.messages[-1]["tool_call_id"], "c1")
        events = [e for e in sess.events
                  if e.get("kind") == "compaction/prune"]
        # 表面消息：task=0、assistant=1、tool=2（system 不计入）
        self.assertEqual(events[0]["start_index"], 2)

    def test_compaction_with_ephemeral_injections_replays(self):
        fake, _ = self._fake_chat(max_calls=8)
        answer, sess = self._run(fake, tool_content="结果" * 2000)
        self.assertEqual(answer, "完成")
        rendered = session.render(sess.events)
        self.assertTrue(any(
            str(m.get("content") or "").startswith("[上下文压缩摘要]")
            for m in rendered))
        self.assertEqual(session.validate_events(sess.events), [])
        kinds = [e.get("kind") for e in sess.events]
        self.assertEqual(kinds.count("compaction/start"),
                         kinds.count("compaction/end"))
        self.assertTrue(any(
            e.get("checkpoint", {}).get("kind") == "compact-checkpoint"
            for e in sess.events if e.get("kind") == "compaction"))


class TestSummaryRequest(unittest.TestCase):
    def test_request_reuses_conversation_prefix(self):
        convo = _msgs_steps(3, result_chars=200)
        request = comp.build_summary_request("系统提示", convo[1:])
        self.assertEqual(request[0], {"role": "system", "content": "系统提示"})
        self.assertEqual(request[1], convo[1])          # 原样引用，不拍平
        self.assertEqual(request[2], convo[2])
        self.assertEqual(request[-1]["role"], "user")
        self.assertIn(comp.COMPACTION_MARK, request[-1]["content"])

    def test_instruction_asks_to_merge_prior_checkpoint(self):
        text = comp.COMPACTION_INSTRUCTION
        self.assertIn("PRIOR checkpoint", text)
        self.assertIn("不要原样照抄", text)
        self.assertIn("不要调用任何工具", text)

    def test_system_text(self):
        self.assertEqual(comp.system_text(_msgs_steps(1)), "系统提示")
        self.assertEqual(comp.system_text([{"role": "user", "content": "x"}]), "")

    def test_clip_only_touches_oversized_message(self):
        small = {"role": "tool", "tool_call_id": "c1", "content": "短"}
        self.assertIs(comp._clip_message(small), small)
        big = {"role": "tool", "tool_call_id": "c1", "content": "字" * 50_000}
        clipped = comp._clip_message(big)
        self.assertLess(len(clipped["content"]), 50_000)
        self.assertIn("中间省略", clipped["content"])
        self.assertTrue(clipped["content"].startswith("字"))
        self.assertTrue(clipped["content"].endswith("字"))
        self.assertEqual(clipped["tool_call_id"], "c1")

    def test_summarize_falls_back_without_tools(self):
        calls = []

        def complete(messages, specs, *, usage_out=None):
            calls.append(specs)
            if specs:
                return {"role": "assistant", "content": "",
                        "tool_calls": [{"id": "x"}]}
            return {"role": "assistant", "content": "摘要正文"}

        result = comp.summarize_prefix(
            [{"role": "user", "content": "x"}], complete, [{"type": "function"}])
        self.assertIsNotNone(result)
        self.assertEqual(result.text, "摘要正文")
        self.assertEqual(calls, [[{"type": "function"}], None])

    def test_summarize_gives_up_on_error_or_empty(self):
        def boom(messages, specs, *, usage_out=None):
            raise RuntimeError("boom")

        self.assertIsNone(comp.summarize_prefix(
            [{"role": "user", "content": "x"}], boom))

        def empty(messages, specs, *, usage_out=None):
            return {"role": "assistant", "content": ""}

        self.assertIsNone(comp.summarize_prefix(
            [{"role": "user", "content": "x"}], empty))


if __name__ == "__main__":
    unittest.main()
