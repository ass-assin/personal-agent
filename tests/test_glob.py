"""glob 语义：与 ripgrep（globset）一致。

跑法：python3 -m tests.test_glob

覆盖三件事：

1. 匹配器本身（`_glob_matches`）：`**` 匹配零或多层、`*` 不跨目录、
   不含 `/` 只比文件名、花括号、字符类、转义、结尾 `/`；
2. `glob()` 工具在真实目录上跑：相对路径、不跟随软链、SKIP_DIRS；
3. 有 ripgrep 时做一次**真机对拍**（找不到 rg 就跳过，不依赖它）。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from bwrap_agent.core.isolation import policy as policy_mod
from bwrap_agent.core import tools

RG_CANDIDATES = tuple(filter(None, (
    shutil.which("rg"),
    "/usr/share/code/resources/app/node_modules/@vscode/ripgrep/bin/rg",
    "/usr/local/bin/rg",
    "/usr/bin/rg",
)))

TREE = (
    "a.py", "b.md", "c.txt", "README.md", ".hidden.py",
    "src/a.py", "src/b.md", "src/deep/x.py", "src/deep/y.md",
    "docs/a.md", "docs/img/z.png", "docs/src/e.py",
    "a.b/c.py", "a/x/b.py", "x/a/b/c.md", "foo/bar/baz/qux.py",
)


def _rg() -> str | None:
    for path in RG_CANDIDATES:
        if os.access(path, os.X_OK):
            return path
    return shutil.which("rg")


class MatcherTest(unittest.TestCase):
    """纯匹配规则：每条断言都对应 ripgrep 的一个已知行为。"""

    def match(self, pattern: str, *paths: str) -> list[bool]:
        return [tools._glob_matches(p, pattern) for p in paths]

    def test_basename_pattern_matches_any_depth(self):
        self.assertEqual(self.match("*.py", "a.py", "src/deep/x.py", "a.pyc"),
                         [True, True, False])

    def test_star_does_not_cross_slash(self):
        self.assertEqual(self.match("src/*.py", "src/a.py", "src/deep/x.py"),
                         [True, False])

    def test_double_star_matches_zero_layers(self):
        # 这是原来的 bug：`work/**/*` 匹配不到 `work/a.txt`
        self.assertEqual(self.match("work/**/*", "work/a.txt", "work/sub/b.txt"),
                         [True, True])
        self.assertEqual(self.match("**/*.md", "a.md", "d/b.md", "d/e/c.md"),
                         [True, True, True])

    def test_double_star_in_middle(self):
        self.assertEqual(self.match("a/**/b.py", "a/b.py", "a/x/b.py", "a/x/y/b.py", "z/a/b.py"),
                         [True, True, True, False])

    def test_double_star_at_end(self):
        self.assertEqual(self.match("docs/**", "docs/a.md", "docs/x/y.md", "src/a.md"),
                         [True, True, False])

    def test_path_pattern_is_anchored(self):
        self.assertEqual(self.match("src/*.py", "x/src/a.py"), [False])
        self.assertEqual(self.match("/src/*.py", "src/a.py"), [True])

    def test_question_mark_single_char(self):
        self.assertEqual(self.match("a?.py", "ab.py", "abc.py"), [True, False])

    def test_character_class(self):
        self.assertEqual(self.match("[ab].md", "a.md", "c.md"), [True, False])
        self.assertEqual(self.match("[!a].md", "a.md", "b.md"), [False, True])
        self.assertEqual(self.match("[a-c].py", "b.py", "d.py"), [True, False])

    def test_braces(self):
        self.assertEqual(self.match("*.{py,md}", "a.py", "b.md", "c.txt"),
                         [True, True, False])
        self.assertEqual(self.match("{a,b}/**", "a/x.py", "b/y/z.md", "c/q.py"),
                         [True, True, False])
        self.assertEqual(self.match("{a,{b,c}}.*", "a.py", "c.md", "d.md"),
                         [True, True, False])

    def test_escape(self):
        self.assertEqual(self.match("\\*.py", "a.py", "*.py"), [False, True])

    def test_trailing_slash_matches_no_file(self):
        # ripgrep 里 `src/` 只匹配目录，而本工具只列文件
        self.assertEqual(self.match("src/", "src/a.py", "src/deep/x.py"), [False, False])
        self.assertEqual(self.match("/", "a.py"), [False])

    def test_double_star_alone(self):
        self.assertEqual(self.match("**", "a.py", "x/y/z.txt"), [True, True])

    def test_empty_pattern_rejected(self):
        self.assertFalse(tools._glob_matches("a.py", "   "))


class GlobToolTest(unittest.TestCase):
    """`glob()` 在真实目录上跑。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for rel in TREE:
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x")
        (self.root / "node_modules").mkdir()
        (self.root / "node_modules" / "skip.py").write_text("x")
        self.policy = policy_mod.build_policy("workspace-write", workdir=self.root,
                                              ro=(self.root,))

    def hits(self, pattern: str) -> set[str]:
        out = tools.glob(self.policy, pattern, str(self.root))
        names = set()
        for line in out.splitlines()[1:]:
            head, _, rest = line.strip().partition(" ")
            names.add(rest.strip())
        return names

    def test_relative_paths_and_no_vcs_dirs(self):
        self.assertIn("src/deep/x.py", self.hits("**/*.py"))
        self.assertNotIn("node_modules/skip.py", self.hits("**/*.py"))

    def test_double_star_covers_root_level_files(self):
        self.assertIn("a.py", self.hits("**/*.py"))
        self.assertIn("README.md", self.hits("**/*.md"))

    def test_symlink_not_followed(self):
        link = self.root / "link.py"
        link.symlink_to(self.root / "a.py")
        self.assertNotIn("link.py", self.hits("*.py"))

    def test_no_match_message(self):
        self.assertIn("[无匹配]", tools.glob(self.policy, "*.rs", str(self.root)))

    def test_trailing_slash_gets_hint(self):
        out = tools.glob(self.policy, "src/", str(self.root))
        self.assertIn("只匹配目录", out)


class RipgrepParityTest(unittest.TestCase):
    """有真机 rg 就把 37 个模式逐个对拍；没有就跳过。"""

    PATTERNS = (
        "*.py", "*.md", "**/*.md", "**/*.py", "src/*.py", "src/**/*.py", "src/**", "**",
        "a?py", "[ab].md", "[!a].py", "[a-c].py", "docs/**/*.md", "**/deep/*.py", "a/**/b.py",
        "*.{py,md}", "*.{py}", "**/{a,x}/*.py", "{a,b}/**", "{a,{b,c}}.*", "src/**/x.py",
        "./src/*.py", "/src/*.py", "**/src/**/*.py", "a.b/*.py", "**/a/*.py", "\\*.py",
        "**/**.py", "src/**/", "*.py/", "/", "src/", "**/", "**/docs/**", "**/*", "*/*.py",
        "src/*.py*",
    )

    @classmethod
    def setUpClass(cls):
        cls.rg = _rg()
        if not cls.rg:
            raise unittest.SkipTest("没有可用的 ripgrep，跳过对拍")

    def test_patterns_match_ripgrep(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in TREE:
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("x")
            mismatches = []
            for pattern in self.PATTERNS:
                proc = subprocess.run(
                    [self.rg, "--files", f"--glob={pattern}", "--no-ignore", "--hidden",
                     "--sort=path"], cwd=root, capture_output=True, text=True)
                if proc.returncode not in (0, 1):
                    continue
                theirs = set(proc.stdout.split())
                ours = {rel for rel in TREE if tools._glob_matches(rel, pattern)}
                if theirs != ours:
                    mismatches.append((pattern, sorted(theirs - ours), sorted(ours - theirs)))
            self.assertEqual(mismatches, [], f"与 ripgrep 不一致：{mismatches}")


if __name__ == "__main__":
    unittest.main()
