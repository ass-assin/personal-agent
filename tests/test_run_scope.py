#!/usr/bin/env python3
"""历史报告隔离解析与工作目录布局测试。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bwrap_agent.core.isolation.policy import Policy
from bwrap_agent.core.isolation import run_scope


def _write(path: Path, text: str = "{}\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class TestRunScope(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.policy = Policy(
            mode="workspace-write",
            writable=(self.work,),
            ro_roots=(self.root,),
            cwd=self.root,
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_single_line_midline_output_dir_variants(self):
        expected = self.work / "DEMO-005" / "analysis"
        task_texts = [
            "当前任务：请把结果放到 work/DEMO-005，输出目录：work/DEMO-005/analysis，完成后继续",
            "任务，输出目录: work/DEMO-005/analysis; 后续读取",
            "任务、输出目录：work/DEMO-005/analysis、后续读取",
            "任务 输出目录：`work/DEMO-005/analysis`, 后续读取",
            '任务；输出目录："work/DEMO-005/analysis"；后续读取',
            "- 输出目录：work/DEMO-005/analysis",
            "  输出目录：work/DEMO-005/analysis",
            "任务，输出目录：work/DEMO-005/analysis,日志目录：work/DEMO-005/faults",
        ]
        for task in task_texts:
            with self.subTest(task=task):
                self.assertEqual(run_scope.task_output_dir(self.policy, task), expected)

    def test_real_task_text_with_midline_field(self):
        task = (
            "当前日志采集结果和故障定界结果在两个目录下，能不能合并到一个大目录的子目录中，"
            "如work/DEMO-005/faults，work/DEMO-005/analysis，定界时直接从这个大目录中获取即可，"
            "输出目录：work/DEMO-005/analysis，日志目录：work/DEMO-005/faults；完成后继续。"
        )
        self.assertEqual(
            run_scope.task_output_dir(self.policy, task),
            self.work / "DEMO-005" / "analysis",
        )

    def test_malformed_output_field_fails_closed(self):
        for task in (
            "任务，输出目录：",
            "任务，输出目录：，后续",
            "任务；输出目录：``",
            "输出目录:   ; 后续",
            '任务，输出目录："work/DEMO-005/analysis',
            "任务，输出目录：'work/DEMO-005/analysis",
        ):
            with self.subTest(task=task):
                with self.assertRaises(ValueError):
                    run_scope.task_output_dir(self.policy, task)

    def test_no_declared_field_does_not_activate_isolation(self):
        self.assertIsNone(
            run_scope.task_output_dir(
                self.policy,
                "请总结当前工作区，不要访问其他历史问题。",
            )
        )
        self.assertEqual(
            run_scope.apply_run_scope(self.policy, "普通分析任务"),
            self.policy,
        )

    def test_new_layout_hides_sibling_issue_directories(self):
        _write(self.work / "DEMO-001" / "analysis" / "task.json")
        _write(self.work / "DEMO-001" / "faults" / "manifest.json")
        _write(self.work / "DEMO-002" / "analysis" / "task.json")
        _write(self.work / "OTHER" / "task.json")
        _write(self.work / "misc" / "manifest.json")
        _write(self.root / "evals" / "runs" / "run.json")

        with patch.object(run_scope, "DEFAULT_WORKDIR", self.work), patch.object(
            run_scope, "PROJECT_ROOT", self.root
        ):
            scoped = run_scope.apply_run_scope(
                self.policy,
                "任务，输出目录：work/DEMO-001/analysis，后续读取",
            )

        self.assertTrue(scoped.is_hidden(self.work / "DEMO-002"))
        self.assertTrue(scoped.is_hidden(self.work / "OTHER"))
        self.assertTrue(scoped.is_hidden(self.work / "misc"))
        self.assertTrue(scoped.is_hidden(self.root / "evals" / "runs"))
        self.assertFalse(scoped.is_hidden(self.work / "DEMO-001"))
        self.assertFalse(scoped.is_hidden(self.work / "DEMO-001" / "analysis"))
        self.assertFalse(scoped.is_hidden(self.work / "DEMO-001" / "faults"))

    def test_legacy_layout_does_not_activate_isolation(self):
        _write(self.work / "analysis" / "DEMO-003" / "task.json")
        _write(self.work / "analysis" / "DEMO-004" / "task.json")

        with patch.object(run_scope, "DEFAULT_WORKDIR", self.work):
            scoped = run_scope.apply_run_scope(
                self.policy,
                "分析任务，输出目录：work/analysis/DEMO-003，完成",
            )

        self.assertEqual(scoped, self.policy)


if __name__ == "__main__":
    unittest.main()
