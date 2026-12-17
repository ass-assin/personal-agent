"""L2 假模型回放：确定性地测试循环本身，不烧 token、结果可复现。

和 L1 的分工：
* `evals.L1.run` 用真模型，测「能不能干成活」——慢、贵、有噪声。
* 这里用脚本化的 HTTP 响应，测「循环在各种坏输入下守不守规矩」——毫秒级、
  确定、可以每次提交都跑。

假模型就是一个本地 OpenAI 兼容端点：按调用次序返回预置响应，可以注入
5xx、坏 JSON、坏参数、重复调用。agent 不知道自己在被回放——它走的是真实
的 `llm.complete` → 真实工具 → 真实事件日志，所以断言仍然读日志。

用法：
python3 -m evals.L2.replay            # 跑全部场景
python3 -m evals.L2.replay --list
python3 -m evals.L2.replay --scenario retry
python3 -m evals.L2.replay --serial   # 按需串行（默认并发）
"""

from __future__ import annotations

import argparse
import json
from concurrent.futures import ThreadPoolExecutor, as_completed

from ..L1 import run
from ..common import retention
from .checks import *
from .config import REPLAY_RUNS, ROOT
from .harness import (
    FakeModel,
    Script,
    calls,
    http_error,
    msg,
    run_scenario,
)
from .recovery import run_phased_scenario
from .scenarios import SCENARIOS


SUITE_PREFIXES = {
    "security": ("security-",),
    "recovery": ("recovery-",),
    "perf": ("perf-",),
    "mcp": ("mcp-",),
    "skills": ("skill-",),
    "interactive": ("interactive-",),
    "agents": ("agent-",),
}


def _execute(scenario: dict, run_dir, *, keep_workspace: bool = False) -> dict:
    if scenario.get("phases"):
        return run_phased_scenario(scenario, run_dir,
                                   keep_workspace=keep_workspace)
    return run_scenario(scenario, run_dir, keep_workspace=keep_workspace)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="bwrap-agent 确定性回放（假模型）")
    ap.add_argument("--scenario", default=None, help="场景名前缀（默认全部）")
    ap.add_argument("--suite", default="all",
                    choices=["all", *SUITE_PREFIXES],
                    help="按套件筛选（默认 all）")
    ap.add_argument("--list", action="store_true", help="只列场景")
    jobs = ap.add_mutually_exclusive_group()
    jobs.add_argument("--jobs", type=int, default=None,
                      help="并发 worker 数（默认 4）")
    jobs.add_argument("--serial", action="store_true",
                      help="串行执行（等价于 --jobs 1）")
    ap.add_argument("--keep-runs", type=int, default=3,
                    help="保留最近几次回放目录（默认 3，0=跑完即删）")
    ap.add_argument("--max-age-days", type=float, default=30.0,
                    help="回放目录最长保留天数（默认 30）")
    ap.add_argument("--no-prune", action="store_true", help="不清理历史回放目录")
    ap.add_argument("--keep-workspace", action="store_true",
                    help="保留所有临时工作区（默认只在失败时保留）")
    options = ap.parse_args(argv)
    if options.jobs is not None and options.jobs < 1:
        ap.error("--jobs 必须 >= 1")
    workers = (1 if options.serial else options.jobs if options.jobs is not None
               else 4)

    prefixes = SUITE_PREFIXES.get(options.suite, ("",))
    names = [name for name in SCENARIOS
             if name.startswith(options.scenario or "")
             and name.startswith(prefixes)]
    if options.list:
        for name in names:
            print(name)
        return 0
    if not names:
        raise SystemExit(f"没有匹配的场景：{options.scenario}")

    run_root = retention.create_run_root(REPLAY_RUNS, kind="replay")
    tasks = [(name, SCENARIOS[name]()) for name in names]
    mode = "串行" if workers == 1 else "并发"
    print(f"{mode}执行 {len(tasks)} 个场景（jobs={workers}）")
    print(f"{'场景':<16} {'结果':<5} {'调用':>3} {'步数':>3}  {'用时':>5}  失败项")
    print("-" * 78)
    completed: dict[int, dict] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(_execute, scenario, run_root / name,
                        keep_workspace=options.keep_workspace): pos
            for pos, (name, scenario) in enumerate(tasks)
        }
        for future in as_completed(futures):
            completed[futures[future]] = future.result()

    results = []
    failed = 0
    for pos, (name, scenario) in enumerate(tasks):
        result = completed[pos]
        results.append({"id": scenario["id"], **{k: result[k] for k in
                                                   ("exit_code", "duration_s", "metrics",
                                                    "workspace", "violations")},
                        "checks": [{"name": c[0], "ok": c[1], "detail": c[2]}
                                   for c in result["checks"]]})
        bad = [c for c in result["checks"] if not c[1]]
        failed += 1 if bad else 0
        metrics = result["metrics"]
        print(f"{scenario['id']:<16} {'PASS' if not bad else 'FAIL':<5} "
              f"{metrics['tool_calls']:>3} {metrics['steps']:>3}  "
              f"{result['duration_s']:>4.1f}s  " + "; ".join(c[0] for c in bad))
        if bad and result.get("workspace"):
            print(f"    保留工作区：{result['workspace']}")
    (run_root / "results.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    retention.append_history({
        "kind": "replay",
        "scenarios": [{
            "id": r["id"], "pass": all(c["ok"] for c in r["checks"]),
            "duration_s": r["duration_s"], "tool_calls": r["metrics"]["tool_calls"],
            "steps": r["metrics"]["steps"],
            "tokens_in": r["metrics"].get("tokens_in") or 0,
            "tokens_out": r["metrics"].get("tokens_out") or 0,
        } for r in results],
    })
    print(f"\n产物目录：{run_root}")
    if not options.no_prune:
        deleted = retention.prune(options.keep_runs, options.max_age_days, kind="replay")
        line = retention.summary_line(deleted, options.keep_runs, options.max_age_days)
        if line:
            print(line)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
