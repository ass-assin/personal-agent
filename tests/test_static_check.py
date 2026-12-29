"""增量静态检查：语法、参数、注解、基线扣减与未跟踪文件。"""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from fault_fix import static_check


def _has_tool(name: str) -> bool:
    return bool(shutil.which(name)) or importlib.util.find_spec(name) is not None


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        text=True,
        capture_output=True,
        check=True,
    )
    return proc.stdout


class TestStaticCheck(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "user.email", "test@example.com")
        _git(self.repo, "config", "user.name", "tester")
        self._write("README.md", "base\n")
        self._commit("base")
        self.base = _git(self.repo, "rev-parse", "HEAD").strip()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, name: str, content: str) -> None:
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def _commit(self, message: str) -> None:
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", message)

    def test_ast_checks_new_function(self) -> None:
        self._write("mod.py", "def old(x):\n    return x\n")
        self._commit("old")
        base = _git(self.repo, "rev-parse", "HEAD").strip()
        self._write(
            "mod.py",
            "def old(x):\n    return x\n\n\n"
            "def new(a, b, c, d, e, f):\n    return a\n",
        )
        result = static_check.run_checker(
            self.repo,
            base,
            static_check.CheckOptions(use_mypy=False, use_flake8=False),
        )
        codes = {item["code"] for item in result["issues"]}
        self.assertFalse(result["ok"])
        self.assertIn("ARG001", codes)
        self.assertIn("ANN001", codes)
        self.assertIn("ANN201", codes)
        self.assertEqual(result["changed_files"], ["mod.py"])
        self.assertTrue(result["patch_hash"])

    def test_untracked_file_and_patch_hash(self) -> None:
        self._write("new.py", "def f(:\n    pass\n")
        result = static_check.run_checker(
            self.repo,
            self.base,
            static_check.CheckOptions(use_mypy=False, use_flake8=False),
        )
        self.assertFalse(result["ok"])
        self.assertIn("SYN001", {item["code"] for item in result["issues"]})
        before = static_check.patch_hash(self.repo, self.base)
        self._write("new.py", "def f() -> None:\n    pass\n")
        after = static_check.patch_hash(self.repo, self.base)
        self.assertNotEqual(before, after)
        self.assertIn("new.py", result["changed_files"])

    def test_tests_are_excluded_by_default(self) -> None:
        self._write("tests/test_new.py", "def test_new():\n    pass\n")
        default = static_check.run_checker(
            self.repo,
            self.base,
            static_check.CheckOptions(use_mypy=False, use_flake8=False),
        )
        self.assertEqual(default["changed_files"], [])
        included = static_check.run_checker(
            self.repo,
            self.base,
            static_check.CheckOptions(
                use_mypy=False,
                use_flake8=False,
                include_tests=True,
            ),
        )
        self.assertEqual(included["changed_files"], ["tests/test_new.py"])
        self.assertFalse(included["ok"])

    def test_changed_line_expands_to_function_scope(self) -> None:
        self._write("mod.py", "def f(x):\n    return x\n")
        self._commit("f")
        base = _git(self.repo, "rev-parse", "HEAD").strip()
        self._write("mod.py", "def f(x):\n    return x + 1\n")
        result = static_check.run_checker(
            self.repo,
            base,
            static_check.CheckOptions(use_mypy=False, use_flake8=False),
        )
        codes = {item["code"] for item in result["issues"]}
        self.assertFalse(result["ok"])
        self.assertIn("ANN001", codes)
        self.assertIn("ANN201", codes)

    @unittest.skipUnless(_has_tool("flake8"), "需要 flake8")
    def test_flake8_baseline_is_subtracted(self) -> None:
        self._write(
            "mod.py",
            "def f(x: int) -> int:\n    import os\n    return x\n",
        )
        self._commit("f")
        base = _git(self.repo, "rev-parse", "HEAD").strip()
        self._write(
            "mod.py",
            "def f(x: int) -> int:\n    import os\n    return x + 1\n",
        )
        result = static_check.run_checker(
            self.repo,
            base,
            static_check.CheckOptions(
                use_mypy=False,
                use_flake8=True,
                baseline=True,
            ),
        )
        self.assertTrue(result["ok"], result["issues"])
        self.assertTrue(
            any(item["code"] == "F401" for item in result["carried"]),
            result["carried"],
        )

    @unittest.skipUnless(_has_tool("mypy"), "需要 mypy")
    def test_mypy_baseline_is_subtracted(self) -> None:
        self._write(
            "mod.py",
            "def f() -> int:\n    return \"x\"\n",
        )
        self._commit("f")
        base = _git(self.repo, "rev-parse", "HEAD").strip()
        self._write(
            "mod.py",
            "def f() -> int:\n    y: int = \"s\"\n    return \"x\"\n",
        )
        result = static_check.run_checker(
            self.repo,
            base,
            static_check.CheckOptions(
                use_mypy=True,
                use_flake8=False,
                baseline=True,
            ),
        )
        codes = {item["code"] for item in result["issues"]}
        self.assertFalse(result["ok"])
        self.assertIn("assignment", codes)
        self.assertTrue(
            any(item["code"] == "return-value" for item in result["carried"]),
            result["carried"],
        )


if __name__ == "__main__":
    unittest.main()
