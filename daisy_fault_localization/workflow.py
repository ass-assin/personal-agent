"""daisy 故障定界工作区的确定性准备逻辑。"""

from __future__ import annotations

import json
import re
import shlex
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .artifact_check import (
    ARTIFACTS,
    DEGRADED_WORKER_STATUSES,
    _find_stage1_gate,
    artifact_incomplete,
    auto_complete_workers,
)
from .branches import (
    active_hypothesis_branch,
    branch_next,
    branch_summary,
    ensure_retry,
    review_attention_notices,
    review_gate,
    review_next,
    retry_exhausted_message,
    sync_branches,
)
from .code_files import build_code_files
from .code_explore import (
    CODE_ANALYSIS_ARTIFACT,
    CODE_EXPLORE_ARTIFACT,
    validate_code_explore,
)
from .long_line_scan import scan_long_lines
from .log_tools import scan_log_overview
from .prompts import render_role_prompts
from .report_builder import (
    build_draft_template,
    build_report_from_draft,
    preflight_report_draft,
)
from .report_validation import ALLOWED_COMPONENTS
from .roles import ARTIFACT_NAMES, ROLE_SPECS, role_spec
from .state import init_state, load_state, save_state, state_path
from .tasks import AnalysisTask, TaskError
from .trace_scan import scan_trace_references
from .validation import set_control, validate_workflow

READ_DOCS_RE = re.compile(r"READ_DOCS\s*[:：]\s*(\d+)")


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8")
    temp.replace(path)


def _manifest_warnings(task: AnalysisTask) -> list[str]:
    warnings: list[str] = []
    manifest_path = task.logs_dir / "manifest.json"
    if not manifest_path.is_file():
        warnings.append(f"logs_dir 缺少 manifest.json：{manifest_path}")
    else:
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise TaskError(f"无法读取日志 manifest {manifest_path}：{exc}") from exc
        status = manifest.get("status") if isinstance(manifest, dict) else None
        if status in {"failed", "empty"}:
            raise TaskError(
                f"日志 manifest 状态为 {status}，不能开始故障分析：{manifest_path}"
            )
        if status not in {"success", "partial"}:
            warnings.append(f"日志 manifest 状态未知：{status!r}")
    rule_dir = task.daisy_root / ".cursor" / "rules"
    for name in ("common-ibugfix.mdc", "extract-key-information.mdc"):
        if not (rule_dir / name).is_file():
            warnings.append(f"缺少稳定规则文件：{rule_dir / name}")
    return warnings


def prepare_workspace(task: AnalysisTask) -> dict[str, Any]:
    """校验任务、创建目录、写 task.json / prompts / spawn_plan.json。"""
    warnings = _manifest_warnings(task)
    repo_root = Path(__file__).resolve().parents[1]
    task_dir = task.output_dir
    prompts_dir = task_dir / "prompts"
    artifacts_dir = task_dir / "artifacts"
    task_dir.mkdir(parents=True, exist_ok=True)
    prompts_dir.mkdir(parents=True, exist_ok=True)
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    init_state(task)

    task_path = task_dir / "task.json"
    _write_text(
        task_path,
        json.dumps(task.to_dict(), ensure_ascii=False, indent=2) + "\n",
    )

    pre_scan_results: dict[str, Any] = {}
    cleaned = task.logs_dir / "cleaned"
    if cleaned.is_dir():
        try:
            pre_scan_results["long_line_scan"] = scan_long_lines(task)
        except TaskError as exc:
            warnings.append(f"prepare 运行 long-line-scan 失败：{exc}")
        try:
            pre_scan_results["log_overview"] = scan_log_overview(task)
        except TaskError as exc:
            warnings.append(f"prepare 运行 log-overview 失败：{exc}")
    else:
        pre_scan_results["long_line_scan"] = {
            "status": "skipped",
            "reason": f"cleaned 目录不存在：{cleaned}",
        }
        pre_scan_results["log_overview"] = {
            "status": "skipped",
            "reason": f"cleaned 目录不存在：{cleaned}",
        }

    rendered = render_role_prompts(task)
    git_spec = role_spec("git")
    initial_specs = [
        spec for spec in ROLE_SPECS
        if spec["role"] not in ("git",)
    ]
    prompt_specs = list(ROLE_SPECS)
    prompt_paths: dict[str, Path] = {}
    for spec in prompt_specs:
        prompt_path = prompts_dir / f"{spec['agent_name']}.md"
        _write_text(prompt_path, rendered[spec["role"]])
        prompt_paths[spec["role"]] = prompt_path
    def stage_entry(spec: dict[str, Any]) -> dict[str, Any]:
        artifact_path = artifacts_dir / spec["artifact"]
        derived = spec.get("derived_artifact")
        derived_path = (
            artifacts_dir / derived if isinstance(derived, str) and derived else None
        )
        return {
            "role": spec["role"],
            "stage": spec["stage"],
            "preset": spec["preset"],
            "agent_name": spec["agent_name"],
            "prompt_file": f"prompts/{spec['agent_name']}.md",
            "prompt_path": str(prompt_paths[spec["role"]]),
            "artifact": f"artifacts/{spec['artifact']}",
            "artifact_path": str(artifact_path),
            **(
                {
                    "derived_artifact": f"artifacts/{derived}",
                    "derived_artifact_path": str(derived_path),
                }
                if derived_path is not None
                else {}
            ),
            "depends_on": list(spec["depends_on"]),
            "max_steps": spec["max_steps"],
            "max_seconds": spec["max_seconds"],
            **(
                {
                    "checkpoint_fraction": spec["checkpoint_fraction"],
                    "checkpoint_artifact": spec["checkpoint_artifact"],
                }
                if spec.get("checkpoint_fraction")
                else {}
            ),
        }

    stages = [stage_entry(spec) for spec in initial_specs]
    conditional_git_stage = stage_entry(git_spec)
    conditional_git_stage.update({
        "when": "component == Daisy组件（最终归属组件；非 Daisy 不运行）",
        "required_artifact": "artifacts/code_files.md",
    })

    report_path = task_dir / "report.json"
    git_command = (
        "python3 -m daisy_fault_localization git-scan --task "
        + shlex.quote(str(task_path))
    )
    validate_command = (
        "python3 -m daisy_fault_localization validate --task "
        + shlex.quote(str(task_path))
        + " --require-report"
    )
    build_report_command = (
        "python3 -m daisy_fault_localization build-report --task "
        + shlex.quote(str(task_path))
        + " --input "
        + shlex.quote(str(task_dir / "report_draft.json"))
    )
    long_line_command = (
        "python3 -m daisy_fault_localization long-line-scan --task "
        + shlex.quote(str(task_path))
    )
    log_overview_command = (
        "python3 -m daisy_fault_localization log-overview --task "
        + shlex.quote(str(task_path))
    )
    log_slice_command = (
        "python3 -m daisy_fault_localization log-slice --task "
        + shlex.quote(str(task_path))
        + " --file <相对 logs_dir 的日志路径> --start-time <时间> --end-time <时间>"
    )
    trace_command = (
        "python3 -m daisy_fault_localization trace-scan --task "
        + shlex.quote(str(task_path))
    )
    artifact_check_command = (
        "python3 -m daisy_fault_localization validate --task "
        + shlex.quote(str(task_path))
        + " --role kb --role log-key-facts"
    )
    code_explore_check_command = (
        "python3 -m daisy_fault_localization validate --task "
        + shlex.quote(str(task_path))
        + " --role kb --role log-key-facts --role code-explore"
    )
    evidence_command = (
        "python3 -m daisy_fault_localization verify-evidence --task "
        + shlex.quote(str(task_path))
    )
    next_command = (
        "python3 -m daisy_fault_localization next --task "
        + shlex.quote(str(task_path))
    )
    advance_command = (
        "python3 -m daisy_fault_localization advance --task "
        + shlex.quote(str(task_path))
    )
    finalize_command = (
        "python3 -m daisy_fault_localization finalize --task "
        + shlex.quote(str(task_path))
    )
    branch_command = (
        "python3 -m daisy_fault_localization branch propose --task "
        + shlex.quote(str(task_path))
        + " --input <branch_plan.json>"
    )
    plan: dict[str, Any] = {
        "issue_id": task.issue_id,
        "run_from": str(repo_root),
        "task_file": str(task_path),
        "daisy_root": str(task.daisy_root),
        "logs_dir": str(task.logs_dir),
        "output_dir": str(task.output_dir),
        "state_file": str(state_path(task)),
        "stages": stages,
        "conditional_stages": [conditional_git_stage],
        "controller": {
            "state_file": str(state_path(task)),
            "next_command": next_command,
            "validate_command": validate_command,
            "advance_command": advance_command,
            "finalize_command": finalize_command,
            "branch_command": branch_command,
        },
        "git_scan": {
            "stage": 3,
            "when": "component == Daisy组件（非 Daisy 不运行）",
            "depends_on": ["code-explore"],
            "command": git_command,
            "raw_artifact": str(artifacts_dir / "git_history_raw.md"),
        },
        "long_line_scan": {
            "stage": 0,
            "depends_on": [],
            "ran_during_prepare": True,
            "command": long_line_command,
            "json_artifact": str(artifacts_dir / "long_line_evidence.json"),
            "markdown_artifact": str(artifacts_dir / "long_line_evidence.md"),
        },
        "log_overview": {
            "stage": 0,
            "depends_on": [],
            "ran_during_prepare": True,
            "command": log_overview_command,
            "json_artifact": str(artifacts_dir / "log_overview.json"),
            "markdown_artifact": str(artifacts_dir / "log_overview.md"),
        },
        "log_slice": {
            "command": log_slice_command,
        },
        "trace_scan": {
            "stage": 1.5,
            "depends_on": ["log-key-facts", "log"],
            "required": False,
            "automatic": True,
            "when": "log_key_facts.md 或 log_analysis_report.md 生成后由 next 自动运行；仅作为候选提示，不阻塞流程",
            "command": trace_command,
            "json_artifact": str(artifacts_dir / "trace_scan.json"),
            "markdown_artifact": str(artifacts_dir / "trace_scan.md"),
        },
        "artifact_check": {
            "stage": 1.5,
            "depends_on": ["kb", "log-key-facts"],
            "required_roles": ["kb", "log-key-facts"],
            "command": artifact_check_command,
            "output": str(artifacts_dir / "artifact_check.md"),
            "blocking": True,
        },
        "code_files": {
            "stage": 2.5,
            "depends_on": ["code-explore"],
            "automatic": True,
            "generator": "daisy_fault_localization.code_files.build_code_files",
            "when": "component == Daisy组件 且 code_files.md 缺失或早于 code_explore.json 时由 next 自动生成（无 code-read worker）",
            "output": str(artifacts_dir / "code_files.md"),
        },
        "code_explore_artifact_check": {
            "stage": 2.5,
            "depends_on": ["code-explore"],
            "required_roles": ["kb", "log-key-facts", "code-explore"],
            "command": code_explore_check_command,
            "output": str(artifacts_dir / "artifact_check.md"),
            "blocking": True,
        },
        "evidence_check": {
            "stage": 4,
            "depends_on": ["report"],
            "command": evidence_command,
            "output": str(artifacts_dir / "evidence_verification.md"),
        },
        "report": {
            "path": str(report_path),
            "draft": str(task_dir / "report_draft.json"),
            "build_command": build_report_command,
            "validation_command": validate_command,
            "evidence_check_command": evidence_command,
            "finalize_command": finalize_command,
        },
        "branches": {
            "state_key": "branches",
            "dir": str(task_dir / "branches"),
            "retry_policy": "policies.retry.max_retries",
            "review": {
                "enabled": "policies.review.enabled",
                "max_reviews": "policies.review.max_reviews",
                "auto_extend_after_pass": (
                    "policies.review.auto_extend_after_pass"
                ),
                "max_auto_extensions": (
                    "policies.review.max_auto_extensions"
                ),
                "extend_command": (
                    "python3 -m daisy_fault_localization review-extend --task "
                    + shlex.quote(str(task_path))
                    + " --confirm"
                ),
                "prompt": "branches/<review_branch_id>/reviewer_prompt.md",
                "prompt_mode": "per-review-branch",
                "artifact": str(artifacts_dir / "review_findings.json"),
            },
            "hypothesis": {
                "checkpoint": "component",
                "max_hypotheses": "policies.hypothesis.max_hypotheses",
                "max_agents": "policies.hypothesis.max_agents",
                "propose_command": branch_command,
            },
        },
        "skipped": [],
        "warnings": warnings,
        "pre_scan": pre_scan_results,
    }
    plan_path = task_dir / "spawn_plan.json"
    _write_text(plan_path, json.dumps(plan, ensure_ascii=False, indent=2) + "\n")
    return {
        "task": str(task_path),
        "spawn_plan": str(plan_path),
        "prompts": {role: str(path) for role, path in prompt_paths.items()},
        "warnings": warnings,
    }


def _task_path(task: AnalysisTask) -> Path:
    return task.output_dir / "task.json"


def _command(task: AnalysisTask, subcommand: str, *args: str) -> str:
    parts = [
        "python3",
        "-m",
        "daisy_fault_localization",
        subcommand,
        "--task",
        str(_task_path(task)),
        *args,
    ]
    return " ".join(shlex.quote(part) for part in parts)


def _load_plan(task: AnalysisTask) -> dict[str, Any]:
    path = task.output_dir / "spawn_plan.json"
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TaskError(f"无法读取 spawn_plan.json：{path}：{exc}") from exc
    if not isinstance(plan, dict):
        raise TaskError(f"spawn_plan.json 结构无效：{path}")
    return plan


def _stages_by_role(plan: dict[str, Any]) -> dict[str, dict[str, Any]]:
    stages: dict[str, dict[str, Any]] = {}
    for stage in [*plan.get("stages", []), *plan.get("conditional_stages", [])]:
        if isinstance(stage, dict) and isinstance(stage.get("role"), str):
            stages[stage["role"]] = stage
    return stages


def _stage_action(
    stage: dict[str, Any],
    reason: str,
    **extra: Any,
) -> dict[str, Any]:
    action: dict[str, Any] = {
        "kind": "spawn",
        "role": stage["role"],
        "stage": stage.get("stage"),
        "preset": stage["preset"],
        "agent_name": stage["agent_name"],
        "name": stage["agent_name"],
        "prompt_path": stage["prompt_path"],
        "prompt_file": stage.get("prompt_file"),
        "max_steps": stage.get("max_steps"),
        "max_seconds": stage.get("max_seconds"),
        "artifact": stage.get("artifact"),
        "artifact_path": stage.get("artifact_path"),
        "reason": reason,
    }
    if "derived_artifact" in stage:
        action["derived_artifact"] = stage["derived_artifact"]
        action["derived_artifact_path"] = stage.get("derived_artifact_path")
    if "depends_on" in stage:
        action["depends_on"] = stage["depends_on"]
    if stage.get("checkpoint_fraction"):
        action["checkpoint_fraction"] = stage["checkpoint_fraction"]
        action["checkpoint_artifact"] = stage.get("checkpoint_artifact")
    action.update(extra)
    return action


def _validate_action(
    task: AnalysisTask,
    roles: list[str],
    *,
    allow_partial: bool,
) -> dict[str, Any]:
    args: list[str] = []
    for role in roles:
        args.extend(["--role", role])
    if allow_partial:
        args.append("--allow-partial")
    return {
        "kind": "command",
        "name": "validate",
        "command": _command(task, "validate", *args),
        "roles": list(roles),
    }


def _nonempty(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _log_problem(path: Path) -> str | None:
    if not _nonempty(path):
        return f"log 产物缺失或为空：{path}"
    if artifact_incomplete(path):
        return (
            f"log 产物为未完成 checkpoint（CHECKPOINT: INCOMPLETE）：{path}；"
            "请续跑 log 或查看 retry action"
        )
    return None


def _key_facts_problem(path: Path) -> str | None:
    if not _nonempty(path):
        return f"log-key-facts 里程碑产物缺失：{path}"
    if artifact_incomplete(path):
        return (
            f"log-key-facts 为未完成 checkpoint（CHECKPOINT: INCOMPLETE）：{path}"
        )
    return None


def _kb_problem(path: Path) -> str | None:
    if not _nonempty(path):
        return f"kb 产物缺失或为空：{path}"
    if artifact_incomplete(path):
        return (
            f"kb 产物为未完成 checkpoint（CHECKPOINT: INCOMPLETE）：{path}；"
            "请续跑 kb 或查看 retry action"
        )
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"kb 产物无法读取：{exc}"
    match = READ_DOCS_RE.search(text)
    if match is None:
        return f"kb 产物缺少 READ_DOCS 标记：{path}"
    if int(match.group(1)) <= 0:
        return f"kb 产物 READ_DOCS={match.group(1)}，未读取正文：{path}"
    return None


def _has_passing_check(
    checks: list[Any],
    roles: set[str],
    *,
    after_ns: int | None = None,
) -> bool:
    for item in reversed(checks):
        if not isinstance(item, dict):
            continue
        if roles - set(item.get("checked_roles", [])):
            continue
        status = item.get("status")
        if status not in {"ok", "partial"}:
            continue
        if status == "partial" and not item.get("allow_partial"):
            continue
        if after_ns is not None:
            checked_at_ns = item.get("checked_at_ns")
            if not isinstance(checked_at_ns, int) or checked_at_ns < after_ns:
                continue
        return True
    return False


def _worker_degraded(state: dict[str, Any], role: str) -> bool:
    entry = state.get("workers", {}).get(role)
    return (
        isinstance(entry, dict)
        and entry.get("current_status") in DEGRADED_WORKER_STATUSES
    )


def _worker_attempted(state: dict[str, Any], role: str) -> bool:
    entry = state.get("workers", {}).get(role)
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("events"), list)
        and bool(entry["events"])
    )


def _retry_action(
    stage: dict[str, Any],
    branch: dict[str, Any],
    reason: str,
) -> dict[str, Any]:
    action = _stage_action(
        stage,
        reason,
        retry=True,
        branch_id=branch.get("branch_id"),
        attempt=branch.get("attempt"),
        max_attempts=branch.get("max_attempts"),
        previous_artifact=branch.get("previous_artifact"),
        retry_reason=branch.get("reason"),
    )
    if branch.get("prompt_path"):
        action["prompt_path"] = branch["prompt_path"]
    if branch.get("prompt_file"):
        action["prompt_file"] = branch["prompt_file"]
    if branch.get("prompt_path"):
        action["resume"] = True
    return action


def next_workflow(
    task: AnalysisTask,
    *,
    component: str | None = None,
    allow_partial: bool | None = None,
) -> dict[str, Any]:
    """根据持久化状态返回下一步确定性动作，避免 root 手写流程顺序。"""
    plan = _load_plan(task)
    state = set_control(
        task,
        component=component,
        allow_partial=allow_partial,
    )
    if auto_complete_workers(task, state, source="workflow"):
        save_state(task, state)
    if sync_branches(task, state):
        save_state(task, state)
    allow = bool(state.get("allow_partial", False))
    stages = _stages_by_role(plan)
    artifacts = task.output_dir / "artifacts"
    checks = list(state.get("checks", []))
    attention: list[str] = []
    blocking: list[str] = []

    def in_flight(role: str) -> bool:
        entry = state.get("spawns", {}).get(role)
        if not isinstance(entry, dict):
            return False
        at_ns = entry.get("at_ns")
        if not isinstance(at_ns, int):
            return False
        max_seconds = (stages.get(role) or {}).get("max_seconds") or 720
        return time.time_ns() - at_ns < int(max_seconds + 120) * 1_000_000_000

    def latest_join_result() -> dict[str, Any] | None:
        for branch in reversed(state.get("branches", [])):
            if (
                isinstance(branch, dict)
                and branch.get("type") == "hypothesis"
                and branch.get("status") == "joined"
                and isinstance(branch.get("result"), dict)
            ):
                return branch["result"]
        return None

    def result(
        phase: str,
        actions: list[dict[str, Any]],
        *,
        status: str = "ready",
        wait_for_roles: list[str] | None = None,
    ) -> dict[str, Any]:
        spawn_actions = [
            action
            for action in actions
            if action.get("kind") == "spawn" and action.get("role")
        ]
        if spawn_actions:
            spawns = state.setdefault("spawns", {})
            now_ns = time.time_ns()
            now_iso = datetime.fromtimestamp(
                now_ns / 1_000_000_000, timezone.utc
            ).isoformat()
            for action in spawn_actions:
                spawns[action["role"]] = {
                    "at": now_iso,
                    "at_ns": now_ns,
                    "retry": bool(action.get("retry")),
                    "branch_id": action.get("branch_id"),
                }
            save_state(task, state)
        payload: dict[str, Any] = {
            "status": status,
            "phase": phase,
            "component": state.get("component"),
            "allow_partial": allow,
            "state_file": str(state_path(task)),
            "actions": actions,
            "attention": attention,
            "blocking": blocking,
            "branches": [
                branch_summary(branch)
                for branch in state.get("branches", [])
                if isinstance(branch, dict)
            ],
            "branch_result": latest_join_result(),
        }
        wait_for: list[dict[str, Any]] = []
        for action in spawn_actions:
            if not action.get("wait_for", True):
                continue
            wait_for.append(
                {
                    "role": action.get("role"),
                    "agent_name": action.get("agent_name"),
                    "max_seconds": action.get("max_seconds"),
                }
            )
        for role in wait_for_roles or []:
            if any(item.get("role") == role for item in wait_for):
                continue
            stage = stages.get(role) or {}
            if not stage.get("agent_name"):
                continue
            wait_for.append(
                {
                    "role": role,
                    "agent_name": stage.get("agent_name"),
                    "max_seconds": stage.get("max_seconds"),
                }
            )
        payload["wait_for"] = wait_for
        if spawn_actions:
            payload["wait_hint"] = (
                "spawn 后不要结束本轮：只对 wait_for 列出的里程碑 worker 调用 "
                "wait_agent(target=agent_name, timeout_seconds=max_seconds) 做一次长等待"
                "（全部返回后再调用 next）；未列入 wait_for 的后台 worker（如 log）"
                "继续运行，不要为它阻塞 next。等待完成后仍需在结束本轮前等全部已启动"
                "worker 完成（或按 next 的 log_pending wait_for 等待），因为本仓库 "
                "agent.py 单轮运行会在根 turn 结束后中断仍在运行的子 agent；"
                "不要用 60~180s 短超时反复轮询。"
            )
        return payload

    def retry_degraded(
        role: str,
        reason: str,
    ) -> tuple[dict[str, Any] | None, bool]:
        branch = ensure_retry(
            task,
            state,
            role=role,
            reason=reason,
            stage=stages[role],
        )
        if branch is not None:
            return _retry_action(stages[role], branch, reason), False
        message = retry_exhausted_message(role)
        if not allow:
            blocking.append(message)
            return {
                "kind": "attention",
                "role": role,
                "reason": message,
            }, True
        attention.append(f"{role} 已达重试预算，按 allow_partial 继续")
        return None, False

    kb_path = artifacts / ARTIFACT_NAMES["kb"]
    log_path = artifacts / ARTIFACT_NAMES["log"]
    key_facts_path = artifacts / ARTIFACTS["log-key-facts"]
    trace_markdown = artifacts / "trace_scan.md"
    trace_json = artifacts / "trace_scan.json"
    if (_nonempty(log_path) or _nonempty(key_facts_path)) and (
        not _nonempty(trace_markdown) or not _nonempty(trace_json)
    ):
        try:
            scan_trace_references(task)
        except (TaskError, OSError) as exc:
            attention.append(f"trace-scan 自动执行失败（非阻塞）：{exc}")

    kb_problem = _kb_problem(kb_path)
    log_problem = _log_problem(log_path)
    key_facts_problem = _key_facts_problem(key_facts_path)
    key_facts_ready = key_facts_problem is None
    key_facts_started = _nonempty(key_facts_path)
    log_in_flight = bool(
        log_problem
        and not _worker_degraded(state, "log")
        and in_flight("log")
    )
    kb_in_flight = bool(
        kb_problem
        and not _worker_degraded(state, "kb")
        and in_flight("kb")
    )
    key_facts_in_flight = bool(
        key_facts_problem
        and not _worker_degraded(state, "log-key-facts")
        and in_flight("log-key-facts")
    )
    in_flight_by_role = {
        "kb": kb_in_flight,
        "log-key-facts": key_facts_in_flight,
        "log": log_in_flight,
    }
    stage1_actions: list[dict[str, Any]] = []
    stage1_blocked = False
    for role, path, problem in (
        ("kb", kb_path, kb_problem),
        ("log-key-facts", key_facts_path, key_facts_problem),
        ("log", log_path, log_problem),
    ):
        if not problem:
            continue
        if in_flight_by_role.get(role):
            if role == "log":
                attention.append(
                    "log worker 已启动并在后台生成产物；不要为它阻塞 next，"
                    "结束等待时由下一次 next 的 wait_for/log_pending 统一给出等待目标"
                )
            else:
                attention.append(
                    f"{role} worker 已启动，产物仍在生成；保持本轮用 wait_agent "
                    "长超时等待，返回后重新 next，勿重复 spawn"
                )
            continue
        attention.append(problem)
        should_retry = (
            _worker_degraded(state, role)
            or _worker_attempted(state, role)
            or (
                isinstance(state.get("spawns", {}).get(role), dict)
                and not in_flight(role)
            )
            or (role == "log" and key_facts_started)
            or path.is_file()
        )
        if should_retry:
            branch = ensure_retry(
                task,
                state,
                role=role,
                reason=problem,
                stage=stages[role],
            )
            if branch is None:
                message = retry_exhausted_message(role)
                if allow:
                    attention.append(f"{role} 已达重试预算，按 allow_partial 继续")
                else:
                    blocking.append(message)
                    stage1_blocked = True
                    stage1_actions.append(
                        {
                            "kind": "attention",
                            "role": role,
                            "reason": message,
                        }
                    )
                continue
            stage1_actions.append(_retry_action(stages[role], branch, problem))
        else:
            extra = {"retry": path.exists()}
            if role == "log":
                # 完整日志报告在后台并行推进，不阻塞基于 key-facts 的
                # code-explore 里程碑。
                extra["wait_for"] = False
            stage1_actions.append(
                _stage_action(stages[role], problem, **extra)
            )
    if stage1_actions:
        # KB 与 log 相互独立；只要任一项仍可推进，就把两项 action 一并返回，
        # 让 root 在同一轮并行 spawn，而不是先等 KB 完成再启动 log。
        return result(
            "stage1",
            stage1_actions,
            status="blocked" if stage1_blocked else "ready",
        )

    if kb_in_flight or key_facts_in_flight:
        attention.append(
            "阶段1 里程碑 worker 仍在生成产物；保持本轮用 wait_agent 长超时等待，"
            "返回后重新调用 next。"
        )
        return result(
            "stage1",
            [],
            status="waiting",
            wait_for_roles=[
                role
                for role in ("kb", "log-key-facts")
                if in_flight_by_role.get(role)
            ],
        )

    if log_problem is not None and not key_facts_ready:
        attention.append(
            "log 完整报告尚未就绪，key-facts 里程碑也未生成；"
            "等待 log worker 完成通知后重新调用 next。"
        )
        return result("log_pending", [], status="waiting")

    structured_path = artifacts / CODE_EXPLORE_ARTIFACT
    structured_mtime_ns = (
        structured_path.stat().st_mtime_ns
        if structured_path.is_file()
        else None
    )
    retry_actions: list[dict[str, Any]] = []
    retry_degraded_any = False
    for role in ("kb", "log-key-facts", "log"):
        if _worker_degraded(state, role):
            action, exhausted = retry_degraded(
                role,
                f"{role} worker 状态为 {state['workers'][role].get('current_status')}，"
                "产物虽可复用但需受控重跑",
            )
            if action is not None:
                retry_actions.append(action)
                retry_degraded_any = True
    if retry_degraded_any:
        return result(
            "retry",
            retry_actions,
            status="blocked" if blocking else "ready",
        )

    if _find_stage1_gate(checks, structured_mtime_ns) is None:
        if structured_path.is_file():
            blocking.append(
                "code_explore.json 已生成，但缺少生成前的阶段1 gate；"
                "请先移走旧 code_explore.json，运行 validate --role kb --role log "
                "--required，再重新生成代码探索产物"
            )
            return result("stage1_gate", [], status="blocked")
        if log_problem is None:
            gate_roles = ["kb", "log-key-facts", "log"]
        else:
            gate_roles = ["kb", "log-key-facts"]
        return result(
            "stage1_gate",
            [_validate_action(task, gate_roles, allow_partial=allow)],
        )

    if not _nonempty(structured_path):
        code_explore_in_flight = bool(
            not _worker_degraded(state, "code-explore")
            and in_flight("code-explore")
        )
        if code_explore_in_flight:
            attention.append(
                "code-explore worker 已启动，产物仍在生成；保持本轮用 "
                "wait_agent 长超时等待，返回后重新 next，勿重复 spawn"
            )
            return result(
                "code_explore",
                [],
                status="waiting",
                wait_for_roles=["code-explore"],
            )
        reason = f"code_explore.json 缺失或为空：{structured_path}"
        should_retry = (
            _worker_degraded(state, "code-explore")
            or _worker_attempted(state, "code-explore")
        )
        if should_retry:
            branch = ensure_retry(
                task,
                state,
                role="code-explore",
                reason=reason,
                stage=stages["code-explore"],
            )
            if branch is None:
                blocking.append(retry_exhausted_message("code-explore"))
                return result(
                    "code_explore",
                    [{"kind": "attention", "role": "code-explore", "reason": retry_exhausted_message("code-explore")}],
                    status="blocked",
                )
            return result(
                "code_explore",
                [_retry_action(stages["code-explore"], branch, reason)],
            )
        return result(
            "code_explore",
            [
                _stage_action(
                    stages["code-explore"],
                    reason,
                    retry=structured_path.exists(),
                )
            ],
        )
    try:
        structured_data = json.loads(structured_path.read_text(encoding="utf-8"))
        structured_errors = validate_code_explore(structured_data)
    except (OSError, json.JSONDecodeError) as exc:
        structured_errors = [f"无法读取或解析 JSON：{exc}"]
    if structured_errors:
        if (
            not _worker_degraded(state, "code-explore")
            and in_flight("code-explore")
        ):
            attention.append(
                "code-explore worker 已启动（当前 code_explore.json 尚不可解析）；"
                "保持本轮用 wait_agent 长超时等待，返回后重新 next，勿重复 spawn"
            )
            return result(
                "code_explore",
                [],
                status="waiting",
                wait_for_roles=["code-explore"],
            )
        attention.extend(structured_errors)
        reason = "修复 code_explore.json 结构并保留已有证据"
        branch = ensure_retry(
            task,
            state,
            role="code-explore",
            reason=reason,
            stage=stages["code-explore"],
        )
        if branch is None:
            blocking.append(retry_exhausted_message("code-explore"))
            return result(
                "code_explore",
                [{"kind": "attention", "role": "code-explore", "reason": retry_exhausted_message("code-explore")}],
                status="blocked",
            )
        return result(
            "code_explore",
            [
                _retry_action(
                    stages["code-explore"],
                    branch,
                    reason,
                ) | {"structured_errors": structured_errors}
            ],
        )
    if log_problem is None:
        check_roles = {"kb", "log", "code-explore"}
        validate_roles = ["kb", "log"] + (
            ["log-key-facts"] if key_facts_ready else []
        ) + ["code-explore"]
    else:
        check_roles = {"kb", "log-key-facts", "code-explore"}
        validate_roles = ["kb", "log-key-facts", "code-explore"]
    if not _has_passing_check(
        checks,
        check_roles,
        after_ns=structured_path.stat().st_mtime_ns,
    ):
        return result(
            "code_explore_check",
            [
                _validate_action(
                    task,
                    validate_roles,
                    allow_partial=allow,
                )
            ],
        )
    derived_path = artifacts / CODE_ANALYSIS_ARTIFACT
    if not _nonempty(derived_path):
        return result(
            "code_explore_check",
            [
                _validate_action(
                    task,
                    validate_roles,
                    allow_partial=allow,
                )
            ],
        )

    if log_problem is not None:
        attention.append(
            "code-explore 已基于 key-facts 里程碑完成；log 完整报告仍在生成，"
            "保持本轮用 wait_agent 长超时等待，返回后重新调用 next 做最终一致性校验。"
        )
        return result(
            "log_pending",
            [],
            status="waiting",
            wait_for_roles=["log"] if log_in_flight else None,
        )

    if _worker_degraded(state, "code-explore"):
        action, exhausted = retry_degraded(
            "code-explore",
            "code-explore worker 状态异常，产物虽可复用但需受控重跑",
        )
        if action is not None:
            return result(
                "retry",
                [action],
                status="blocked" if exhausted else "ready",
            )

    hypothesis_branch = active_hypothesis_branch(state)
    if hypothesis_branch is not None:
        outcome = branch_next(task, state, hypothesis_branch)
        if outcome.get("status") == "actions":
            attention.extend(outcome.get("attention", []))
            return result("branch_hypothesis", outcome.get("actions", []))
        if outcome.get("status") == "failed":
            blocking.extend(outcome.get("blocking", []))
            return result("branch_hypothesis", [], status="blocked")
        if outcome.get("status") == "joined":
            attention.extend(outcome.get("attention", []))

    selected_component = state.get("component")
    if selected_component is None:
        recommendation = latest_join_result()
        hint = (
            "根据日志和代码证据确定最终归属组件后，调用 "
            + _command(task, "next", "--component", "<组件>")
            + " 或 finalize --component <组件>"
        )
        action: dict[str, Any] = {
            "kind": "decide_component",
            "allowed_components": list(ALLOWED_COMPONENTS),
            "hint": hint,
        }
        if recommendation is not None:
            action["branch_result"] = recommendation
            hint += (
                "；当前多假设合并结果："
                f"decision={recommendation.get('decision')}，"
                f"recommended={recommendation.get('recommended_hypothesis')}，"
                f"component={recommendation.get('recommended_component')}"
            )
        return result("component", [action])

    if selected_component == "Daisy组件":
        code_files = artifacts / ARTIFACT_NAMES["code-read"]
        stale_code_files = not _nonempty(code_files)
        if not stale_code_files and _nonempty(structured_path):
            try:
                stale_code_files = (
                    structured_path.stat().st_mtime_ns
                    > code_files.stat().st_mtime_ns
                )
            except OSError:
                stale_code_files = True
        if stale_code_files:
            try:
                build_code_files(
                    task,
                    code_explore_path=structured_path,
                    output_path=code_files,
                )
            except (TaskError, OSError) as exc:
                blocking.append(f"自动生成 code_files.md 失败：{exc}")
                return result("code_files", [], status="blocked")
            if not _nonempty(code_files):
                blocking.append(
                    f"自动生成 code_files.md 后产物仍为空：{code_files}"
                )
                return result("code_files", [], status="blocked")
            attention.append(
                "已按 code_explore.json 自动生成 code_files.md（确定性脚本，"
                "不再有 code-read worker）"
            )
        git_raw = artifacts / "git_history_raw.md"
        if not _nonempty(git_raw):
            return result(
                "git_scan",
                [
                    {
                        "kind": "command",
                        "name": "git-scan",
                        "command": _command(task, "git-scan"),
                        "reason": f"git_history_raw.md 缺失或为空：{git_raw}",
                    }
                ],
            )
        git_analysis = artifacts / ARTIFACT_NAMES["git"]
        if not _nonempty(git_analysis):
            if (
                not _worker_degraded(state, "git")
                and in_flight("git")
            ):
                attention.append(
                    "git-history worker 已启动，产物仍在生成；保持本轮用 "
                    "wait_agent 长超时等待，返回后重新 next，勿重复 spawn"
                )
                return result(
                    "git",
                    [],
                    status="waiting",
                    wait_for_roles=["git"],
                )
            reason = f"缺少 {git_analysis.name}"
            attention.append(reason)
            should_retry = (
                _worker_degraded(state, "git") or _worker_attempted(state, "git")
            )
            if should_retry:
                branch = ensure_retry(
                    task,
                    state,
                    role="git",
                    reason=reason,
                    stage=stages["git"],
                )
                if branch is None:
                    blocking.append(retry_exhausted_message("git"))
                    return result(
                        "git",
                        [{"kind": "attention", "role": "git", "reason": retry_exhausted_message("git")}],
                        status="blocked",
                    )
                return result(
                    "git",
                    [_retry_action(stages["git"], branch, reason)],
                )
            return result(
                "git",
                [
                    _stage_action(
                        stages["git"],
                        reason,
                        retry=git_analysis.exists(),
                    )
                ],
            )
        if _worker_degraded(state, "git"):
            action, exhausted = retry_degraded(
                "git",
                "git worker 状态异常，产物虽可复用但需受控重跑",
            )
            if action is not None:
                return result(
                    "retry",
                    [action],
                    status="blocked" if exhausted else "ready",
                )

    draft = task.output_dir / "report_draft.json"
    if not _nonempty(draft):
        template = artifacts / "report_draft_template.json"
        if not _nonempty(template):
            try:
                build_draft_template(
                    task,
                    component=selected_component,
                    output_path=template,
                )
            except (TaskError, OSError, ValueError, KeyError) as exc:
                attention.append(f"生成报告草案模板失败（非阻塞）：{exc}")
        template_action: dict[str, Any] = {}
        if _nonempty(template):
            template_action = {
                "template_path": str(template),
            }
        return result(
            "draft",
            [
                {
                    "kind": "write_draft",
                    "path": str(draft),
                    **template_action,
                    "hint": "以 artifacts/report_draft_template.json 为骨架（若存在）"
                    "填充 report_draft.json：替换所有 TODO 占位、核对每条引用、"
                    "写入 worker 降级状态后运行 next",
                }
            ],
        )

    try:
        preflight_report_draft(task, draft_path=draft)
    except TaskError as exc:
        return result(
            "draft_preflight",
            [
                {
                    "kind": "write_draft",
                    "path": str(draft),
                    **(
                        {
                            "template_path": str(
                                artifacts / "report_draft_template.json"
                            )
                        }
                        if _nonempty(artifacts / "report_draft_template.json")
                        else {}
                    ),
                    "reason": f"report_draft 预检失败：{exc}",
                    "hint": "修复报告结构或引用后运行 next；引用问题已由 preflight-draft 给出候选",
                }
            ],
            status="attention",
        )

    review = review_next(task, state)
    review_status = review.get("status")
    if review_status == "needs_spawn":
        return result("review", review.get("actions", []))
    if review_status == "needs_rework":
        attention.extend(review.get("attention", []))
        return result(
            "review_rework",
            review.get("actions", []),
            status="attention",
        )
    if review_status in {"blocked", "exhausted"}:
        blocking.extend(review.get("blocking", []))
        return result(
            "review",
            review.get("actions", []),
            status="blocked",
        )
    if review_status == "passed":
        attention.extend(review.get("attention", []))

    report = task.output_dir / "report.json"
    finalized = state.get("finalize")
    report_mtime_ns = report.stat().st_mtime_ns if report.is_file() else None
    if (
        isinstance(finalized, dict)
        and finalized.get("status") in {"ok", "attention"}
        and finalized.get("component") == selected_component
        and bool(finalized.get("allow_partial")) == allow
        and finalized.get("draft_mtime_ns") == draft.stat().st_mtime_ns
        and finalized.get("report_mtime_ns") == report_mtime_ns
    ):
        attention.extend(finalized.get("attention", []))
        return result("done", [], status="done")
    if isinstance(finalized, dict) and finalized.get("status") == "blocking":
        blocking.extend(str(item) for item in finalized.get("blocking", []))
    finalize_args = ["--allow-partial"] if allow else []
    return result(
        "finalize",
        [
            {
                "kind": "command",
                "name": "finalize",
                "command": _command(task, "finalize", *finalize_args),
            }
        ],
    )

def _now() -> tuple[str, int]:
    now_ns = time.time_ns()
    return (
        datetime.fromtimestamp(now_ns / 1_000_000_000, timezone.utc).isoformat(),
        now_ns,
    )


def _record_finalize(
    task: AnalysisTask,
    *,
    status: str,
    component: str | None,
    allow_partial: bool,
    draft: Path,
    report: Path,
    blocking: list[str],
    attention: list[str],
    stage: str,
) -> None:
    at, _ = _now()
    state = load_state(task)
    state["finalize"] = {
        "status": status,
        "at": at,
        "stage": stage,
        "component": component,
        "allow_partial": allow_partial,
        "draft": str(draft),
        "report": str(report),
        "draft_mtime_ns": (
            draft.stat().st_mtime_ns if draft.is_file() else None
        ),
        "report_mtime_ns": (
            report.stat().st_mtime_ns if report.is_file() else None
        ),
        "blocking": blocking,
        "attention": attention,
    }
    save_state(task, state)


def finalize_workflow(
    task: AnalysisTask,
    *,
    component: str | None = None,
    allow_partial: bool | None = None,
    draft_path: Path | str | None = None,
    report_path: Path | str | None = None,
    strict_evidence: bool = False,
) -> dict[str, Any]:
    """一次完成 artifact 校验、报告生成、报告校验与证据复核。"""
    state = set_control(
        task,
        component=component,
        allow_partial=allow_partial,
    )
    allow = bool(state.get("allow_partial", False))
    selected_component = state.get("component")
    draft = (
        Path(draft_path).expanduser().resolve()
        if draft_path is not None
        else task.output_dir / "report_draft.json"
    )
    report = (
        Path(report_path).expanduser().resolve()
        if report_path is not None
        else task.output_dir / "report.json"
    )
    if not _nonempty(draft):
        blocking = [f"report_draft.json 缺失或为空：{draft}"]
        _record_finalize(
            task,
            status="blocking",
            component=selected_component,
            allow_partial=allow,
            draft=draft,
            report=report,
            blocking=blocking,
            attention=[],
            stage="draft",
        )
        return {
            "status": "blocking",
            "stage": "draft",
            "component": selected_component,
            "allow_partial": allow,
            "blocking": blocking,
            "attention": [],
            "draft": str(draft),
            "report": str(report),
            "state_file": str(state_path(task)),
        }

    try:
        preflight_report_draft(task, draft_path=draft)
    except TaskError as exc:
        blocking = [f"report_draft 预检失败：{exc}"]
        _record_finalize(
            task,
            status="blocking",
            component=selected_component,
            allow_partial=allow,
            draft=draft,
            report=report,
            blocking=blocking,
            attention=[],
            stage="preflight",
        )
        return {
            "status": "blocking",
            "stage": "preflight",
            "component": selected_component,
            "allow_partial": allow,
            "blocking": blocking,
            "attention": [],
            "draft": str(draft),
            "report": str(report),
            "state_file": str(state_path(task)),
        }

    pending_branch = active_hypothesis_branch(state)
    if pending_branch is not None:
        blocking = [
            f"多假设分支 {pending_branch.get('branch_id')} 尚未完成（status="
            f"{pending_branch.get('status')}）；请先运行 next 完成分支合并"
        ]
        _record_finalize(
            task,
            status="blocking",
            component=selected_component,
            allow_partial=allow,
            draft=draft,
            report=report,
            blocking=blocking,
            attention=[],
            stage="branch",
        )
        return {
            "status": "blocking",
            "stage": "branch",
            "component": selected_component,
            "allow_partial": allow,
            "blocking": blocking,
            "attention": [],
            "draft": str(draft),
            "report": str(report),
            "state_file": str(state_path(task)),
        }

    review_blocking = review_gate(task, state)
    if review_blocking:
        _record_finalize(
            task,
            status="blocking",
            component=selected_component,
            allow_partial=allow,
            draft=draft,
            report=report,
            blocking=review_blocking,
            attention=[],
            stage="review",
        )
        return {
            "status": "blocking",
            "stage": "review",
            "component": selected_component,
            "allow_partial": allow,
            "blocking": review_blocking,
            "attention": [],
            "draft": str(draft),
            "report": str(report),
            "state_file": str(state_path(task)),
        }

    review_attention = review_attention_notices(task, state)
    first = validate_workflow(
        task,
        component=selected_component,
        allow_partial=allow,
        run_report_validation=False,
        run_evidence_check=False,
        source="finalize",
    )
    if first["status"] == "blocking":
        _record_finalize(
            task,
            status="blocking",
            component=selected_component,
            allow_partial=allow,
            draft=draft,
            report=report,
            blocking=list(first["blocking"]),
            attention=list(review_attention) + list(first["attention"]),
            stage="artifacts",
        )
        return {
            "status": "blocking",
            "stage": "artifacts",
            "component": selected_component,
            "allow_partial": allow,
            "blocking": first["blocking"],
            "attention": list(review_attention) + list(first["attention"]),
            "artifact_check": first.get("artifact_check"),
            "draft": str(draft),
            "report": str(report),
            "state_file": str(state_path(task)),
        }
    try:
        build_summary = build_report_from_draft(
            task,
            draft_path=draft,
            output_path=report,
        )
    except (TaskError, OSError, ValueError) as exc:
        blocking = [f"生成 report.json 失败：{exc}"]
        _record_finalize(
            task,
            status="blocking",
            component=selected_component,
            allow_partial=allow,
            draft=draft,
            report=report,
            blocking=blocking,
            attention=list(review_attention) + list(first["attention"]),
            stage="build_report",
        )
        return {
            "status": "blocking",
            "stage": "build_report",
            "component": selected_component,
            "allow_partial": allow,
            "blocking": blocking,
            "attention": list(review_attention) + list(first["attention"]),
            "artifact_check": first.get("artifact_check"),
            "draft": str(draft),
            "report": str(report),
            "state_file": str(state_path(task)),
        }

    final = validate_workflow(
        task,
        component=selected_component,
        allow_partial=allow,
        report_path=report,
        require_report=True,
        strict_evidence=strict_evidence,
        run_artifact_check=False,
        run_report_validation=True,
        run_evidence_check=True,
        source="finalize",
    )
    combined_attention = list(review_attention) + list(final["attention"])
    _record_finalize(
        task,
        status=final["status"],
        component=selected_component,
        allow_partial=allow,
        draft=draft,
        report=report,
        blocking=list(final["blocking"]),
        attention=combined_attention,
        stage="finalize",
    )
    return {
        **{**final, "attention": combined_attention},
        "stage": "finalize",
        "draft": str(draft),
        "report": str(report),
        "build": build_summary,
        "artifact_check": first.get("artifact_check"),
    }
