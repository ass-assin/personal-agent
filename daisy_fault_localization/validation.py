"""统一的故障定界校验入口。

所有校验（artifact、报告结构、引用证据）都通过这里执行，结果统一为
`ok / attention / blocking`，并写入 `workflow_state.json` 的 checks 历史。
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .artifact_check import check_artifacts
from .branches import sync_branches
from .evidence_check import verify_evidence
from .report_validation import ALLOWED_COMPONENTS, validate_report_file
from .state import load_state, save_state, state_path
from .tasks import AnalysisTask, TaskError


def _now() -> tuple[str, int]:
    now_ns = time.time_ns()
    return datetime.fromtimestamp(now_ns / 1_000_000_000, timezone.utc).isoformat(), now_ns


def set_control(
    task: AnalysisTask,
    *,
    component: str | None = None,
    allow_partial: bool | None = None,
) -> dict[str, Any]:
    """持久化 root 决定的归属组件与 partial 策略。"""
    state = load_state(task)
    if component is not None:
        if component not in ALLOWED_COMPONENTS:
            raise TaskError(
                f"未知归属组件：{component!r}；允许：{', '.join(ALLOWED_COMPONENTS)}"
            )
        state["component"] = component
    if allow_partial is not None:
        state["allow_partial"] = bool(allow_partial)
    save_state(task, state)
    return state


def _effective_roles(
    state: dict[str, Any],
    roles: list[str] | None,
) -> list[str]:
    if roles:
        return list(roles)
    selected = ["kb", "log-key-facts", "log", "code-explore"]
    if state.get("component") == "Daisy组件":
        selected.extend(["code-read", "git"])
    return selected


def validate_workflow(
    task: AnalysisTask,
    *,
    roles: list[str] | None = None,
    worker_statuses: dict[str, str] | None = None,
    worker_notes: dict[str, str] | None = None,
    allow_partial: bool | None = None,
    component: str | None = None,
    report_path: Path | str | None = None,
    require_report: bool = False,
    strict_evidence: bool = False,
    run_artifact_check: bool = True,
    run_report_validation: bool = True,
    run_evidence_check: bool = True,
    output_path: Path | None = None,
    source: str = "validate",
    record: bool = True,
) -> dict[str, Any]:
    """运行统一校验并返回唯一的 ok/attention/blocking 结果。"""
    state = set_control(task, component=component, allow_partial=allow_partial)
    effective_allow_partial = bool(state.get("allow_partial", False))
    effective_roles = _effective_roles(state, roles)
    blocking: list[str] = []
    attention: list[str] = []
    artifact_summary: dict[str, Any] | None = None
    report_summary: dict[str, Any] | None = None
    evidence_summary: dict[str, Any] | None = None

    if run_artifact_check:
        artifact_summary = check_artifacts(
            task,
            roles=effective_roles,
            worker_statuses=worker_statuses,
            worker_notes=worker_notes,
            allow_partial=effective_allow_partial,
            output_path=output_path,
        )
        artifact_status = artifact_summary.get("status")
        if artifact_status == "attention":
            blocking.extend(artifact_summary.get("issues", []))
        elif artifact_status == "partial":
            if effective_allow_partial:
                attention.extend(artifact_summary.get("warnings", []))
                attention.extend(artifact_summary.get("issues", []))
            else:
                blocking.extend(artifact_summary.get("warnings", []))
                blocking.extend(artifact_summary.get("issues", []))
                blocking.append(
                    "artifact_check 状态为 partial；需显式 allow_partial 且报告记录降级"
                )
        elif artifact_status != "ok":
            blocking.append(f"artifact_check 状态异常：{artifact_status}")

    report = (
        Path(report_path).expanduser().resolve()
        if report_path is not None
        else task.output_dir / "report.json"
    )
    if run_report_validation:
        if not report.is_file():
            if require_report:
                blocking.append(f"report 不存在：{report}")
        else:
            result = validate_report_file(
                report,
                artifacts_dir=task.output_dir / "artifacts",
                require_artifacts=True,
                allow_partial=effective_allow_partial,
            )
            report_summary = {
                "path": str(report),
                "valid": result.valid,
                "errors": list(result.errors),
                "warnings": list(result.warnings),
                "component": result.component,
                "confidence": result.confidence,
            }
            if result.errors:
                blocking.extend(result.errors)
            attention.extend(result.warnings)
            if run_evidence_check and result.component is not None:
                try:
                    reported = verify_evidence(task, report_path=report)
                    evidence_summary = {
                        "status": reported.get("status"),
                        "warnings": list(reported.get("warnings", [])),
                        "conflicts": reported.get("conflicts", []),
                        "unresolved": reported.get("unresolved", []),
                        "output": reported.get("output"),
                    }
                    warnings = [
                        str(item) for item in reported.get("warnings", [])
                    ]
                    if strict_evidence and warnings:
                        blocking.extend(f"证据复核：{item}" for item in warnings)
                    else:
                        attention.extend(f"证据复核：{item}" for item in warnings)
                except TaskError as exc:
                    blocking.append(f"证据复核失败：{exc}")

    if blocking:
        status = "blocking"
    elif attention:
        status = "attention"
    else:
        status = "ok"
    checked_at, checked_at_ns = _now()
    payload: dict[str, Any] = {
        "status": status,
        "component": state.get("component"),
        "allow_partial": effective_allow_partial,
        "roles": effective_roles,
        "artifact_check": artifact_summary,
        "report_validation": report_summary,
        "evidence": evidence_summary,
        "blocking": blocking,
        "attention": attention,
        "state_file": str(state_path(task)),
        "checked_at": checked_at,
    }
    if record:
        state = load_state(task)
        state.setdefault("checks", []).append(
            {
                "kind": "validation",
                "checked_at": checked_at,
                "checked_at_ns": checked_at_ns,
                "source": source,
                "status": status,
                "roles": effective_roles,
                "component": state.get("component"),
                "allow_partial": effective_allow_partial,
                "blocking": blocking,
                "attention": attention,
            }
        )
        state.setdefault("validation_cache", {})["latest"] = {
            "status": status,
            "checked_at": checked_at,
            "blocking": blocking,
            "attention": attention,
        }
        save_state(task, state)
        if sync_branches(task, state):
            save_state(task, state)
    return payload
