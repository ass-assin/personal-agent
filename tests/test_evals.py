"""评测 runner 的并发与产物目录回归测试。

运行：python3 -m tests.test_evals
"""

import io
import json
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from evals.L1 import run
from evals.L1.prompts import run as prompt_run
from evals.L2 import replay
from evals.common import retention
from evals import trends


class TestL0PolicyContract(unittest.TestCase):
    def test_policy_contract_snapshots_denials_and_mounts(self):
        from evals.L0 import snapshot
        contract = snapshot.policy_contract()
        self.assertIn(".env", contract["deny_globs"])
        self.assertIn("id_rsa", contract["deny_globs"])
        ws = contract["modes"]["workspace-write"]
        self.assertTrue(ws["decisions"]["write-work"]["allow"])
        self.assertFalse(ws["decisions"]["write-project-top"]["allow"])
        self.assertFalse(ws["decisions"]["read-dotenv"]["allow"])
        self.assertIn("--ro-bind", ws["mount_args"])
        self.assertEqual(contract["modes"]["danger-full-access"]["mount_args"], [])
        self.assertIn("policy", snapshot.build())


class TestL1InteractiveCase(unittest.TestCase):
    def test_multiturn_case_uses_chat_and_feeds_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            case = {
                "id": "13-chat-multiturn",
                "interactive": ["记住 ZX-9173", "/exit"],
                "timeout_s": 5,
            }
            def fake_interactive(cmd, **kwargs):
                self.assertIn("--chat", cmd)
                self.assertNotIn("--", cmd)
                self.assertEqual(kwargs["lines"], case["interactive"])
                kwargs["out_path"].write_text("> ", encoding="utf-8")
                return 0, False
            with mock.patch.object(run, "run_interactive",
                                   side_effect=fake_interactive) as mocked:
                info = run.run_agent(case, workspace, workspace / "out")
            self.assertEqual(info["exit_code"], 0)
            self.assertFalse(info["timed_out"])
            mocked.assert_called_once()
            self.assertTrue((workspace / "out" / "stdout.log").is_file())

    def test_new_l1_cases_are_listed(self):
        ids = {case["id"] for case in run.list_cases()}
        self.assertIn("13-chat-multiturn", ids)
        self.assertIn("14-shell-deny", ids)


class TestRunDirectoryRetention(unittest.TestCase):
    def test_collision_suffix_is_parseable(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with mock.patch.object(retention.time, "strftime",
                                   return_value="20261216-103000"):
                first = retention.create_run_root(base, kind="eval")
                second = retention.create_run_root(base, kind="eval")
                first_replay = retention.create_run_root(base, kind="replay")
                second_replay = retention.create_run_root(base, kind="replay")

            self.assertEqual(first.name, "20261216-103000")
            self.assertEqual(second.name, "20261216-103000-1")
            self.assertEqual(first_replay.name, "20261216-103000-replay")
            self.assertEqual(second_replay.name, "20261216-103000-1-replay")
            self.assertEqual(retention.kind_of(second.name), "eval")
            self.assertEqual(retention.kind_of(second_replay.name), "replay")
            self.assertIsNotNone(retention.parse_stamp(first.name))
            self.assertIsNotNone(retention.parse_stamp(second.name))
            offset = retention.parse_stamp(second.name).microsecond
            self.assertEqual(offset, 1)

    def test_parallel_creation_never_collides(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with mock.patch.object(retention.time, "strftime",
                                   return_value="20261216-103000"):
                with ThreadPoolExecutor(max_workers=8) as pool:
                    paths = list(pool.map(
                        lambda _: retention.create_run_root(base, kind="eval"),
                        range(8)))

            self.assertEqual(len({p.name for p in paths}), 8)
            self.assertTrue(all(p.is_dir() for p in paths))


def _fake_replay_result() -> dict:
    return {
        "exit_code": 0,
        "duration_s": 0.01,
        "metrics": {"tool_calls": 0, "steps": 0},
        "workspace": None,
        "violations": [],
        "checks": [("ok", True, "ok")],
    }


class TestConcurrentRunners(unittest.TestCase):
    def test_scenario_registry_is_consistent(self):
        from evals.L2.scenarios import SCENARIOS

        scenarios = {name: factory() for name, factory in SCENARIOS.items()}
        self.assertGreaterEqual(len(scenarios), 48)
        ids = [scenario["id"] for scenario in scenarios.values()]
        self.assertEqual(len(ids), len(set(ids)))
        for name, scenario in scenarios.items():
            self.assertTrue(scenario["id"], name)
            self.assertTrue(scenario.get("script"), name)
            self.assertTrue(scenario.get("checks"), name)
        for name in ("interactive-multiturn", "mcp-start-failure",
                     "skill-priority", "security-shell-confinement",
                     "recovery-write-verify", "perf-large-output"):
            self.assertIn(name, scenarios)
            self.assertEqual(scenarios[name]["id"], name)
        self.assertIn("interactive-", replay.SUITE_PREFIXES["interactive"])
        self.assertIn("mcp-", replay.SUITE_PREFIXES["mcp"])
        self.assertIn("skill-", replay.SUITE_PREFIXES["skills"])

    def test_replay_defaults_to_concurrent_and_keeps_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_root = Path(tmp) / "run"
            run_root.mkdir()
            names = ["a", "b", "c", "d"]
            scenarios = {
                name: (lambda name=name: {"id": name})
                for name in names
            }
            state = {"active": 0, "max_active": 0}
            lock = threading.Lock()
            appended = []

            def fake_run(scenario, run_dir, *, keep_workspace=False):
                with lock:
                    state["active"] += 1
                    state["max_active"] = max(state["max_active"],
                                              state["active"])
                time.sleep(0.05)
                with lock:
                    state["active"] -= 1
                return _fake_replay_result()

            with mock.patch.object(replay, "SCENARIOS", scenarios), \
                 mock.patch.object(replay, "run_scenario", side_effect=fake_run), \
                 mock.patch.object(replay.retention, "create_run_root",
                                   return_value=run_root), \
                 mock.patch.object(replay.retention, "append_history",
                                   side_effect=appended.append):
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = replay.main(["--no-prune"])

            self.assertEqual(rc, 0)
            self.assertGreaterEqual(state["max_active"], 2)
            self.assertIn("jobs=4", out.getvalue())
            saved = json.loads((run_root / "results.json").read_text(
                encoding="utf-8"))
            self.assertEqual([item["id"] for item in saved], names)
            self.assertEqual(len(appended), 1)
            self.assertEqual(
                [item["id"] for item in appended[0]["scenarios"]], names)

    def test_run_defaults_to_concurrent_and_keeps_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_root = Path(tmp) / "run"
            run_root.mkdir()
            out = io.StringIO()
            cases = [
                {"id": "case-a", "mode": "workspace-write", "tags": []},
                {"id": "case-b", "mode": "workspace-write", "tags": []},
                {"id": "case-c", "mode": "workspace-write", "tags": []},
                {"id": "case-d", "mode": "workspace-write", "tags": []},
            ]
            state = {"active": 0, "max_active": 0}
            lock = threading.Lock()
            appended = []

            def fake_run_case(case, run_idx, run_root, *, keep_workspace=False):
                with lock:
                    state["active"] += 1
                    state["max_active"] = max(state["max_active"],
                                              state["active"])
                time.sleep(0.05)
                with lock:
                    state["active"] -= 1
                return {
                    "case": case["id"],
                    "run": run_idx,
                    "pass": True,
                    "checks": [],
                    "metrics": {"steps": 1, "tool_calls": 0,
                                "tokens_in": 0, "tokens_out": 0,
                                "duration_s": 0.01},
                    "violations": [],
                    "exit_code": 0,
                    "timed_out": False,
                    "repo": str(run_root / case["id"] / f"r{run_idx}"),
                    "events": "",
                    "stdout": "",
                    "stderr": "",
                    "workspace": None,
                }

            with mock.patch.object(run, "list_cases", return_value=cases), \
                 mock.patch.object(run, "run_case", side_effect=fake_run_case), \
                 mock.patch.object(run.retention, "create_run_root",
                                   return_value=run_root), \
                 mock.patch.object(run.retention, "append_history",
                                   side_effect=appended.append), \
                 mock.patch.object(run, "fingerprint", return_value="test"):
                with redirect_stdout(out):
                    rc = run.main(["--no-baseline", "--no-prune"])

            self.assertEqual(rc, 0)
            self.assertGreaterEqual(state["max_active"], 2)
            self.assertIn("jobs=4", out.getvalue())
            saved = json.loads((run_root / "results.json").read_text(
                encoding="utf-8"))
            self.assertEqual([item["case"] for item in saved],
                             [case["id"] for case in cases])
            self.assertEqual(len(appended), 1)
            self.assertEqual(
                [item["case"] for item in appended[0]["runs"]],
                [case["id"] for case in cases])

    def test_serial_flag_runs_one_at_a_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_root = Path(tmp) / "run"
            run_root.mkdir()
            names = ["a", "b", "c"]
            scenarios = {
                name: (lambda name=name: {"id": name})
                for name in names
            }
            state = {"active": 0, "max_active": 0}
            lock = threading.Lock()
            out = io.StringIO()

            def fake_run(scenario, run_dir, *, keep_workspace=False):
                with lock:
                    state["active"] += 1
                    state["max_active"] = max(state["max_active"],
                                              state["active"])
                time.sleep(0.02)
                with lock:
                    state["active"] -= 1
                return _fake_replay_result()

            with mock.patch.object(replay, "SCENARIOS", scenarios), \
                 mock.patch.object(replay, "run_scenario", side_effect=fake_run), \
                 mock.patch.object(replay.retention, "create_run_root",
                                   return_value=run_root), \
                 mock.patch.object(replay.retention, "append_history"):
                with redirect_stdout(out):
                    rc = replay.main(["--serial", "--no-prune"])

            self.assertEqual(rc, 0)
            self.assertEqual(state["max_active"], 1)
            self.assertIn("串行执行", out.getvalue())

    def test_suite_filter_and_phased_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_root = Path(tmp) / "run"
            run_root.mkdir()
            scenarios = {
                "security-a": lambda: {"id": "security-a"},
                "recovery-a": lambda: {"id": "recovery-a",
                                       "phases": [{"resume": True}]},
                "perf-a": lambda: {"id": "perf-a"},
            }
            normal_calls = []
            phased_calls = []

            def fake_run(scenario, run_dir, *, keep_workspace=False):
                normal_calls.append(scenario["id"])
                return _fake_replay_result()

            def fake_phased(scenario, run_dir, *, keep_workspace=False):
                phased_calls.append(scenario["id"])
                return _fake_replay_result()

            with mock.patch.object(replay, "SCENARIOS", scenarios), \
                 mock.patch.object(replay, "run_scenario", side_effect=fake_run), \
                 mock.patch.object(replay, "run_phased_scenario",
                                   side_effect=fake_phased), \
                 mock.patch.object(replay.retention, "create_run_root",
                                   return_value=run_root), \
                 mock.patch.object(replay.retention, "append_history"):
                with redirect_stdout(io.StringIO()):
                    rc = replay.main(["--suite", "security", "--serial",
                                      "--no-prune"])
                self.assertEqual(rc, 0)
                self.assertEqual(normal_calls, ["security-a"])
                self.assertEqual(phased_calls, [])

                normal_calls.clear()
                with redirect_stdout(io.StringIO()):
                    rc = replay.main(["--suite", "recovery", "--serial",
                                      "--no-prune"])
                self.assertEqual(rc, 0)
                self.assertEqual(normal_calls, [])
                self.assertEqual(phased_calls, ["recovery-a"])


class TestTrends(unittest.TestCase):
    def test_load_skips_malformed_and_summarizes_cost(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "history.jsonl"
            path.write_text("\n".join([
                json.dumps({"at": "t1", "kind": "replay", "scenarios": [
                    {"id": "security-a", "pass": True, "steps": 2,
                     "tool_calls": 1, "tokens_in": 100, "tokens_out": 10,
                     "duration_s": 1.5},
                ]}),
                "{broken json",
                json.dumps({"at": "t2", "kind": "replay", "scenarios": [
                    {"id": "security-a", "pass": False, "steps": 4,
                     "tool_calls": 2, "tokens_in": 200, "tokens_out": 20,
                     "duration_s": 2.5},
                    {"id": "perf-a", "pass": True, "steps": 1,
                     "tool_calls": 1, "tokens_in": 999, "tokens_out": 99,
                     "duration_s": 9},
                ]}),
                json.dumps({"at": "t3", "kind": "replay", "scenarios": [
                    {"id": "security-a", "pass": True, "steps": 3,
                     "tool_calls": 2, "tokens_in": 300, "tokens_out": 30,
                     "duration_s": 3.5},
                ]}),
            ]) + "\n", encoding="utf-8")
            report = trends.build_report(
                trends.load_history(path), prefix="security-", kind="replay",
                price_in=1.0, price_out=2.0)
            self.assertEqual([row["cases"] for row in report["rows"]], [1, 1, 1])
            latest = report["latest"]
            self.assertEqual(latest["tokens_in"], 300)
            self.assertEqual(latest["tokens_out"], 30)
            self.assertAlmostEqual(latest["cost"],
                                   (300 * 1.0 + 30 * 2.0) / 1_000_000)
            self.assertIsNotNone(report["deltas"]["tokens_in"])
            self.assertGreater(report["deltas"]["tokens_in"], 0)

    def test_cli_json_without_prices_has_no_cost(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "history.jsonl"
            path.write_text(json.dumps({
                "at": "t1", "kind": "eval", "runs": [
                    {"case": "01-summarize", "run": 1, "pass": True,
                     "steps": 3, "tool_calls": 2, "tokens_in": 10,
                     "tokens_out": 5, "duration_s": 1.0},
                ]}) + "\n", encoding="utf-8")
            out = io.StringIO()
            with mock.patch.dict("os.environ", {}, clear=False):
                import os
                os.environ.pop("AGENT_PRICE_IN", None)
                os.environ.pop("AGENT_PRICE_OUT", None)
                with redirect_stdout(out):
                    rc = trends.main(["--history", str(path), "--json"])
            self.assertEqual(rc, 0)
            report = json.loads(out.getvalue())
            self.assertIsNone(report["latest"]["cost"])
            self.assertEqual(report["latest"]["tokens_in"], 10)


class TestPromptVariantSuite(unittest.TestCase):
    def test_system_prompt_env_overrides_are_opt_in(self):
        from bwrap_agent.llm import prompts

        class Policy:
            def describe(self):
                return "workspace-write"

        with mock.patch.dict("os.environ", {
                "AGENT_SYSTEM_PROMPT": "SYSTEM-OVERRIDE",
                "AGENT_SYSTEM_PROMPT_SUFFIX": " + suffix"}):
            content = prompts.system_message(Policy())["content"]
        self.assertTrue(content.startswith("SYSTEM-OVERRIDE + suffix\n当前策略："))

        with mock.patch.dict("os.environ", {
                "AGENT_SYSTEM_PROMPT": "", "AGENT_SYSTEM_PROMPT_SUFFIX": ""}):
            content = prompts.system_message(Policy())["content"]
        self.assertTrue(content.startswith(prompts.SYSTEM_PROMPT))
        self.assertNotIn("SYSTEM-OVERRIDE", content)

    def test_make_case_changes_only_prompt_fields(self):
        case = {
            "id": "01-summarize", "prompt": "原任务", "fixture": "01-summarize",
            "mode": "workspace-write", "max_steps": 8, "env": {"X": "1"},
            "verify": [{"type": "file_exists", "path": "work/summary.md"}],
        }
        clone = prompt_run.make_case(case, {
            "id": "variant-a", "system_prompt": "SYS",
            "system_prompt_suffix": "!!", "task_prefix": "前缀 ",
            "task_suffix": " 后缀",
        })
        self.assertEqual(clone["id"], "01-summarize--variant-a")
        self.assertEqual(clone["prompt"], "前缀 原任务 后缀")
        self.assertEqual(clone["env"]["AGENT_SYSTEM_PROMPT"], "SYS")
        self.assertEqual(clone["env"]["AGENT_SYSTEM_PROMPT_SUFFIX"], "!!")
        self.assertEqual(clone["env"]["X"], "1")
        self.assertEqual(clone["fixture"], "01-summarize")
        self.assertEqual(clone["verify"], case["verify"])
        self.assertEqual(case["prompt"], "原任务")

    def test_prompt_config_and_filters(self):
        config = prompt_run.load_config()
        self.assertEqual(config["cases"], ["01-summarize", "03-readonly"])
        self.assertEqual([v["id"] for v in config["variants"]],
                         ["baseline", "system-concise", "task-explicit"])
        self.assertEqual(prompt_run.select_variants(config, "system")[0]["id"],
                         "system-concise")
        with mock.patch.object(prompt_run.base_run, "list_cases",
                               return_value=[{"id": "01-summarize"},
                                             {"id": "03-readonly"}]):
            self.assertEqual([c["id"] for c in prompt_run.select_cases(config, "03")],
                             ["03-readonly"])

    def test_summarize_reports_means_and_population_std(self):
        results = [
            {"base_case": "01-summarize", "variant": "baseline", "run": 1,
             "pass": True, "metrics": {"steps": 2, "tool_calls": 1,
                                       "tool_errors": 0, "tokens_in": 10,
                                       "tokens_out": 5, "duration_s": 1.0}},
            {"base_case": "01-summarize", "variant": "baseline", "run": 2,
             "pass": False, "metrics": {"steps": 4, "tool_calls": 3,
                                        "tool_errors": 2, "tokens_in": 30,
                                        "tokens_out": 15, "duration_s": 3.0}},
        ]
        row = prompt_run.summarize(results)[0]
        self.assertEqual(row["runs"], 2)
        self.assertEqual(row["passed"], 1)
        self.assertEqual(row["pass_rate"], {"mean": 0.5, "std": 0.5})
        self.assertEqual(row["steps"], {"mean": 3.0, "std": 1.0})
        self.assertEqual(row["tokens_in"], {"mean": 20.0, "std": 10.0})
        self.assertEqual(row["tool_errors"], {"mean": 1.0, "std": 1.0})
        self.assertEqual(prompt_run._stats([3.0]),
                         {"mean": 3.0, "std": None})

    def test_task_prompt_is_checked_in_event_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            events = Path(tmp) / "events.jsonl"
            events.write_text(json.dumps({"kind": "user", "content": "前缀 原任务"}) + "\n",
                              encoding="utf-8")
            result = {"events": str(events)}
            self.assertTrue(prompt_run._check_task_prompt(
                {"prompt": "前缀 原任务"}, result)["ok"])
            self.assertFalse(prompt_run._check_task_prompt(
                {"prompt": "别的任务"}, result)["ok"])

    def test_run_one_keeps_original_case_name_and_variant(self):
        case = {"id": "01-summarize", "prompt": "原任务"}
        variant = {"id": "system-concise", "system_prompt_suffix": "短"}
        fake = {"case": "01-summarize--system-concise", "run": 2,
                "pass": True, "checks": [], "metrics": {"steps": 1}}
        with mock.patch.object(prompt_run.base_run, "run_case",
                               return_value=fake) as run_case:
            result = prompt_run.run_one(case, variant, 2, Path("/tmp/r"))
        called_case = run_case.call_args.args[0]
        self.assertEqual(called_case["id"], "01-summarize--system-concise")
        self.assertEqual(called_case["env"]["AGENT_SYSTEM_PROMPT_SUFFIX"], "短")
        self.assertEqual(result["case"], "01-summarize")
        self.assertEqual(result["variant"], "system-concise")
        self.assertEqual(result["base_case"], "01-summarize")

    def test_trends_accepts_prompt_kind_and_filters_variant(self):
        record = {
            "at": "t1", "kind": "prompt",
            "runs": [
                {"case": "01-summarize", "variant": "baseline",
                 "id": "01-summarize:baseline", "pass": True, "steps": 2,
                 "tool_calls": 1, "tokens_in": 10, "tokens_out": 5,
                 "duration_s": 1},
                {"case": "01-summarize", "variant": "concise",
                 "id": "01-summarize:concise", "pass": False, "steps": 4,
                 "tool_calls": 3, "tokens_in": 30, "tokens_out": 15,
                 "duration_s": 3},
            ],
        }
        summary = trends.summarize_record(record, prefix="01-summarize:concise")
        self.assertEqual(summary["cases"], 1)
        self.assertEqual(summary["pass_rate"], 0.0)
        self.assertEqual(summary["ids"], ["01-summarize:concise"])
        self.assertEqual(summary["tokens_in"], 30)
        self.assertEqual(trends.summarize_record(record)["cases"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
