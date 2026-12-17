"""read_file 的读取窗口：行级截断要说清、页脚要给 offset、字节上限、大文件流式。

跑法：python3 -m tests.test_read
"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from bwrap_agent.core import tools
from bwrap_agent.core.isolation.policy import build_policy


class ReadWindowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=str(Path.cwd() / "work"))
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.policy = build_policy("workspace-write", workdir=str(self.root),
                                   ro=(str(Path.cwd()),))

    def _read(self, name: str, **kw) -> str:
        return tools.read_file(self.policy, str(self.root / name), **kw)

    def test_plain_file_reports_end_of_file(self):
        (self.root / "a.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
        out = self._read("a.txt")
        self.assertIn("共 3 行，显示 1-3", out)
        self.assertIn("3\tthree", out)
        self.assertIn("已到文件末尾，共 3 行", out)

    def test_pagination_footer_names_next_offset(self):
        (self.root / "b.txt").write_text("\n".join(str(i) for i in range(1, 11)), encoding="utf-8")
        out = self._read("b.txt", offset=1, limit=3)
        self.assertIn("显示 1-3", out)
        self.assertIn("还有 7 行未显示", out)
        self.assertIn("用 offset=4 继续", out)
        page2 = self._read("b.txt", offset=4, limit=3)
        self.assertIn("4\t4", page2)
        self.assertIn("用 offset=7 继续", page2)

    def test_long_line_is_marked_with_real_length(self):
        (self.root / "c.json").write_text('{"k":"' + "x" * 10000 + '"}', encoding="utf-8")
        out = self._read("c.json")
        self.assertIn("本行共 10008 字符，已截断到 4000", out)
        self.assertIn("已到文件末尾，共 1 行", out)
        # 没有被静默截断：截断提示必须和正文同行出现，页脚再给「怎么取剩余部分」
        body = out.splitlines()[1]
        self.assertIn("本行共", body)
        self.assertIn("有 1 行超过 4000 字符被截断", out)
        self.assertIn("offset 只能翻行，不能翻列", out)

    def test_byte_cap_stops_and_points_to_offset(self):
        (self.root / "big.txt").write_text("\n".join("y" * 100 for _ in range(2000)),
                                           encoding="utf-8")
        out = self._read("big.txt")
        self.assertIn(f"已达 {tools.READ_MAX_BYTES} 字节上限", out)
        self.assertIn("用 offset=", out)
        # 预算是正文字节；行号与制表符让渲染后略长
        self.assertLess(len(out), tools.READ_MAX_BYTES + 20000)

    def test_offset_out_of_range_says_how_to_recover(self):
        (self.root / "d.txt").write_text("only\n", encoding="utf-8")
        out = self._read("d.txt", offset=99)
        self.assertIn("共 1 行", out)
        self.assertIn("超出范围", out)
        self.assertIn("offset=1", out)

    def test_empty_file(self):
        (self.root / "e.txt").write_text("", encoding="utf-8")
        self.assertIn("共 0 行", self._read("e.txt"))

    def test_missing_trailing_newline_still_counts_last_line(self):
        (self.root / "f.txt").write_text("a\nb", encoding="utf-8")
        out = self._read("f.txt")
        self.assertIn("共 2 行", out)
        self.assertIn("2\tb", out)

    def test_crlf_is_stripped(self):
        (self.root / "g.txt").write_bytes(b"a\r\nb\r\n")
        out = self._read("g.txt")
        self.assertIn("1\ta\n", out + "\n")
        self.assertNotIn("\r", out)

    def test_huge_single_line_is_bounded(self):
        """60 MB 的单行文件：必须流式跳过，不能整行读进内存。"""
        path = self.root / "huge.json"
        with open(path, "w", encoding="utf-8") as fh:
            fh.write('{"k":"')
            for _ in range(600):
                fh.write("z" * 100000)
            fh.write('"}')
        size = path.stat().st_size
        self.assertGreater(size, 50 * 1024 * 1024)
        start = time.time()
        out = tools.read_file(self.policy, str(path), limit=3)
        elapsed = time.time() - start
        self.assertLess(len(out), tools.READ_MAX_BYTES + 5000)
        self.assertIn("共 1 行", out)
        self.assertLess(elapsed, 10.0)


if __name__ == "__main__":
    unittest.main()
