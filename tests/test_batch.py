"""并发工具批次的离线测试：不需要网络、不需要 bwrap。

用假 tools.run_tool 记录每次调用的起止时间与并发峰值，验证四件事：
  1. 相邻只读调用真的同时在跑（墙钟接近最慢那一个，而不是累加）；
  2. 结果按调用序回填（完成顺序打乱也不影响 tool_call → tool 消息配对）；
  3. 写文件/跑命令/会弹审批的调用是屏障：前面的段必须先落地；
  4. 单个调用抛异常只影响它自己，事件仍然一一配对。

运行：python3 -m tests.test_batch
"""

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from bwrap_agent import config, loop
from bwrap_agent.core import tools
from bwrap_agent.core.isolation.policy import build_policy
from bwrap_agent.session import session as session_mod
from bwrap_agent.session.session import Session

ROOT = Path(__file__).resolve().parents[1]
_REAL_MAY_RUN_CONCURRENTLY = tools.may_run_concurrently


def call(cid: str, name: str, **args) -> dict:
    """拼一个模型会发回来的 tool_call。"""
    return {"id": cid, "type": "function",
            "function": {"name": name,
                         "arguments": json.dumps(args, ensure_ascii=False)}}


class Recorder:
    """假工具：按 `_sleep` 睡一会儿，记录并发峰值与每个调用的时间区间。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.spans: dict[str, tuple[float, float]] = {}
        self.order: list[str] = []
        self.active = 0
        self.peak = 0

    def __call__(self, name, args, policy, approve=None, **kwargs):
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            start = time.monotonic()
        try:
            time.sleep(float(args.get("_sleep", 0.0)))
            if args.get("_interrupt"):
                raise KeyboardInterrupt        # 模拟「body 跑着跑着被 Ctrl+C」
            if args.get("_raise"):
                raise RuntimeError("boom")
            return args.get("_reply") or f"done:{name}"
        finally:
            with self.lock:
                self.active -= 1
                self.spans[str(args.get("path") or name)] = (start, time.monotonic())
                self.order.append(str(args.get("path") or name))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="batch-"))
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.policy = build_policy("workspace-write", workdir=self.work, ro=(ROOT,))
        self.sess = Session()
        self.sess.turn_start("测试并发", mode=self.policy.mode, max_steps=5)
        self.runner = loop.TurnRunner(self.sess, self.policy, verbose=False)
        self.rec = Recorder()
        self._patch = mock.patch.object(tools, "run_tool", side_effect=self.rec)
        self._patch.start()
        # 假工具用 `_sleep`/`_reply` 这些测试专用键，真校验会把它们当成未知参数；
        # 这里先把 `_` 开头的键剥掉，再交给真的判定函数（声明与 fence 仍在测）。
        self._patch_may = mock.patch.object(
            tools, "may_run_concurrently", side_effect=self._may_run_concurrently)
        self._patch_may.start()

    @staticmethod
    def _may_run_concurrently(name: str, args: dict, policy) -> bool:
        cleaned = {k: v for k, v in args.items() if not k.startswith("_")}
        return _REAL_MAY_RUN_CONCURRENTLY(name, cleaned, policy)

    def tearDown(self):
        self._patch_may.stop()
        self._patch.stop()
        self.sess.close()

    def run_calls(self, calls: list[dict]) -> list[str]:
        results = [0]
        self.runner._dispatch_calls(calls, 1, results)
        self.assertEqual(results[0], len(calls))
        return [m["content"] for m in self.runner.messages if m["role"] == "tool"]

    def reads(self, *names: str, sleep: float = 0.0) -> list[dict]:
        return [call(f"c{i}", "read_file", path=str(self.work / n), _sleep=sleep)
                for i, n in enumerate(names)]


class _FakeFuture:
    """替身 future：让「已取消 / 抛错 / 有结果」三种收尾都能离线构造。"""

    def __init__(self, *, cancelled: bool = False, value=None, exc=None):
        self._cancelled = cancelled
        self._value = value
        self._exc = exc

    def cancelled(self) -> bool:
        return self._cancelled

    def done(self) -> bool:
        return self._cancelled or self._value is not None or self._exc is not None

    def result(self):
        if self._exc is not None:
            raise self._exc
        return self._value


class TestAbortKeepsResults(Base):
    """Ctrl+C 落在采集结果的地方：算完的结果必须落盘，不能只剩一条「可能已生效」。

    对应 DSH 的 `BatchSettlement.skip()`：已启动的收「结果未知」，没启动的收
    「未执行」，两条都在 batch 内当场写完，日志任何时刻都能重放。
    """

    def kinds(self):
        return [e["kind"] for e in self.sess.events]

    def tool_messages(self):
        return [m["content"] for m in self.runner.messages if m["role"] == "tool"]

    def aborted_marks(self):
        return [e.get("aborted") for e in self.sess.events
                if e["kind"] == "tool/result"]

    def test_finished_bodies_are_committed_before_the_interrupt_propagates(self):
        calls = [
            call("c1", "read_file", path=str(self.work / "a.txt"), _reply="A 的内容"),
            call("c2", "read_file", path=str(self.work / "b.txt"), _interrupt=True),
            call("c3", "read_file", path=str(self.work / "c.txt"), _reply="C 的内容"),
        ]
        results = [0]
        with self.assertRaises(KeyboardInterrupt):
            self.runner._dispatch_calls(calls, 1, results)
        self.assertEqual(results[0], 3, "中断也要记账：三段都有配对结果")
        self.assertEqual(self.kinds().count("tool/call"), 3)
        self.assertEqual(self.kinds().count("tool/result"), 3, "不能留孤立的 tool/call")
        # c2 被打断，但 c1 和 c3 的真实结果都保住了（串行版会把它们一起丢掉）
        self.assertEqual(self.tool_messages(),
                         ["A 的内容", session_mod.INTERRUPT_MARK_STARTED, "C 的内容"])
        self.assertEqual(self.aborted_marks(), [None, "unknown", None])

    def test_parallel_batch_event_is_still_written(self):
        calls = [
            call("c1", "read_file", path=str(self.work / "a.txt"), _reply="A"),
            call("c2", "read_file", path=str(self.work / "b.txt"), _interrupt=True),
        ]
        with self.assertRaises(KeyboardInterrupt):
            self.runner._dispatch_calls(calls, 1, [0])
        batch = [e for e in self.sess.events if e["kind"] == "parallel_batch"]
        self.assertEqual(len(batch), 1, "中断也要留一条批次事件")
        self.assertEqual(batch[0]["aborted"], "interrupted")
        self.assertEqual(batch[0]["size"], 2)

    def test_single_call_interrupt_still_leaves_a_result(self):
        calls = [call("c1", "read_file", path=str(self.work / "a.txt"), _interrupt=True)]
        with self.assertRaises(KeyboardInterrupt):
            self.runner._dispatch_calls(calls, 1, [0])
        self.assertEqual(self.kinds().count("tool/call"), 1)
        self.assertEqual(self.kinds().count("tool/result"), 1)

    def test_never_started_calls_get_a_before_start_mark(self):
        jobs = [loop._ToolJob("c1", "read_file", {}), loop._ToolJob("c2", "read_file", {})]
        futures = [_FakeFuture(cancelled=True), _FakeFuture(cancelled=True)]
        self.runner._settle_batch_in_order(jobs, futures, [None, None], 1)
        self.assertEqual(self.tool_messages(),
                         [session_mod.INTERRUPT_MARK] * 2)
        self.assertEqual(self.aborted_marks(), ["before-start", "before-start"])

    def test_started_write_is_marked_as_possibly_applied(self):
        jobs = [loop._ToolJob("c1", "write_file", {})]
        futures = [_FakeFuture(exc=KeyboardInterrupt())]
        self.runner._settle_batch_in_order(jobs, futures, [None], 1)
        self.assertEqual(self.tool_messages(), [session_mod.INTERRUPT_MARK_WRITE])
        self.assertEqual(self.aborted_marks(), ["unknown"])

    def test_pool_drain_recovers_late_results(self):
        """池排空后回头捡：没来得及收的 future 其实是算完的。"""
        jobs = [loop._ToolJob("c1", "read_file", {})]
        futures = [_FakeFuture(value=("晚到的内容", 0.5))]
        self.runner._settle_batch_in_order(jobs, futures, [None], 1)
        self.assertEqual(self.tool_messages(), ["晚到的内容"])
        self.assertEqual(self.aborted_marks(), [None], "真实结果不该带中断标记")

    def test_repair_open_turn_has_nothing_left_to_patch(self):
        calls = [
            call("c1", "read_file", path=str(self.work / "a.txt"), _reply="A"),
            call("c2", "read_file", path=str(self.work / "b.txt"), _interrupt=True),
        ]
        with self.assertRaises(KeyboardInterrupt):
            self.runner._dispatch_calls(calls, 1, [0])
        adds = session_mod.repair_open_turn(list(self.sess.events), cause="aborted")
        tool_results = [e for e in adds if e["kind"] == "tool/result"]
        self.assertEqual(tool_results, [], "中止处已经补完，兜底不该再造占位")


class TestParallelWallClock(Base):
    def test_reads_run_at_the_same_time(self):
        started = time.monotonic()
        self.run_calls(self.reads("a", "b", "c", "d", sleep=0.15))
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.45, f"四个 0.15s 的读文件应并发，实际 {elapsed:.2f}s")
        self.assertEqual(self.rec.peak, 4)

    def test_peak_respects_max_parallel_calls(self):
        with mock.patch.object(config, "MAX_PARALLEL_CALLS", 2):
            self.run_calls(self.reads("a", "b", "c", "d", "e", sleep=0.05))
        self.assertEqual(self.rec.peak, 2, "并发上限必须被遵守")

    def test_mixed_read_tools_share_a_batch(self):
        calls = [call("c1", "read_file", path=str(self.work / "a"), _sleep=0.12),
                 call("c2", "glob", pattern="*.py", path=str(self.work), _sleep=0.12),
                 call("c3", "grep", pattern="x", path=str(self.work), _sleep=0.12)]
        started = time.monotonic()
        self.run_calls(calls)
        self.assertLess(time.monotonic() - started, 0.32)
        self.assertEqual(self.rec.peak, 3)


class TestOrderAndBarrier(Base):
    def test_results_follow_call_order_not_finish_order(self):
        calls = [call("c1", "read_file", path="a", _sleep=0.25, _reply="A"),
                 call("c2", "read_file", path="b", _sleep=0.02, _reply="B"),
                 call("c3", "read_file", path="c", _sleep=0.12, _reply="C")]
        self.assertEqual(self.run_calls(calls), ["A", "B", "C"])
        self.assertEqual(self.rec.order, ["b", "c", "a"], "完成顺序应当被打乱")
        ids = [m["tool_call_id"] for m in self.runner.messages if m["role"] == "tool"]
        self.assertEqual(ids, ["c1", "c2", "c3"])

    def test_write_is_a_barrier(self):
        calls = [call("c1", "read_file", path="a", _sleep=0.15),
                 call("c2", "read_file", path="b", _sleep=0.15),
                 call("c3", "write_file", path=str(self.work / "x.txt"),
                      content="hi", _sleep=0.12),
                 call("c4", "read_file", path="c", _sleep=0.02)]
        self.run_calls(calls)
        spanned = {name: self.rec.spans[name] for name in
                   ("a", "b", str(self.work / "x.txt"), "c")}
        write_start, write_end = spanned[str(self.work / "x.txt")]
        self.assertGreaterEqual(write_start, max(spanned["a"][1], spanned["b"][1]),
                                "写文件必须在前面两个读都结束之后开始")
        self.assertGreaterEqual(spanned["c"][0], write_end,
                                "写文件之后的读必须等它结束")

    def test_run_shell_and_approval_calls_break_the_batch(self):
        approval = call("c2", "read_file", path=str(self.work / "secret"),
                        sandbox_permissions="workspace-write",
                        justification="需要读工作区外的文件做对照实验")
        segments = self.runner._split_into_batches([
            call("c1", "read_file", path=str(self.work / "a")),
            approval,
            call("c3", "run_shell", command="ls"),
            call("c4", "read_file", path=str(self.work / "b")),
            call("c5", "read_file", path=str(self.work / "c")),
        ])
        self.assertEqual([len(s) for s in segments], [1, 1, 1, 2])

    def test_denied_path_does_not_join_a_batch(self):
        # 策略会拒 → 要走审批 → 只能单独跑（家目录对 fence 不可见）
        hidden = str(Path.home() / ".ssh" / "id_rsa")
        outside = call("c1", "read_file", path=hidden)
        self.assertFalse(tools.may_run_concurrently("read_file", {"path": hidden},
                                              self.policy))
        self.assertEqual([len(s) for s in self.runner._split_into_batches([outside])], [1])


class TestToolDeclaration(Base):
    """并发由工具自己声明，默认关闭（对应 DSH 的 isConcurrencySafe）。"""

    def test_default_is_not_concurrent(self):
        for name in ("write_file", "edit_file", "run_shell"):
            self.assertIs(type(tools.TOOL_REGISTRY[name]), tools.Tool, name)
            self.assertFalse(tools.TOOL_REGISTRY[name].concurrency_safe({}), name)

    def test_read_tools_declare_concurrency(self):
        for name in ("read_file", "glob", "grep", "web_search", "web_fetch"):
            self.assertIsInstance(tools.TOOL_REGISTRY[name], tools.ReadOnlyTool, name)
            self.assertTrue(tools.TOOL_REGISTRY[name].concurrency_safe({}), name)

    def test_unknown_tool_is_not_concurrent(self):
        self.assertFalse(tools.may_run_concurrently("nope", {}, self.policy))
        self.assertIsNone(tools.TOOL_REGISTRY.get("nope"))

    def test_registry_is_the_single_source(self):
        names = {s["function"]["name"] for s in tools.TOOL_SPECS}
        self.assertEqual(names, set(tools.TOOL_REGISTRY))
        self.assertEqual(set(tools.TOOL_PERMISSIONS), set(tools.TOOL_REGISTRY))
        for name, tool in tools.TOOL_REGISTRY.items():
            self.assertEqual(tool.name, name)
            self.assertEqual(tool.spec["function"]["name"], name)
            self.assertEqual(tools.TOOL_PERMISSIONS[name], tool.permission)

    def test_declaration_can_look_at_arguments(self):
        # 声明是「工具 + 参数」的函数：参数一变就能改口（DSH 同样把 args 传进来）
        class Probe(tools.Tool):
            def concurrency_safe(self, args):
                return args.get("cheap") is True

        probe = Probe("probe", "read", lambda policy, **kw: "x", {"type": "function"})
        self.assertTrue(probe.concurrency_safe({"cheap": True}))
        self.assertFalse(probe.concurrency_safe({}))


class TestFailureIsolation(Base):
    def test_one_exception_does_not_kill_the_batch(self):
        calls = [call("c1", "read_file", path="a", _reply="A"),
                 call("c2", "read_file", path="b", _raise=True),
                 call("c3", "read_file", path="c", _reply="C")]
        out = self.run_calls(calls)
        self.assertEqual(out[0], "A")
        self.assertTrue(out[1].startswith("错误：工具执行异常"), out[1])
        self.assertEqual(out[2], "C")
        self.assertEqual(len([m for m in self.runner.messages if m["role"] == "tool"]), 3)

    def test_bad_json_only_affects_its_own_call(self):
        calls = [call("c1", "read_file", path="a", _reply="A"),
                 {"id": "c2", "type": "function",
                  "function": {"name": "read_file", "arguments": "{oops"}},
                 call("c3", "read_file", path="c", _reply="C")]
        out = self.run_calls(calls)
        self.assertEqual(out[0], "A")
        self.assertIn("不是合法 JSON", out[1])
        self.assertEqual(out[2], "C")


class TestEventPairing(Base):
    def test_every_call_has_exactly_one_result(self):
        self.run_calls(self.reads("a", "b", "c", sleep=0.01))
        kinds = [e["kind"] for e in self.sess.events]
        self.assertEqual(kinds.count("tool/call"), 3)
        self.assertEqual(kinds.count("tool/result"), 3)

    def test_parallel_batch_event_records_size_and_names(self):
        self.run_calls(self.reads("a", "b", "c", sleep=0.01))
        batch = [e for e in self.sess.events if e["kind"] == "parallel_batch"]
        self.assertEqual(len(batch), 1)
        self.assertEqual(batch[0]["size"], 3)
        self.assertEqual(batch[0]["tools"], ["read_file"] * 3)
        self.assertIn("elapsed_s", batch[0])

    def test_single_call_logs_no_parallel_event(self):
        self.run_calls([call("c1", "read_file", path="a", _reply="A")])
        self.assertFalse([e for e in self.sess.events if e["kind"] == "parallel_batch"])

    def test_serial_path_still_works(self):
        calls = [call("c1", "write_file", path=str(self.work / "x.txt"), content="1"),
                 call("c2", "write_file", path=str(self.work / "y.txt"), content="2")]
        self.run_calls(calls)
        self.assertEqual(self.rec.peak, 1, "写文件绝不能并发")
        self.assertEqual(self.rec.order, [str(self.work / "x.txt"),
                                          str(self.work / "y.txt")])


class TestNoProgressDetection(Base):
    """重复 / 重试 / 坏参数三种「没进展」：阈值不同、文案不同、收口方式不同。

    注意：同一批里的相同调用在派发时还看不到结果，所以一律按「重复」计；
    「重试」是跨 step 的语义——上一次失败了，下一个 step 又发一模一样的。
    """

    def setUp(self):
        super().setUp()
        self._step_no = 0
        self._out: list[str] = []

    def _run(self, calls, reply):
        self._step_no += 1
        with mock.patch.object(tools, "run_tool",
                               side_effect=lambda *a, **k: self._out.append(reply) or reply):
            try:
                self.runner._dispatch_calls(calls, self._step_no, [0])
            except (loop.TurnStuck, loop.TurnBrokenArgs) as exc:
                return exc
        return None

    def step(self, reply: str, *, name: str = "read_file", **args):
        """一个 step 发一个调用；返回异常（如果这一批触发了熔断）。"""
        calls = [call(f"c{self._step_no}", name, **args)]
        return self._run(calls, reply)

    def batch(self, n: int, reply: str, *, name: str = "read_file", **args):
        """一个 step 发 n 个相同调用。"""
        calls = [call(f"c{i}", name, **args) for i in range(1, n + 1)]
        return self._run(calls, reply)

    def kinds(self):
        return [e["kind"] for e in self.sess.events]

    def test_three_successful_repeats_warn_once(self):
        self.assertIsNone(self.batch(3, "同样的内容", path="same.txt"))
        self.assertEqual(self.kinds().count("repeat_warning"), 1)
        self.assertEqual(self.runner.same_count, 3)
        # 提示排在三条 tool 消息之后：tool_calls 与 tool 消息不能被 user 插开
        roles = [m["role"] for m in self.runner.messages]
        self.assertEqual(roles[-1], "user")
        self.assertEqual(roles.count("tool"), 3)

    def test_repeat_warning_only_once(self):
        self.batch(4, "同样的内容", path="same.txt")
        self.assertEqual(self.kinds().count("repeat_warning"), 1)

    def test_five_repeats_stop_but_leave_a_trace(self):
        exc = self.batch(5, "同样的内容", path="same.txt")
        self.assertIsInstance(exc, loop.TurnStuck)
        self.assertEqual(self.kinds().count("repeat_warning"), 1, "停之前也要留痕迹")
        self.assertNotIn("user", [m["role"] for m in self.runner.messages],
                         "要收口了，注入的消息没人读，只留事件")

    def test_failed_repeats_across_steps_are_retries(self):
        for _ in range(3):
            self.assertIsNone(self.step("错误：读取超时", path="same.txt"))
        self.assertEqual(self.kinds().count("repeat_warning"), 0)
        self.assertEqual(self.kinds().count("retry_warning"), 0,
                         "3 次失败还在重试阈值内，不打扰模型")
        self.assertEqual(self.runner.same_count, 3)
        self.assertFalse(self.runner.last_ok)

    def test_retry_warns_at_five(self):
        for _ in range(5):
            self.assertIsNone(self.step("错误：读取超时", path="same.txt"))
        self.assertEqual(self.kinds().count("retry_warning"), 1)
        self.assertEqual(self.kinds().count("repeat_warning"), 0)

    def test_retry_stops_at_eight(self):
        exc = None
        for _ in range(8):
            exc = self.step("错误：读取超时", path="same.txt")
        self.assertIsInstance(exc, loop.TurnStuck)
        self.assertEqual(self.kinds().count("retry_warning"), 2, "5 次提醒、8 次留痕")
        self.assertEqual(self.runner.same_count, 8)

    def test_success_after_failures_switches_back_to_repeat(self):
        self.step("错误：读取超时", path="same.txt")
        self.step("错误：读取超时", path="same.txt")
        self.step("这一次成功了", path="same.txt")
        self.assertEqual(self.runner.same_count, 3, "三次同调用：两次失败 + 一次成功")
        self.assertTrue(self.runner.last_ok)
        self.assertEqual(self.kinds().count("retry_warning"), 0)
        self.assertEqual(self.kinds().count("repeat_warning"), 1,
                         "这次成功了还继续发同一个 → 按「原地打转」提醒")

    def test_bad_json_warns_at_three_and_stops_at_five(self):
        def bad(n):
            return [{"id": f"b{i}", "type": "function",
                     "function": {"name": "read_file", "arguments": "{oops"}}
                    for i in range(1, n + 1)]

        with mock.patch.object(tools, "run_tool", side_effect=AssertionError("不应执行")):
            self.runner._dispatch_calls(bad(3), 1, [0])
            self.assertEqual(self.kinds().count("invalid_args_warning"), 1)
            self.assertEqual(self.runner.invalid_args, 3)
            with self.assertRaises(loop.TurnBrokenArgs):
                self.runner._dispatch_calls(bad(5), 2, [0])

    def test_valid_call_resets_invalid_streak(self):
        bad = {"id": "b1", "type": "function",
               "function": {"name": "read_file", "arguments": "{oops"}}
        self.runner._dispatch_calls([bad], 1, [0])
        self.assertEqual(self.runner.invalid_args, 1)
        self.step("内容", path="a.txt")
        self.assertEqual(self.runner.invalid_args, 0)

    def test_schema_argument_errors_count_as_invalid_args(self):
        reply = ('错误：参数不合法（工具 read_file）：\n'
                 '  - "path" 是必填参数')
        for _ in range(3):
            self.assertIsNone(self.step(reply, path="a.txt"))
        self.assertEqual(self.kinds().count("invalid_args_warning"), 1)
        self.assertEqual(self.runner.invalid_args, 3)

        exc = None
        for _ in range(2):
            exc = self.step(reply, path="a.txt")
        self.assertIsInstance(exc, loop.TurnBrokenArgs)
        self.assertEqual(self.runner.invalid_args, 5)

    def test_valid_schema_call_resets_schema_invalid_streak(self):
        reply = ('错误：参数不合法（工具 read_file）：\n'
                 '  - "path" 是必填参数')
        self.step(reply, path="a.txt")
        self.assertEqual(self.runner.invalid_args, 1)
        self.step("文件内容", path="a.txt")
        self.assertEqual(self.runner.invalid_args, 0)

    def test_structured_marker_overrides_text_prefix(self):
        from bwrap_agent.core.runtime.tool_pipeline import ToolText

        reply = ToolText("错误：参数不合法（工具 read_file）：\n  - 假装是参数错误", {})
        self.assertIsNone(self.step(reply, path="a.txt"))
        self.assertEqual(self.runner.invalid_args, 0,
                         "带结构化 metadata 的成功结果不能被文本前缀误判为参数错误")

    def test_no_arg_tool_still_counts_as_repeat(self):
        """无参工具同样进签名：`name\x00{}` 相同即重复。"""
        self.assertIsNone(self.batch(3, "同一份结果", name="run_shell"))
        self.assertEqual(self.kinds().count("repeat_warning"), 1)
        self.assertEqual(self.runner.same_count, 3)


class TestParallelReady(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ready-"))
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.policy = build_policy("workspace-write", workdir=self.work, ro=(ROOT,))

    def ready(self, name, **args):
        return tools.may_run_concurrently(name, args, self.policy)

    def test_read_only_tools_are_ready(self):
        self.assertTrue(self.ready("read_file", path=str(self.work / "a")))
        self.assertTrue(self.ready("glob", pattern="*", path=str(self.work)))
        self.assertTrue(self.ready("web_search", queries=["x"]))

    def test_mutating_and_shell_tools_are_not(self):
        for name in ("write_file", "edit_file", "run_shell"):
            self.assertFalse(self.ready(name, path=str(self.work / "a")), name)

    def test_permission_request_disqualifies(self):
        self.assertFalse(self.ready("web_fetch", url="https://example.com",
                                    sandbox_permissions="danger-full-access",
                                    justification="需要越过网络限制抓取对照页面"))
        self.assertTrue(self.ready("web_fetch", url="https://example.com"))

    def test_hidden_path_disqualifies(self):
        self.assertFalse(self.ready("read_file", path=str(Path.home() / ".ssh" / "id_rsa")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
