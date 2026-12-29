"""影响面分析：测试策略、Python 符号引用、Shell 动态引用与显式映射。"""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from fault_fix import impact


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        text=True,
        capture_output=True,
        check=True,
    )
    return proc.stdout


class TestImpact(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "user.email", "test@example.com")
        _git(self.repo, "config", "user.name", "Test")

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, rel: str, text: str) -> None:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def _commit(self, message: str = "base") -> None:
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", message)

    def test_python_business_without_test_is_blocking_in_review(self):
        self._write("pkg/app.py", "def f(x: int) -> int:\n    return x\n")
        self._commit()
        self._write("pkg/app.py", "def f(x: int) -> int:\n    return x + 1\n")
        result = impact.run_impact(
            self.repo,
            "HEAD",
            options=impact.ImpactOptions(mode="review"),
        )
        self.assertFalse(result["ok"])
        codes = [item["code"] for item in result["issues"]]
        self.assertIn("TEST001", codes)

    def test_waiver_turns_test_gap_into_warning(self):
        self._write("pkg/app.py", "def f(x: int) -> int:\n    return x\n")
        self._commit()
        self._write("pkg/app.py", "def f(x: int) -> int:\n    return x + 1\n")
        result = impact.run_impact(
            self.repo,
            "HEAD",
            options=impact.ImpactOptions(
                mode="review", test_waiver="无法在当前离线环境复现"
            ),
        )
        self.assertTrue(result["ok"])
        test_issue = [
            item for item in result["issues"] if item["code"] == "TEST001"
        ][0]
        self.assertEqual(test_issue["severity"], "warning")

    def test_removed_python_symbol_with_code_reference_blocks_review(self):
        self._write(
            "pkg/app.py",
            "def old_name(x: int) -> int:\n    return x\n",
        )
        self._write(
            "pkg/caller.py",
            "from pkg.app import old_name\n\n"
            "def caller() -> int:\n    return old_name(1)\n",
        )
        self._commit()
        self._write(
            "pkg/app.py",
            "def new_name(x: int) -> int:\n    return x\n",
        )
        self._write(
            "tests/test_app.py",
            "from pkg.app import new_name\n\n"
            "def test_new_name() -> None:\n    assert new_name(1) == 1\n",
        )
        result = impact.run_impact(
            self.repo,
            "HEAD",
            options=impact.ImpactOptions(mode="review"),
        )
        self.assertFalse(result["ok"])
        codes = [item["code"] for item in result["issues"]]
        self.assertIn("SYM001", codes)
        symbols = {item["name"]: item for item in result["symbols"]}
        self.assertTrue(symbols["old_name"]["blocking"])

    def test_plan_mode_records_symbol_references_without_blocking(self):
        self._write("pkg/app.py", "def old_name() -> int:\n    return 1\n")
        self._write(
            "pkg/caller.py",
            "from pkg.app import old_name\n\n"
            "def caller() -> int:\n    return old_name()\n",
        )
        self._commit()
        self._write("pkg/app.py", "def new_name() -> int:\n    return 1\n")
        self._write(
            "tests/test_app.py",
            "from pkg.app import new_name\n\n"
            "def test_new_name() -> None:\n    assert new_name() == 1\n",
        )
        result = impact.run_impact(
            self.repo,
            "HEAD",
            options=impact.ImpactOptions(mode="plan"),
        )
        self.assertFalse(
            any(item["code"] == "SYM001" for item in result["issues"])
        )
        symbols = {item["name"]: item for item in result["symbols"]}
        self.assertEqual(symbols["old_name"]["remaining_references"], 2)

    def test_shell_dynamic_reference_is_self_fix_warning(self):
        self._write("bin/run.sh", "#!/usr/bin/env bash\necho ok\n")
        self._commit()
        self._write(
            "bin/run.sh",
            "#!/usr/bin/env bash\ncmd=\"echo ok\"\neval \"$cmd\"\n",
        )
        result = impact.run_impact(
            self.repo,
            "HEAD",
            options=impact.ImpactOptions(mode="review"),
        )
        self.assertTrue(result["ok"])
        codes = [item["code"] for item in result["issues"]]
        self.assertIn("SHELL002", codes)
        self.assertTrue(result["shell_dynamic_hints"])

    def test_shell_baseline_dynamic_reference_is_not_reported(self):
        self._write(
            "bin/run.sh",
            "#!/usr/bin/env bash\neval \"$OLD_CMD\"\necho old\n",
        )
        self._commit()
        self._write(
            "bin/run.sh",
            "#!/usr/bin/env bash\neval \"$OLD_CMD\"\necho old\necho new\n",
        )
        result = impact.run_impact(
            self.repo,
            "HEAD",
            options=impact.ImpactOptions(mode="review"),
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["shell_dynamic_hints"], [])
        self.assertFalse(
            any(item["code"] == "SHELL002" for item in result["issues"])
        )

    def test_untracked_shell_dynamic_reference_is_reported(self):
        self._write("README.md", "base\n")
        self._commit("empty")
        self._write(
            "bin/new.sh",
            "#!/usr/bin/env bash\neval \"$CMD\"\n",
        )
        result = impact.run_impact(
            self.repo,
            "HEAD",
            options=impact.ImpactOptions(mode="review"),
        )
        self.assertTrue(result["ok"])
        self.assertEqual(
            [(item["path"], item["line"]) for item in result["shell_dynamic_hints"]],
            [("bin/new.sh", 2)],
        )

    def test_shell_syntax_pass_marks_policy_satisfied(self):
        self._write("bin/run.sh", "#!/usr/bin/env bash\necho ok\n")
        self._commit()
        self._write("bin/run.sh", "#!/usr/bin/env bash\necho changed\n")
        result = impact.run_impact(
            self.repo,
            "HEAD",
            options=impact.ImpactOptions(mode="review"),
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["shell_check"]["ok"])
        policy = next(
            item
            for item in result["changed_files"]
            if item["path"] == "bin/run.sh"
        )["test_policy"]
        self.assertTrue(policy["satisfied"])

    def test_shell_syntax_failure_blocks_review(self):
        self._write("bin/run.sh", "#!/usr/bin/env bash\necho ok\n")
        self._commit()
        self._write("bin/run.sh", "#!/usr/bin/env bash\nif then\n")
        result = impact.run_impact(
            self.repo,
            "HEAD",
            options=impact.ImpactOptions(mode="review"),
        )
        self.assertFalse(result["ok"])
        self.assertFalse(result["shell_check"]["ok"])
        self.assertIn(
            "SHELL001",
            [item["code"] for item in result["issues"]],
        )
        policy = next(
            item
            for item in result["changed_files"]
            if item["path"] == "bin/run.sh"
        )["test_policy"]
        self.assertFalse(policy["satisfied"])

    def test_explicit_symbol_mapping_only_docs_reference_is_warning(self):
        self._write("docs/design.md", "old_name is used here\n")
        self._write("pkg/app.py", "def old_name() -> int:\n    return 1\n")
        self._commit()
        self._write("pkg/app.py", "def new_name() -> int:\n    return 1\n")
        self._write(
            "tests/test_app.py",
            "from pkg.app import new_name\n\n"
            "def test_new_name() -> None:\n    assert new_name() == 1\n",
        )
        result = impact.run_impact(
            self.repo,
            "HEAD",
            options=impact.ImpactOptions(
                mode="review", symbols=(("old_name", "new_name"),)
            ),
        )
        self.assertTrue(result["ok"])
        symbols = {item["name"]: item for item in result["symbols"]}
        self.assertEqual(symbols["old_name"]["blocking_references"], 0)
        codes = [item["code"] for item in result["issues"]]
        self.assertIn("SYM002", codes)


if __name__ == "__main__":
    unittest.main()
