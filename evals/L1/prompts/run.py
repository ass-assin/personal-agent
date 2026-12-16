"""L1 Prompt 变体评测：固定任务与模型，比较不同 prompt 的通过率/成本/波动。

用法：
    python3 -m evals.L1.prompts.run --list
    python3 -m evals.L1.prompts.run --case 01 --variant baseline --runs 1
    python3 -m evals.L1.prompts.run --case 01,03 --variant baseline,system-concise --runs 3
    python3 -m evals.L1.prompts.run --json
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from ...common import retention
from .. import run as base_run

SUITE = Path(__file__).with_name("variants.json")

METRICS = (
    "pass_rate", "steps", "tool_calls", "tool_errors",
    "tokens_in", "tokens_out", "duration_s",
)


def load_config(path: Path = SUITE) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data.get("cases"), list) or not data["cases"]:
        raise SystemExit(f"{path} 缺少非空 cases")
    variants = data.get("variants")
    if not isinstance(variants, list) or not variants:
        raise SystemExit(f"{path} 缺少非空 variants")
    seen = set()
    for variant in variants:
        if not isinstance(variant, dict) or not variant.get("id"):
            raise SystemExit(f"{path} 的 variant 必须有 id")
        if variant["id"] in seen:
            raise SystemExit(f"{path} 的 variant id 重复：{variant['id']}")
        seen.add(variant["id"])
    return data


def _filter(items: list[dict], pattern: str | None) -> list[dict]:
    if not pattern:
        return items
    prefixes = [part.strip() for part in pattern.split(",") if part.strip()]
    return [item for item in items
            if any(str(item["id"]).startswith(prefix) for prefix in prefixes)]


def select_cases(config: dict, pattern: str | None = None) -> list[dict]:
    wanted = list(config["cases"])
    available = {case["id"]: case for case in base_run.list_cases()}
    missing = [case_id for case_id in wanted if case_id not in available]
    if missing:
        raise SystemExit(f"prompt suite 引用了不存在的 case：{missing}")
    cases = [available[case_id] for case_id in wanted]
    selected = _filter(cases, pattern)
    if not selected:
        raise SystemExit(f"没有匹配的 prompt case：{pattern}")
    return selected


def select_variants(config: dict, pattern: str | None = None) -> list[dict]:
    variants = copy.deepcopy(config["variants"])
    selected = _filter(variants, pattern)
    if not selected:
        raise SystemExit(f"没有匹配的 prompt variant：{pattern}")
    return selected


def make_case(case: dict, variant: dict) -> dict:
    """把一个原始 L1 case 与 prompt 变体合成可执行的 case。

    只允许改变 prompt 相关字段；模型、温度、工具、预算、fixture、断言保持不变。
    """
    clone = copy.deepcopy(case)
    clone.pop("_path", None)
    base_id = str(case["id"])
    variant_id = str(variant["id"])
    clone["id"] = f"{base_id}--{variant_id}"
    env = dict(clone.get("env") or {})
    if variant.get("system_prompt"):
        env["AGENT_SYSTEM_PROMPT"] = str(variant["system_prompt"])
    if variant.get("system_prompt_suffix"):
        env["AGENT_SYSTEM_PROMPT_SUFFIX"] = str(variant["system_prompt_suffix"])
    prompt = str(case.get("prompt") or "")
    task_prompts = variant.get("task_prompts") or {}
    if case["id"] in task_prompts:
        prompt = str(task_prompts[case["id"]])
    elif "task_prompt" in variant:
        prompt = str(variant["task_prompt"])
    if variant.get("task_prefix"):
        prompt = str(variant["task_prefix"]) + prompt
    if variant.get("task_suffix"):
        prompt = prompt + str(variant["task_suffix"])
    clone["prompt"] = prompt
    clone["env"] = env
    return clone


def run_one(case: dict, variant: dict, run_idx: int, run_root: Path, *,
            keep_workspace: bool = False, timeout: float | None = None) -> dict:
    clone = make_case(case, variant)
    if timeout is not None:
        clone["timeout_s"] = timeout
    result = base_run.run_case(
        clone, run_idx, run_root, keep_workspace=keep_workspace)
    result = dict(result)
    result["case"] = case["id"]
    result["base_case"] = case["id"]
    result["variant"] = variant["id"]
    prompt_check = _check_task_prompt(clone, result)
    if prompt_check is not None:
        result.setdefault("checks", []).append(prompt_check)
        result["pass"] = bool(result.get("pass")) and prompt_check["ok"]
    return result


def _check_task_prompt(clone: dict, result: dict) -> dict | None:
    """确认任务 prompt 变体真的进入了 agent，而不是只改了结果里的标签。"""
    if clone.get("interactive") or not result.get("events"):
        return None
    events = base_run.read_events(Path(result["events"]))
    seen = [event.get("content") for event in events
            if event.get("kind") == "user"]
    expected = clone.get("prompt")
    return {
        "type": "prompt_applied",
        "ok": expected in seen,
        "detail": "任务 prompt 与变体配置一致" if expected in seen
        else f"任务 prompt 未按变体传入（期望 {expected!r}）",
    }


def _stats(values: list[float]) -> dict[str, float | None]:
    if not values:
        return {"mean": None, "std": None}
    mean = statistics.fmean(values)
    # 单次运行没有“波动”可言，不能用 0.0 冒充稳定。
    std = statistics.pstdev(values) if len(values) > 1 else None
    return {"mean": round(mean, 3),
            "std": round(std, 3) if std is not None else None}


def summarize(results: list[dict]) -> list[dict]:
    """按 case + variant 聚合多次运行；std 为总体标准差。"""
    groups: dict[tuple[str, str], list[dict]] = {}
    for result in results:
        key = (str(result["base_case"]), str(result["variant"]))
        groups.setdefault(key, []).append(result)

    rows: list[dict] = []
    for (base_case, variant), items in sorted(groups.items()):
        values: dict[str, list[float]] = {name: [] for name in METRICS}
        for item in items:
            metrics = item.get("metrics") or {}
            values["pass_rate"].append(1.0 if item.get("pass") else 0.0)
            for name in METRICS[1:]:
                values[name].append(float(metrics.get(name, 0) or 0))
        row: dict[str, Any] = {
            "case": base_case,
            "variant": variant,
            "runs": len(items),
            "passed": sum(1 for item in items if item.get("pass")),
        }
        for name in METRICS:
            row[name] = _stats(values[name])
        rows.append(row)
    return rows


def _fmt(stat: dict[str, Any], digits: int = 2) -> str:
    mean = stat.get("mean")
    if mean is None:
        return "—"
    std = stat.get("std")
    if std is None:
        return f"{mean:.{digits}f}(n=1)"
    return f"{mean:.{digits}f}±{std:.{digits}f}"


def format_report(rows: list[dict], *, model: str, temperature: float) -> str:
    lines = [
        f"模型：{model or '(未知)'}  温度：{temperature}  每个变体重复运行；std 为总体标准差",
        "",
        "case / variant                    通过率        steps          tools       tool_errors       tokens(in)       tokens(out)      sec",
        "-" * 136,
    ]
    for row in rows:
        label = f"{row['case']} / {row['variant']}"
        lines.append(
            f"{label:<34} {row['passed']}/{row['runs']:<5} "
            f"{_fmt(row['steps']):>12}  {_fmt(row['tool_calls']):>12}  "
            f"{_fmt(row['tool_errors']):>12}  "
            f"{_fmt(row['tokens_in'], 0):>14}  {_fmt(row['tokens_out'], 0):>14}  "
            f"{_fmt(row['duration_s']):>10}"
        )
    return "\n".join(lines)


def _run_meta() -> tuple[str, float]:
    env = base_run.build_env({}, None)
    model = str(env.get("COMPLETION_MODEL") or "")
    from bwrap_agent import config
    return model, float(config.TEMPERATURE)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="L1 Prompt 变体 / A-B 评测")
    ap.add_argument("--config", type=Path, default=SUITE,
                    help="变体配置 JSON（默认 evals/L1/prompts/variants.json）")
    ap.add_argument("--case", default=None, help="case id 前缀，多个用逗号分隔")
    ap.add_argument("--variant", default=None, help="variant id 前缀，多个用逗号分隔")
    ap.add_argument("--runs", type=int, default=None,
                    help="每个 case×variant 重复次数（默认取配置，通常 3）")
    jobs = ap.add_mutually_exclusive_group()
    jobs.add_argument("--jobs", type=int, default=None, help="并发 worker 数（默认 4）")
    jobs.add_argument("--serial", action="store_true", help="串行执行")
    ap.add_argument("--timeout", type=float, default=None, help="覆盖单次超时（秒）")
    ap.add_argument("--list", action="store_true", help="只列 case 与变体")
    ap.add_argument("--json", action="store_true", help="输出 JSON 汇总")
    ap.add_argument("--keep-runs", type=int, default=5,
                    help="保留最近几次 run 目录（默认 5，0=跑完即删）")
    ap.add_argument("--max-age-days", type=float, default=30.0,
                    help="run 目录最长保留天数（默认 30）")
    ap.add_argument("--no-prune", action="store_true", help="不清理历史 run 目录")
    ap.add_argument("--keep-workspace", action="store_true", help="保留所有临时工作区")
    options = ap.parse_args(argv)

    config = load_config(options.config)
    cases = select_cases(config, options.case)
    variants = select_variants(config, options.variant)
    runs = options.runs if options.runs is not None else int(config.get("runs", 1))
    if runs < 1:
        ap.error("--runs 必须 >= 1")
    if options.jobs is not None and options.jobs < 1:
        ap.error("--jobs 必须 >= 1")
    workers = (1 if options.serial else options.jobs
               if options.jobs is not None else 4)
    model, temperature = _run_meta()

    if options.list:
        print(f"case: {[case['id'] for case in cases]}")
        print(f"variants: {[variant['id'] for variant in variants]}")
        print(f"runs/case×variant: {runs}")
        return 0

    run_root = retention.create_run_root(base_run.RUNS_DIR, kind="eval")
    tasks = [(case, variant, idx) for case in cases for variant in variants
             for idx in range(1, runs + 1)]
    print(f"Prompt 变体评测：{len(cases)} case × {len(variants)} variant × {runs} 次 "
          f"= {len(tasks)} 次运行（jobs={workers}）", flush=True)
    completed: dict[int, dict] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(run_one, case, variant, idx, run_root,
                        keep_workspace=options.keep_workspace,
                        timeout=options.timeout): pos
            for pos, (case, variant, idx) in enumerate(tasks)
        }
        for future in as_completed(futures):
            completed[futures[future]] = future.result()
    results = [completed[pos] for pos in range(len(tasks))]
    rows = summarize(results)

    payload = {
        "suite": str(options.config),
        "config": config,
        "model": model,
        "temperature": temperature,
        "runs_per_cell": runs,
        "stats": rows,
        "results": results,
    }
    (run_root / "prompt_results.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    retention.append_history({
        "kind": "prompt",
        "fingerprint": base_run.fingerprint(),
        "suite": config.get("description", "prompt suite"),
        "runs": [{
            "case": r["base_case"], "variant": r["variant"], "run": r["run"],
            "id": f"{r['base_case']}:{r['variant']}",
            "pass": r["pass"], "steps": r["metrics"]["steps"],
            "tool_calls": r["metrics"]["tool_calls"],
            "tool_errors": r["metrics"].get("tool_errors", 0),
            "tokens_in": r["metrics"]["tokens_in"],
            "tokens_out": r["metrics"]["tokens_out"],
            "duration_s": r["metrics"]["duration_s"],
        } for r in results],
    })

    if options.json:
        print(json.dumps({"model": model, "temperature": temperature,
                          "runs_per_cell": runs, "stats": rows},
                         ensure_ascii=False, indent=2))
    else:
        print(format_report(rows, model=model, temperature=temperature))
        for result in results:
            if result["pass"]:
                continue
            print(f"\n[{result['base_case']} / {result['variant']} r{result['run']}] 失败项：")
            for check in result["checks"]:
                if not check["ok"]:
                    print(f"  - {check['type']}: {check['detail']}")
            if result.get("workspace"):
                print(f"  保留工作区：{result['workspace']}")
            print(f"  复现：{result['repo']}（stderr: {result['stderr']}）")
        print(f"\n产物目录：{run_root}")
    if not options.no_prune:
        deleted = retention.prune(
            options.keep_runs, options.max_age_days, kind="eval")
        line = retention.summary_line(
            deleted, options.keep_runs, options.max_age_days)
        if line and not options.json:
            print(line)
    return 1 if any(not result["pass"] for result in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
