"""大输出落盘（spill）的测试：够短不写盘、够长写盘且能读回、git/grep/shell 都走这条路。

跑法：python3 -m tests.test_spill
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from bwrap_agent import config
from bwrap_agent.core.isolation import policy as policy_mod
from bwrap_agent.core.runtime import spill
from bwrap_agent.core import tools


def _spill_files(root: Path) -> list[Path]:
    return sorted(root.rglob("*.txt")) if root.exists() else []


class SpillRenderTest(unittest.TestCase):
    """render() 的三条规则。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self._old_log_dir = config.LOG_DIR
        config.LOG_DIR = self.root
        self.addCleanup(self._restore)

    def _restore(self):
        config.LOG_DIR = self._old_log_dir

    def test_short_text_not_written(self):
        out = spill.render("短结果", kind="demo")
        self.assertEqual(out, "短结果")
        self.assertEqual(_spill_files(spill.root()), [])

    def test_long_text_written_and_readable(self):
        text = "头" * 10 + "中" * 20000 + "尾" * 10
        out = spill.render(text, kind="demo", note="n")
        self.assertIn("已落盘", out)
        self.assertTrue(out.startswith(text[:10]))
        self.assertTrue(out.endswith(text[-10:]))
        files = _spill_files(spill.root())
        self.assertEqual(len(files), 1)
        saved = files[0].read_text(encoding="utf-8")
        self.assertIn(text, saved)          # 全文在盘上，一个字符都没少
        self.assertIn("kind=demo", saved)

    def test_pointer_path_is_in_text(self):
        out = spill.render("x" * 20000, kind="demo")
        files = _spill_files(spill.root())
        self.assertIn(files[0].name, out)   # 指针里有文件名，模型才找得到

    def test_two_spills_get_distinct_files(self):
        spill.render("y" * 20000, kind="a")
        spill.render("z" * 20000, kind="b")
        names = {p.name for p in _spill_files(spill.root())}
        self.assertEqual(len(names), 2)

    def test_oversize_clipped_with_note(self):
        old = spill.MAX_BYTES
        spill.MAX_BYTES = 200
        self.addCleanup(setattr, spill, "MAX_BYTES", old)
        path = spill.save("w" * 1000, kind="demo")
        saved = path.read_text(encoding="utf-8")
        self.assertIn("只保留前 200 字节", saved)
        self.assertLessEqual(len(saved.encode()), 400)   # 头部注释 + 200 字节上限


class SpillInToolsTest(unittest.TestCase):
    """真执行面：shell 的全量输出落盘，grep 收集超过显示上限也落盘。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name).resolve()
        self._old_log_dir = config.LOG_DIR
        config.LOG_DIR = self.work / "logs"
        self.addCleanup(self._restore)
        self.policy = policy_mod.build_policy(
            "workspace-write", workdir=self.work, ro=(policy_mod.PROJECT_ROOT,))

    def _restore(self):
        config.LOG_DIR = self._old_log_dir

    def test_shell_output_kept_in_full(self):
        out = tools.run_tool("run_shell", {"command": "seq 1 2000"}, self.policy)
        self.assertIn("已落盘", out)
        files = _spill_files(spill.root())
        self.assertEqual(len(files), 1)
        body = files[0].read_text(encoding="utf-8")
        self.assertIn("\n2000\n", body)     # 末尾那行也在，说明没被 4000 字符截掉

    def test_shell_short_output_not_written(self):
        out = tools.run_tool("run_shell", {"command": "echo hi"}, self.policy)
        self.assertNotIn("已落盘", out)
        self.assertEqual(_spill_files(spill.root()), [])

    def test_spill_file_readable_by_read_file(self):
        out = tools.run_tool("run_shell", {"command": "seq 1 2000"}, self.policy)
        path = _spill_files(spill.root())[0]
        rel = path.relative_to(policy_mod.PROJECT_ROOT).as_posix() \
            if path.is_relative_to(policy_mod.PROJECT_ROOT) else str(path)
        self.assertTrue(path.is_file())
        # 落盘目录在项目根的只读可见范围内（这里用绝对路径读，模拟模型照指针读）
        read = tools.run_tool("read_file", {"path": str(path), "offset": 1, "limit": 2},
                              self.policy)
        self.assertIn("[file:", read)
        self.assertIn("spill", read)
        self.assertIn(rel if rel else "spill", out)

    def test_grep_collects_more_than_display_limit(self):
        target = self.work / "many.txt"
        target.write_text("\n".join(f"hit line {i}" for i in range(300)), encoding="utf-8")
        out = tools.run_tool("grep", {"pattern": "hit line", "path": str(self.work)},
                             self.policy)
        self.assertIn("命中 300 条", out)
        self.assertIn("已落盘", out)        # 300 条 > 显示上限，走 spill
        files = _spill_files(spill.root())
        self.assertEqual(len(files), 1)
        self.assertIn("hit line 299", files[0].read_text(encoding="utf-8"))

    def test_skill_result_not_spilled(self):
        from bwrap_agent.core.runtime.tool_pipeline import ToolCall, ToolResult
        from bwrap_agent.core.tools.pipeline import SpillToolResultMiddleware

        text = "技能规则" * 5000
        call = ToolCall(name="skill", args={}, policy=self.policy,
                        runtime=None, approve=lambda req: True)
        result = SpillToolResultMiddleware()(call, lambda c: ToolResult(text=text))
        self.assertEqual(result.text, text)
        self.assertEqual(_spill_files(spill.root()), [])


class RetrievalHintTest(unittest.TestCase):
    """溢出提示要告诉模型「怎么读回来」，而不是只给一条路径。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self._old_log_dir = config.LOG_DIR
        config.LOG_DIR = self.root
        self.addCleanup(self._restore)

    def _restore(self):
        config.LOG_DIR = self._old_log_dir

    def test_single_line_json_gets_json_advice(self):
        text = '{"a":1,"body":"' + "x" * 20000 + '"}'
        out = spill.render(text, kind="tool", note="mcp__edw__get_document_details")
        self.assertIn("单行 JSON", out)
        self.assertIn("别用 read_file 按行读", out)
        self.assertIn("python3 -c", out)

    def test_ordinary_long_text_gets_read_advice(self):
        out = spill.render("line\n" * 5000, kind="tool", note="grep")
        self.assertIn("read_file 配 offset/limit", out)
        self.assertNotIn("单行 JSON", out)

    def test_shell_output_gets_grep_advice(self):
        out = spill.render("build\n" * 5000, kind="shell", note="make")
        self.assertIn("grep 关键字", out)


class InlineCapSpillTest(unittest.TestCase):
    """grep / glob 自己按「行数 + 字符」双预算内联，超出整份落盘。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name).resolve()
        self._old_log_dir = config.LOG_DIR
        config.LOG_DIR = self.work / "logs"
        self.addCleanup(self._restore)
        self.policy = policy_mod.build_policy(
            "workspace-write", workdir=self.work, ro=(policy_mod.PROJECT_ROOT,))

    def _restore(self):
        config.LOG_DIR = self._old_log_dir

    def test_glob_over_limit_spills_complete_list(self):
        for i in range(150):
            (self.work / f"f{i:03d}.py").write_text(f"hit {i}\n", encoding="utf-8")
        out = tools.glob(self.policy, "*.py", str(self.work))
        self.assertIn("命中 150 个", out)
        self.assertIn("只显示前 100 个", out)
        self.assertIn("已落盘", out)
        files = _spill_files(spill.root())
        self.assertEqual(len(files), 1)
        self.assertEqual(len(files[0].read_text(encoding="utf-8").splitlines()), 151)  # 头 + 150

    def test_grep_over_limit_spills_complete_matches(self):
        (self.work / "many.txt").write_text(
            "\n".join(f"hit line {i}" for i in range(300)), encoding="utf-8")
        out = tools.grep(self.policy, "hit line", str(self.work))
        self.assertIn("命中 300 条", out)
        self.assertIn("已落盘", out)
        files = _spill_files(spill.root())
        self.assertEqual(len(files), 1)
        self.assertIn("hit line 299", files[0].read_text(encoding="utf-8"))

    def test_grep_inline_stays_below_generic_spill(self):
        """内联必须小于 6000，否则 run_tool 会再包一层指针（双层 spill）。"""
        (self.work / "many.txt").write_text(
            "\n".join(f"hit line {i}" for i in range(300)), encoding="utf-8")
        out = tools.run_tool("grep", {"pattern": "hit line", "path": str(self.work)},
                            self.policy)
        self.assertIn("已落盘", out)
        self.assertNotIn("中间", out)
        self.assertLess(len(out), config.SPILL_INLINE_CHARS)

    def test_grep_streams_large_text_file(self):
        path = self.work / "large.log"
        with path.open("w", encoding="utf-8") as handle:
            handle.write(("padding line " + "x" * 200 + "\n") * 12000)
            handle.write("2026-12-28 unique-target\n")
        self.assertGreater(path.stat().st_size, 2_097_152)
        out = tools.grep(self.policy, "unique-target", str(self.work),
                         include="large.log")
        self.assertIn("large.log:12001: 2026-12-28 unique-target", out)
        self.assertIn("扫描 1 个文件", out)

        (self.work / "binary.bin").write_bytes(b"abc\x00match")
        out = tools.grep(self.policy, "match", str(self.work), include="binary.bin")
        self.assertIn("跳过二进制 1 个", out)


class SpillForDynamicToolTest(unittest.TestCase):
    """兜底：任何注册进来的工具（MCP 就是这条路）返回太长也会落盘。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name).resolve()
        self._old_log_dir = config.LOG_DIR
        config.LOG_DIR = self.work / "logs"
        self.addCleanup(self._restore)
        self.policy = policy_mod.build_policy(
            "workspace-write", workdir=self.work, ro=(policy_mod.PROJECT_ROOT,))

    def _restore(self):
        config.LOG_DIR = self._old_log_dir

    def test_dynamic_tool_result_spilled(self):
        spec = {"type": "function", "function": {
            "name": "big_tool", "description": "返回一大段文本",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        }}
        tools.register_tool(tools.Tool("big_tool", "read", lambda policy: "B" * 30000, spec))
        self.addCleanup(tools.unregister_tool, "big_tool")
        out = tools.run_tool("big_tool", {}, self.policy)
        self.assertIn("已落盘", out)
        self.assertEqual(len(_spill_files(spill.root())), 1)


if __name__ == "__main__":
    unittest.main()
