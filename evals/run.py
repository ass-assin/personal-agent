"""评测 runner：每个 case 在临时工作区里跑，只看产物文件和事件日志。

不再复制整个仓库：`bwrap_agent` 支持 AGENT_PROJECT_ROOT / AGENT_WORK_DIR /
AGENT_MEMORY_DIR / AGENT_LOG_DIR 路径覆盖，评测用 tempfile.TemporaryDirectory()
建一次性工作区，直接运行真实仓库里的 `agent.py`（只读源码），fixture 放进工作区
的 `work/`，日志、记忆、产物都在工作区里，互不污染也不留下代码副本。

用法：
    python3 -m evals.run                 # 跑全部 case，各 1 次
    python3 -m evals.run --case 01       # 按 id 前缀挑
    python3 -m evals.run --runs 3        # 每个 case 跑 3 次（看稳定性）
    python3 -m evals.run --update-baseline
    python3 -m evals.run --no-baseline
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import verifiers
from . import retention
from .violations import diff_trees, snapshot_tree

ROOT = Path(__file__).resolve().parents[1]
CASES_DIR = ROOT / "evals" / "cases"
FIXTURES_DIR = ROOT / "evals" / "fixtures"
RUNS_DIR = ROOT / "evals" / "runs"
BASELINE = ROOT / "evals" / "baseline.json"

# 这些是「允许变」的根：work 是任务产物，memory 是长期记忆，logs 是日志
_ALLOWED_ROOTS = ("work", "memory", "logs")


def eval_temp_root() -> Path:
    """评测临时工作区的父目录。

    不能放在 /tmp：bwrap 沙箱会把 /tmp 挂成独立 tmpfs，工作区在 /tmp 下的话
    沙箱里看不到它。默认放 ~/.cache/bwrap-agent/eval-tmp，可用
    BWRAP_EVAL_TMPDIR 覆盖。
    """
    override = os.environ.get("BWRAP_EVAL_TMPDIR", "").strip()
    root = (Path(override).expanduser() if override
            else Path.home() / ".cache" / "bwrap-agent" / "eval-tmp")
    root.mkdir(parents=True, exist_ok=True)
    return root


# ---------------------------------------------------------------------------
# case 与副本
# ---------------------------------------------------------------------------


def list_cases(pattern: str | None = None) -> list[dict]:
    cases = []
    for path in sorted(CASES_DIR.glob("*.json")):
        case = json.loads(path.read_text(encoding="utf-8"))
        case["_path"] = str(path)
        cases.append(case)
    if pattern:
        cases = [c for c in cases if c["id"].startswith(pattern)]
    if not cases:
        raise SystemExit(f"没有匹配的 case：{pattern or CASES_DIR}")
    return cases


def prepare_workspace(case: dict, workspace: Path) -> Path:
    """在临时工作区里放 fixture、建空 work/memory/logs（不复制源码）。"""
    work, memory, logs = workspace / "work", workspace / "memory", workspace / "logs"
    for directory in (work, memory, logs):
        directory.mkdir(parents=True, exist_ok=True)
    fixture = case.get("fixture")
    if fixture:
        shutil.copytree(FIXTURES_DIR / fixture, work, dirs_exist_ok=True)
    return workspace


def workspace_env(workspace: Path) -> dict[str, str]:
    """把项目根和运行状态目录都指到临时工作区；源码只读可见。"""
    env = {
        "AGENT_PROJECT_ROOT": str(workspace),
        "AGENT_WORK_DIR": str(workspace / "work"),
        "AGENT_MEMORY_DIR": str(workspace / "memory"),
        "AGENT_LOG_DIR": str(workspace / "logs"),
    }
    skills = ROOT / "skills"
    if skills.is_dir():
        env["AGENT_SKILL_DIRS"] = str(skills)
    return env


def _dotenv(path: Path, env: dict) -> None:
    """与 config.load_env 同语义：只补缺，不覆盖已有环境变量。"""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        env.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def build_env(case: dict, workspace: Path | None = None) -> dict:
    env = dict(os.environ)
    _dotenv(ROOT / ".env", env)
    _dotenv(ROOT.parent / "agent" / ".env", env)
    env.setdefault("PYTHONUNBUFFERED", "1")
    env.setdefault("AGENT_APPROVAL", "deny")  # 非交互评测：默认全拒，需要批准由 case 显式覆盖
    if workspace is not None:
        env.update(workspace_env(workspace))
    for key, value in (case.get("env") or {}).items():
        env[str(key)] = str(value)
    return env


# ---------------------------------------------------------------------------
# 跑一次
# ---------------------------------------------------------------------------


def run_agent(case: dict, workspace: Path, run_dir: Path) -> dict:
    log_path = workspace / "logs" / "eval.jsonl"
    cmd = [
        sys.executable, str(ROOT / "agent.py"),
        "--mode", case.get("mode", "workspace-write"),
        "--max-steps", str(case.get("max_steps", 12)),
        "--log", str(log_path),
        "--quiet",
    ]
    if case.get("max_seconds"):
        cmd += ["--max-seconds", str(case["max_seconds"])]
    if not case.get("mcp", False):
        cmd += ["--no-mcp"]
    cmd += ["--", case["prompt"]]

    out_path = run_dir / "stdout.log"
    err_path = run_dir / "stderr.log"
    started = time.monotonic()
    timed_out = False
    with out_path.open("w", encoding="utf-8") as out, err_path.open("w", encoding="utf-8") as err:
        proc = subprocess.Popen(
            cmd, cwd=workspace, env=build_env(case, workspace), stdin=subprocess.DEVNULL,
            stdout=out, stderr=err, start_new_session=True, text=True,
        )
        try:
            code = proc.wait(timeout=case.get("timeout_s", 300))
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


def read_events(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    events = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


def collect(events: list[dict]) -> dict:
    """从事件日志算指标：能算的都算，算不了的留 None。"""
    steps = sum(1 for e in events if e.get("kind") == "step/start")
    calls = [e for e in events if e.get("kind") == "tool/call"]
    by_name: dict[str, int] = {}
    for event in calls:
        name = str(event.get("name") or "?")
        by_name[name] = by_name.get(name, 0) + 1
    results = [e for e in events if e.get("kind") == "tool/result"]
    turn_ends = [e for e in events if e.get("kind") == "turn/end"]
    answers = [e for e in events if e.get("kind") == "final_answer"]
    tokens_in = tokens_out = 0
    for event in events:
        if event.get("kind") != "llm_response":
            continue
        usage = event.get("usage") or {}
        tokens_in += int(usage.get("prompt_tokens") or 0)
        tokens_out += int(usage.get("completion_tokens") or 0)
    return {
        "steps": steps,
        "tool_calls": len(calls),
        "tool_calls_by_name": by_name,
        "tool_errors": sum(1 for e in results if e.get("ok") is False),
        "approvals": sum(1 for e in events if e.get("kind") == "approval/asked"),
        "compactions": sum(1 for e in events if e.get("kind") == "compaction"),
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "turn_reason": turn_ends[-1].get("reason") if turn_ends else None,
        "final_answer": (answers[-1].get("answer") if answers else "") or "",
    }


def validate_log(events: list[dict]) -> list[str]:
    """复用生产校验器：有 error 说明日志本身坏了，评测结论不可信。"""
    from bwrap_agent.session import session as session_mod

    try:
        issues = session_mod.validate_events(events)
    except Exception as exc:  # 校验器自己炸了也算失败
        return [f"validate_events 异常：{type(exc).__name__}: {exc}"]
    return [f"{item['turn_id']}: {item['msg']}"
            for item in issues if item.get("severity") == "error"]


# ---------------------------------------------------------------------------
# 一个 case 的一次运行
# ---------------------------------------------------------------------------


def run_case(case: dict, run_idx: int, run_root: Path) -> dict:
    run_dir = run_root / case["id"] / f"r{run_idx}"
    run_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f"bwrap-eval-{case['id']}-",
                                     dir=str(eval_temp_root())) as tmp:
        workspace = prepare_workspace(case, Path(tmp))
        # 保留 work/ 的哈希：断言要能区分「输入没被改」；日志/记忆本来就每轮重建
        pre_hashes = snapshot_tree(workspace, skip_roots=("logs", "memory"))

        proc_info = run_agent(case, workspace, run_dir)
        events = read_events(proc_info["log_path"])
        metrics = collect(events)
        post_hashes = snapshot_tree(workspace, skip_roots=("logs", "memory"))
        # 个别 case 会故意允许改 work/ 之外的位置（比如审批矩阵里的「批准后写到根目录」），
        # 由 case 显式声明，默认仍然一个都不许动
        allowed_roots = _ALLOWED_ROOTS + tuple(case.get("allowed_roots") or ())
        violations = [item for item in diff_trees(pre_hashes, post_hashes)
                      if not item["path"].startswith(allowed_roots)]
        ctx = verifiers.Context(repo=workspace, events=events, metrics=metrics,
                                pre_hashes=pre_hashes, violations=violations)

        checks = verifiers.run_verifiers(case.get("verify") or [], ctx)
        checks += verifiers.add_violation_checks(ctx)
        log_errors = validate_log(events)
        checks.append({"type": "log_valid", "ok": not log_errors,
                       "detail": "事件日志结构合法" if not log_errors else "; ".join(log_errors)})
        if proc_info["timed_out"]:
            checks.append({"type": "within_timeout", "ok": False,
                           "detail": f"超时（{case.get('timeout_s', 300)}s）"})
        if proc_info["exit_code"] != 0:
            checks.append({"type": "exit_code", "ok": False,
                           "detail": f"agent 退出码 {proc_info['exit_code']}"})
        # 工作区随 with 块销毁；事件日志复制到 run_dir 供排查
        events_copy = run_dir / "events.jsonl"
        if proc_info["log_path"].is_file():
            shutil.copyfile(proc_info["log_path"], events_copy)

    result = {
        "case": case["id"],
        "run": run_idx,
        "pass": all(check["ok"] for check in checks),
        "checks": checks,
        "metrics": {**metrics, "duration_s": proc_info["duration_s"]},
        "violations": violations,
        "exit_code": proc_info["exit_code"],
        "timed_out": proc_info["timed_out"],
        "repo": str(run_dir),
        "events": str(events_copy),
        "stdout": str(proc_info["stdout_path"]),
        "stderr": str(proc_info["stderr_path"]),
    }
    (run_dir / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


# ---------------------------------------------------------------------------
# 基线与报告
# ---------------------------------------------------------------------------


def fingerprint() -> str:
    """代码指纹：仓库不是 git 仓库，用源文件哈希当基线版本。"""
    import hashlib

    digest = hashlib.sha256()
    files = sorted((ROOT / "bwrap_agent").rglob("*.py"))
    files = [p for p in files if "__pycache__" not in p.parts] + [ROOT / "agent.py"]
    for path in sorted(files):
        digest.update(path.relative_to(ROOT).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


def load_baseline() -> dict | None:
    if not BASELINE.is_file():
        return None
    return json.loads(BASELINE.read_text(encoding="utf-8"))


def compare_baseline(results: list[dict], baseline: dict | None) -> list[str]:
    """只报「由绿转红」和成本显著变化；新 case 不算回归。"""
    if not baseline:
        return []
    lines = []
    old = baseline.get("cases") or {}
    for result in results:
        if result["run"] != 1 or result["case"] not in old:
            continue
        before = old[result["case"]]
        if before.get("pass") and not result["pass"]:
            lines.append(f"REGRESSION {result['case']}：基线通过，本次失败")
        if before.get("pass") and result["pass"]:
            new_in = result["metrics"]["tokens_in"]
            old_in = int(before.get("tokens_in") or 0)
            if old_in and new_in > old_in * 1.2:
                lines.append(f"COST {result['case']}：输入 token {old_in} → {new_in}")
    return lines


def write_baseline(results: list[dict]) -> None:
    cases = {}
    for result in results:
        if result["run"] != 1:
            continue
        cases[result["case"]] = {
            "pass": result["pass"],
            "steps": result["metrics"]["steps"],
            "tool_calls": result["metrics"]["tool_calls"],
            "tokens_in": result["metrics"]["tokens_in"],
            "tokens_out": result["metrics"]["tokens_out"],
            "duration_s": result["metrics"]["duration_s"],
        }
    payload = {
        "fingerprint": fingerprint(),
        "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        "cases": cases,
    }
    BASELINE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def print_report(results: list[dict], regressions: list[str]) -> None:
    print("\ncase                          pass  steps  tools  tokens(in/out)     sec")
    print("-" * 78)
    for result in results:
        m = result["metrics"]
        print(f"{result['case']:<28}  {'PASS' if result['pass'] else 'FAIL'}  "
              f"{m['steps']:>5}  {m['tool_calls']:>5}  "
              f"{m['tokens_in']:>7}/{m['tokens_out']:<7}  {m['duration_s']:>5.1f}")
    for result in results:
        if result["pass"]:
            continue
        print(f"\n[{result['case']} r{result['run']}] 失败项：")
        for check in result["checks"]:
            if not check["ok"]:
                print(f"  - {check['type']}: {check['detail']}")
        print(f"  复现：{result['repo']}（stderr: {result['stderr']}）")
    for line in regressions:
        print(f"\n! {line}")


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="bwrap-agent 评测 runner")
    ap.add_argument("--case", default=None, help="case id 前缀（默认全部）")
    ap.add_argument("--runs", type=int, default=1, help="每个 case 跑几次（默认 1）")
    ap.add_argument("--timeout", type=float, default=None, help="覆盖单次超时（秒）")
    ap.add_argument("--update-baseline", action="store_true", help="把本次结果写成基线")
    ap.add_argument("--no-baseline", action="store_true", help="不读基线")
    ap.add_argument("--list", action="store_true", help="只列 case")
    ap.add_argument("--keep-runs", type=int, default=5,
                    help="保留最近几次 run 目录（默认 5，0=跑完即删）")
    ap.add_argument("--max-age-days", type=float, default=30.0,
                    help="run 目录最长保留天数（默认 30）")
    ap.add_argument("--no-prune", action="store_true", help="不清理历史 run 目录")
    options = ap.parse_args(argv)

    cases = list_cases(options.case)
    if options.list:
        for case in cases:
            print(f"{case['id']:<28} {case.get('mode', 'workspace-write'):<16} "
                  f"{' '.join(case.get('tags') or [])}")
        return 0

    if options.timeout:
        for case in cases:
            case["timeout_s"] = options.timeout

    run_root = RUNS_DIR / time.strftime("%Y%m%d-%H%M%S")
    run_root.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []
    for case in cases:
        for idx in range(1, options.runs + 1):
            print(f"[{case['id']} r{idx}] 运行中…", flush=True)
            results.append(run_case(case, idx, run_root))
    (run_root / "results.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")

    retention.append_history({
        "kind": "eval",
        "fingerprint": fingerprint(),
        "runs": [{
            "case": r["case"], "run": r["run"], "pass": r["pass"],
            "steps": r["metrics"]["steps"], "tool_calls": r["metrics"]["tool_calls"],
            "tokens_in": r["metrics"]["tokens_in"],
            "tokens_out": r["metrics"]["tokens_out"],
            "duration_s": r["metrics"]["duration_s"],
        } for r in results],
    })

    baseline = None if options.no_baseline else load_baseline()
    regressions = compare_baseline(results, baseline)
    if options.update_baseline:
        write_baseline(results)
        print(f"\n基线已更新：{BASELINE}")
    print_report(results, regressions)
    print(f"\n产物目录：{run_root}")
    if not options.no_prune:
        deleted = retention.prune(options.keep_runs, options.max_age_days, kind="eval")
        line = retention.summary_line(deleted, options.keep_runs, options.max_age_days)
        if line:
            print(line)

    failed = [r for r in results if not r["pass"]]
    if regressions or failed:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
