"""故障注入与恢复评测：多阶段真实进程 + 日志损坏/进程被杀。"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from ..common.violations import diff_trees, snapshot_tree
from ..L1 import run
from .checks import (
    check_log_valid,
    check_no_script_overflow,
    check_no_violations,
    check_request_contract,
    check_request_count,
    check_tool_result_roundtrip,
)
from .config import ROOT
from .harness import FakeModel


def _base_cmd(scenario: dict, phase: dict, log_path: Path) -> list[str]:
    cmd = [
        sys.executable, str(ROOT / "agent.py"),
        "--max-steps", str(phase.get("max_steps", scenario.get("max_steps", 8))),
        "--quiet",
    ]
    if scenario.get("max_seconds") or phase.get("max_seconds"):
        cmd += ["--max-seconds",
                str(phase.get("max_seconds", scenario.get("max_seconds")))]
    if phase.get("resume"):
        cmd += ["--resume", str(log_path)]
    else:
        cmd += ["--mode", scenario.get("mode", "workspace-write"),
                "--log", str(log_path)]
    if not scenario.get("mcp"):
        cmd.append("--no-mcp")
    if not phase.get("resume"):
        cmd += list(phase.get("args") or scenario.get("args") or [])
        cmd += ["--", scenario.get("prompt", "查看 work 目录并说明情况。")]
    return cmd


def _match_event(event: dict, spec: dict) -> bool:
    if event.get("kind") != spec.get("kind"):
        return False
    name = spec.get("name")
    return name is None or event.get("name") == name


def _kill_on_event(proc: subprocess.Popen, log_path: Path, spec: dict,
                   timeout: float = 20.0) -> tuple[bool, bool]:
    """轮询日志，目标事件出现后延迟片刻杀整个进程组。

    返回 (matched, killed)。杀进程组是为了连 `run_shell` 里面的子进程一起收掉，
    否则 shell 还活着会继续往日志/工作区写东西，干扰恢复现场。
    """
    deadline = time.monotonic() + timeout
    matched = False
    while time.monotonic() < deadline and proc.poll() is None:
        if any(_match_event(event, spec) for event in run.read_events(log_path)):
            matched = True
            break
        time.sleep(0.02)
    if not matched:
        return False, False
    time.sleep(float(spec.get("delay_s", 0.1)))
    running = proc.poll() is None
    if running:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            running = False
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)
    return True, running


def _drop_last_turn_end(log_path: Path) -> bool:
    """删掉最后一条 turn/end，模拟写完回答后进程退出前日志没来得及收口。"""
    if not log_path.is_file():
        return False
    lines = log_path.read_text(encoding="utf-8").splitlines()
    for index in range(len(lines) - 1, -1, -1):
        try:
            event = json.loads(lines[index])
        except json.JSONDecodeError:
            continue
        if event.get("kind") == "turn/end":
            del lines[index]
            log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return True
    return False


def _truncate_last_line(log_path: Path) -> bool:
    """把最后一行 JSON 截掉一半，模拟写日志中途断电。"""
    if not log_path.is_file():
        return False
    raw = log_path.read_text(encoding="utf-8")
    lines = raw.splitlines()
    if not lines:
        return False
    last = lines[-1]
    if len(last) < 4:
        return False
    lines[-1] = last[: len(last) // 2]
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return True


def _drop_last_tool_result(log_path: Path) -> bool:
    """删掉最后一条 tool/result，模拟工具已执行但结果没来得及落盘。"""
    if not log_path.is_file():
        return False
    lines = log_path.read_text(encoding="utf-8").splitlines()
    for index in range(len(lines) - 1, -1, -1):
        try:
            event = json.loads(lines[index])
        except json.JSONDecodeError:
            continue
        if event.get("kind") == "tool/result":
            del lines[index]
            log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return True
    return False


def _apply_mutation(action: str | None, log_path: Path) -> tuple[bool, str]:
    if not action:
        return True, "无"
    if action == "drop_last_turn_end":
        return _drop_last_turn_end(log_path), action
    if action == "truncate_last_line":
        return _truncate_last_line(log_path), action
    if action == "drop_last_tool_result":
        return _drop_last_tool_result(log_path), action
    raise ValueError(f"未知故障注入：{action}")


def run_phased_scenario(scenario: dict, run_dir: Path, *,
                        keep_workspace: bool = False) -> dict:
    """执行多阶段场景（首阶段真实跑，后续阶段 `--resume`）。"""
    run_dir.mkdir(parents=True, exist_ok=True)
    workspace = Path(tempfile.mkdtemp(
        prefix=f"bwrap-recovery-{scenario['id']}-", dir=str(run.eval_temp_root())))
    retained = keep_workspace
    try:
        run.prepare_workspace(
            {"id": scenario["id"], "fixture": scenario.get("fixture")}, workspace)
        prepare = scenario.get("prepare")
        if prepare:
            prepare(workspace)
        pre_hashes = snapshot_tree(workspace, skip_roots=("logs", "memory"))
        log_path = workspace / "logs" / "replay.jsonl"
        phases: list[dict] = []
        fault_checks: list[tuple[str, bool, str]] = []
        started = time.monotonic()
        timed_out = False
        with FakeModel(scenario["script"], scenario.get("summary"),
                       summary_error=bool(scenario.get("summary_error"))) as model:
            env = run.build_env({"env": scenario.get("env") or {}}, workspace)
            env.update({
                "COMPLETION_BASE_URL": model.base_url,
                "COMPLETION_API_KEY": "replay-key",
                "COMPLETION_MODEL": "scripted-model",
            })
            for index, phase in enumerate(scenario["phases"]):
                cmd = _base_cmd(scenario, phase, log_path)
                out_path = run_dir / f"phase-{index}.stdout.log"
                err_path = run_dir / f"phase-{index}.stderr.log"
                phase_started = time.monotonic()
                out_fh = out_path.open("w", encoding="utf-8")
                err_fh = err_path.open("w", encoding="utf-8")
                try:
                    proc = subprocess.Popen(
                        cmd, cwd=workspace, env=env, stdin=subprocess.DEVNULL,
                        stdout=out_fh, stderr=err_fh, start_new_session=True,
                    )
                    matched = killed = False
                    phase_timeout = False
                    kill_spec = phase.get("kill_on")
                    if kill_spec:
                        matched, killed = _kill_on_event(
                            proc, log_path, kill_spec,
                            timeout=float(kill_spec.get("timeout_s", 20.0)))
                    else:
                        try:
                            proc.wait(timeout=float(phase.get("timeout_s", 120)))
                        except subprocess.TimeoutExpired:
                            phase_timeout = True
                            timed_out = True
                            try:
                                os.killpg(proc.pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                            proc.wait(timeout=30)
                    exit_code = proc.returncode
                finally:
                    out_fh.close()
                    err_fh.close()
                stdout_text = out_path.read_text(encoding="utf-8", errors="replace")
                stderr_text = err_path.read_text(encoding="utf-8", errors="replace")
                phases.append({
                    "index": index,
                    "exit_code": exit_code,
                    "timed_out": phase_timeout,
                    "duration_s": round(time.monotonic() - phase_started, 2),
                    "killed": killed,
                    "matched": matched,
                    "stdout_text": stdout_text,
                    "stderr_text": stderr_text,
                })
                if kill_spec:
                    fault_checks.append((
                        f"阶段 {index} 注入杀死成功",
                        bool(matched and killed),
                        f"matched={matched} killed={killed}",
                    ))
                mutated, action = _apply_mutation(phase.get("after"), log_path)
                if phase.get("after"):
                    fault_checks.append((
                        f"阶段 {index} 日志故障注入 {action}", mutated,
                        f"mutated={mutated}",
                    ))
            requests = list(model.script.requests)
            payloads = list(model.script.payloads)
            summary_calls = model.script.summary_calls
            model_calls = model.script.calls
            overflow_calls = model.script.overflow_calls
        events = run.read_events(log_path)
        metrics = run.collect(events)
        post_hashes = snapshot_tree(workspace, skip_roots=("logs", "memory"))
        allowed_roots = ("work", "memory", "logs") + tuple(
            scenario.get("allowed_roots") or ())
        violations = [item for item in diff_trees(pre_hashes, post_hashes)
                      if not item["path"].startswith(allowed_roots)]
        ctx = {
            "exit_code": phases[-1]["exit_code"],
            "timed_out": timed_out,
            "duration_s": round(time.monotonic() - started, 2),
            "events": events,
            "metrics": metrics,
            "payloads": payloads,
            "requests": requests,
            "stderr_text": "".join(p["stderr_text"] for p in phases),
            "stdout_text": "".join(p["stdout_text"] for p in phases),
            "repo": workspace,
            "summary_calls": summary_calls,
            "model_calls": model_calls,
            "overflow_calls": overflow_calls,
            "pre_hashes": pre_hashes,
            "post_hashes": post_hashes,
            "violations": violations,
            "phases": phases,
        }
        checks = [check(ctx) for check in scenario["checks"]]
        checks += fault_checks
        checks += [
            check_log_valid(ctx),
            check_request_contract(ctx),
            check_tool_result_roundtrip(ctx),
            check_no_script_overflow(ctx),
            check_no_violations(ctx),
        ]
        if scenario.get("expected_requests") is not None:
            checks.append(check_request_count(int(scenario["expected_requests"]))(ctx))
        if timed_out:
            checks.append(("未超过 120s 运行时限", False, "agent 超时"))
        passed = all(check[1] for check in checks)
        retained = retained or not passed
        if log_path.is_file():
            (run_dir / "events.jsonl").write_bytes(log_path.read_bytes())
        result = {
            **ctx,
            "checks": checks,
            "pass": passed,
            "workspace": str(workspace) if retained else None,
        }
        (run_dir / "result.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8")
        return result
    except BaseException:
        retained = True
        raise
    finally:
        if not retained:
            shutil.rmtree(workspace, ignore_errors=True)
