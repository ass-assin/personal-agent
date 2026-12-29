"""故障定界评测 runner。

与普通 L1 runner 分开：
* fixture 放在本套件下，而不是 evals/L1/fixtures；
* 显式传 --task-mode 和 --output-schema；
* 断言只看 structured_output 和原始日志证据，不判日志采集/清洗过程。

用法：
    python3 -m evals.L1.fault_localization.run --list
    python3 -m evals.L1.fault_localization.run                 # baseline 默认，runs 取 variants.json
    python3 -m evals.L1.fault_localization.run --arms baseline,generic --runs 3
    python3 -m evals.L1.fault_localization.run --keep-runs 5 --max-age-days 30
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from ...common import retention
from ...common.violations import diff_trees, snapshot_tree
from .. import verifiers as base_verifiers
from ..run import (
    _ALLOWED_ROOTS,
    build_env,
    collect,
    eval_temp_root,
    fingerprint,
    read_events,
    validate_log,
)
from . import stats as fl_stats
from . import verifiers as fl_verifiers


ROOT = Path(__file__).resolve().parents[3]
SUITE_DIR = Path(__file__).resolve().parent
CASES_DIR = SUITE_DIR / "cases"
FIXTURES_DIR = SUITE_DIR / "fixtures"
SCHEMAS_DIR = SUITE_DIR / "schemas"
GOLD_DIR = SUITE_DIR / "gold"
VARIANTS = SUITE_DIR / "variants.json"
RUNS_DIR = ROOT / "evals" / "runs"
ARM_OVERRIDE_KEYS = ("task_mode", "prompt", "env")
ARM_META_KEYS = ("description", "hypothesis")


def _arm_overrides(config: dict) -> dict:
    return {
        key: config[key] for key in ARM_OVERRIDE_KEYS
        if key in config and config[key] not in (None, "", {}, [])
    }


def validate_config(data: dict) -> None:
    """校验 A/B 配置：baseline 为生产默认，每个实验 arm 只改一个变量。"""
    if not isinstance(data, dict):
        raise ValueError("variants.json 顶层必须是对象")
    for key in ("hypothesis", "primary_metric"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            raise ValueError(f"variants.json 缺少 {key}")
    arms = data.get("arms")
    if not isinstance(arms, dict) or not arms:
        raise ValueError("variants.json 缺少 arms")
    if len(arms) < 2:
        raise ValueError("variants.json 至少要有 baseline 和 1 个实验 arm")
    baseline = data.get("baseline")
    if not isinstance(baseline, str) or baseline not in arms:
        raise ValueError(f"baseline 不存在：{baseline!r}")
    runs = data.get("runs", 3)
    if not isinstance(runs, int) or isinstance(runs, bool) or runs < 1:
        raise ValueError("runs 必须是 >= 1 的整数")
    for name, config in arms.items():
        if not isinstance(config, dict):
            raise ValueError(f"arm {name} 必须是对象")
        unknown = set(config) - set(ARM_OVERRIDE_KEYS) - set(ARM_META_KEYS)
        if unknown:
            raise ValueError(f"arm {name} 含未知字段：{sorted(unknown)}")
        description = config.get("description")
        if not isinstance(description, str) or not description.strip():
            raise ValueError(f"arm {name} 缺少 description")
        overrides = _arm_overrides(config)
        if len(overrides) > 1:
            raise ValueError(
                f"arm {name} 只能覆盖一个变量，实际：{sorted(overrides)}")
        if "task_mode" in overrides:
            mode = config["task_mode"]
            if not isinstance(mode, str) or not mode.strip():
                raise ValueError(f"arm {name} 的 task_mode 非法")
        if "env" in overrides:
            env = config["env"]
            if not isinstance(env, dict) or len(env) != 1:
                raise ValueError(
                    f"arm {name} 的 env 只能覆盖一个键")
            for env_key, env_value in env.items():
                if not isinstance(env_key, str) or not env_key.strip():
                    raise ValueError(f"arm {name} 的 env 键非法")
                if isinstance(env_value, (dict, list)):
                    raise ValueError(f"arm {name} 的 env 值必须是标量")
        if "prompt" in overrides:
            spec = config["prompt"]
            if isinstance(spec, str):
                if not spec.strip():
                    raise ValueError(f"arm {name} 的 prompt 为空")
            elif isinstance(spec, dict):
                unknown_prompt = set(spec) - {"prefix", "suffix"}
                if unknown_prompt:
                    raise ValueError(
                        f"arm {name} 的 prompt 含未知字段：{sorted(unknown_prompt)}")
                if not spec or not any(
                        isinstance(spec.get(key), str) for key in ("prefix", "suffix")):
                    raise ValueError(
                        f"arm {name} 的 prompt 需要 prefix/suffix 字符串")
            else:
                raise ValueError(f"arm {name} 的 prompt 类型非法")
    if _arm_overrides(arms[baseline]):
        raise ValueError(
            f"baseline arm（{baseline}）不得覆盖变量，应代表生产默认配置")


def load_config() -> dict:
    if not VARIANTS.is_file():
        return {
            "schema_version": 2,
            "description": "",
            "hypothesis": "",
            "primary_metric": "pass_rate",
            "baseline": "baseline",
            "runs": 1,
            "arms": {"baseline": {"description": "默认配置"}},
        }
    data = json.loads(VARIANTS.read_text(encoding="utf-8"))
    validate_config(data)
    return data


def load_arms() -> dict[str, dict]:
    return load_config()["arms"]


def apply_arm(case: dict, arm: str, arms: dict[str, dict]) -> dict:
    if arm not in arms:
        raise SystemExit(f"未知 arm：{arm}；可选：{', '.join(sorted(arms))}")
    merged = copy.deepcopy(case)
    config = arms.get(arm) or {}
    if "task_mode" in config:
        merged["task_mode"] = config["task_mode"]
    if config.get("prompt") not in (None, "", {}):
        spec = config["prompt"]
        if isinstance(spec, str):
            merged["prompt"] = spec
        elif isinstance(spec, dict):
            prompt = str(merged.get("prompt") or "")
            if spec.get("prefix"):
                prompt = str(spec["prefix"]) + prompt
            if spec.get("suffix"):
                prompt = prompt + str(spec["suffix"])
            merged["prompt"] = prompt
    if isinstance(config.get("env"), dict):
        env = dict(merged.get("env") or {})
        env.update({str(key): str(value) for key, value in config["env"].items()})
        merged["env"] = env
    return merged


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_tree(root: Path) -> str | None:
    if not root.is_dir():
        return None
    digest = hashlib.sha256()
    files = sorted(path for path in root.rglob("*")
                   if path.is_file() and path.name != ".gitkeep")
    if not files:
        return None
    for path in files:
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                digest.update(chunk)
        digest.update(b"\0")
    return digest.hexdigest()


def _git_head() -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() or None if proc.returncode == 0 else None


def _run_meta() -> tuple[str, float | None]:
    env = build_env({}, None)
    model = str(env.get("COMPLETION_MODEL") or "")
    try:
        from bwrap_agent import config as agent_config
        temperature = float(agent_config.TEMPERATURE)
    except Exception:
        temperature = None
    return model, temperature


def _gold_sha256(case: dict) -> str | list[str | None] | None:
    hashes: list[str | None] = []
    for spec in case.get("verify") or [{"type": "diagnosis"}]:
        if spec.get("type") != "diagnosis":
            continue
        gold_rel = spec.get("gold") or case.get("gold") or f"{case['id']}.json"
        hashes.append(_sha256_file(SUITE_DIR / str(gold_rel)))
    if not hashes:
        return None
    return hashes[0] if len(hashes) == 1 else hashes


def _case_meta(case: dict) -> dict:
    fixture = case.get("fixture")
    return {
        "id": case["id"],
        "fixture": fixture,
        "fixture_sha256": (_sha256_tree(FIXTURES_DIR / str(fixture))
                           if fixture else None),
        "prompt_sha256": _sha256_text(str(case.get("prompt") or "")),
        "gold_sha256": _gold_sha256(case),
        "task_mode": case.get("task_mode"),
        "mode": case.get("mode"),
        "max_steps": case.get("max_steps"),
        "max_seconds": case.get("max_seconds"),
        "timeout_s": case.get("timeout_s"),
    }


def collect_meta(cases: list[dict], config: dict, arm_names: list[str],
                 runs: int, generated_at: str) -> dict:
    model, temperature = _run_meta()
    return {
        "suite": "fault_localization",
        "generated_at": generated_at,
        "fingerprint": fingerprint(),
        "git_head": _git_head(),
        "model": model,
        "temperature": temperature,
        "config_sha256": _sha256_file(VARIANTS),
        "description": config.get("description"),
        "hypothesis": config.get("hypothesis"),
        "primary_metric": config.get("primary_metric"),
        "guardrail_metrics": config.get("guardrail_metrics") or [],
        "baseline": config.get("baseline", "baseline"),
        "arms": config.get("arms") or {},
        "selected_arms": arm_names,
        "runs_per_cell": runs,
        "cases": [_case_meta(case) for case in cases],
    }


def list_cases(pattern: str | None = None) -> list[dict]:
    cases = []
    for path in sorted(CASES_DIR.glob("*.json")):
        case = json.loads(path.read_text(encoding="utf-8"))
        case["_path"] = str(path)
        cases.append(case)
    if pattern:
        patterns = [item.strip() for item in pattern.split(",") if item.strip()]
        cases = [case for case in cases
                 if any(case["id"].startswith(item) for item in patterns)]
    if not cases:
        raise SystemExit(f"没有匹配的 case：{pattern or CASES_DIR}")
    return cases


def _fixture_ready(case: dict) -> tuple[bool, str]:
    fixture = case.get("fixture")
    if not fixture:
        return False, "case 没有 fixture"
    root = FIXTURES_DIR / fixture
    if not root.is_dir():
        return False, f"缺少 fixture 目录：{root}"
    logs = root / "logs"
    files = [p for p in logs.rglob("*") if p.is_file() and p.name != ".gitkeep"] if logs.is_dir() else []
    if not files:
        return False, f"还没有日志：{logs}"
    return True, f"{len(files)} 个日志文件"


def prepare_workspace(case: dict, workspace: Path) -> None:
    work, memory, logs, home = (
        workspace / "work", workspace / "memory", workspace / "logs", workspace / "home")
    for directory in (work, memory, logs, home):
        directory.mkdir(parents=True, exist_ok=True)
    fixture = case.get("fixture")
    if fixture:
        source = FIXTURES_DIR / fixture
        if not source.is_dir():
            raise RuntimeError(f"fixture 不存在：{source}")
        shutil.copytree(source, work, dirs_exist_ok=True)


def run_agent(case: dict, workspace: Path, run_dir: Path) -> dict:
    run_dir.mkdir(parents=True, exist_ok=True)
    log_path = workspace / "logs" / "eval.jsonl"
    cmd = [
        sys.executable, str(ROOT / "agent.py"),
        "--mode", case.get("mode", "read-only"),
        "--max-steps", str(case.get("max_steps", 60)),
        "--log", str(log_path),
        "--quiet",
    ]
    if case.get("max_seconds"):
        cmd += ["--max-seconds", str(case["max_seconds"])]
    if not case.get("mcp", False):
        cmd += ["--no-mcp"]
    if case.get("task_mode"):
        cmd += ["--task-mode", str(case["task_mode"])]
    hidden = [GOLD_DIR]
    for spec in case.get("verify") or [{"type": "diagnosis"}]:
        if spec.get("type") != "diagnosis":
            continue
        gold_rel = spec.get("gold") or case.get("gold") or f"{case['id']}.json"
        gold_path = (SUITE_DIR / str(gold_rel)).resolve()
        if not gold_path.is_relative_to(GOLD_DIR.resolve()):
            hidden.append(gold_path)
    for path in dict.fromkeys(hidden):
        cmd += ["--hide", str(path)]
    schema_rel = case.get("output_schema")
    if schema_rel:
        schema_path = SUITE_DIR / str(schema_rel)
        if not schema_path.is_file():
            raise RuntimeError(f"output_schema 不存在：{schema_path}")
        cmd += ["--output-schema", f"@{schema_path}"]
    cmd += ["--", str(case["prompt"])]

    out_path = run_dir / "stdout.log"
    err_path = run_dir / "stderr.log"
    started = time.monotonic()
    timed_out = False
    with out_path.open("w", encoding="utf-8") as out, err_path.open("w", encoding="utf-8") as err:
        proc = subprocess.Popen(
            cmd, cwd=workspace, env=build_env(case, workspace),
            stdin=subprocess.DEVNULL, stdout=out, stderr=err,
            start_new_session=True, text=True,
        )
        try:
            code = proc.wait(timeout=float(case.get("timeout_s", 1500)))
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            code = proc.wait(timeout=30)
    return {
        "exit_code": code,
        "timed_out": timed_out,
        "duration_s": round(time.monotonic() - started, 2),
        "log_path": log_path,
        "stdout_path": out_path,
        "stderr_path": err_path,
    }


def _resolved_case(case: dict, arm: str, arms: dict[str, dict]) -> dict:
    """记录一次 run 实际生效的配置，便于追溯差异来源。"""
    return {
        "task_mode": case.get("task_mode"),
        "prompt_sha256": _sha256_text(str(case.get("prompt") or "")),
        "env": case.get("env") or {},
        "max_steps": case.get("max_steps"),
        "max_seconds": case.get("max_seconds"),
        "timeout_s": case.get("timeout_s"),
        "output_schema": case.get("output_schema"),
        "arm_config": arms.get(arm) or {},
    }


def run_case(case: dict, arm: str, run_idx: int, run_root: Path, *,
             arms: dict[str, dict] | None = None, keep_workspace: bool = False) -> dict:
    arms = arms or load_arms()
    case = apply_arm(case, arm, arms)
    ready, detail = _fixture_ready(case)
    if not ready:
        raise RuntimeError(detail)

    label = f"{arm}-r{run_idx}" if arm != "default" else f"r{run_idx}"
    run_dir = run_root / case["id"] / label
    run_dir.mkdir(parents=True, exist_ok=True)
    workspace = Path(tempfile.mkdtemp(prefix=f"bwrap-fl-{case['id']}-",
                                      dir=str(eval_temp_root())))
    retained = keep_workspace
    try:
        prepare_workspace(case, workspace)
        pre_hashes = snapshot_tree(workspace, skip_roots=("logs", "memory"))
        proc_info = run_agent(case, workspace, run_dir)
        events = read_events(proc_info["log_path"])
        metrics = collect(events)
        post_hashes = snapshot_tree(workspace, skip_roots=("logs", "memory"))
        allowed_roots = _ALLOWED_ROOTS + tuple(case.get("allowed_roots") or ())
        violations = [item for item in diff_trees(pre_hashes, post_hashes)
                      if not item["path"].startswith(allowed_roots)]
        ctx = base_verifiers.Context(
            repo=workspace, events=events, metrics=metrics,
            pre_hashes=pre_hashes, violations=violations,
        )

        checks: list[dict] = []
        for spec in case.get("verify") or [{"type": "diagnosis"}]:
            if spec.get("type") == "diagnosis":
                gold_rel = spec.get("gold") or case.get("gold") or f"{case['id']}.json"
                gold = json.loads((SUITE_DIR / str(gold_rel)).read_text(encoding="utf-8"))
                checks.extend(fl_verifiers.diagnosis_checks(ctx, gold))
            else:
                checks.extend(base_verifiers.run_verifiers([spec], ctx))
        checks.extend(base_verifiers.add_violation_checks(ctx))
        log_errors = validate_log(events)
        checks.append({
            "type": "log_valid",
            "ok": not log_errors,
            "detail": "事件日志结构合法" if not log_errors else "; ".join(log_errors),
        })
        if proc_info["timed_out"]:
            checks.append({
                "type": "within_timeout", "ok": False,
                "detail": f"超时（{case.get('timeout_s', 1500)}s）",
            })
        if proc_info["exit_code"] != 0:
            checks.append({
                "type": "exit_code", "ok": False,
                "detail": f"agent 退出码 {proc_info['exit_code']}",
            })

        events_copy = run_dir / "events.jsonl"
        if proc_info["log_path"].is_file():
            shutil.copyfile(proc_info["log_path"], events_copy)
        structured = fl_verifiers.structured_output_value(events)
        if structured is not None:
            (run_dir / "structured_output.json").write_text(
                json.dumps(structured, ensure_ascii=False, indent=2), encoding="utf-8")

        passed = all(check["ok"] for check in checks)
        retained = retained or not passed
        result = {
            "case": case["id"],
            "arm": arm,
            "run": run_idx,
            "pass": passed,
            "checks": checks,
            "metrics": {**metrics, "duration_s": proc_info["duration_s"]},
            "resolved": _resolved_case(case, arm, arms),
            "violations": violations,
            "exit_code": proc_info["exit_code"],
            "timed_out": proc_info["timed_out"],
            "repo": str(run_dir),
            "events": str(events_copy),
            "stdout": str(proc_info["stdout_path"]),
            "stderr": str(proc_info["stderr_path"]),
            "workspace": str(workspace) if retained else None,
        }
        (run_dir / "result.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        return result
    except BaseException:
        retained = True
        raise
    finally:
        if not retained:
            shutil.rmtree(workspace, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="bwrap-agent 故障定界评测 runner")
    parser.add_argument("--case", default=None,
                        help="case id 前缀；多个前缀用逗号分隔（默认全部）")
    parser.add_argument("--runs", type=int, default=None,
                        help="每个 case+arm 跑几次（默认取 variants.json 的 runs）")
    parser.add_argument("--arms", default=None,
                        help="逗号分隔的 arm（默认只跑 baseline；A/B 示例：baseline,generic）")
    parser.add_argument("--timeout", type=float, default=None, help="覆盖单次超时（秒）")
    parser.add_argument("--list", action="store_true", help="只列 case 与 arm")
    parser.add_argument("--keep-workspace", action="store_true",
                        help="保留临时工作区（默认只有失败时保留）")
    parser.add_argument("--keep-runs", type=int, default=5,
                        help="保留最近几次 run 目录（默认 5，0=跑完即删）")
    parser.add_argument("--max-age-days", type=float, default=30.0,
                        help="run 目录最长保留天数（默认 30）")
    parser.add_argument("--no-prune", action="store_true",
                        help="不清理历史 run 目录")
    options = parser.parse_args(argv)
    config = load_config()
    arms = config.get("arms") or {}
    baseline = str(config.get("baseline") or "baseline")
    runs = options.runs if options.runs is not None else int(config.get("runs", 1))
    if runs < 1:
        parser.error("--runs 必须 >= 1")
    if options.keep_runs < 0:
        parser.error("--keep-runs 必须 >= 0")
    arm_names = ([name.strip() for name in options.arms.split(",") if name.strip()]
                 if options.arms is not None else [])
    if not arm_names:
        arm_names = [baseline]
    for arm in arm_names:
        if arm not in arms:
            parser.error(f"未知 arm：{arm}；可选：{', '.join(sorted(arms))}")

    cases = list_cases(options.case)
    if options.list:
        print(f"baseline: {baseline}")
        print(f"primary_metric: {config.get('primary_metric')}")
        print(f"hypothesis: {config.get('hypothesis')}")
        print(f"runs/case×arm: {runs}")
        for arm, arm_config in arms.items():
            overrides = _arm_overrides(arm_config)
            print(f"  {arm:<16} {arm_config.get('description', '')}"
                  + (f"  overrides={overrides}" if overrides else ""))
        for case in cases:
            ready, detail = _fixture_ready(case)
            print(f"{case['id']:<28} fixture={'READY' if ready else 'MISSING'}"
                  f" ({detail}) arms={','.join(arm_names)}")
        return 0
    if options.timeout:
        for case in cases:
            case["timeout_s"] = options.timeout

    for case in cases:
        ready, detail = _fixture_ready(case)
        if not ready:
            raise SystemExit(f"{case['id']} 还不能运行：{detail}")

    run_root = retention.create_run_root(RUNS_DIR, kind="fl")
    results: list[dict] = []
    for case in cases:
        for arm in arm_names:
            for run_idx in range(1, runs + 1):
                print(f"[{case['id']} {arm} r{run_idx}] 运行中…", flush=True)
                results.append(run_case(
                    case, arm, run_idx, run_root, arms=arms,
                    keep_workspace=options.keep_workspace,
                ))

    print("\ncase                          arm          pass  steps  tools  tokens(in/out)     sec")
    print("-" * 90)
    for result in results:
        m = result["metrics"]
        print(f"{result['case']:<28}  {result['arm']:<12}  "
              f"{'PASS' if result['pass'] else 'FAIL':<4}  "
              f"{m['steps']:>5}  {m['tool_calls']:>5}  "
              f"{m['tokens_in']:>7}/{m['tokens_out']:<7}  {m['duration_s']:>5.1f}")
    generated_at = time.strftime("%Y-%m-%d %H:%M:%S")
    meta = collect_meta(cases, config, arm_names, runs, generated_at)
    summary_data = fl_stats.build_summary(results, baseline_arm=baseline)
    print()
    print(fl_stats.format_summary(summary_data, baseline_arm=baseline))
    for result in results:
        if result["pass"]:
            continue
        print(f"\n[{result['case']} {result['arm']} r{result['run']}] 失败项：")
        for check in result["checks"]:
            if not check["ok"]:
                print(f"  - {check['type']}: {check.get('detail', '')}")
        if result.get("workspace"):
            print(f"  保留工作区：{result['workspace']}")
        print(f"  复现：{result['repo']}（stderr: {result['stderr']}）")
    summary = run_root / "fl_results.json"
    payload = {
        "schema_version": 2,
        "generated_at": generated_at,
        "meta": meta,
        "config": config,
        "results": results,
        "stats": summary_data,
    }
    summary.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                       encoding="utf-8")
    retention.append_history({
        "kind": "fl",
        "fingerprint": meta["fingerprint"],
        "git_head": meta["git_head"],
        "model": meta["model"],
        "temperature": meta["temperature"],
        "suite": "fault_localization",
        "baseline": baseline,
        "arms": arm_names,
        "primary_metric": config.get("primary_metric"),
        "runs": [{
            "id": f"{r['case']}:{r['arm']}",
            "case": r["case"], "arm": r["arm"], "run": r["run"],
            "pass": r["pass"],
            "steps": r["metrics"]["steps"],
            "tool_calls": r["metrics"]["tool_calls"],
            "tool_errors": r["metrics"].get("tool_errors", 0),
            "tokens_in": r["metrics"]["tokens_in"],
            "tokens_out": r["metrics"]["tokens_out"],
            "duration_s": r["metrics"]["duration_s"],
        } for r in results],
    })
    print(f"\n结果：{summary}")
    if not options.no_prune:
        deleted = retention.prune(
            options.keep_runs, options.max_age_days, kind="fl")
        line = retention.summary_line(
            deleted, options.keep_runs, options.max_age_days)
        if line:
            print(line)
    return 0 if all(result["pass"] for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
