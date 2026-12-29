#!/usr/bin/env python3
"""daisy_fault_localization 外部工具的离线测试。"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from daisy_fault_localization.citation_resolver import CitationIndex
from daisy_fault_localization import cli
from daisy_fault_localization.artifact_check import check_artifacts
from daisy_fault_localization.branches import (
    join_hypothesis_branch,
    propose_hypothesis_branch,
)
from daisy_fault_localization.code_explore import validate_code_explore
from daisy_fault_localization.git_scan import parse_analyzed_files, scan_git_history
from daisy_fault_localization.log_tools import scan_log_overview, search_logs, slice_log
from daisy_fault_localization.report_builder import (
    build_report_from_draft,
    preflight_report_draft,
)
from daisy_fault_localization.report_validation import validate_report_file
from daisy_fault_localization.tasks import AnalysisTask, TaskError
from daisy_fault_localization.validation import validate_workflow
from daisy_fault_localization.workflow import (
    finalize_workflow,
    next_workflow,
    prepare_workspace,
)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def make_task(root: Path) -> AnalysisTask:
    daisy = root / "daisy"
    write(daisy / ".cursor" / "rules" / "common-ibugfix.mdc", "rule")
    write(daisy / ".cursor" / "rules" / "extract-key-information.mdc", "rule")
    logs = root / "logs"
    write(logs / "manifest.json", json.dumps({"status": "success"}))
    return AnalysisTask.from_values(
        issue_id="DEMO-001",
        daisy_root=str(daisy),
        logs_dir=str(logs),
        output_dir=str(root / "out"),
        issue_info={
            "tcf_scene": "一键式升级",
            "issue_involved_function": "改配",
        },
    )


def valid_report() -> dict[str, str]:
    return {
        "Conclusion": (
            "## 故障定界结论\n\n"
            "### 归属组件\n\n"
            "- **组件名称**：非故障\n"
            "- **置信度**：中\n"
        ),
        "Process": (
            "## 详细分析\n\n"
            "### 定界依据\n\n依据日志。\n\n"
            "### 核心日志证据\n\n关键证据。\n\n"
            "### 排查过程\n\n"
            "#### 1. 日志分析过程\n\n日志过程。\n\n"
            "#### 2. 代码分析过程\n\n代码过程。\n\n"
            "#### 3. 历史提交变更分析\n\n历史过程。\n\n"
            "#### 4. 矛盾点分析\n\n矛盾分析。\n\n"
            "#### 5. 关键发现和根因推断\n\n结论。\n"
        ),
    }


class TestTasksAndPrepare(unittest.TestCase):
    def test_task_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = make_task(root)
            self.assertEqual(task.issue_id, "DEMO-001")
            self.assertEqual(task.output_dir, (root / "out").resolve())
            with self.assertRaises(TaskError):
                AnalysisTask.from_values(
                    issue_id="../bad",
                    daisy_root=str(task.daisy_root),
                    logs_dir=str(task.logs_dir),
                    output_dir=str(root / "x"),
                    issue_info=task.issue_info,
                )
            with self.assertRaises(TaskError):
                AnalysisTask.from_values(
                    issue_id="DEMO-001",
                    daisy_root=str(task.daisy_root),
                    logs_dir=str(task.logs_dir),
                    output_dir=str(task.daisy_root / "inside"),
                    issue_info=task.issue_info,
                )

    def test_prepare_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            summary = prepare_workspace(task)
            self.assertEqual(summary["warnings"], [])
            plan = json.loads(Path(summary["spawn_plan"]).read_text(encoding="utf-8"))
            stages = {stage["role"]: stage for stage in plan["stages"]}
            self.assertEqual(
                set(stages), {"kb", "log-key-facts", "log", "code-explore"}
            )
            self.assertEqual(stages["code-explore"]["max_seconds"], 1500)
            self.assertEqual(stages["code-explore"]["max_steps"], 120)
            self.assertEqual(
                stages["code-explore"]["checkpoint_fraction"], 0.7
            )
            self.assertEqual(stages["log-key-facts"]["max_seconds"], 420)
            conditional = {
                stage["role"]: stage for stage in plan["conditional_stages"]
            }
            self.assertNotIn("code-read", conditional)
            self.assertEqual(conditional["git"]["depends_on"], ["code-explore"])
            self.assertEqual(conditional["git"]["when"], "component == Daisy组件（最终归属组件；非 Daisy 不运行）")
            self.assertIn("git-scan --task", plan["git_scan"]["command"])
            self.assertNotIn("issue_scope", plan)
            self.assertNotIn("log_pre_scan", plan["pre_scan"])
            self.assertNotIn("orchestration", plan)
            self.assertNotIn("component_gate", plan)
            self.assertIn("code_explore_artifact_check", plan)
            self.assertIn(
                "--role kb --role log-key-facts --role code-explore",
                plan["code_explore_artifact_check"]["command"],
            )
            self.assertIn("build-report --task", plan["report"]["build_command"])
            self.assertIn(
                "validate --task",
                plan["report"]["validation_command"],
            )
            self.assertIn("--require-report", plan["report"]["validation_command"])
            self.assertEqual(
                plan["state_file"],
                str(task.output_dir / "artifacts" / "workflow_state.json"),
            )
            self.assertIn("next", plan["controller"]["next_command"])
            self.assertIn("finalize", plan["controller"]["finalize_command"])
            for prompt_path in summary["prompts"].values():
                self.assertTrue(Path(prompt_path).is_file())
            prompt = Path(summary["prompts"]["log"]).read_text(encoding="utf-8")
            self.assertIn(str(task.daisy_root), prompt)
            self.assertNotIn("{daisy_root}", prompt)
            self.assertNotIn("log_scope", prompt)
            self.assertIn("head -1", prompt)
            self.assertIn("tail -1", prompt)
            self.assertIn("log-slice", prompt)
            self.assertIn("不要用 python heredoc", prompt)
            code_prompt = Path(summary["prompts"]["code-explore"]).read_text(
                encoding="utf-8"
            )
            self.assertIn("findings", code_prompt)
            self.assertIn("claim", code_prompt)
            self.assertIn("unresolved", code_prompt)
            self.assertIn("不能写成字符串数组", code_prompt)
            self.assertIn("codegraph_explore", code_prompt)
            self.assertIn("mcp_load_tools", code_prompt)

    def test_prepare_rejects_failed_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            (task.logs_dir / "manifest.json").write_text(
                json.dumps({"status": "failed"}), encoding="utf-8"
            )
            with self.assertRaises(TaskError):
                prepare_workspace(task)

    def test_cli_prepare_defaults_from_issue_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            issue_root = root / "work" / "DEMO-007"
            daisy = root / "daisy"
            write(daisy / ".cursor" / "rules" / "common-ibugfix.mdc", "rule")
            write(
                daisy / ".cursor" / "rules" / "extract-key-information.mdc",
                "rule",
            )
            write(
                issue_root / "faults" / "manifest.json",
                json.dumps({"status": "success"}),
            )
            info = {
                "tcf_scene": "一键式升级",
                "issue_involved_function": "改配",
            }
            stdout = StringIO()
            with redirect_stdout(stdout), redirect_stderr(StringIO()):
                code = cli.main(
                    [
                        "prepare",
                        "--issue-root",
                        str(issue_root),
                        "--daisy-root",
                        str(daisy),
                        "--issue-info-json",
                        json.dumps(info),
                    ]
                )
            self.assertEqual(code, 0)
            task = AnalysisTask.load(issue_root / "analysis" / "task.json")
            self.assertEqual(task.issue_id, "DEMO-007")
            self.assertEqual(task.logs_dir, (issue_root / "faults").resolve())
            self.assertEqual(
                task.output_dir, (issue_root / "analysis").resolve()
            )

    def test_cli_prepare_explicit_dirs_override_issue_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            issue_root = root / "work" / "DEMO-008"
            daisy = root / "daisy"
            write(daisy / ".cursor" / "rules" / "common-ibugfix.mdc", "rule")
            write(
                daisy / ".cursor" / "rules" / "extract-key-information.mdc",
                "rule",
            )
            logs = root / "custom_logs"
            output = root / "custom_analysis"
            write(logs / "manifest.json", json.dumps({"status": "success"}))
            info = {
                "tcf_scene": "一键式升级",
                "issue_involved_function": "改配",
            }
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                code = cli.main(
                    [
                        "prepare",
                        "--issue-root",
                        str(issue_root),
                        "--logs-dir",
                        str(logs),
                        "--output-dir",
                        str(output),
                        "--daisy-root",
                        str(daisy),
                        "--issue-info-json",
                        json.dumps(info),
                    ]
                )
            self.assertEqual(code, 0)
            task = AnalysisTask.load(output / "task.json")
            self.assertEqual(task.issue_id, "DEMO-008")
            self.assertEqual(task.logs_dir, logs.resolve())
            self.assertEqual(task.output_dir, output.resolve())

    def test_cli_prepare_daisy_root_defaults_when_not_provided(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            issue_root = root / "work" / "DEMO-009"
            daisy = root / "default_daisy"
            write(daisy / ".cursor" / "rules" / "common-ibugfix.mdc", "rule")
            write(
                daisy / ".cursor" / "rules" / "extract-key-information.mdc",
                "rule",
            )
            write(
                issue_root / "faults" / "manifest.json",
                json.dumps({"status": "success"}),
            )
            info = {
                "tcf_scene": "一键式升级",
                "issue_involved_function": "改配",
            }
            with mock.patch.object(cli, "DEFAULT_DAISY_ROOT", str(daisy)), \
                    mock.patch.dict("os.environ", {"DAISY_ROOT": ""}):
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    code = cli.main(
                        [
                            "prepare",
                            "--issue-root",
                            str(issue_root),
                            "--issue-info-json",
                            json.dumps(info),
                        ]
                    )
            self.assertEqual(code, 0)
            task = AnalysisTask.load(issue_root / "analysis" / "task.json")
            self.assertEqual(task.daisy_root, daisy.resolve())

    def test_cli_prepare_daisy_root_env_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            issue_root = root / "work" / "DEMO-010"
            daisy = root / "env_daisy"
            write(daisy / ".cursor" / "rules" / "common-ibugfix.mdc", "rule")
            write(
                daisy / ".cursor" / "rules" / "extract-key-information.mdc",
                "rule",
            )
            write(
                issue_root / "faults" / "manifest.json",
                json.dumps({"status": "success"}),
            )
            info = {
                "tcf_scene": "一键式升级",
                "issue_involved_function": "改配",
            }
            with mock.patch.object(cli, "DEFAULT_DAISY_ROOT", str(root / "missing")), \
                    mock.patch.dict("os.environ", {"DAISY_ROOT": str(daisy)}):
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    code = cli.main(
                        [
                            "prepare",
                            "--issue-root",
                            str(issue_root),
                            "--issue-info-json",
                            json.dumps(info),
                        ]
                    )
            self.assertEqual(code, 0)
            task = AnalysisTask.load(issue_root / "analysis" / "task.json")
            self.assertEqual(task.daisy_root, daisy.resolve())

    def test_cli_prepare_requires_issue_identifier(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            daisy = root / "daisy"
            stderr = StringIO()
            with redirect_stdout(StringIO()), redirect_stderr(stderr):
                code = cli.main(
                    [
                        "prepare",
                        "--daisy-root",
                        str(daisy),
                        "--issue-info-json",
                        '{"tcf_scene": "一键式升级"}',
                    ]
                )
            self.assertEqual(code, 2)
            self.assertIn("--issue-id", stderr.getvalue())


class TestGitScan(unittest.TestCase):
    def test_parse_analyzed_files(self):
        text = (
            "ANALYZED_FILES: a.py, b.py\n"
            "ANALYZED_FILES: `pkg/c.py`，`pkg/d.py`\n"
        )
        self.assertEqual(
            parse_analyzed_files(text), ["pkg/c.py", "pkg/d.py"]
        )
        self.assertIsNone(parse_analyzed_files("no marker"))

    @unittest.skipUnless(shutil.which("git"), "git not installed")
    def test_git_scan_real_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            source = task.daisy_root / "pkg" / "sample.py"
            write(source, "print('v1')\n")
            subprocess.run(
                ["git", "init", "-q", str(task.daisy_root)], check=True
            )
            subprocess.run(
                ["git", "-C", str(task.daisy_root), "config", "user.email", "t@example.com"],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(task.daisy_root), "config", "user.name", "Tester"],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(task.daisy_root), "add", "pkg/sample.py"],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(task.daisy_root), "commit", "-q", "-m", "fix sample"],
                check=True,
            )
            code_files = task.output_dir / "artifacts" / "code_files.md"
            write(code_files, "ANALYZED_FILES: pkg/sample.py\n")
            result = scan_git_history(task)
            self.assertEqual(result["status"], "ok")
            output = Path(result["output"])
            self.assertTrue(output.is_file())
            text = output.read_text(encoding="utf-8")
            self.assertIn("pkg/sample.py", text)
            self.assertIn("fix sample", text)
            self.assertIn("print('v1')", text)

    def test_git_scan_non_git_is_not_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            write(task.daisy_root / "pkg" / "sample.py", "x\n")
            write(
                task.output_dir / "artifacts" / "code_files.md",
                "ANALYZED_FILES: pkg/sample.py\n",
            )
            result = scan_git_history(task)
            self.assertIn(result["status"], {"not_git", "ok"})
            if result["status"] == "not_git":
                self.assertIn(
                    "不是可读取的 Git 工作区",
                    Path(result["output"]).read_text(encoding="utf-8"),
                )


class TestLogTools(unittest.TestCase):
    def test_overview_and_slice_by_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            log = task.logs_dir / "cleaned" / "calla.log"
            write(
                log,
                "2026-12-23 09:59:00 before\n"
                "2026-12-23 10:00:00 in\n"
                "2026-12-23 10:01:00 after\n",
            )
            overview = scan_log_overview(task)
            self.assertEqual(overview["file_count"], 1)
            self.assertEqual(overview["total_lines"], 3)
            data = json.loads(Path(overview["json_artifact"]).read_text(encoding="utf-8"))
            self.assertEqual(data["files"][0]["first_timestamp"], "2026-12-23 09:59:00")
            self.assertEqual(data["files"][0]["last_timestamp"], "2026-12-23 10:01:00")
            result = slice_log(
                task,
                file="cleaned/calla.log",
                start_time="2026-12-23 10:00:00",
                end_time="2026-12-23 10:00:30",
            )
            self.assertEqual(result["total_lines"], 3)
            self.assertEqual(result["returned"], 1)
            self.assertEqual(result["lines"][0]["line"], 2)

    def test_log_slice_basename_ambiguity(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            write(task.logs_dir / "cleaned" / "a" / "same.log", "a\n")
            write(task.logs_dir / "cleaned" / "b" / "same.log", "b\n")
            with self.assertRaises(TaskError):
                slice_log(task, file="same.log", start_line=1)

    def test_log_search_large_file_and_time_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            write(
                task.logs_dir / "manifest.json",
                json.dumps({"status": "success", "master_node": "192.168.32.155"}),
            )
            log = task.logs_dir / "cleaned" / "calla.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("w", encoding="utf-8") as handle:
                handle.write(("2026-12-23 09:59:00 padding\n") * 100000)
                handle.write("2026-12-23 10:00:00 target-error\n")
                handle.write("2026-12-23 10:01:00 after-error\n")
            self.assertGreater(log.stat().st_size, 2_097_152)
            result = search_logs(
                task,
                pattern="error",
                start_time="2026-12-23 10:00:00",
                end_time="2026-12-23 10:00:30",
            )
            self.assertEqual(result["returned"], 1)
            self.assertEqual(result["matches"][0]["line"], 100001)
            self.assertEqual(
                result["matches"][0]["relative_path"], "cleaned/calla.log"
            )
            overview = scan_log_overview(task)
            data = json.loads(
                Path(overview["json_artifact"]).read_text(encoding="utf-8")
            )
            self.assertEqual(
                data["manifest"]["master_node"], "192.168.32.155"
            )


class TestCitationResolver(unittest.TestCase):
    def test_unique_basename_and_ambiguous(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            log = task.logs_dir / "cleaned" / "unique.log"
            write(log, "x\n")
            source = task.daisy_root / "pkg" / "a" / "same.py"
            other = task.daisy_root / "pkg" / "b" / "same.py"
            write(source, "x\n")
            write(other, "x\n")
            resolver = CitationIndex(task)
            self.assertEqual(resolver.resolve("unique.log").status, "resolved")
            ambiguous = resolver.resolve("same.py")
            self.assertEqual(ambiguous.status, "ambiguous")
            self.assertEqual(len(ambiguous.candidates), 2)


class TestCodeExploreValidation(unittest.TestCase):
    def _valid(self):
        return {
            "schema_version": "1.0",
            "summary": "测试",
            "coverage": {
                "searched_roots": ["pkg"],
                "limited": False,
                "limits": [],
            },
            "files": [{"path": "pkg/sample.py", "symbols": ["f"]}],
            "call_chains": [],
            "findings": [],
            "unresolved": [],
        }

    def test_valid_and_invalid_enum(self):
        data = self._valid()
        self.assertEqual(validate_code_explore(data), [])
        data["findings"] = [{"claim": "推断", "kind": "guess"}]
        data["unresolved"] = [{"topic": "未确认", "status": "maybe"}]
        errors = validate_code_explore(data)
        self.assertTrue(any("kind" in error for error in errors))
        self.assertTrue(any("unresolved[0].status" in error for error in errors))

    def test_chain_requires_file_and_line(self):
        data = self._valid()
        data["call_chains"] = [
            {
                "id": "C1",
                "title": "测试链",
                "status": "executed",
                "confidence": "high",
                "entry": {"file": "pkg/sample.py", "line": 0},
                "steps": [{"file": "pkg/other.py", "line": 2}],
            }
        ]
        errors = validate_code_explore(data)
        self.assertTrue(any("entry.line" in error for error in errors))

    def test_symbols_and_chain_symbols_must_be_nonempty_strings(self):
        data = self._valid()
        data["files"] = [{"path": "pkg/sample.py", "symbols": [""]}]
        data["call_chains"] = [
            {
                "id": "C1",
                "title": "测试链",
                "status": "executed",
                "confidence": "high",
                "entry": {
                    "file": "pkg/sample.py",
                    "line": 1,
                    "symbol": " ",
                },
                "steps": [
                    {
                        "file": "pkg/other.py",
                        "line": 2,
                        "symbol": "",
                    }
                ],
            }
        ]
        errors = validate_code_explore(data)
        self.assertTrue(any("files[0].symbols" in error for error in errors))
        self.assertTrue(any("entry.symbol" in error for error in errors))
        self.assertTrue(any("steps[0].symbol" in error for error in errors))

    def test_finding_claim_and_unresolved_objects_are_required(self):
        data = self._valid()
        data["findings"] = [{"text": "alias", "kind": "fact"}]
        data["unresolved"] = ["not-an-object"]
        errors = validate_code_explore(data)
        self.assertTrue(any("findings[0].claim" in error for error in errors))
        self.assertTrue(any("unresolved[0] 必须是对象" in error for error in errors))

    def test_schema_version_summary_and_coverage_match_guidance(self):
        data = self._valid()
        data["schema_version"] = "2.0"
        data["summary"] = "  "
        data["coverage"] = {"limited": False}
        errors = validate_code_explore(data)
        self.assertTrue(any("schema_version" in error for error in errors))
        self.assertTrue(any("summary" in error for error in errors))
        self.assertTrue(any("coverage.searched_roots" in error for error in errors))
        self.assertTrue(any("coverage.limits" in error for error in errors))

    def test_artifact_check_blocks_invalid_code_explore_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            artifacts = task.output_dir / "artifacts"
            write(artifacts / "knowledge_summary.md", "READ_DOCS: 1\n知识\n")
            write(artifacts / "log_analysis_report.md", "日志\n")
            write(artifacts / "log_key_facts.md", "window_start: 2026-12-26 17:30:00\nwindow_end: 2026-12-26 17:56:00\n失败 timeout\n证据: sample.log:1\n")
            write(artifacts / "code_analysis.md", "代码\n")
            write(
                artifacts / "code_explore.json",
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "summary": "坏结构",
                        "coverage": {},
                        "files": [],
                        "call_chains": [],
                        "findings": [{"text": "wrong", "kind": "fact"}],
                        "unresolved": [],
                    },
                    ensure_ascii=False,
                ),
            )
            summary = check_artifacts(
                task, roles=["kb", "log", "code-explore"]
            )
            self.assertEqual(summary["status"], "attention")
            record = next(
                item for item in summary["files"] if item["role"] == "code-explore"
            )
            self.assertFalse(record["structured_valid"])
            self.assertTrue(record["structured_errors"])


class TestArtifactCheckState(unittest.TestCase):
    def test_code_explore_check_requires_stage1_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            artifacts = task.output_dir / "artifacts"
            write(artifacts / "knowledge_summary.md", "READ_DOCS: 1\n知识\n")
            write(artifacts / "log_analysis_report.md", "日志\n")
            write(artifacts / "log_key_facts.md", "window_start: 2026-12-26 17:30:00\nwindow_end: 2026-12-26 17:56:00\n失败 timeout\n证据: sample.log:1\n")
            write(artifacts / "code_analysis.md", "代码\n")
            write(
                artifacts / "code_explore.json",
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "summary": "结构化产物",
                        "coverage": {"searched_roots": ["pkg"], "limits": []},
                        "files": [],
                        "call_chains": [],
                        "findings": [],
                        "unresolved": [],
                    },
                    ensure_ascii=False,
                ),
            )
            summary = check_artifacts(
                task, roles=["kb", "log", "code-explore"]
            )
            self.assertEqual(summary["status"], "attention")
            self.assertFalse(summary["stage1_gate"]["passed"])
            self.assertTrue(
                any("阶段1 gate 未通过" in issue for issue in summary["issues"])
            )

    def test_worker_timeout_history_stays_partial_after_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            artifacts = task.output_dir / "artifacts"
            write(artifacts / "knowledge_summary.md", "READ_DOCS: 1\n知识\n")
            write(artifacts / "log_analysis_report.md", "日志\n")
            write(artifacts / "log_key_facts.md", "window_start: 2026-12-26 17:30:00\nwindow_end: 2026-12-26 17:56:00\n失败 timeout\n证据: sample.log:1\n")
            stage1 = check_artifacts(
                task,
                roles=["kb", "log"],
                worker_statuses={"kb": "completed", "log": "timeout"},
                allow_partial=True,
            )
            self.assertEqual(stage1["status"], "partial")
            write(artifacts / "code_analysis.md", "代码\n")
            write(
                artifacts / "code_explore.json",
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "summary": "结构化产物",
                        "coverage": {"searched_roots": ["pkg"], "limits": []},
                        "files": [],
                        "call_chains": [],
                        "findings": [],
                        "unresolved": [],
                    },
                    ensure_ascii=False,
                ),
            )
            stage2 = check_artifacts(
                task,
                roles=["kb", "log", "code-explore"],
                worker_statuses={
                    "log": "completed",
                    "code-explore": "completed",
                },
                worker_notes={"log": "超时后恢复"},
                allow_partial=True,
            )
            self.assertEqual(stage2["status"], "partial")
            self.assertIn("log", stage2["degraded_workers"])
            self.assertTrue(stage2["stage1_gate"]["passed"])
            state = json.loads(
                (artifacts / "workflow_state.json").read_text(encoding="utf-8")
            )
            log_statuses = [
                event["status"]
                for event in state["workers"]["log"]["events"]
            ]
            self.assertIn("timeout", log_statuses)
            self.assertEqual(log_statuses[-1], "completed")
            self.assertGreaterEqual(len(state["checks"]), 2)

    def test_auto_completes_worker_when_artifact_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            artifacts = task.output_dir / "artifacts"
            write(artifacts / "knowledge_summary.md", "READ_DOCS: 1\n知识\n")
            write(artifacts / "log_analysis_report.md", "日志\n")
            write(artifacts / "log_key_facts.md", "window_start: 2026-12-26 17:30:00\nwindow_end: 2026-12-26 17:56:00\n失败 timeout\n证据: sample.log:1\n")
            summary = check_artifacts(
                task,
                roles=["kb", "log"],
                worker_statuses={"log": "timeout"},
                allow_partial=True,
            )
            self.assertEqual(summary["status"], "partial")
            state = json.loads(
                (artifacts / "workflow_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                state["workers"]["kb"]["current_status"], "completed"
            )
            # 显式记录的超时历史不能被自动完成覆盖。
            self.assertEqual(
                state["workers"]["log"]["current_status"], "timeout"
            )


class TestReportValidation(unittest.TestCase):
    def test_valid_report_and_artifact_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "report.json"
            report.write_text(
                json.dumps(valid_report(), ensure_ascii=False), encoding="utf-8"
            )
            result = validate_report_file(report, artifacts_dir=root / "artifacts")
            self.assertTrue(result.valid)
            self.assertEqual(result.component, "非故障")
            self.assertEqual(result.confidence, "中")
            self.assertTrue(result.warnings)
            strict = validate_report_file(
                report, artifacts_dir=root / "artifacts", require_artifacts=True
            )
            self.assertFalse(strict.valid)

    def test_invalid_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "report.json"
            data = valid_report()
            data["Conclusion"] = "结论"
            data["Extra"] = "not allowed"
            report.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            result = validate_report_file(report)
            self.assertFalse(result.valid)
            self.assertTrue(any("不允许的顶级字段" in error for error in result.errors))
            self.assertTrue(any("章节标题" in error for error in result.errors))


class TestComponentGatedReportBuilder(unittest.TestCase):
    def _write_base_artifacts(self, task: AnalysisTask) -> Path:
        artifacts = task.output_dir / "artifacts"
        write(artifacts / "knowledge_summary.md", "READ_DOCS: 1\ncontent\n")
        write(artifacts / "log_analysis_report.md", "content\n")
        write(artifacts / "log_key_facts.md", "window_start: 2026-12-26 17:30:00\nwindow_end: 2026-12-26 17:56:00\n失败 timeout\n证据: sample.log:1\n")
        stage1 = check_artifacts(
            task,
            roles=["kb", "log"],
            worker_statuses={"kb": "completed", "log": "completed"},
        )
        self.assertEqual(stage1["status"], "ok")
        write(artifacts / "code_analysis.md", "content\n")
        write(
            artifacts / "code_explore.json",
            json.dumps(
                {
                    "schema_version": "1.0",
                    "summary": "测试结构化产物",
                    "coverage": {"searched_roots": ["pkg"], "limits": []},
                    "files": [{"path": "pkg/sample.py", "symbols": []}],
                    "call_chains": [],
                    "findings": [],
                    "unresolved": [],
                },
                ensure_ascii=False,
            ),
        )
        stage2 = check_artifacts(
            task,
            roles=["kb", "log", "code-explore"],
            worker_statuses={"code-explore": "completed"},
        )
        self.assertEqual(stage2["status"], "ok")
        write(task.logs_dir / "cleaned" / "calla.log", "2026-12-23 10:00:00 test\n")
        write(task.daisy_root / "pkg" / "sample.py", "print('x')\n")
        return artifacts

    def _draft(self, task: AnalysisTask, component: str) -> dict:
        sections = {
            "basis": "日志证据。",
            "core_log_evidence": "cleaned/calla.log:1",
            "log_analysis": "日志过程。",
            "code_analysis": "代码过程。",
            "git_analysis": "未执行 Git 历史分析。" if component != "Daisy组件" else "历史过程。",
            "contradiction_analysis": "无。",
            "root_cause_inference": "结论。",
        }
        draft = {
            "component": component,
            "confidence": "中",
            "conclusion_summary": "结论摘要。",
            "sections": sections,
        }
        if component == "Daisy组件":
            draft["daisy"] = {
                "location": "pkg/sample.py:1",
                "root_cause": "测试根因",
                "trigger_condition": "测试触发",
                "call_chain": "入口 -> 失败点",
            }
        return draft

    def test_only_daisy_component_requires_code_and_git_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            artifacts = self._write_base_artifacts(task)
            draft = task.output_dir / "report_draft.json"
            write(draft, json.dumps(self._draft(task, "非故障"), ensure_ascii=False))
            result = build_report_from_draft(task, draft_path=draft)
            report = Path(result["report"])
            validation = validate_report_file(
                report,
                artifacts_dir=artifacts,
                require_artifacts=True,
            )
            self.assertTrue(validation.valid, validation.errors)

            write(
                draft,
                json.dumps(self._draft(task, "Daisy组件"), ensure_ascii=False),
            )
            result = build_report_from_draft(task, draft_path=draft)
            report = Path(result["report"])
            validation = validate_report_file(
                report,
                artifacts_dir=artifacts,
                require_artifacts=True,
            )
            self.assertFalse(validation.valid)
            self.assertTrue(
                any(name in e for e in validation.errors for name in ("code_files.md", "git_history_analysis.md"))
            )
            write(artifacts / "code_files.md", "content\n")
            write(artifacts / "git_history_analysis.md", "git\n")
            validation = validate_report_file(
                report,
                artifacts_dir=artifacts,
                require_artifacts=True,
            )
            self.assertTrue(validation.valid, validation.errors)

    def test_partial_requires_allow_partial_and_report_disclosure(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            artifacts = task.output_dir / "artifacts"
            write(
                artifacts / "knowledge_summary.md",
                "READ_DOCS: 1\ncontent\n",
            )
            write(artifacts / "log_analysis_report.md", "content\n")
            write(artifacts / "log_key_facts.md", "window_start: 2026-12-26 17:30:00\nwindow_end: 2026-12-26 17:56:00\n失败 timeout\n证据: sample.log:1\n")
            stage1 = check_artifacts(
                task,
                roles=["kb", "log"],
                worker_statuses={"kb": "completed", "log": "timeout"},
                allow_partial=True,
            )
            self.assertEqual(stage1["status"], "partial")
            write(artifacts / "code_analysis.md", "content\n")
            write(
                artifacts / "code_explore.json",
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "summary": "测试结构化产物",
                        "coverage": {"searched_roots": ["pkg"], "limits": []},
                        "files": [{"path": "pkg/sample.py", "symbols": []}],
                        "call_chains": [],
                        "findings": [],
                        "unresolved": [],
                    },
                    ensure_ascii=False,
                ),
            )
            stage2 = check_artifacts(
                task,
                roles=["kb", "log", "code-explore"],
                worker_statuses={
                    "log": "completed",
                    "code-explore": "completed",
                },
                worker_notes={"log": "超时后恢复"},
                allow_partial=True,
            )
            self.assertEqual(stage2["status"], "partial")
            write(
                task.logs_dir / "cleaned" / "calla.log",
                "2026-12-23 10:00:00 test\n",
            )
            write(task.daisy_root / "pkg" / "sample.py", "print('x')\n")
            draft = task.output_dir / "report_draft.json"
            payload = self._draft(task, "非故障")
            write(draft, json.dumps(payload, ensure_ascii=False))
            report = Path(
                build_report_from_draft(task, draft_path=draft)["report"]
            )
            validation = validate_report_file(
                report,
                artifacts_dir=artifacts,
                require_artifacts=True,
            )
            self.assertFalse(validation.valid)
            self.assertTrue(
                any("partial" in error for error in validation.errors)
            )
            payload["sections"]["log_analysis"] = (
                "日志过程。降级：log worker 曾超时，时间窗覆盖受限。"
            )
            write(draft, json.dumps(payload, ensure_ascii=False))
            report = Path(
                build_report_from_draft(task, draft_path=draft)["report"]
            )
            validation = validate_report_file(
                report,
                artifacts_dir=artifacts,
                require_artifacts=True,
                allow_partial=True,
            )
            self.assertTrue(validation.valid, validation.errors)

    def test_builder_normalizes_citation_to_absolute_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            source = task.daisy_root / "pkg" / "sample.py"
            write(source, "print('x')\n")
            draft = task.output_dir / "report_draft.json"
            data = self._draft(task, "非故障")
            data["sections"]["core_log_evidence"] = "pkg/sample.py:1"
            write(draft, json.dumps(data, ensure_ascii=False))
            result = build_report_from_draft(task, draft_path=draft)
            report_text = Path(result["report"]).read_text(encoding="utf-8")
            self.assertIn(f"{source.resolve()}:1", report_text)

    def test_builder_rejects_unresolved_and_ambiguous_citations(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            write(task.daisy_root / "pkg" / "a" / "same.py", "x\n")
            write(task.daisy_root / "pkg" / "b" / "same.py", "x\n")
            draft = task.output_dir / "report_draft.json"
            data = self._draft(task, "非故障")
            data["sections"]["core_log_evidence"] = "missing.py:1"
            write(draft, json.dumps(data, ensure_ascii=False))
            with self.assertRaises(TaskError) as missing:
                build_report_from_draft(task, draft_path=draft)
            self.assertIn("missing.py", str(missing.exception))

            data["sections"]["core_log_evidence"] = "same.py:1"
            write(draft, json.dumps(data, ensure_ascii=False))
            with self.assertRaises(TaskError) as ambiguous:
                build_report_from_draft(task, draft_path=draft)
            self.assertIn("ambiguous", str(ambiguous.exception))

    def test_preflight_normalizes_and_rejects_before_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            write(task.logs_dir / "cleaned" / "calla.log", "2026-12-23 10:00:00 x\n")
            draft = task.output_dir / "report_draft.json"
            data = self._draft(task, "非故障")
            write(draft, json.dumps(data, ensure_ascii=False))
            first = preflight_report_draft(task, draft_path=draft)
            self.assertTrue(first["citations_normalized"])
            normalized = json.loads(draft.read_text(encoding="utf-8"))
            self.assertIn(
                str((task.logs_dir / "cleaned" / "calla.log").resolve()),
                normalized["sections"]["core_log_evidence"],
            )
            second = preflight_report_draft(task, draft_path=draft)
            self.assertFalse(second["citations_normalized"])
            evidence = json.loads(
                (task.output_dir / "artifacts" / "citation_evidence.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(evidence["citation_count"], 1)
            entry = evidence["citations"][0]
            self.assertTrue(entry["claim_contexts"])
            self.assertIn("semantic_check", entry)
            self.assertIn("overlap_tokens", entry["semantic_check"])

            data["sections"]["core_log_evidence"] = "missing.py:1"
            write(draft, json.dumps(data, ensure_ascii=False))
            with self.assertRaises(TaskError) as missing:
                preflight_report_draft(task, draft_path=draft, write=False)
            self.assertIn("预检失败", str(missing.exception))

    def test_validate_report_rejects_invalid_code_explore_and_stale_artifact_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            artifacts = self._write_base_artifacts(task)
            draft = task.output_dir / "report_draft.json"
            write(draft, json.dumps(self._draft(task, "非故障"), ensure_ascii=False))
            result = build_report_from_draft(task, draft_path=draft)
            report = Path(result["report"])

            # 结构字段不符合约定的 code_explore.json 不能被报告校验放过
            structured = artifacts / "code_explore.json"
            write(
                structured,
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "summary": "坏结构",
                        "coverage": {},
                        "files": [],
                        "call_chains": [],
                        "findings": [{"text": "wrong field", "kind": "fact"}],
                        "unresolved": ["string"],
                    },
                    ensure_ascii=False,
                ),
            )
            validation = validate_report_file(
                report, artifacts_dir=artifacts, require_artifacts=True
            )
            self.assertFalse(validation.valid)
            self.assertTrue(
                any("code_explore.json 结构无效" in error for error in validation.errors)
            )

            # artifact_check 未覆盖 code-explore 或早于 code_explore 都算过期
            write(
                artifacts / "code_explore.json",
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "summary": "合法结构",
                        "coverage": {"searched_roots": ["pkg"], "limits": []},
                        "files": [{"path": "pkg/sample.py", "symbols": []}],
                        "call_chains": [],
                        "findings": [],
                        "unresolved": [],
                    },
                    ensure_ascii=False,
                ),
            )
            write(
                artifacts / "artifact_check.json",
                json.dumps({"status": "ok", "files": []}, ensure_ascii=False),
            )
            validation = validate_report_file(
                report, artifacts_dir=artifacts, require_artifacts=True
            )
            self.assertFalse(validation.valid)
            self.assertTrue(
                any("未覆盖 code-explore" in error for error in validation.errors)
            )

            write(
                artifacts / "artifact_check.json",
                json.dumps(
                    {
                        "status": "ok",
                        "files": [{"role": "code-explore", "status": "ok"}],
                    },
                    ensure_ascii=False,
                ),
            )
            # 将 artifact_check 的 mtime 人为调到 code_explore 之前
            old = structured.stat().st_mtime_ns - 1_000_000_000
            import os

            os.utime(artifacts / "artifact_check.json", ns=(old, old))
            validation = validate_report_file(
                report, artifacts_dir=artifacts, require_artifacts=True
            )
            self.assertFalse(validation.valid)
            self.assertTrue(
                any("早于 code_explore.json" in error for error in validation.errors)
            )


class TestPresets(unittest.TestCase):
    def test_project_presets_load(self):
        from bwrap_agent.core.runtime.presets import load_presets

        presets = load_presets(project_root=ROOT)
        expected = {
            "daisy-kb-worker",
            "daisy-log-worker",
            "daisy-code-explore",
            "daisy-git-history",
            "daisy-reviewer",
            "daisy-hypothesis",
            "daisy-verifier",
        }
        self.assertTrue(expected.issubset(presets))
        for name in expected:
            preset = presets[name]
            # 角色规则由 prompts.py 单源渲染；preset 只保留工具范围与模型预算。
            self.assertIsNone(preset.prompt)
            self.assertIsNotNone(preset.model)
            self.assertEqual(preset.model.max_output_tokens, 16384)
            self.assertIsNotNone(preset.tool_scope)
            self.assertEqual(preset.tool_scope.permission_mode, "workspace-write")
        git_scope = presets["daisy-git-history"].tool_scope
        self.assertNotIn("run_shell", git_scope.allowed_names)
        self.assertNotIn("daisy-code-read", presets)
        reviewer_scope = presets["daisy-reviewer"].tool_scope
        self.assertIn("read_file", reviewer_scope.allowed_names)
        self.assertIn("write_file", reviewer_scope.allowed_names)
        self.assertNotIn("glob", reviewer_scope.allowed_names)
        self.assertNotIn("grep", reviewer_scope.allowed_names)
        explore_scope = presets["daisy-code-explore"].tool_scope
        self.assertIn("mcp_load_tools", explore_scope.allowed_names)
        self.assertIn(
            "mcp__codegraph__codegraph_explore", explore_scope.allowed_names
        )
        # CodeGraph 只对代码探索 worker 开放；且该 worker 只分析、不提供 edit_file。
        self.assertNotIn("edit_file", explore_scope.allowed_names)
        for name in expected - {"daisy-code-explore"}:
            scope = presets[name].tool_scope
            self.assertNotIn("mcp_load_tools", scope.allowed_names)
            self.assertNotIn(
                "mcp__codegraph__codegraph_explore", scope.allowed_names
            )


class TestControllerWorkflow(unittest.TestCase):
    def _structured_payload(self) -> dict:
        return {
            "schema_version": "1.0",
            "summary": "测试结构化产物",
            "coverage": {"searched_roots": ["pkg"], "limits": []},
            "files": [{"path": "pkg/sample.py", "symbols": []}],
            "call_chains": [],
            "findings": [],
            "unresolved": [],
        }

    def test_next_drives_full_non_daisy_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            prepare_workspace(task)
            artifacts = task.output_dir / "artifacts"
            first = next_workflow(task)
            self.assertEqual(first["phase"], "stage1")
            self.assertEqual(
                {action["role"] for action in first["actions"]},
                {"kb", "log-key-facts", "log"},
            )
            self.assertEqual(
                {item["role"] for item in first["wait_for"]},
                {"kb", "log-key-facts"},
            )
            log_action = next(
                action for action in first["actions"] if action["role"] == "log"
            )
            self.assertFalse(log_action["wait_for"])

            write(artifacts / "knowledge_summary.md", "READ_DOCS: 1\n知识\n")
            write(artifacts / "log_analysis_report.md", "日志\n")
            write(artifacts / "log_key_facts.md", "window_start: 2026-12-26 17:30:00\nwindow_end: 2026-12-26 17:56:00\n失败 timeout\n证据: sample.log:1\n")
            stage1 = next_workflow(task)
            self.assertEqual(stage1["phase"], "stage1_gate")
            self.assertEqual(stage1["actions"][0]["name"], "validate")
            state = json.loads(
                (artifacts / "workflow_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                state["workers"]["kb"]["current_status"], "completed"
            )
            self.assertEqual(
                state["workers"]["log"]["current_status"], "completed"
            )
            self.assertTrue((artifacts / "trace_scan.md").is_file())
            self.assertTrue((artifacts / "trace_scan.json").is_file())
            self.assertEqual(
                validate_workflow(task, roles=["kb", "log"])["status"], "ok"
            )

            step = next_workflow(task)
            self.assertEqual(step["phase"], "code_explore")

            write(
                artifacts / "code_explore.json",
                json.dumps(self._structured_payload(), ensure_ascii=False),
            )
            step = next_workflow(task)
            self.assertEqual(step["phase"], "code_explore_check")
            self.assertEqual(
                validate_workflow(
                    task, roles=["kb", "log", "code-explore"]
                )["status"],
                "ok",
            )
            self.assertTrue((artifacts / "code_analysis.md").is_file())

            step = next_workflow(task)
            self.assertEqual(step["phase"], "component")
            step = next_workflow(task, component="非故障")
            self.assertEqual(step["phase"], "draft")

            write(task.logs_dir / "cleaned" / "calla.log", "2026-12-23 10:00:00 test\n")
            write(task.daisy_root / "pkg" / "sample.py", "print('x')\n")
            draft = {
                "component": "非故障",
                "confidence": "中",
                "conclusion_summary": "结论摘要。",
                "sections": {
                    "basis": "日志证据。",
                    "core_log_evidence": "cleaned/calla.log:1",
                    "log_analysis": "日志过程。",
                    "code_analysis": "代码过程。",
                    "git_analysis": "未执行 Git 历史分析。",
                    "contradiction_analysis": "无。",
                    "root_cause_inference": "结论。",
                },
            }
            write(
                task.output_dir / "report_draft.json",
                json.dumps(draft, ensure_ascii=False),
            )
            step = next_workflow(task)
            self.assertEqual(step["phase"], "review")
            self.assertEqual(step["actions"][0]["role"], "reviewer")
            write(
                artifacts / "review_findings.json",
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "summary": "无 blocking 问题",
                        "findings": [],
                    },
                    ensure_ascii=False,
                ),
            )
            step = next_workflow(task)
            self.assertEqual(step["phase"], "finalize")
            result = finalize_workflow(task)
            self.assertIn(result["status"], {"ok", "attention"}, result)
            self.assertEqual(next_workflow(task)["status"], "done")

    def test_next_blocks_when_code_explore_exists_without_stage1_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            prepare_workspace(task)
            artifacts = task.output_dir / "artifacts"
            write(artifacts / "knowledge_summary.md", "READ_DOCS: 1\n知识\n")
            write(artifacts / "log_analysis_report.md", "日志\n")
            write(artifacts / "log_key_facts.md", "window_start: 2026-12-26 17:30:00\nwindow_end: 2026-12-26 17:56:00\n失败 timeout\n证据: sample.log:1\n")
            write(
                artifacts / "code_explore.json",
                json.dumps(self._structured_payload(), ensure_ascii=False),
            )
            result = next_workflow(task)
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(result["phase"], "stage1_gate")

    def test_advance_combines_validate_and_next(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            prepare_workspace(task)
            artifacts = task.output_dir / "artifacts"
            write(artifacts / "knowledge_summary.md", "READ_DOCS: 1\n知识\n")
            write(artifacts / "log_analysis_report.md", "日志\n")
            write(artifacts / "log_key_facts.md", "window_start: 2026-12-26 17:30:00\nwindow_end: 2026-12-26 17:56:00\n失败 timeout\n证据: sample.log:1\n")
            stdout = StringIO()
            with redirect_stdout(stdout), redirect_stderr(StringIO()):
                code = cli.main(
                    ["advance", "--task", str(task.output_dir / "task.json")]
                )
            self.assertEqual(code, 0)
            payload = json.loads(stdout.getvalue())
            self.assertIn("validation", payload)
            self.assertIn("next", payload)
            self.assertEqual(payload["validation"]["status"], "ok")
            self.assertEqual(payload["next"]["phase"], "code_explore")

    def test_code_read_worker_removed_and_located_by_script(self):
        from daisy_fault_localization.prompts import render_role_prompts

        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            prompts = render_role_prompts(task)
            self.assertNotIn("code-read", prompts)
            self.assertIn("log-key-facts", prompts)
            self.assertIn("log_key_facts.md", prompts["log-key-facts"])
            self.assertIn("key-facts", prompts["code-explore"])


class TestDynamicBranches(unittest.TestCase):
    def _structured_payload(self) -> dict:
        return {
            "schema_version": "1.0",
            "summary": "测试结构化产物",
            "coverage": {"searched_roots": ["pkg"], "limits": []},
            "files": [{"path": "pkg/sample.py", "symbols": []}],
            "call_chains": [],
            "findings": [],
            "unresolved": [],
        }

    def _reach_component_gate(self, task: AnalysisTask):
        artifacts = task.output_dir / "artifacts"
        write(artifacts / "knowledge_summary.md", "READ_DOCS: 1\n知识\n")
        write(artifacts / "log_analysis_report.md", "日志\n")
        write(artifacts / "log_key_facts.md", "window_start: 2026-12-26 17:30:00\nwindow_end: 2026-12-26 17:56:00\n失败 timeout\n证据: sample.log:1\n")
        self.assertEqual(
            validate_workflow(task, roles=["kb", "log"])["status"], "ok"
        )
        write(
            artifacts / "code_explore.json",
            json.dumps(self._structured_payload(), ensure_ascii=False),
        )
        self.assertEqual(
            validate_workflow(
                task, roles=["kb", "log", "code-explore"]
            )["status"],
            "ok",
        )

    def _reach_draft(self, task: AnalysisTask):
        prepare_workspace(task)
        self._reach_component_gate(task)
        write(task.logs_dir / "cleaned" / "calla.log", "2026-12-23 10:00:00 test\n")
        self.assertEqual(next_workflow(task, component="非故障")["phase"], "draft")
        draft = {
            "component": "非故障",
            "confidence": "中",
            "conclusion_summary": "结论摘要。",
            "sections": {
                "basis": "日志证据。",
                "core_log_evidence": "cleaned/calla.log:1",
                "log_analysis": "日志过程。",
                "code_analysis": "代码过程。",
                "git_analysis": "未执行 Git 历史分析。",
                "contradiction_analysis": "无。",
                "root_cause_inference": "结论。",
            },
        }
        write(
            task.output_dir / "report_draft.json",
            json.dumps(draft, ensure_ascii=False),
        )
        return draft

    def test_retry_branch_snapshots_and_completes(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            prepare_workspace(task)
            artifacts = task.output_dir / "artifacts"
            write(artifacts / "knowledge_summary.md", "READ_DOCS: 1\n知识\n")
            write(artifacts / "log_analysis_report.md", "日志\n")
            write(artifacts / "log_key_facts.md", "window_start: 2026-12-26 17:30:00\nwindow_end: 2026-12-26 17:56:00\n失败 timeout\n证据: sample.log:1\n")
            validate_workflow(
                task,
                roles=["kb", "log"],
                worker_statuses={"log": "timeout"},
                allow_partial=True,
            )
            step = next_workflow(task)
            self.assertEqual(step["phase"], "retry")
            action = step["actions"][0]
            self.assertEqual(action["role"], "log")
            self.assertTrue(action["retry"])
            self.assertEqual(action["attempt"], 2)
            self.assertEqual(action["max_attempts"], 2)
            state = json.loads(
                (artifacts / "workflow_state.json").read_text(encoding="utf-8")
            )
            branch = state["branches"][0]
            self.assertEqual(branch["type"], "retry")
            self.assertEqual(branch["status"], "proposed")
            self.assertEqual(branch["previous_worker_status"], "timeout")
            self.assertTrue(Path(branch["previous_artifact"]).is_file())

            validate_workflow(
                task,
                roles=["kb", "log"],
                worker_statuses={"log": "completed"},
                worker_notes={"log": "重试成功"},
                allow_partial=True,
            )
            state = json.loads(
                (artifacts / "workflow_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state["branches"][0]["status"], "completed")
            step = next_workflow(task)
            self.assertEqual(step["phase"], "code_explore")
            self.assertEqual(step["status"], "ready")

    def test_retry_budget_exhaustion_becomes_attention(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            prepare_workspace(task)
            artifacts = task.output_dir / "artifacts"
            write(artifacts / "knowledge_summary.md", "READ_DOCS: 1\n知识\n")
            write(artifacts / "log_analysis_report.md", "日志\n")
            write(artifacts / "log_key_facts.md", "window_start: 2026-12-26 17:30:00\nwindow_end: 2026-12-26 17:56:00\n失败 timeout\n证据: sample.log:1\n")
            validate_workflow(
                task,
                roles=["kb", "log"],
                worker_statuses={"log": "timeout"},
                allow_partial=True,
            )
            self.assertEqual(next_workflow(task)["phase"], "retry")
            validate_workflow(
                task,
                roles=["kb", "log"],
                worker_statuses={"log": "failed"},
                worker_notes={"log": "重试仍失败"},
                allow_partial=True,
            )
            state = json.loads(
                (artifacts / "workflow_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state["branches"][0]["status"], "exhausted")
            step = next_workflow(task)
            self.assertEqual(step["phase"], "code_explore")
            self.assertTrue(any("重试预算" in item for item in step["attention"]))

    def test_reviewer_rework_re_review_and_finalize_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            draft = self._reach_draft(task)
            artifacts = task.output_dir / "artifacts"
            step = next_workflow(task)
            self.assertEqual(step["phase"], "review")
            self.assertEqual(step["actions"][0]["role"], "reviewer")
            write(
                artifacts / "review_findings.json",
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "summary": "发现 blocking 问题",
                        "findings": [
                            {
                                "id": "R1",
                                "severity": "blocking",
                                "location": "conclusion_summary",
                                "issue": "结论缺少证据",
                                "required_action": "补充日志证据",
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
            )
            step = next_workflow(task)
            self.assertEqual(step["phase"], "review_rework")
            self.assertEqual(step["status"], "attention")
            self.assertEqual(step["actions"][0]["kind"], "write_draft")
            self.assertEqual(
                finalize_workflow(task)["stage"], "review"
            )

            draft["conclusion_summary"] = "补充证据后的结论。"
            write(
                task.output_dir / "report_draft.json",
                json.dumps(draft, ensure_ascii=False),
            )
            step = next_workflow(task)
            self.assertEqual(step["phase"], "review")
            action = step["actions"][0]
            self.assertEqual(action["scope_mode"], "incremental")
            self.assertEqual(action["max_steps"], 60)
            self.assertGreater(action["max_seconds"], 0)
            self.assertLessEqual(action["max_seconds"], 420)
            self.assertIn("phase_remaining_seconds", action)
            prompt = Path(action["prompt_path"]).read_text(encoding="utf-8")
            self.assertIn("增量复核", prompt)
            self.assertIn("citation_evidence.json", prompt)
            write(
                artifacts / "review_findings.json",
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "summary": "通过",
                        "findings": [],
                    },
                    ensure_ascii=False,
                ),
            )
            step = next_workflow(task)
            self.assertEqual(step["phase"], "finalize")
            result = finalize_workflow(task)
            self.assertIn(result["status"], {"ok", "attention"}, result)
            state = json.loads(
                (artifacts / "workflow_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                [item["status"] for item in state["branches"]],
                ["needs_rework", "passed"],
            )

    def test_review_gate_binds_content_not_mtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            self._reach_draft(task)
            artifacts = task.output_dir / "artifacts"
            self.assertEqual(next_workflow(task)["phase"], "review")
            write(
                artifacts / "review_findings.json",
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "summary": "通过",
                        "findings": [],
                    },
                    ensure_ascii=False,
                ),
            )
            self.assertEqual(next_workflow(task)["phase"], "finalize")

            draft = task.output_dir / "report_draft.json"
            current = draft.stat()
            import os

            os.utime(
                draft,
                ns=(
                    current.st_atime_ns,
                    current.st_mtime_ns + 1_000_000_000,
                ),
            )

            step = next_workflow(task)
            self.assertEqual(step["phase"], "finalize", step)
            state = json.loads(
                (artifacts / "workflow_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(len(state["branches"]), 1)
            self.assertEqual(state["branches"][0]["status"], "passed")

    def test_review_auto_extends_once_after_passed_review_draft_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            draft = self._reach_draft(task)
            artifacts = task.output_dir / "artifacts"
            for index in range(4):
                step = next_workflow(task)
                self.assertEqual(step["phase"], "review", step)
                self.assertEqual(step["actions"][0]["role"], "reviewer")
                write(
                    artifacts / "review_findings.json",
                    json.dumps(
                        {
                            "schema_version": "1.0",
                            "summary": f"pass-{index}",
                            "findings": [],
                        },
                        ensure_ascii=False,
                    ),
                )
                step = next_workflow(task)
                self.assertEqual(step["phase"], "finalize", step)
                draft["conclusion_summary"] = f"修订 {index}"
                write(
                    task.output_dir / "report_draft.json",
                    json.dumps(draft, ensure_ascii=False),
                )

            step = next_workflow(task)
            self.assertEqual(step["phase"], "review", step)
            self.assertEqual(step["actions"][0]["role"], "reviewer")
            state = json.loads(
                (artifacts / "workflow_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state["policies"]["review"]["max_reviews"], 5)
            self.assertEqual(
                [item["status"] for item in state["branches"]],
                ["passed", "passed", "passed", "passed", "proposed"],
            )
            self.assertEqual(
                state["review_extensions"][-1]["source"], "auto"
            )

            write(
                artifacts / "review_findings.json",
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "summary": "pass-2",
                        "findings": [],
                    },
                    ensure_ascii=False,
                ),
            )
            step = next_workflow(task)
            self.assertEqual(step["phase"], "finalize", step)
            draft["conclusion_summary"] = "再次修订"
            write(
                task.output_dir / "report_draft.json",
                json.dumps(draft, ensure_ascii=False),
            )
            step = next_workflow(task)
            self.assertEqual(step["phase"], "review", step)
            state = json.loads(
                (artifacts / "workflow_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state["policies"]["review"]["max_reviews"], 6)
            self.assertEqual(
                sum(
                    1 for item in state["review_extensions"]
                    if item["source"] == "auto"
                ),
                2,
            )

            write(
                artifacts / "review_findings.json",
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "summary": "pass-5",
                        "findings": [],
                    },
                    ensure_ascii=False,
                ),
            )
            step = next_workflow(task)
            self.assertEqual(step["phase"], "finalize", step)
            draft["conclusion_summary"] = "最后修订"
            write(
                task.output_dir / "report_draft.json",
                json.dumps(draft, ensure_ascii=False),
            )
            step = next_workflow(task)
            self.assertEqual(step["status"], "blocked", step)
            self.assertEqual(step["phase"], "review", step)
            self.assertIn("review-extend", " ".join(step["blocking"]))

    def test_review_extend_requires_confirm_and_reopens_current_draft(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            draft = self._reach_draft(task)
            artifacts = task.output_dir / "artifacts"
            state_path = artifacts / "workflow_state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["policies"]["review"]["max_reviews"] = 2
            state["policies"]["review"]["max_auto_extensions"] = 0
            write(state_path, json.dumps(state, ensure_ascii=False))
            for index in range(2):
                step = next_workflow(task)
                self.assertEqual(step["phase"], "review", step)
                write(
                    artifacts / "review_findings.json",
                    json.dumps(
                        {
                            "schema_version": "1.0",
                            "summary": f"blocking-{index}",
                            "findings": [
                                {
                                    "id": f"R{index}",
                                    "severity": "blocking",
                                    "location": "conclusion_summary",
                                    "issue": "证据不足",
                                    "required_action": "补充证据",
                                }
                            ],
                        },
                        ensure_ascii=False,
                    ),
                )
                step = next_workflow(task)
                self.assertEqual(step["phase"], "review_rework", step)
                draft["conclusion_summary"] = f"补充证据 {index}"
                write(
                    task.output_dir / "report_draft.json",
                    json.dumps(draft, ensure_ascii=False),
                )

            step = next_workflow(task)
            self.assertEqual(step["status"], "blocked", step)
            self.assertIn("review-extend", " ".join(step["blocking"]))

            task_json = task.output_dir / "task.json"
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = cli.main(["review-extend", "--task", str(task_json)])
            self.assertEqual(code, 2)
            self.assertIn("--confirm", stderr.getvalue())
            state = json.loads(
                (artifacts / "workflow_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state["policies"]["review"]["max_reviews"], 2)
            self.assertEqual(len(state["branches"]), 2)

            stdout = StringIO()
            with redirect_stdout(stdout):
                code = cli.main(
                    [
                        "review-extend",
                        "--task",
                        str(task_json),
                        "--confirm",
                    ]
                )
            self.assertEqual(code, 0)
            payload = json.loads(stdout.getvalue())
            self.assertEqual(payload["status"], "needs_spawn")
            self.assertTrue(payload["extended"])
            self.assertEqual(payload["actions"][0]["role"], "reviewer")
            state = json.loads(
                (artifacts / "workflow_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state["policies"]["review"]["max_reviews"], 3)
            self.assertEqual(
                state["review_extensions"][-1]["source"], "manual"
            )
            self.assertEqual(len(state["branches"]), 3)
            self.assertEqual(state["branches"][-1]["status"], "proposed")

    def test_review_phase_shared_budget_limits_actions_and_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            self._reach_draft(task)
            artifacts = task.output_dir / "artifacts"
            step = next_workflow(task)
            self.assertEqual(step["phase"], "review")
            action = step["actions"][0]
            self.assertGreater(action["max_seconds"], 0)
            self.assertLessEqual(action["max_seconds"], 420)
            state_path = artifacts / "workflow_state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["branches"][-1]["created_at_ns"] = (
                time.time_ns() - 300 * 1_000_000_000
            )
            write(state_path, json.dumps(state, ensure_ascii=False))
            step = next_workflow(task)
            self.assertEqual(step["phase"], "review")
            action = step["actions"][0]
            self.assertGreater(action["max_seconds"], 0)
            self.assertLessEqual(action["max_seconds"], 120)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["branches"][-1]["created_at_ns"] = (
                time.time_ns() - 421 * 1_000_000_000
            )
            write(state_path, json.dumps(state, ensure_ascii=False))
            step = next_workflow(task)
            self.assertEqual(step["status"], "blocked")
            self.assertEqual(step["phase"], "review")
            self.assertTrue(
                any(
                    "review 阶段总时长预算" in item
                    for item in step["blocking"]
                )
            )

    def test_review_phase_exhausted_blocks_passed_findings(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            self._reach_draft(task)
            artifacts = task.output_dir / "artifacts"
            step = next_workflow(task)
            self.assertEqual(step["phase"], "review")
            write(
                artifacts / "review_findings.json",
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "summary": "通过",
                        "findings": [],
                    },
                    ensure_ascii=False,
                ),
            )
            state_path = artifacts / "workflow_state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["branches"][-1]["created_at_ns"] = (
                time.time_ns() - 421 * 1_000_000_000
            )
            write(state_path, json.dumps(state, ensure_ascii=False))
            step = next_workflow(task)
            self.assertEqual(step["status"], "blocked")
            self.assertEqual(step["phase"], "review")
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["branches"][-1]["status"], "failed")
            self.assertIn(
                "review 阶段总时长预算",
                state["branches"][-1].get("failure_reason", ""),
            )

    def test_first_review_scope_is_narrowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            self._reach_draft(task)
            step = next_workflow(task)
            self.assertEqual(step["phase"], "review")
            prompt = Path(step["actions"][0]["prompt_path"]).read_text(
                encoding="utf-8"
            )
            self.assertIn("只检查决定定界结论的部分", prompt)
            self.assertIn("不要先通读 worker 全套产物", prompt)
            self.assertNotIn("knowledge_summary.md", prompt)
            self.assertNotIn("log_analysis_report.md", prompt)

    def test_hypothesis_branch_join_and_component_recommendation(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            prepare_workspace(task)
            self._reach_component_gate(task)
            plan = task.output_dir / "branch_plan.json"
            write(
                plan,
                json.dumps(
                    {
                        "type": "hypothesis",
                        "checkpoint": "component",
                        "question": "故障在哪个组件？",
                        "hypotheses": [
                            {
                                "id": "H1",
                                "claim": "网络超时",
                                "component": "基础网络组件",
                            },
                            {
                                "id": "H2",
                                "claim": "存储延迟",
                                "component": "OS组件",
                            },
                        ],
                        "max_agents": 4,
                    },
                    ensure_ascii=False,
                ),
            )
            branch = propose_hypothesis_branch(task, plan)
            self.assertEqual(branch["type"], "hypothesis")
            self.assertEqual(len(branch["hypotheses"]), 2)
            step = next_workflow(task)
            self.assertEqual(step["phase"], "branch_hypothesis")
            self.assertEqual(
                {action["hypothesis_id"] for action in step["actions"]},
                {"H1", "H2"},
            )
            for item in branch["hypotheses"]:
                write(
                    Path(item["hypothesis_path"]),
                    json.dumps(
                        {
                            "hypothesis_id": item["id"],
                            "claim": item["claim"],
                            "status": "supported",
                            "confidence": "high",
                            "evidence": [
                                {
                                    "artifact": "artifacts/log_analysis_report.md",
                                    "location": "1",
                                    "finding": "日志证据",
                                }
                            ],
                            "checks": [],
                            "unresolved": [],
                        },
                        ensure_ascii=False,
                    ),
                )
            step = next_workflow(task)
            self.assertEqual(step["phase"], "branch_hypothesis")
            self.assertEqual(
                {action["role"] for action in step["actions"]}, {"verifier"}
            )
            for item in branch["hypotheses"]:
                verdict = "supported" if item["id"] == "H1" else "refuted"
                write(
                    Path(item["verification_path"]),
                    json.dumps(
                        {
                            "hypothesis_id": item["id"],
                            "verdict": verdict,
                            "confidence": "high",
                            "evidence": [
                                {
                                    "artifact": "artifacts/log_analysis_report.md",
                                    "location": "1",
                                    "finding": "验证证据",
                                }
                            ],
                            "reason": "独立复核",
                            "unresolved": [],
                        },
                        ensure_ascii=False,
                    ),
                )
            step = next_workflow(task)
            self.assertEqual(step["phase"], "component")
            result = step["branch_result"]
            self.assertEqual(result["decision"], "resolved")
            self.assertEqual(result["recommended_hypothesis"], "H1")
            self.assertEqual(result["recommended_component"], "基础网络组件")
            self.assertTrue(
                (task.output_dir / "branches" / branch["branch_id"] / "branch_result.json").is_file()
            )

    def test_hypothesis_join_is_deterministically_ambiguous(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            branch_dir = task.output_dir / "branches" / "hyp-test"
            hypotheses = []
            for hid in ("H1", "H2"):
                hyp_path = branch_dir / f"{hid}.json"
                ver_path = branch_dir / f"{hid}-verify.json"
                write(
                    hyp_path,
                    json.dumps(
                        {
                            "hypothesis_id": hid,
                            "claim": hid,
                            "status": "supported",
                            "confidence": "high",
                            "evidence": [
                                {"artifact": "a", "location": "1", "finding": "证据"}
                            ],
                            "checks": [],
                            "unresolved": [],
                        },
                        ensure_ascii=False,
                    ),
                )
                write(
                    ver_path,
                    json.dumps(
                        {
                            "hypothesis_id": hid,
                            "verdict": "supported",
                            "confidence": "high",
                            "evidence": [
                                {"artifact": "a", "location": "1", "finding": "证据"}
                            ],
                            "reason": "验证",
                            "unresolved": [],
                        },
                        ensure_ascii=False,
                    ),
                )
                hypotheses.append(
                    {
                        "id": hid,
                        "hypothesis_path": str(hyp_path),
                        "verification_path": str(ver_path),
                    }
                )
            branch = {
                "branch_id": "hyp-test",
                "hypotheses": hypotheses,
            }
            result = join_hypothesis_branch(task, {}, branch)
            self.assertEqual(result["decision"], "ambiguous")
            self.assertIsNone(result["recommended_hypothesis"])
            self.assertEqual(result["supported_hypotheses"], ["H1", "H2"])


if __name__ == "__main__":
    unittest.main()


class TestCheckpointMilestoneAndClaimCheck(unittest.TestCase):
    def test_kb_and_log_declare_checkpoint_discipline(self):
        from daisy_fault_localization.roles import role_spec

        for role in ("kb", "log"):
            spec = role_spec(role)
            self.assertGreater(spec.get("checkpoint_fraction", 0), 0)
            self.assertTrue(spec.get("checkpoint_artifact"))

    def test_artifact_incomplete_uses_last_marker(self):
        from daisy_fault_localization.artifact_check import artifact_incomplete

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.md"
            write(path, "CHECKPOINT: INCOMPLETE\nbody\n")
            self.assertTrue(artifact_incomplete(path))
            write(path, "CHECKPOINT: INCOMPLETE\nbody\nCHECKPOINT: COMPLETE\n")
            self.assertFalse(artifact_incomplete(path))
            write(path, "no marker\n")
            self.assertFalse(artifact_incomplete(path))

    def test_key_facts_validation_and_window_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            prepare_workspace(task)
            artifacts = task.output_dir / "artifacts"
            write(artifacts / "knowledge_summary.md", "READ_DOCS: 1\n知识\n")
            write(
                artifacts / "log_analysis_report.md",
                "window_start: 2026-12-26 17:30:00\n"
                "window_end: 2026-12-26 17:56:00\n错误日志\n",
            )
            write(
                artifacts / "log_key_facts.md",
                "window_start: 2026-12-26 17:30:00\n"
                "window_end: 2026-12-26 17:56:00\n"
                "失败现象: timeout\n"
                f"证据: {artifacts / 'log_analysis_report.md'}:2\n",
            )
            ok = check_artifacts(
                task, roles=["kb", "log", "log-key-facts"]
            )
            self.assertEqual(ok["status"], "ok", ok.get("issues"))

            write(
                artifacts / "log_key_facts.md",
                "window_start: 2026-12-25 10:00:00\n"
                "window_end: 2026-12-26 17:56:00\n"
                "失败现象: timeout\n"
                f"证据: {artifacts / 'log_analysis_report.md'}:2\n",
            )
            bad = check_artifacts(
                task, roles=["kb", "log", "log-key-facts"]
            )
            self.assertEqual(bad["status"], "attention")
            self.assertTrue(
                any("时间窗不一致" in issue for issue in bad["issues"]),
                bad.get("issues"),
            )

            write(
                artifacts / "log_key_facts.md",
                "window_start: 2026-12-26 17:30:00\n"
                "window_end: 2026-12-26 17:56:00\n",
            )
            missing = check_artifacts(
                task, roles=["kb", "log", "log-key-facts"]
            )
            self.assertEqual(missing["status"], "attention")

    def test_milestone_allows_early_code_explore_then_log_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            prepare_workspace(task)
            artifacts = task.output_dir / "artifacts"
            first = next_workflow(task)
            self.assertEqual(first["phase"], "stage1")
            payload = {
                "schema_version": "1.0",
                "summary": "测试",
                "coverage": {"searched_roots": ["pkg"], "limits": []},
                "files": [{"path": "pkg/sample.py", "symbols": []}],
                "call_chains": [],
                "findings": [],
                "unresolved": [],
            }
            write(artifacts / "knowledge_summary.md", "READ_DOCS: 1\n知识\n")
            write(
                artifacts / "log_key_facts.md",
                "window_start: 2026-12-26 17:30:00\n"
                "window_end: 2026-12-26 17:56:00\n"
                "失败现象: timeout\n"
                f"证据: {artifacts / 'log_key_facts.md'}:1\n",
            )
            gate = next_workflow(task)
            self.assertEqual(gate["phase"], "stage1_gate")
            self.assertIn("log-key-facts", gate["actions"][0]["roles"])
            self.assertEqual(
                validate_workflow(task, roles=["kb", "log-key-facts"])["status"],
                "ok",
            )
            explore = next_workflow(task)
            self.assertEqual(explore["phase"], "code_explore")
            write(
                artifacts / "code_explore.json",
                json.dumps(payload, ensure_ascii=False),
            )
            check = next_workflow(task)
            self.assertEqual(check["phase"], "code_explore_check")
            self.assertIn(
                "log-key-facts", check["actions"][0]["roles"]
            )
            self.assertEqual(
                validate_workflow(
                    task, roles=["kb", "log-key-facts", "code-explore"]
                )["status"],
                "ok",
            )
            pending = next_workflow(task)
            self.assertEqual(pending["phase"], "log_pending")
            self.assertEqual(pending["status"], "waiting")
            self.assertEqual(pending["actions"], [])
            write(
                artifacts / "log_analysis_report.md",
                "window_start: 2026-12-26 17:30:00\n"
                "window_end: 2026-12-26 17:56:00\n失败 timeout\n",
            )
            consistency = next_workflow(task)
            self.assertEqual(consistency["phase"], "code_explore_check")
            self.assertEqual(
                validate_workflow(
                    task,
                    roles=[
                        "kb",
                        "log",
                        "log-key-facts",
                        "code-explore",
                    ],
                )["status"],
                "ok",
            )
            final = next_workflow(task)
            self.assertEqual(final["phase"], "component")

    def test_incomplete_log_creates_retry_with_resume_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            prepare_workspace(task)
            artifacts = task.output_dir / "artifacts"
            write(artifacts / "knowledge_summary.md", "READ_DOCS: 1\n知识\n")
            write(
                artifacts / "log_analysis_report.md",
                "CHECKPOINT: INCOMPLETE\n已扫描前半\n",
            )
            step = next_workflow(task)
            self.assertEqual(step["phase"], "stage1")
            log_action = next(
                action for action in step["actions"] if action["role"] == "log"
            )
            self.assertTrue(log_action.get("retry"))
            prompt_path = Path(log_action["prompt_path"])
            text = prompt_path.read_text(encoding="utf-8")
            self.assertIn("续跑说明", text)
            self.assertIn("previous_log_analysis_report.md", text)
            self.assertTrue(Path(log_action["previous_artifact"]).is_file())

    def test_claim_check_flags_non_earliest_and_accepts_others(self):
        from daisy_fault_localization.claim_check import find_claim_issues

        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            log = Path(tmp) / "sample.log"
            write(
                log,
                "line1\n"
                "line2 启动失败 timeout\n"
                "line3\n"
                "line4\n"
                "line5 错误\n",
            )
            bad = find_claim_issues(
                task, f"首条 `启动失败 timeout` 出现在 `{log}:5`。"
            )
            self.assertEqual(len(bad), 1)
            self.assertEqual(bad[0]["earliest_line"], 2)
            self.assertEqual(bad[0]["cited_line"], 5)
            good = find_claim_issues(
                task, f"首条 `启动失败 timeout` 出现在 `{log}:2`。"
            )
            self.assertEqual(good, [])
            vague = find_claim_issues(task, f"查看 `{log}:5` 的日志。")
            self.assertEqual(vague, [])

    def test_build_draft_template_prefills_citations(self):
        from daisy_fault_localization.report_builder import build_draft_template

        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            artifacts = task.output_dir / "artifacts"
            log = Path(tmp) / "sample.log"
            write(log, "l1\nl2\n")
            write(
                artifacts / "log_analysis_report.md",
                f"证据 `{log}:2`\n",
            )
            write(
                artifacts / "code_analysis.md",
                f"代码 `{log}:1`\n",
            )
            summary = build_draft_template(task, component="环境")
            template = json.loads(
                Path(summary["path"]).read_text(encoding="utf-8")
            )
            self.assertEqual(template["component"], "环境")
            self.assertEqual(len(template["sections"]), 7)
            self.assertIn(f"`{log}:2`", template["sections"]["core_log_evidence"])
            self.assertIn(f"`{log}:1`", template["sections"]["code_analysis"])
            self.assertEqual(summary["log_citations_prefilled"], 1)
            self.assertEqual(summary["code_citations_prefilled"], 1)


class TestCodeFilesDeterministic(unittest.TestCase):
    def test_build_code_files_extracts_symbols_and_chain_lines(self):
        from daisy_fault_localization.code_files import build_code_files

        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            write(
                task.daisy_root / "pkg" / "sample.py",
                "def helper():\n    return 1\n\n"
                "class Worker:\n    def run(self):\n        return helper()\n"
                + "".join(f"# filler {i}\n" for i in range(12)),
            )
            payload = {
                "schema_version": "1.0",
                "summary": "测试",
                "coverage": {"searched_roots": ["pkg"], "limits": []},
                "files": [
                    {"path": "pkg/sample.py", "symbols": ["helper"]},
                ],
                "call_chains": [
                    {
                        "id": "c1",
                        "title": "链",
                        "status": "executed",
                        "confidence": "high",
                        "entry": {"file": "pkg/sample.py", "line": 1, "symbol": "helper"},
                        "steps": [
                            {"file": "pkg/sample.py", "line": 5, "symbol": "run"}
                        ],
                    }
                ],
                "findings": [],
                "unresolved": [],
            }
            code_explore = task.output_dir / "artifacts" / "code_explore.json"
            write(code_explore, json.dumps(payload, ensure_ascii=False))
            result = build_code_files(
                task, code_explore_path=code_explore,
                output_path=task.output_dir / "artifacts" / "code_files.md",
            )
            text = Path(result["output"]).read_text(encoding="utf-8")
            self.assertIn("def helper", text)
            self.assertIn("def run(self)", text)
            self.assertIn("ANALYZED_FILES:", text)
            self.assertIn("pkg/sample.py", text)

    def test_missing_file_is_reported_not_fabricated(self):
        from daisy_fault_localization.code_files import build_code_files

        with tempfile.TemporaryDirectory() as tmp:
            task = make_task(Path(tmp))
            code_explore = task.output_dir / "artifacts" / "code_explore.json"
            write(
                code_explore,
                json.dumps({
                    "schema_version": "1.0",
                    "summary": "测试",
                    "coverage": {"searched_roots": ["pkg"], "limits": []},
                    "files": [{"path": "pkg/missing.py", "symbols": ["x"]}],
                    "call_chains": [],
                    "findings": [],
                    "unresolved": [],
                }, ensure_ascii=False),
            )
            result = build_code_files(
                task, code_explore_path=code_explore,
                output_path=task.output_dir / "artifacts" / "code_files.md",
            )
            text = Path(result["output"]).read_text(encoding="utf-8")
            self.assertIn("文件不存在", text)
            self.assertNotIn("def x", text)
