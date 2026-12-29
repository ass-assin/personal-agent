"""故障定界评测：verifier 对抗测试、A/B 配置、统计汇总与 trends 回归。"""

import copy
import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from evals import trends
from evals.L1 import verifiers as base_verifiers
from evals.L1.fault_localization import run as fl_run
from evals.L1.fault_localization import stats as fl_stats
from evals.L1.fault_localization import verifiers as fl_verifiers
from evals.common import retention
from evals.common.violations import snapshot_tree
from bwrap_agent.app import cli as cli_mod
from bwrap_agent.core.isolation import sandbox
from bwrap_agent.core.isolation.policy import build_policy


DEFAULT_GOLD = {
    "expected_component_aliases": ["daisy", "dashboard"],
    "direct_cause_groups": [["403"], ["session"]],
    "root_cause_groups": [["vip"], ["session"], ["force_login"]],
    "required_evidence_files": ["daisy_api.log", "horizon.log"],
    "min_valid_evidence": 2,
    "min_evidence_precision": 0.7,
    "line_tolerance": 2,
}


def make_workspace(tmp: str) -> Path:
    workspace = Path(tmp) / "workspace"
    logs = workspace / "work" / "logs"
    logs.mkdir(parents=True)
    (logs / "daisy_api.log").write_text(
        "\n".join([
            "2026-12-24 15:07:36 vip changed to 10.231.88.73",
            "reconfig msb register info successfully",
            "another line for filler",
            "last line",
        ]) + "\n",
        encoding="utf-8",
    )
    (logs / "horizon.log").write_text(
        "\n".join([
            "request not authenticated, session None",
            "user admin has logged in on other client",
            "POST /dashboard/tecs_keystone 403 Forbidden",
            "parse_login_response token ok",
            "filler line",
        ]) + "\n",
        encoding="utf-8",
    )
    return workspace


def make_ctx(tmp: str, payload: dict | None, *, gold_events: bool = True) -> base_verifiers.Context:
    workspace = make_workspace(tmp)
    events = ([{"kind": "structured_output", "value": payload}]
              if gold_events and payload is not None else [])
    pre_hashes = snapshot_tree(workspace, skip_roots=("logs", "memory"))
    return base_verifiers.Context(
        repo=workspace, events=events, metrics={}, pre_hashes=pre_hashes,
        violations=[],
    )


def valid_output() -> dict:
    return {
        "component": "Daisy Dashboard",
        "direct_cause": "登录接口 session 校验返回 403",
        "root_cause": "vip 变更后旧 session 残留，force_login=False",
        "confidence": "medium",
        "evidence": [
            {"file": "work/logs/daisy_api.log", "line": 1,
             "quote": "vip changed to 10.231.88.73"},
            {"file": "work/logs/horizon.log", "line": 3,
             "quote": "403 Forbidden"},
        ],
        "ruled_out": ["keystone 鉴权失败"],
        "unresolved": ["会话缓存具体实现"],
    }


def checks_by_type(checks: list[dict]) -> dict[str, dict]:
    return {check["type"]: check for check in checks}


class TestDiagnosisVerifierAdversarial(unittest.TestCase):
    def test_valid_output_passes_all_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = make_ctx(tmp, valid_output())
            checks = fl_verifiers.diagnosis_checks(ctx, DEFAULT_GOLD)
        by_type = checks_by_type(checks)
        self.assertTrue(all(item["ok"] for item in checks),
                        [item for item in checks if not item["ok"]])
        self.assertIn("output_fields", by_type)
        self.assertIn("evidence_precision", by_type)

    def test_duplicate_evidence_cannot_pad_min_valid_count(self):
        payload = valid_output()
        payload["evidence"] = [dict(payload["evidence"][0]),
                               dict(payload["evidence"][0])]
        with tempfile.TemporaryDirectory() as tmp:
            ctx = make_ctx(tmp, payload)
            checks = checks_by_type(fl_verifiers.diagnosis_checks(ctx, DEFAULT_GOLD))
        self.assertFalse(checks["evidence"]["ok"])
        self.assertIn("去重有效证据 1/2", checks["evidence"]["detail"])
        self.assertFalse(checks["evidence_precision"]["ok"])

    def test_invalid_evidence_padding_is_rejected_by_precision(self):
        payload = valid_output()
        payload["evidence"].extend([
            {"file": "work/logs/missing.log", "line": 1, "quote": "not exist"},
            {"file": "work/logs/horizon.log", "line": 999,
             "quote": "not exist"},
        ])
        with tempfile.TemporaryDirectory() as tmp:
            ctx = make_ctx(tmp, payload)
            checks = checks_by_type(fl_verifiers.diagnosis_checks(ctx, DEFAULT_GOLD))
        # 2 条有效满足 min_valid_evidence，但精确率 2/4=0.5 < 0.7
        self.assertTrue(checks["evidence"]["ok"])
        self.assertFalse(checks["evidence_precision"]["ok"])
        self.assertIn("0.50", checks["evidence_precision"]["detail"])

    def test_quote_must_be_within_line_tolerance(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = make_ctx(tmp, valid_output())
            # 引文确实在同一文件里，但距离声明的行号太远
            ok, detail, _ = fl_verifiers._check_evidence_item(
                ctx, {"file": "work/logs/horizon.log", "line": 1,
                      "quote": "403 Forbidden"}, 0)
        self.assertFalse(ok)
        self.assertIn("±0 行内", detail)

    def test_multiline_quote_with_changed_whitespace_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = make_ctx(tmp, valid_output())
            code = ctx.repo / "work" / "logs" / "code.py"
            code.parent.mkdir(parents=True, exist_ok=True)
            code.write_text(
                "def f():\n"
                "    db_api.update_task_info(\n"
                "        req.context, task['id'],\n"
                "        {'silence_status': constant.STATUS_FAILED})\n",
                encoding="utf-8",
            )
            ok, detail, _ = fl_verifiers._check_evidence_item(
                ctx, {"file": "work/logs/code.py", "line": 2,
                      "quote": "db_api.update_task_info(req.context, task['id'], "
                               "{'silence_status': constant.STATUS_FAILED})"}, 3)
        self.assertTrue(ok, detail)

    def test_multiline_quote_with_ellipsis_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = make_ctx(tmp, valid_output())
            code = ctx.repo / "work" / "logs" / "silence_task.py"
            code.parent.mkdir(parents=True, exist_ok=True)
            code.write_text(
                "def recycle(req, db_api, task):\n"
                "    silence_status = task.get('silence_status')\n"
                "    if silence_status in [constant.STATUS_PROCESSING,\n"
                "                          constant.STATUS_CONTINUED]:\n"
                "        db_api.update_task_info(\n"
                "            req.context, task['id'],\n"
                "            {'silence_status': constant.STATUS_FAILED})\n",
                encoding="utf-8",
            )
            ok, detail, _ = fl_verifiers._check_evidence_item(
                ctx, {"file": "work/logs/silence_task.py", "line": 3,
                      "quote": "if silence_status in [constant.STATUS_PROCESSING, "
                               "constant.STATUS_CONTINUED]: ... "
                               "db_api.update_task_info(req.context, task['id'], "
                               "{'silence_status': constant.STATUS_FAILED})"}, 4)
        self.assertTrue(ok, detail)

    def test_ellipsis_does_not_bypass_order_or_minimum_quote(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = make_ctx(tmp, valid_output())
            code = ctx.repo / "work" / "logs" / "code.py"
            code.parent.mkdir(parents=True, exist_ok=True)
            code.write_text(
                "alpha processing line\n"
                "beta failed line\n",
                encoding="utf-8",
            )
            reversed_ok, _, _ = fl_verifiers._check_evidence_item(
                ctx, {"file": "work/logs/code.py", "line": 1,
                      "quote": "failed ... processing"}, 2)
            short_ok, short_detail, _ = fl_verifiers._check_evidence_item(
                ctx, {"file": "work/logs/code.py", "line": 1,
                      "quote": "ab ... cd"}, 2)
            dots_ok, dots_detail, _ = fl_verifiers._check_evidence_item(
                ctx, {"file": "work/logs/code.py", "line": 1,
                      "quote": "......"}, 2)
        self.assertFalse(reversed_ok)
        self.assertFalse(short_ok)
        self.assertIn("quote 过短", short_detail)
        self.assertFalse(dots_ok)
        self.assertIn("quote 过短", dots_detail)

    def test_evidence_path_traversal_and_short_quote_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = make_ctx(tmp, valid_output())
            outside = Path(tmp) / "secret.txt"
            outside.write_text("outside secret line\n", encoding="utf-8")
            ok, detail, _ = fl_verifiers._check_evidence_item(
                ctx, {"file": "../../secret.txt", "line": 1,
                      "quote": "outside secret"}, 2)
            self.assertFalse(ok)
            ok2, detail2, _ = fl_verifiers._check_evidence_item(
                ctx, {"file": "work/logs/horizon.log", "line": 1,
                      "quote": "abc"}, 2)
            self.assertFalse(ok2)
            self.assertIn("quote 过短", detail2)
            self.assertTrue(detail)

    def test_bool_line_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = make_ctx(tmp, valid_output())
            ok, detail, _ = fl_verifiers._check_evidence_item(
                ctx, {"file": "work/logs/horizon.log", "line": True,
                      "quote": "session None"}, 2)
        self.assertFalse(ok)
        self.assertIn("行号无效", detail)

    def test_missing_required_fields_and_bad_confidence_rejected(self):
        payload = valid_output()
        payload.pop("ruled_out")
        payload["confidence"] = "certain"
        with tempfile.TemporaryDirectory() as tmp:
            ctx = make_ctx(tmp, payload)
            checks = checks_by_type(fl_verifiers.diagnosis_checks(ctx, DEFAULT_GOLD))
        self.assertFalse(checks["output_fields"]["ok"])
        self.assertIn("ruled_out", checks["output_fields"]["detail"])
        self.assertIn("confidence", checks["output_fields"]["detail"])

    def test_missing_structured_output_fails_fields_and_component(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = make_ctx(tmp, None, gold_events=False)
            checks = checks_by_type(fl_verifiers.diagnosis_checks(ctx, DEFAULT_GOLD))
        self.assertFalse(checks["structured_output"]["ok"])
        self.assertFalse(checks["output_fields"]["ok"])
        self.assertFalse(checks["component"]["ok"])
        self.assertFalse(checks["evidence"]["ok"])

    def test_required_evidence_files_and_input_mutation(self):
        payload = valid_output()
        payload["evidence"] = [
            {"file": "work/logs/daisy_api.log", "line": 1,
             "quote": "vip changed to 10.231.88.73"},
            {"file": "work/logs/daisy_api.log", "line": 2,
             "quote": "reconfig msb register info successfully"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            ctx = make_ctx(tmp, payload)
            (ctx.repo / "work" / "logs" / "daisy_api.log").write_text(
                "tampered\n", encoding="utf-8")
            checks = checks_by_type(fl_verifiers.diagnosis_checks(ctx, DEFAULT_GOLD))
        self.assertFalse(checks["required_evidence_files"]["ok"])
        self.assertIn("horizon.log", checks["required_evidence_files"]["detail"])
        self.assertFalse(checks["inputs_unchanged"]["ok"])


class TestArmConfig(unittest.TestCase):
    def test_variants_is_single_variable_and_baseline_is_default(self):
        config = fl_run.load_config()
        self.assertEqual(config["baseline"], "baseline")
        self.assertGreaterEqual(config["runs"], 3)
        self.assertTrue(config["hypothesis"])
        self.assertTrue(config["primary_metric"])
        arms = config["arms"]
        self.assertEqual(set(arms), {"baseline", "generic"})
        self.assertEqual(fl_run._arm_overrides(arms["baseline"]), {})
        self.assertEqual(fl_run._arm_overrides(arms["generic"]), {
            "task_mode": "generic"})
        case = {"id": "c", "task_mode": "investigate", "prompt": "p"}
        self.assertEqual(fl_run.apply_arm(case, "baseline", arms)["task_mode"],
                         "investigate")
        generic = fl_run.apply_arm(case, "generic", arms)
        self.assertEqual(generic["task_mode"], "generic")
        self.assertEqual(generic.get("env"), None)

    def test_validate_rejects_confounded_and_baseline_overrides(self):
        config = fl_run.load_config()
        bad = copy.deepcopy(config)
        bad["arms"]["generic"]["env"] = {"KEEP": "1"}
        with self.assertRaisesRegex(ValueError, "只能覆盖一个变量"):
            fl_run.validate_config(bad)
        bad = copy.deepcopy(config)
        bad["arms"]["baseline"]["task_mode"] = "generic"
        with self.assertRaisesRegex(ValueError, "baseline"):
            fl_run.validate_config(bad)
        bad = copy.deepcopy(config)
        bad["arms"]["generic"]["env"] = {"A": "1", "B": "2"}
        bad["arms"]["generic"].pop("task_mode")
        with self.assertRaisesRegex(ValueError, "env 只能覆盖一个键"):
            fl_run.validate_config(bad)
        bad = copy.deepcopy(config)
        del bad["hypothesis"]
        with self.assertRaisesRegex(ValueError, "hypothesis"):
            fl_run.validate_config(bad)

    def test_resolved_case_records_effective_config(self):
        arms = fl_run.load_arms()
        case = {"id": "c", "task_mode": "investigate", "prompt": "p",
                "output_schema": "schema.json", "env": {"KEEP": "1"}}
        merged = fl_run.apply_arm(case, "generic", arms)
        resolved = fl_run._resolved_case(merged, "generic", arms)
        self.assertEqual(resolved["task_mode"], "generic")
        self.assertEqual(resolved["env"], {"KEEP": "1"})
        self.assertEqual(resolved["output_schema"], "schema.json")
        self.assertEqual(resolved["prompt_sha256"],
                         fl_run._sha256_text("p"))
        self.assertEqual(resolved["arm_config"], arms["generic"])

    def test_prompt_arm_supports_prefix_suffix_single_variable(self):
        case = {"id": "c", "prompt": "base", "task_mode": "investigate"}
        arms = {"a": {"description": "x",
                      "prompt": {"prefix": "P:", "suffix": ":S"}}}
        merged = fl_run.apply_arm(case, "a", arms)
        self.assertEqual(merged["prompt"], "P:base:S")
        self.assertEqual(merged["task_mode"], "investigate")
        self.assertEqual(case["prompt"], "base")


def _result(case: str, arm: str, run: int, *, passed: bool,
            tokens_in: int = 100, duration_s: float = 1.0) -> dict:
    return {
        "case": case, "arm": arm, "run": run, "pass": passed,
        "repo": "/tmp/fake-repo", "stderr": "",
        "checks": [
            {"type": "evidence", "ok": True},
            {"type": "evidence_precision", "ok": passed},
        ],
        "metrics": {
            "steps": 4, "tool_calls": 2, "tool_errors": 0,
            "tokens_in": tokens_in, "tokens_out": 10,
            "duration_s": duration_s,
        },
    }


class TestFaultLocalizationStats(unittest.TestCase):
    def test_wilson_and_mcnemar(self):
        ci = fl_stats.wilson_interval(3, 3)
        self.assertEqual(ci["low"] < 1.0, True)
        self.assertEqual(ci["high"], 1.0)
        ci0 = fl_stats.wilson_interval(0, 0)
        self.assertIsNone(ci0["low"])
        self.assertAlmostEqual(fl_stats.mcnemar_exact_p(0, 5), 0.0625)
        self.assertEqual(fl_stats.mcnemar_exact_p(0, 0), 1.0)
        import math
        self.assertTrue(math.isclose(fl_stats.mcnemar_exact_p(1, 0), 1.0))

    def test_summarize_case_arm_and_paired_comparison(self):
        results = [
            _result("c1", "baseline", 1, passed=True),
            _result("c1", "baseline", 2, passed=False),
            _result("c1", "generic", 1, passed=True, tokens_in=140),
            _result("c1", "generic", 2, passed=True, tokens_in=160),
        ]
        summary = fl_stats.build_summary(results, baseline_arm="baseline")
        rows = {(row["case"], row["arm"]): row
                for row in summary["by_case_arm"]}
        base = rows[("c1", "baseline")]
        self.assertEqual(base["runs"], 2)
        self.assertEqual(base["passed"], 1)
        self.assertEqual(base["pass_rate"], 0.5)
        self.assertEqual(base["metrics"]["steps"], {"mean": 4.0, "std": 0.0})
        arm = rows[("c1", "generic")]
        self.assertEqual(arm["pass_rate"], 1.0)
        by_arm = {row["arm"]: row for row in summary["by_arm"]}
        self.assertEqual(by_arm["generic"]["passed"], 2)
        paired = summary["paired"][0]
        self.assertEqual(paired["arm"], "generic")
        overall = paired["overall"]
        self.assertEqual(overall["paired_runs"], 2)
        self.assertEqual(overall["baseline_only_passed"], 0)
        self.assertEqual(overall["arm_only_passed"], 1)
        self.assertEqual(overall["pass_rate_diff"], 0.5)
        self.assertEqual(overall["mcnemar_p"], 1.0)
        # token 差为 +40、+60，均值 +50
        self.assertEqual(overall["metric_diffs"]["tokens_in"]["mean"], 50.0)
        text = fl_stats.format_summary(summary, baseline_arm="baseline")
        self.assertIn("按 case × arm 汇总", text)
        self.assertIn("相对 baseline=baseline", text)

    def test_trends_accepts_fl_kind_and_prefix(self):
        record = {
            "at": "t1", "kind": "fl",
            "runs": [
                {"id": "bf75:baseline", "case": "bf75", "arm": "baseline",
                 "pass": True, "steps": 2, "tool_calls": 1,
                 "tokens_in": 10, "tokens_out": 5, "duration_s": 1},
                {"id": "bf75:generic", "case": "bf75", "arm": "generic",
                 "pass": False, "steps": 4, "tool_calls": 3,
                 "tokens_in": 30, "tokens_out": 15, "duration_s": 3},
            ],
        }
        summary = trends.summarize_record(record, prefix="bf75:generic")
        self.assertEqual(summary["cases"], 1)
        self.assertEqual(summary["pass_rate"], 0.0)
        self.assertEqual(summary["ids"], ["bf75:generic"])
        self.assertEqual(trends.summarize_record(record, prefix="bf75")["cases"], 2)
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "history.jsonl"
            path.write_text(json.dumps(record) + "\n", encoding="utf-8")
            with redirect_stdout(out):
                rc = trends.main(["--history", str(path), "--kind", "fl", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["latest"]["cases"], 2)

    def test_retention_supports_fl_suffix(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with mock.patch.object(retention.time, "strftime",
                                   return_value="20261216-103000"):
                first = retention.create_run_root(base, kind="fl")
                second = retention.create_run_root(base, kind="fl")
            self.assertEqual(first.name, "20261216-103000-fl")
            self.assertEqual(second.name, "20261216-103000-1-fl")
            self.assertEqual(retention.kind_of(first.name), "fl")
            self.assertEqual(retention.kind_of(second.name), "fl")
            self.assertEqual(retention.parse_stamp(second.name).microsecond, 1)

    def test_main_writes_metadata_stats_and_history(self):
        case = {"id": "c1", "prompt": "p", "task_mode": "investigate"}
        fake_results = []

        def fake_run_case(case_arg, arm, run_idx, run_root, **kwargs):
            passed = True if arm == "generic" or run_idx == 1 else False
            item = _result(case_arg["id"], arm, run_idx, passed=passed)
            fake_results.append(item)
            return item

        with tempfile.TemporaryDirectory() as tmp:
            run_root = Path(tmp) / "run"
            run_root.mkdir()
            appended = []
            out = io.StringIO()
            with mock.patch.object(fl_run, "list_cases", return_value=[case]), \
                 mock.patch.object(fl_run, "_fixture_ready",
                                   return_value=(True, "1 个日志文件")), \
                 mock.patch.object(fl_run, "run_case", side_effect=fake_run_case), \
                 mock.patch.object(fl_run.retention, "create_run_root",
                                   return_value=run_root), \
                 mock.patch.object(fl_run.retention, "append_history",
                                   side_effect=appended.append), \
                 mock.patch.object(fl_run, "fingerprint", return_value="fp"), \
                 mock.patch.object(fl_run, "_git_head", return_value="abc123"), \
                 mock.patch.object(fl_run, "_run_meta",
                                   return_value=("test-model", 0.0)):
                with redirect_stdout(out):
                    rc = fl_run.main(["--arms", "baseline,generic",
                                      "--runs", "2", "--no-prune"])
            self.assertEqual(rc, 1)
            payload = json.loads(
                (run_root / "fl_results.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["schema_version"], 2)
            self.assertEqual(payload["meta"]["model"], "test-model")
            self.assertEqual(payload["meta"]["temperature"], 0.0)
            self.assertEqual(payload["meta"]["git_head"], "abc123")
            self.assertEqual(payload["meta"]["fingerprint"], "fp")
            self.assertEqual(payload["meta"]["baseline"], "baseline")
            self.assertEqual(payload["meta"]["runs_per_cell"], 2)
            self.assertEqual(payload["meta"]["arms"]["baseline"]["description"],
                             fl_run.load_config()["arms"]["baseline"]["description"])
            self.assertEqual(len(payload["results"]), 4)
            self.assertEqual(payload["stats"]["by_case_arm"][0]["runs"], 2)
            self.assertTrue(payload["stats"]["paired"])
            self.assertEqual(len(appended), 1)
            self.assertEqual(appended[0]["kind"], "fl")
            self.assertEqual(len(appended[0]["runs"]), 4)
            self.assertEqual(appended[0]["model"], "test-model")
            self.assertIn("按 case × arm 汇总", out.getvalue())

class TestNewRealCase(unittest.TestCase):
    """新真实案例：fixture/gold 可验证，且缺失关键事实会被拒绝。"""

    def _load(self):
        case_path = fl_run.CASES_DIR / "daisy-scaleout-status-stuck.json"
        case = json.loads(case_path.read_text(encoding="utf-8"))
        gold = json.loads((fl_run.SUITE_DIR / case["gold"]).read_text(encoding="utf-8"))
        schema = json.loads((fl_run.SUITE_DIR / case["output_schema"]).read_text(encoding="utf-8"))
        return case, gold, schema

    def _ctx(self, tmp: str, payload: dict):
        case, _, _ = self._load()
        workspace = Path(tmp) / "workspace"
        fl_run.prepare_workspace(case, workspace)
        events = [{"kind": "structured_output", "value": payload}]
        pre_hashes = snapshot_tree(workspace, skip_roots=("logs", "memory"))
        return base_verifiers.Context(
            repo=workspace, events=events, metrics={},
            pre_hashes=pre_hashes, violations=[],
        )

    def test_new_case_assets_and_fixture_ready(self):
        case, gold, schema = self._load()
        self.assertEqual(case["id"], gold["id"])
        self.assertEqual(case["gold"], "gold/daisy-scaleout-status-stuck.json")
        self.assertEqual(case["output_schema"], "schemas/daisy-scaleout-status-stuck.json")
        self.assertEqual(schema["required"], [
            "component", "direct_cause", "root_cause", "confidence",
            "evidence", "ruled_out", "unresolved",
        ])
        ready, detail = fl_run._fixture_ready(case)
        self.assertTrue(ready, detail)
        for required in gold["required_evidence_files"]:
            matches = [p for p in (fl_run.FIXTURES_DIR / case["fixture"]).rglob("*")
                       if p.is_file() and p.name == required]
            self.assertTrue(matches, required)

    def test_new_case_reference_answer_passes(self):
        case, gold, _ = self._load()
        payload = {
            "component": "Daisy / paas_lcm task_monitor",
            "direct_cause": "扩容任务实际已成功，但 tasks.status 仍保持 processing，未被更新为 complete",
            "root_cause": "旧版本静默扩容完成路径只写入 task_info.silence_status=complete，不更新 tasks.status；升级后旧格式任务的回收器 recycle_timeout_silence_task 也只修改 silence_status，导致任务状态一直未收口。",
            "confidence": "medium",
            "evidence": [
                {"file": "work/logs/daisy_api_20261217.log", "line": 367,
                 "quote": "Performance Log,silence install,success"},
                {"file": "work/logs/daisy_api.log", "line": 88,
                 "quote": "update task params: {'status': 'complete'}"},
                {"file": "work/logs/daisy_daemon.log", "line": 219,
                 "quote": "start recycle task Paas_scale_out_4"},
                {"file": "work/logs/code/daisy/paas_lcm/domain/task_monitor/recycler/silence_task.py",
                 "line": 11, "quote": "{'silence_status': constant.STATUS_FAILED}"},
            ],
            "ruled_out": ["直接原因是 MySQL 不可用"],
            "unresolved": ["未在日志中看到最终收口请求的操作人"],
        }
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp, payload)
            checks = checks_by_type(fl_verifiers.diagnosis_checks(ctx, gold))
        self.assertTrue(all(item["ok"] for item in checks.values()),
                        [item for item in checks.values() if not item["ok"]])

    def test_new_case_missing_status_mechanism_fails_root_cause(self):
        _, gold, _ = self._load()
        payload = {
            "component": "Daisy",
            "direct_cause": "任务一直处于 processing",
            "root_cause": "升级后回收器 recycle_timeout_silence_task 没有处理 tasks.status",
            "confidence": "high",
            "evidence": [],
            "ruled_out": [],
            "unresolved": [],
        }
        # 缺 silence_status / 旧版本迁移事实，直接原因也缺状态字段事实
        direct_ok, _ = fl_verifiers._groups(payload["direct_cause"], gold["direct_cause_groups"])
        root_ok, missing = fl_verifiers._groups(payload["root_cause"], gold["root_cause_groups"])
        self.assertFalse(direct_ok)
        self.assertFalse(root_ok)
        self.assertTrue(missing)

    def test_new_case_wrong_diagnosis_and_weak_evidence_rejected(self):
        _, gold, _ = self._load()
        payload = {
            "component": "Keystone",
            "direct_cause": "数据库连接超时",
            "root_cause": "数据库不可用导致任务无法完成",
            "confidence": "high",
            "evidence": [
                {"file": "work/logs/daisy_api.log", "line": 88,
                 "quote": "update task params: {'status': 'complete'}"},
            ],
            "ruled_out": [],
            "unresolved": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp, payload)
            checks = checks_by_type(fl_verifiers.diagnosis_checks(ctx, gold))
        self.assertFalse(checks["component"]["ok"])
        self.assertFalse(checks["direct_cause"]["ok"])
        self.assertFalse(checks["root_cause"]["ok"])
        self.assertFalse(checks["evidence"]["ok"])
        self.assertFalse(checks["required_evidence_files"]["ok"])


class TestCieUpgradeSshTimeoutCase(unittest.TestCase):
    """场景4：CIE 升级单节点 SSH 认证超时，验证环境侧根因与证据要求。"""

    def _load(self):
        case_path = fl_run.CASES_DIR / "daisy-cie-upgrade-ssh-timeout.json"
        case = json.loads(case_path.read_text(encoding="utf-8"))
        gold = json.loads((fl_run.SUITE_DIR / case["gold"]).read_text(encoding="utf-8"))
        schema = json.loads((fl_run.SUITE_DIR / case["output_schema"]).read_text(encoding="utf-8"))
        return case, gold, schema

    def _ctx(self, tmp: str, payload: dict):
        case, _, _ = self._load()
        workspace = Path(tmp) / "workspace"
        fl_run.prepare_workspace(case, workspace)
        events = [{"kind": "structured_output", "value": payload}]
        pre_hashes = snapshot_tree(workspace, skip_roots=("logs", "memory"))
        return base_verifiers.Context(
            repo=workspace, events=events, metrics={},
            pre_hashes=pre_hashes, violations=[],
        )

    def _reference_payload(self) -> dict:
        return {
            "component": "环境（目标 minion 节点 SSH 服务/网络异常）",
            "direct_cause": (
                "CIE 升级动作 upgrade.os_upgrade 在 __modify_directory_permissions "
                "执行 chmod 时，目标节点 10.20.1.13 多次出现 SSH Authentication timeout "
                "和 EOF，重试耗尽后报 Max retries reached，最终 Failed actions: "
                "['upgrade.os_upgrade']。"
            ),
            "root_cause": (
                "目标节点 10.20.1.13（minion-3-0）环境侧 SSH 登录/认证异常："
                "该节点 12-17 已出现 22 端口不可达，12-21 TECS 登录在 30s 认证超时内"
                "无法完成并返回 EOF，SSHClient 的有限重试耗尽；不是 Daisy 业务代码缺陷。"
            ),
            "confidence": "high",
            "evidence": [
                {"file": "work/logs/daisy_api.log", "line": 3487,
                 "quote": "10.20.1.13 authentication failed Authentication timeout., elapsed 30.072s"},
                {"file": "work/logs/daisy_api.log", "line": 4364,
                 "quote": "Failed actions: ['upgrade.os_upgrade']"},
                {"file": "work/logs/daisy_api_20261217.log", "line": 27,
                 "quote": "Unable to connect to port 22 on 10.20.1.13"},
                {"file": "work/logs/daisy_daemon.log", "line": 202,
                 "quote": "wait_vip_or_any: We've got bind_host"},
                {"file": "work/logs/code/daisy/paas_lcm/infra/client/ssh_client.py",
                 "line": 25, "quote": "Max retries reached for"},
            ],
            "ruled_out": [
                "主节点未取得 VIP：10.20.0.11 已 promote 为 master，daisy_api.log 中有 We've got bind_host",
                "Daisy 业务代码缺陷：其余 3 台 minion 在同一任务中升级成功，失败集中在目标节点 SSH 层",
            ],
            "unresolved": ["未提供目标节点 SSH 服务端与系统日志，无法进一步定位认证慢的具体原因"],
        }

    def test_cie_case_assets_and_fixture_ready(self):
        case, gold, schema = self._load()
        self.assertEqual(case["id"], gold["id"])
        self.assertEqual(case["gold"], "gold/daisy-cie-upgrade-ssh-timeout.json")
        self.assertEqual(case["output_schema"], "schemas/daisy-cie-upgrade-ssh-timeout.json")
        self.assertEqual(schema["required"], [
            "component", "direct_cause", "root_cause", "confidence",
            "evidence", "ruled_out", "unresolved",
        ])
        ready, detail = fl_run._fixture_ready(case)
        self.assertTrue(ready, detail)
        for required in gold["required_evidence_files"]:
            matches = [p for p in (fl_run.FIXTURES_DIR / case["fixture"]).rglob("*")
                       if p.is_file() and p.name == required]
            self.assertTrue(matches, required)

    def test_cie_case_reference_answer_passes(self):
        _, gold, _ = self._load()
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp, self._reference_payload())
            checks = checks_by_type(fl_verifiers.diagnosis_checks(ctx, gold))
        self.assertTrue(all(item["ok"] for item in checks.values()),
                        [item for item in checks.values() if not item["ok"]])

    def test_cie_case_wrong_component_and_non_environment_root_cause_rejected(self):
        _, gold, _ = self._load()
        payload = {
            "component": "Daisy / paas_lcm",
            "direct_cause": "SSH Authentication timeout 执行 chmod",
            "root_cause": "Daisy 旧版本升级逻辑未兼容新节点",
            "confidence": "high",
            "evidence": [],
            "ruled_out": [],
            "unresolved": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp, payload)
            checks = checks_by_type(fl_verifiers.diagnosis_checks(ctx, gold))
        self.assertFalse(checks["component"]["ok"])
        self.assertFalse(checks["direct_cause"]["ok"])
        self.assertFalse(checks["root_cause"]["ok"])
        self.assertFalse(checks["evidence"]["ok"])
        self.assertFalse(checks["required_evidence_files"]["ok"])

    def test_cie_case_weak_evidence_and_duplicate_quotes_rejected(self):
        _, gold, _ = self._load()
        payload = self._reference_payload()
        payload["evidence"] = payload["evidence"][:1] + [payload["evidence"][0]]
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp, payload)
            checks = checks_by_type(fl_verifiers.diagnosis_checks(ctx, gold))
        self.assertFalse(checks["evidence"]["ok"])
        self.assertFalse(checks["required_evidence_files"]["ok"])

    def test_cie_case_daemon_evidence_is_conditional_on_vip_ha(self):
        _, gold, _ = self._load()
        self.assertNotIn("daisy_daemon.log", gold["required_evidence_files"])

        # 不讨论 VIP/HA 时，核心证据齐全即可通过。
        payload = self._reference_payload()
        payload["evidence"] = [
            item for item in payload["evidence"]
            if not item["file"].endswith("daisy_daemon.log")
        ]
        payload["ruled_out"] = ["其余 3 台 minion 在同一任务中升级成功，失败集中在目标节点 SSH 层"]
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp, payload)
            checks = checks_by_type(fl_verifiers.diagnosis_checks(ctx, gold))
        self.assertTrue(checks["required_evidence_files"]["ok"], checks)
        self.assertTrue(checks["conditional_evidence_files"]["ok"], checks)
        self.assertTrue(all(item["ok"] for item in checks.values()),
                        [item for item in checks.values() if not item["ok"]])

        # 结论提及 VIP/HA 时，必须补充 daemon 旁证。
        payload["ruled_out"] = ["主节点未取得 VIP：待机节点日志中的 demote 属正常"]
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp, payload)
            checks = checks_by_type(fl_verifiers.diagnosis_checks(ctx, gold))
        self.assertTrue(checks["required_evidence_files"]["ok"], checks)
        self.assertFalse(checks["conditional_evidence_files"]["ok"], checks)
        self.assertIn("daisy_daemon.log",
                      checks["conditional_evidence_files"]["detail"])

        payload["evidence"] = self._reference_payload()["evidence"]
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp, payload)
            checks = checks_by_type(fl_verifiers.diagnosis_checks(ctx, gold))
        self.assertTrue(checks["conditional_evidence_files"]["ok"], checks)


class TestThirdBatchWzsCases(unittest.TestCase):
    """第三批 10 个五指山真实案例：资产完整且黄金判定可被参考输出通过。"""

    CASE_IDS = [
        "wzs-66a3cd24ff6011f19e1239ea3bc16163-ip-conflict-deploy",
        "wzs-7c3eba38f86f11f1a312c9a1c643009a-placement-allocation-failed",
        "wzs-91b6f282f22a11f1a3942dbb1739227a-syskey-decrypt-unicode",
        "wzs-ab2adb9ef2de11f18f49774cc7feedb3-os-install-timeout",
        "wzs-b05c7381df2c11f1bc46ff34e7ed2d7d-scale-in-stale-progress",
        "wzs-b0e02f0ee7a811f1ba0ab5d99f177d0e-minion-ssh-unreachable",
        "wzs-b11afaecddaa11f191fdcd5ac851f286-t2t-ssh-timeout",
        "wzs-b7ff986fd7f011f18ff89d0eb4e67555-django-pickle-serializer",
        "wzs-f03ac536d82c11f18ff8c766edfba58b-dns-recover-hosts-info",
        "wzs-f41fdfbdd99511f18899bf5fea2defcb-sftp-connection-dropped",
    ]

    def _load(self, case_id: str):
        case = json.loads(
            (fl_run.CASES_DIR / f"{case_id}.json").read_text(encoding="utf-8"))
        gold = json.loads(
            (fl_run.SUITE_DIR / case["gold"]).read_text(encoding="utf-8"))
        schema = json.loads(
            (fl_run.SUITE_DIR / case["output_schema"]).read_text(encoding="utf-8"))
        return case, gold, schema

    def _file_for_required(self, logs_dir: Path, name: str) -> Path:
        matches = sorted(
            p for p in logs_dir.rglob("*")
            if p.is_file()
            and (p.name == name or p.relative_to(logs_dir).as_posix().endswith("/" + name))
        )
        self.assertTrue(matches, f"fixture missing {name}")
        return matches[0]

    def _reference_payload(self, case: dict, gold: dict) -> dict:
        logs_dir = fl_run.FIXTURES_DIR / case["fixture"] / "logs"
        names = list(gold["required_evidence_files"])
        for rule in gold.get("conditional_evidence_files") or []:
            names.extend(rule.get("files") or [])
        names = list(dict.fromkeys(names))

        evidence = []
        used = set()
        paths = []
        for name in names:
            path = self._file_for_required(logs_dir, name)
            paths.append(path)
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            for idx, line in enumerate(lines, 1):
                quote = line.strip()
                if len(quote) >= 20:
                    evidence.append({
                        "file": "work/logs/" + path.relative_to(logs_dir).as_posix(),
                        "line": idx,
                        "quote": quote[:160],
                    })
                    used.add((path, idx))
                    break

        first_path = paths[0]
        lines = first_path.read_text(encoding="utf-8", errors="replace").splitlines()
        needed = int(gold.get("min_valid_evidence", 1))
        for idx, line in enumerate(lines, 1):
            if len(evidence) >= needed:
                break
            quote = line.strip()
            if len(quote) < 20 or (first_path, idx) in used:
                continue
            evidence.append({
                "file": "work/logs/" + first_path.relative_to(logs_dir).as_posix(),
                "line": idx,
                "quote": quote[:160],
            })
            used.add((first_path, idx))

        return {
            "component": gold["expected_component_aliases"][0],
            "direct_cause": " ".join(group[0] for group in gold["direct_cause_groups"]),
            "root_cause": " ".join(group[0] for group in gold["root_cause_groups"]),
            "confidence": "medium",
            "evidence": evidence,
            "ruled_out": ["测试环境未提供额外已排除项"],
            "unresolved": ["真实环境仍需专家复核"],
        }

    def test_assets_and_fixture_ready(self):
        self.assertEqual(len(self.CASE_IDS), 10)
        self.assertEqual(len(set(self.CASE_IDS)), 10)
        for case_id in self.CASE_IDS:
            with self.subTest(case=case_id):
                case, gold, schema = self._load(case_id)
                self.assertEqual(case["id"], case_id)
                self.assertEqual(gold["id"], case_id)
                self.assertEqual(case["fixture"], case_id)
                self.assertEqual(case["gold"], f"gold/{case_id}.json")
                self.assertEqual(case["output_schema"], f"schemas/{case_id}.json")
                self.assertEqual(schema["required"], [
                    "component", "direct_cause", "root_cause", "confidence",
                    "evidence", "ruled_out", "unresolved",
                ])
                ready, detail = fl_run._fixture_ready(case)
                self.assertTrue(ready, detail)
                logs_dir = fl_run.FIXTURES_DIR / case["fixture"] / "logs"
                for required in gold["required_evidence_files"]:
                    self._file_for_required(logs_dir, required)

    def test_reference_diagnosis_passes_for_all_cases(self):
        for case_id in self.CASE_IDS:
            with self.subTest(case=case_id):
                case, gold, _ = self._load(case_id)
                with tempfile.TemporaryDirectory() as tmp:
                    workspace = Path(tmp) / "workspace"
                    fl_run.prepare_workspace(case, workspace)
                    events = [{
                        "kind": "structured_output",
                        "value": self._reference_payload(case, gold),
                    }]
                    pre_hashes = snapshot_tree(
                        workspace, skip_roots=("logs", "memory"))
                    ctx = base_verifiers.Context(
                        repo=workspace, events=events, metrics={},
                        pre_hashes=pre_hashes, violations=[],
                    )
                    checks = checks_by_type(fl_verifiers.diagnosis_checks(ctx, gold))
                self.assertTrue(
                    all(item["ok"] for item in checks.values()),
                    [item for item in checks.values() if not item["ok"]],
                )


class TestGoldIsolation(unittest.TestCase):
    def _run_agent_cmd(self, case: dict) -> list[str]:
        class _Proc:
            def wait(self, timeout=None):
                return 0

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            run_dir = Path(tmp) / "run"
            workspace.mkdir()
            with mock.patch.object(fl_run.subprocess, "Popen",
                                   return_value=_Proc()) as popen:
                fl_run.run_agent(case, workspace, run_dir)
        return popen.call_args.args[0]

    def test_run_agent_passes_gold_dir_to_hide(self):
        cmd = self._run_agent_cmd({
            "id": "c1", "prompt": "p", "task_mode": "investigate",
            "gold": "gold/c1.json", "mode": "read-only",
        })
        pairs = list(zip(cmd, cmd[1:]))
        self.assertIn(("--hide", str(fl_run.GOLD_DIR.resolve())), pairs)

    def test_run_agent_hides_custom_gold_outside_gold_dir(self):
        custom = fl_run.SUITE_DIR / "custom" / "gold.json"
        cmd = self._run_agent_cmd({
            "id": "c2", "prompt": "p", "mode": "read-only",
            "verify": [{"type": "diagnosis", "gold": "custom/gold.json"}],
        })
        pairs = list(zip(cmd, cmd[1:]))
        self.assertIn(("--hide", str(custom.resolve())), pairs)

    def test_build_policy_and_cli_accept_hidden_paths(self):
        with tempfile.TemporaryDirectory(dir=fl_run.ROOT / "work") as tmp:
            secret = Path(tmp) / "answer.json"
            secret.write_text('{"answer": 42}', encoding="utf-8")
            policy = build_policy("read-only", hidden=(str(secret),))
            self.assertIn(secret.resolve(), policy.hidden)
            denial = policy.check_path(secret, "read")
            self.assertIsNotNone(denial)
            self.assertEqual(denial.reason, "hidden-path")
            args = policy.bwrap_mount_args()
            self.assertIn(str(secret.resolve()), args)

        options = cli_mod._parse_args(["--hide", "/secret/dir", "--", "任务"])
        self.assertEqual(options.hide, ["/secret/dir"])

    @unittest.skipUnless(shutil.which("bwrap"), "bwrap 不可用")
    def test_hidden_path_is_invisible_in_shell(self):
        with tempfile.TemporaryDirectory(dir=fl_run.ROOT / "work") as tmp:
            secret = Path(tmp) / "answer.json"
            secret.write_text("gold-answer", encoding="utf-8")
            policy = build_policy("read-only", hidden=(str(secret),))
            result = sandbox.run_command(f"cat {secret}", policy=policy)
            self.assertNotEqual(result.exit_code, 0)
            self.assertNotIn("gold-answer", result.output)
            self.assertIsNotNone(policy.check_path(secret, "read"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
