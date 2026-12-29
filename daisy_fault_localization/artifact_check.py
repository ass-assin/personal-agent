"""确定性检查 worker 产物是否可用，避免把空产物/目录清单当成功。

只读 artifacts，不修改 worker 产物；输出可用性快照，并持久化 worker 状态与
检查历史，供 root 判断重试或降级、供最终报告校验阶段门禁是否被跳过。
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .code_explore import (
    CODE_ANALYSIS_ARTIFACT,
    CODE_EXPLORE_ARTIFACT,
    render_code_analysis_markdown,
    validate_code_explore,
)
from .state import (
    WORKFLOW_STATE_FILE,
    load_check_history,
    load_state,
    load_worker_state,
    save_state,
    save_worker_state,
)
from .tasks import AnalysisTask, TaskError


ARTIFACTS = {
    "kb": "knowledge_summary.md",
    "log": "log_analysis_report.md",
    # log worker 在完整报告完成前的里程碑产物（早于 code-explore 可用）。
    "log-key-facts": "log_key_facts.md",
    "code-explore": CODE_EXPLORE_ARTIFACT,
    "code-read": "code_files.md",
    "git": "git_history_analysis.md",
}
READ_DOCS_RE = re.compile(r"READ_DOCS\s*[:：]\s*(\d+)")
CHECKPOINT_RE = re.compile(
    r"CHECKPOINT\s*[:：]\s*(INCOMPLETE|COMPLETE|DONE)\b", re.IGNORECASE
)
KEY_FACTS_EVIDENCE_RE = re.compile(
    r"[\w./\-]+\.(?:log|txt|md|json|ya?ml|conf|ini):\d+"
)
TIME_TOKEN_RE = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?")

WORKER_STATE_FILE = WORKFLOW_STATE_FILE
WORKER_STATUSES = ("running", "completed", "failed", "timeout", "error")
DEGRADED_WORKER_STATUSES = frozenset({"failed", "timeout", "error"})
_STATUS_ALIASES = {
    "ok": "completed",
    "success": "completed",
    "succeeded": "completed",
    "done": "completed",
    "completed": "completed",
    "running": "running",
    "failed": "failed",
    "failure": "failed",
    "timeout": "timeout",
    "timed_out": "timeout",
    "error": "error",
    "errored": "error",
}


def normalize_worker_status(value: str) -> str:
    """把 CLI/调用方传入的状态规范化为固定枚举，拒绝 unknown 值。"""
    if not isinstance(value, str) or not value.strip():
        raise TaskError("worker 状态不能为空")
    canonical = _STATUS_ALIASES.get(value.strip().lower())
    if canonical is None:
        raise TaskError(
            f"worker 状态未知：{value!r}；允许：{', '.join(WORKER_STATUSES)}"
        )
    return canonical


def _now() -> tuple[str, int]:
    now_ns = time.time_ns()
    return datetime.now(timezone.utc).isoformat(), now_ns


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8")
    temp.replace(path)


def _line_count(path: Path) -> int:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            return sum(1 for _ in handle)
    except OSError:
        return 0


def _kb_read_docs(path: Path) -> tuple[int | None, str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, ""
    match = READ_DOCS_RE.search(text)
    if not match:
        return None, "缺少 READ_DOCS: N 标记，无法确认已读正文数量"
    try:
        count = int(match.group(1))
    except ValueError:
        return None, "READ_DOCS 标记值不是整数"
    if count <= 0:
        return count, "READ_DOCS=0，未读取任何知识库正文"
    return count, ""


def artifact_incomplete(path: Path) -> bool:
    """以最后一条 CHECKPOINT 标记判断产物是否仍处于未完成 checkpoint。"""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    matches = list(CHECKPOINT_RE.finditer(text))
    if not matches:
        return False
    return matches[-1].group(1).upper() == "INCOMPLETE"


def _key_facts_issues(text: str) -> list[str]:
    issues: list[str] = []
    lowered = text.lower()
    for field in ("window_start", "window_end"):
        if field not in lowered:
            issues.append(f"log-key-facts 缺少 {field} 字段")
    if not any(
        marker in text for marker in ("错误", "error", "失败", "timeout", "异常")
    ):
        issues.append("log-key-facts 缺少错误签名/失败现象描述")
    if not KEY_FACTS_EVIDENCE_RE.search(text):
        issues.append("log-key-facts 缺少 日志证据（路径:行号）")
    return issues


def _window_token(text: str, field: str) -> str | None:
    match = re.search(
        rf"{field}\s*[:：]\s*([^\n]+)", text, re.IGNORECASE
    )
    if not match:
        return None
    token = TIME_TOKEN_RE.search(match.group(1))
    return token.group(0) if token else None


def _apply_worker_statuses(
    state: dict[str, Any],
    worker_statuses: dict[str, str],
    worker_notes: dict[str, str],
    *,
    source: str = "validate",
) -> bool:
    """合并 worker 状态并保留事件历史；返回是否有变化。"""
    changed = False
    state.setdefault("workers", {})
    _, now_ns = _now()
    now_iso = datetime.fromtimestamp(now_ns / 1_000_000_000, timezone.utc).isoformat()
    for role, raw_status in worker_statuses.items():
        if role not in ARTIFACTS:
            raise TaskError(f"worker 状态角色未知：{role}")
        status = normalize_worker_status(raw_status)
        note = str(worker_notes.get(role, "") or "").strip()
        entry = state["workers"].setdefault(
            role, {"current_status": None, "events": []}
        )
        if not isinstance(entry.get("events"), list):
            entry["events"] = []
        if entry.get("current_status") != status or note:
            entry["current_status"] = status
            entry["events"].append(
                {
                    "status": status,
                    "recorded_at": now_iso,
                    "recorded_at_ns": now_ns,
                    "note": note,
                    "source": source,
                }
            )
            changed = True
    for role, raw_note in worker_notes.items():
        note = str(raw_note or "").strip()
        if not note or role in worker_statuses:
            continue
        if role not in ARTIFACTS:
            raise TaskError(f"worker 备注角色未知：{role}")
        entry = state["workers"].get(role)
        current = entry.get("current_status") if isinstance(entry, dict) else None
        if not current:
            raise TaskError(
                f"--worker-note 需要已有或同时传入的 worker 状态：{role}"
            )
        entry.setdefault("events", []).append(
            {
                "status": current,
                "recorded_at": now_iso,
                "recorded_at_ns": now_ns,
                "note": note,
                "source": source,
            }
        )
        changed = True
    return changed


def apply_worker_statuses(
    state: dict[str, Any],
    worker_statuses: dict[str, str] | None = None,
    worker_notes: dict[str, str] | None = None,
    *,
    source: str = "workflow",
) -> bool:
    """供 workflow 控制器调用：把 CLI 传入的 worker 状态合并进单一状态。"""
    return _apply_worker_statuses(
        state,
        worker_statuses or {},
        worker_notes or {},
        source=source,
    )


def auto_complete_workers(
    task: AnalysisTask,
    state: dict[str, Any],
    *,
    roles: list[str] | None = None,
    skip_roles: set[str] | None = None,
    source: str = "workflow",
) -> bool:
    """产物非空落盘时自动记录 worker completed。

    只补充尚未记录或仍为 running 的角色；显式传入的状态以及 failed/timeout/error
    记录保持不变，避免覆盖失败历史。
    """
    selected = roles or list(ARTIFACTS)
    skipped = skip_roles or set()
    artifacts_dir = task.output_dir / "artifacts"
    updates: dict[str, str] = {}
    for role in selected:
        if role in skipped or role not in ARTIFACTS:
            continue
        path = artifacts_dir / ARTIFACTS[role]
        try:
            if not path.is_file() or path.stat().st_size <= 0:
                continue
            if role in {"kb", "log", "log-key-facts"} and artifact_incomplete(path):
                continue
        except OSError:
            continue
        entry = state.get("workers", {}).get(role)
        current = (
            entry.get("current_status") if isinstance(entry, dict) else None
        )
        if current in (None, "running"):
            updates[role] = "completed"
    if not updates:
        return False
    return _apply_worker_statuses(state, updates, {}, source=source)


def _find_stage1_gate(
    checks: list[dict[str, Any]],
    structured_mtime_ns: int | None,
) -> dict[str, Any] | None:
    """寻找在 code_explore.json 生成前运行且覆盖 kb+(log 或 log-key-facts) 的通过检查。"""
    candidate: dict[str, Any] | None = None
    for item in checks:
        if not isinstance(item, dict):
            continue
        roles = set(item.get("checked_roles", []))
        if "kb" not in roles or not ({"log", "log-key-facts"} & roles):
            continue
        status = item.get("status")
        if status not in {"ok", "partial"}:
            continue
        if status == "partial" and not item.get("allow_partial"):
            continue
        structured_present = item.get("code_explore_exists_at_check")
        if structured_present is True:
            continue
        if structured_present is False:
            candidate = item
            continue
        if structured_mtime_ns is not None:
            checked_at_ns = item.get("checked_at_ns")
            if not isinstance(checked_at_ns, int):
                continue
            if checked_at_ns > structured_mtime_ns:
                continue
        candidate = item
    return candidate


def _worker_history(state: dict[str, Any]) -> tuple[dict[str, str], list[dict[str, Any]]]:
    statuses: dict[str, str] = {}
    history: list[dict[str, Any]] = []
    for role, entry in sorted(state.get("workers", {}).items()):
        if not isinstance(entry, dict):
            continue
        current = entry.get("current_status")
        if current:
            statuses[role] = current
        events = entry.get("events")
        if isinstance(events, list):
            for event in events:
                if isinstance(event, dict):
                    history.append({"role": role, **event})
    return statuses, history


def check_artifacts(
    task: AnalysisTask,
    *,
    roles: list[str] | None = None,
    worker_statuses: dict[str, str] | None = None,
    worker_notes: dict[str, str] | None = None,
    allow_partial: bool = False,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """检查指定角色的产物，并持久化 worker 状态与阶段检查历史。"""
    selected = roles or list(ARTIFACTS)
    unknown = [role for role in selected if role not in ARTIFACTS]
    if unknown:
        raise TaskError(f"未知角色：{', '.join(unknown)}")
    raw_statuses = worker_statuses or {}
    unknown_status_roles = [role for role in raw_statuses if role not in ARTIFACTS]
    if unknown_status_roles:
        raise TaskError(f"worker 状态角色未知：{', '.join(unknown_status_roles)}")
    worker_notes = worker_notes or {}
    unknown_note_roles = [role for role in worker_notes if role not in ARTIFACTS]
    if unknown_note_roles:
        raise TaskError(f"worker 备注角色未知：{', '.join(unknown_note_roles)}")

    artifacts_dir = task.output_dir / "artifacts"
    state = load_state(task)
    changed = _apply_worker_statuses(state, raw_statuses, worker_notes)
    changed = auto_complete_workers(
        task,
        state,
        roles=selected,
        skip_roles=set(raw_statuses),
        source="artifact_check",
    ) or changed
    if changed:
        save_state(task, state)
    history_checks = state.setdefault("checks", [])

    structured_path = artifacts_dir / CODE_EXPLORE_ARTIFACT
    structured_mtime_ns = (
        structured_path.stat().st_mtime_ns if structured_path.is_file() else None
    )
    stage1_gate: dict[str, Any] | None = None
    records: list[dict[str, Any]] = []
    issues: list[str] = []
    warnings: list[str] = []
    degraded_workers: list[str] = []
    if "code-explore" in selected:
        prior = _find_stage1_gate(history_checks, structured_mtime_ns)
        stage1_gate = {
            "passed": prior is not None,
            "required_roles": ["kb", "log（或 log-key-facts 里程碑）"],
            "allowed_statuses": ["ok", "partial"],
            "basis": "必须在 code_explore.json 生成前运行覆盖 kb+log（或 kb+log-key-facts）的 validate；"
            "partial 需该次检查显式 allow_partial",
            "check": prior,
        }
        if prior is None:
            issues.append(
                "阶段1 gate 未通过：未找到在 code_explore.json 生成前覆盖 kb+log"
                "（或 kb+log-key-facts）的通过检查；请先运行 next 或 "
                "validate --role kb --role log"
            )

    for role in selected:
        path = artifacts_dir / ARTIFACTS[role]
        exists = path.is_file()
        stat = path.stat() if exists else None
        size = stat.st_size if stat is not None else 0
        lines = _line_count(path) if exists else 0
        record: dict[str, Any] = {
            "role": role,
            "path": str(path),
            "exists": exists,
            "bytes": size,
            "lines": lines,
            "mtime_ns": stat.st_mtime_ns if stat is not None else None,
        }
        entry = state.get("workers", {}).get(role)
        current_status = (
            entry.get("current_status") if isinstance(entry, dict) else None
        )
        events = (
            list(entry.get("events", []))
            if isinstance(entry, dict) and isinstance(entry.get("events"), list)
            else []
        )
        if current_status:
            record["worker_status"] = current_status
        if events:
            record["worker_history"] = events
        if not exists:
            record["status"] = "missing"
            issues.append(f"{role} 产物缺失：{path}")
        elif size <= 0 or (role != "kb" and lines <= 0):
            record["status"] = "empty"
            issues.append(f"{role} 产物为空：{path}")
        elif role in {"kb", "log", "log-key-facts"} and artifact_incomplete(path):
            record["status"] = "incomplete"
            record["checkpoint"] = "INCOMPLETE"
            issues.append(
                f"{role} 产物是未完成 checkpoint（CHECKPOINT: INCOMPLETE）：{path}；"
                "请续跑/重试该角色后再继续"
            )
        elif role == "kb":
            count, note = _kb_read_docs(path)
            record["read_docs"] = count
            if count is None:
                record["status"] = "unverified"
                issues.append(f"kb 产物未提供 READ_DOCS 标记：{note}")
            elif count <= 0:
                record["status"] = "empty"
                issues.append(f"kb 产物未读取正文：{note}")
            else:
                record["status"] = "ok"
        else:
            record["status"] = "ok"
        if role == "log-key-facts" and record["status"] == "ok":
            key_facts_problems = _key_facts_issues(
                path.read_text(encoding="utf-8", errors="replace")
            )
            if key_facts_problems:
                record["status"] = "attention"
                issues.extend(key_facts_problems)
        if role == "code-explore":
            structured_exists = structured_path.is_file()
            structured_valid = False
            structured_errors: list[str] = []
            structured_data: Any = None
            if structured_exists:
                try:
                    structured_data = json.loads(
                        structured_path.read_text(encoding="utf-8")
                    )
                    structured_errors = validate_code_explore(structured_data)
                    structured_valid = not structured_errors
                except (OSError, json.JSONDecodeError) as exc:
                    structured_errors = [f"无法读取或解析 JSON：{exc}"]
            else:
                structured_errors = ["结构化产物不存在"]
            record["structured_artifact"] = str(structured_path)
            record["structured_exists"] = structured_exists
            record["structured_valid"] = structured_valid
            derived_path = artifacts_dir / CODE_ANALYSIS_ARTIFACT
            record["derived_artifact"] = str(derived_path)
            if structured_valid and isinstance(structured_data, dict):
                _write_text(
                    derived_path,
                    render_code_analysis_markdown(structured_data),
                )
                record["derived_exists"] = True
                record["derived_mtime_ns"] = derived_path.stat().st_mtime_ns
            else:
                # 不留下与 JSON 不一致的旧 Markdown。
                try:
                    derived_path.unlink(missing_ok=True)
                except OSError:
                    pass
                record["derived_exists"] = False
            if structured_path.is_file():
                record["structured_mtime_ns"] = structured_path.stat().st_mtime_ns
            if structured_errors:
                record["structured_errors"] = structured_errors
                if record["status"] == "ok":
                    record["status"] = "attention"
                issues.append(
                    f"code-explore 结构化产物无效：{structured_path}；"
                    + "；".join(structured_errors)
                )
        history_degraded = any(
            isinstance(event, dict)
            and event.get("status") in DEGRADED_WORKER_STATUSES
            for event in events
        )
        current_degraded = current_status in DEGRADED_WORKER_STATUSES
        degraded = history_degraded or current_degraded
        if degraded:
            record["degraded"] = True
            degraded_workers.append(role)
            if record["status"] == "ok":
                record["status"] = "partial"
            if current_degraded:
                warnings.append(
                    f"{role} worker 状态为 {current_status}，但产物已落盘；"
                    "已按 partial 标记，报告必须记录降级范围和限制"
                )
            else:
                warnings.append(
                    f"{role} worker 历史存在失败/超时记录，当前状态为 "
                    f"{current_status or '未记录'}；历史保留，已按 partial 标记，"
                    "报告必须记录降级/恢复范围和限制"
                )
        records.append(record)

    by_role = {record["role"]: record for record in records}
    if (
        by_role.get("log-key-facts", {}).get("status") in {"ok", "partial"}
        and "log" in by_role
        and by_role["log"].get("exists")
    ):
        try:
            key_text = (
                artifacts_dir / ARTIFACTS["log-key-facts"]
            ).read_text(encoding="utf-8", errors="replace")
            log_text = (
                artifacts_dir / ARTIFACTS["log"]
            ).read_text(encoding="utf-8", errors="replace")
        except OSError:
            key_text = log_text = ""
        mismatches = []
        for field in ("window_start", "window_end"):
            key_token = _window_token(key_text, field)
            log_token = _window_token(log_text, field)
            if key_token and log_token and key_token != log_token:
                mismatches.append(f"{field}: key-facts={key_token} / log={log_token}")
        if mismatches:
            for role in ("log-key-facts", "log"):
                if role in by_role and by_role[role]["status"] == "ok":
                    by_role[role]["status"] = "attention"
            issues.append(
                "log-key-facts 与完整 log 报告时间窗不一致：" + "；".join(mismatches)
            )

    status = "ok"
    if any(record["status"] == "partial" for record in records):
        status = "partial"
    if issues:
        status = "attention"
    output = output_path or artifacts_dir / "artifact_check.json"
    markdown = output.with_suffix(".md")
    generated_at, generated_at_ns = _now()
    worker_status_snapshot, worker_history_snapshot = _worker_history(state)
    payload: dict[str, Any] = {
        "status": status,
        "issue_id": task.issue_id,
        "generated_at": generated_at,
        "generated_at_ns": generated_at_ns,
        "checked_roles": selected,
        "allow_partial": allow_partial,
        "files": records,
        "issues": issues,
        "warnings": warnings,
        "worker_statuses": worker_status_snapshot,
        "worker_history": worker_history_snapshot,
        "degraded_workers": degraded_workers,
    }
    if stage1_gate is not None:
        payload["stage1_gate"] = stage1_gate
    _write_text(output, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    history_checks.append(
        {
            "kind": "artifact",
            "checked_at": generated_at,
            "checked_at_ns": generated_at_ns,
            "checked_roles": selected,
            "code_explore_exists_at_check": structured_mtime_ns is not None,
            "status": status,
            "issues": issues,
            "warnings": warnings,
            "allow_partial": allow_partial,
            "degraded_workers": degraded_workers,
            "stage1_gate_passed": (
                stage1_gate.get("passed") if stage1_gate is not None else None
            ),
        }
    )
    save_state(task, state)

    lines_out = [
        "# Artifact check\n\n",
        f"- issue_id: {task.issue_id}\n",
        f"- 总体状态: {status}\n",
        "- 说明：只检查产物可用性，不判断结论正确性；`partial` 表示 worker 失败/超时"
        "（含历史记录）但产物可复用，报告必须记录降级范围和限制。\n\n",
    ]
    if stage1_gate is not None:
        lines_out.append(
            f"- 阶段1 gate: {'通过' if stage1_gate['passed'] else '未通过'}\n"
        )
    if degraded_workers:
        lines_out.append(
            "- 降级 worker: " + ", ".join(degraded_workers) + "\n"
        )
    lines_out.extend(
        [
            "\n",
            "| 角色 | 状态 | 字节 | 行数 | 产物 |\n",
            "|---|---|---:|---:|---|\n",
        ]
    )
    for record in records:
        lines_out.append(
            f"| {record['role']} | {record['status']} | {record['bytes']} | "
            f"{record['lines']} | `{record['path']}` |\n"
        )
    if issues:
        lines_out.append("\n## 问题\n\n")
        for item in issues:
            lines_out.append(f"- {item}\n")
    if warnings:
        lines_out.append("\n## 提醒\n\n")
        for item in warnings:
            lines_out.append(f"- {item}\n")
    _write_text(markdown, "".join(lines_out))
    result: dict[str, Any] = {
        "status": status,
        "json": str(output),
        "markdown": str(markdown),
        "files": records,
        "issues": issues,
        "warnings": warnings,
        "worker_statuses": worker_status_snapshot,
        "degraded_workers": degraded_workers,
    }
    if stage1_gate is not None:
        result["stage1_gate"] = stage1_gate
    return result
