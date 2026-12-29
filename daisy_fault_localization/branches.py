"""受控动态分支：重试、报告审核、多假设验证。

主干状态机只在这些受控分支上暂停/回退；所有分支都记录在
`workflow_state.json`，并有明确预算和产物契约，避免 root 自由派生 agent。
"""

from __future__ import annotations

import hashlib
import difflib
import json
import re
import shlex
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .artifact_check import DEGRADED_WORKER_STATUSES, artifact_incomplete
from .citation_resolver import CITATION_RE
from .code_explore import CODE_EXPLORE_ARTIFACT, validate_code_explore
from .prompts import (
    render_hypothesis_prompt,
    render_reviewer_prompt,
    render_verifier_prompt,
)
from .roles import ARTIFACT_NAMES, dynamic_role_spec
from .state import load_state, save_state
from .tasks import AnalysisTask, TaskError


RETRY_POLICY = "retry"
REVIEW_POLICY = "review"
HYPOTHESIS_POLICY = "hypothesis"
HYPOTHESIS_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
READ_DOCS_RE = re.compile(r"READ_DOCS\s*[:：]\s*(\d+)")
REVIEW_SEVERITIES = ("blocking", "attention", "info")
HYPOTHESIS_STATUSES = ("supported", "refuted", "inconclusive")
VERIFICATION_VERDICTS = ("supported", "refuted", "inconclusive")
CONFIDENCES = ("high", "medium", "low")
TERMINAL_BRANCH_STATUSES = frozenset(
    {"completed", "exhausted", "joined", "cancelled", "passed"}
)
REVIEW_PHASE_MAX_SECONDS = 420.0
REVIEW_PHASE_MIN_SPAWN_SECONDS = 1.0


def _now() -> tuple[str, int]:
    now_ns = time.time_ns()
    return datetime.fromtimestamp(now_ns / 1_000_000_000, timezone.utc).isoformat(), now_ns


def _review_phase_budget(
    state: dict[str, Any],
    *,
    now_ns: int | None = None,
) -> dict[str, float | int | None]:
    """整个 review 阶段共享 420s 墙钟预算，从首个 review 分支创建时计时。"""
    if now_ns is None:
        _, now_ns = _now()
    started_values = [
        item.get("created_at_ns")
        for item in state.get("branches", [])
        if isinstance(item, dict)
        and item.get("type") == "review"
        and isinstance(item.get("created_at_ns"), int)
    ]
    started_at_ns = min(started_values) if started_values else None
    elapsed = (
        0.0
        if started_at_ns is None
        else max(0.0, (now_ns - started_at_ns) / 1_000_000_000)
    )
    remaining = max(0.0, REVIEW_PHASE_MAX_SECONDS - elapsed)
    return {
        "started_at_ns": started_at_ns,
        "elapsed_seconds": elapsed,
        "remaining_seconds": remaining,
    }


def _review_phase_blocking(budget: dict[str, float | int | None]) -> str:
    return (
        "review 阶段总时长预算已耗尽（上限 420 秒，已用 "
        f"{float(budget['elapsed_seconds'] or 0.0):.1f} 秒）；"
        "reviewer 范围已收窄，但当前草案仍未完成审核"
    )


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temp.replace(path)


def _read_json(path: Path, label: str) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TaskError(f"无法读取 {label}：{path}：{exc}") from exc


def _sha256(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _nonempty(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _branch_dir(task: AnalysisTask, branch_id: str) -> Path:
    return task.output_dir / "branches" / branch_id


def _artifact_path(task: AnalysisTask, role: str, stage: dict[str, Any] | None = None) -> Path:
    if stage and stage.get("artifact_path"):
        return Path(str(stage["artifact_path"]))
    return task.output_dir / "artifacts" / ARTIFACT_NAMES[role]


def _artifact_ok(role: str, path: Path) -> bool:
    if not _nonempty(path):
        return False
    if role in {"kb", "log", "log-key-facts"} and artifact_incomplete(path):
        return False
    if role == "kb":
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        match = READ_DOCS_RE.search(text)
        return bool(match and int(match.group(1)) > 0)
    if role == "code-explore":
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        return not validate_code_explore(data)
    return True


def _worker_entry(state: dict[str, Any], role: str) -> dict[str, Any]:
    entry = state.get("workers", {}).get(role)
    return entry if isinstance(entry, dict) else {}


def _worker_status(state: dict[str, Any], role: str) -> str | None:
    current = _worker_entry(state, role).get("current_status")
    return str(current) if current else None


def _latest_worker_event_ns(state: dict[str, Any], role: str) -> int | None:
    events = _worker_entry(state, role).get("events")
    if not isinstance(events, list):
        return None
    values = [
        item.get("recorded_at_ns")
        for item in events
        if isinstance(item, dict) and isinstance(item.get("recorded_at_ns"), int)
    ]
    return max(values) if values else None


def branch_summary(branch: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "branch_id",
        "type",
        "status",
        "checkpoint",
        "role",
        "attempt",
        "max_attempts",
        "reason",
        "question",
        "result",
    )
    return {key: branch[key] for key in keys if key in branch}


def list_branches(task: AnalysisTask) -> list[dict[str, Any]]:
    return list(load_state(task).get("branches", []))


def _next_branch_id(state: dict[str, Any], prefix: str) -> str:
    seq = int(state.get("branch_seq", 0)) + 1
    state["branch_seq"] = seq
    return f"{prefix}-{seq}"


def _mark_retry_failure(branch: dict[str, Any], now_iso: str) -> bool:
    target = (
        "failed"
        if int(branch.get("attempt", 0)) < int(branch.get("max_attempts", 1))
        else "exhausted"
    )
    if branch.get("status") == target:
        return False
    branch["status"] = target
    branch["failed_at"] = now_iso
    return True


def sync_branches(task: AnalysisTask, state: dict[str, Any]) -> bool:
    """根据 worker 状态/产物推进 retry 分支；返回是否发生变化。"""
    changed = False
    for branch in state.get("branches", []):
        if not isinstance(branch, dict) or branch.get("type") != "retry":
            continue
        if branch.get("status") not in {"proposed", "failed"}:
            continue
        role = branch.get("role")
        if role not in ARTIFACT_NAMES:
            continue
        artifact = Path(
            branch.get("artifact_path")
            or str(_artifact_path(task, role))
        )
        created_ns = branch.get("created_at_ns")
        latest_ns = _latest_worker_event_ns(state, role)
        after_creation = (
            isinstance(latest_ns, int)
            and isinstance(created_ns, int)
            and latest_ns >= created_ns
        )
        current = _worker_status(state, role)
        artifact_ok = _artifact_ok(role, artifact)
        current_sha = _sha256(artifact)
        previous_sha = branch.get("previous_sha256")
        changed_artifact = artifact_ok and (
            previous_sha is None or current_sha != previous_sha
        )
        now_iso, _ = _now()
        if current == "completed" and after_creation:
            if artifact_ok:
                if branch.get("status") != "completed":
                    branch["status"] = "completed"
                    branch["completed_at"] = now_iso
                    changed = True
            else:
                changed = _mark_retry_failure(branch, now_iso) or changed
        elif current in DEGRADED_WORKER_STATUSES and after_creation:
            changed = _mark_retry_failure(branch, now_iso) or changed
        elif changed_artifact and current not in DEGRADED_WORKER_STATUSES:
            if branch.get("status") != "completed":
                branch["status"] = "completed"
                branch["completed_at"] = now_iso
                changed = True
        elif current == "completed" and not artifact_ok:
            changed = _mark_retry_failure(branch, now_iso) or changed
    return changed


def ensure_retry(
    task: AnalysisTask,
    state: dict[str, Any],
    *,
    role: str,
    reason: str,
    stage: dict[str, Any],
) -> dict[str, Any] | None:
    """创建或复用唯一受控 retry 分支；预算耗尽返回 None。"""
    if role not in ARTIFACT_NAMES:
        raise TaskError(f"retry 角色未知：{role}")
    sync_branches(task, state)
    role_branches = [
        branch
        for branch in state.get("branches", [])
        if isinstance(branch, dict)
        and branch.get("type") == "retry"
        and branch.get("role") == role
    ]
    active = [
        branch for branch in role_branches if branch.get("status") == "proposed"
    ]
    if active:
        return active[-1]
    max_retries = int(
        state.get("policies", {}).get(RETRY_POLICY, {}).get("max_retries", 1)
    )
    if max_retries <= 0 or len(role_branches) >= max_retries:
        return None
    latest = role_branches[-1] if role_branches else None
    if latest and latest.get("status") in {"completed", "exhausted"}:
        return None

    artifact = _artifact_path(task, role, stage)
    artifact_before = _nonempty(artifact)
    previous_sha = _sha256(artifact)
    branch_id = _next_branch_id(state, f"retry-{role}")
    branch_dir = _branch_dir(task, branch_id)
    previous_path: str | None = None
    if artifact_before:
        branch_dir.mkdir(parents=True, exist_ok=True)
        snapshot = branch_dir / f"previous_{artifact.name}"
        try:
            shutil.copy2(artifact, snapshot)
            previous_path = str(snapshot)
        except OSError as exc:
            raise TaskError(f"保存 retry 前产物快照失败：{exc}") from exc
    created_at, created_at_ns = _now()
    attempt = len(role_branches) + 2
    max_attempts = max_retries + 1
    branch: dict[str, Any] = {
        "branch_id": branch_id,
        "type": "retry",
        "checkpoint": stage.get("stage"),
        "status": "proposed",
        "created_at": created_at,
        "created_at_ns": created_at_ns,
        "role": role,
        "attempt": attempt,
        "max_attempts": max_attempts,
        "reason": reason,
        "artifact_path": str(artifact),
        "artifact": stage.get("artifact"),
        "previous_artifact": previous_path,
        "previous_sha256": previous_sha,
        "previous_worker_status": _worker_status(state, role),
        "preset": stage.get("preset"),
        "agent_name": stage.get("agent_name"),
        "prompt_path": stage.get("prompt_path"),
        "max_steps": stage.get("max_steps"),
        "max_seconds": stage.get("max_seconds"),
    }
    branch_dir.mkdir(parents=True, exist_ok=True)
    base_prompt = stage.get("prompt_path")
    if base_prompt:
        base_prompt_path = Path(str(base_prompt))
        try:
            base_text = base_prompt_path.read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            base_text = ""
        if base_text:
            resume_text = (
                base_text.rstrip()
                + "\n\n## 续跑说明（retry "
                + branch_id
                + f"，attempt {attempt}/{max_attempts}）\n"
                + f"- 上一次失败/未完成原因：{reason}\n"
                + f"- 已有产物快照：{previous_path or '无（上次未产出可用文件）'}\n"
                + f"- 上次产物 sha256：{previous_sha or '无'}\n"
                + f"- 当前正式产物路径：{artifact}\n"
                + "- 若快照存在，先 read_file 读取并在其基础上补齐/修订，不要从头重做。\n"
                + "- 最终必须写出完整且通过校验的产物：kb/log 需以 "
                + "`CHECKPOINT: COMPLETE` 收尾；log 的 key-facts 需与完整报告"
                + "时间窗一致。\n"
            )
            resume_path = branch_dir / "resume_prompt.md"
            resume_path.write_text(resume_text, encoding="utf-8")
            branch["base_prompt_path"] = str(base_prompt_path)
            branch["prompt_path"] = str(resume_path)
            branch["prompt_file"] = f"branches/{branch_id}/resume_prompt.md"
            branch["resume_prompt"] = True
    _write_json(branch_dir / "branch.json", branch)
    state.setdefault("branches", []).append(branch)
    save_state(task, state)
    return branch


def retry_exhausted_message(role: str) -> str:
    return (
        f"{role} worker 已达到重试预算上限且产物仍不可用；"
        "请修复后手动重跑，或显式 --allow-partial 并记录降级（不得伪造产物）"
    )


# ---------------------------------------------------------------------------
# report reviewer
# ---------------------------------------------------------------------------


def validate_review_findings(data: Any) -> list[str]:
    if not isinstance(data, dict):
        return ["review_findings 顶层必须是对象"]
    findings = data.get("findings")
    if not isinstance(findings, list):
        return ["review_findings.findings 必须是数组"]
    errors: list[str] = []
    for index, item in enumerate(findings):
        prefix = f"review_findings.findings[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix} 必须是对象")
            continue
        if not isinstance(item.get("id"), str) or not item["id"].strip():
            errors.append(f"{prefix}.id 必须是非空字符串")
        if item.get("severity") not in REVIEW_SEVERITIES:
            errors.append(f"{prefix}.severity 必须是 {', '.join(REVIEW_SEVERITIES)}")
        issue = item.get("issue")
        if not isinstance(issue, str) or not issue.strip():
            errors.append(f"{prefix}.issue 必须是非空字符串")
        action = item.get("required_action")
        if not isinstance(action, str) or not action.strip():
            errors.append(f"{prefix}.required_action 必须是非空字符串")
    return errors


def _review_branch_matches(
    branch: dict[str, Any],
    draft_mtime_ns: int,
    draft_sha: str | None,
) -> bool:
    # 审核绑定以内容为准；mtime 仅作诊断元数据，不能因 touch/同内容重写
    # 把已通过的 review 判成失效。
    return (
        branch.get("type") == "review"
        and draft_sha is not None
        and branch.get("draft_sha256") == draft_sha
    )


def _find_review_branch(
    state: dict[str, Any],
    draft_mtime_ns: int,
    draft_sha: str | None,
) -> dict[str, Any] | None:
    for branch in reversed(state.get("branches", [])):
        if isinstance(branch, dict) and _review_branch_matches(
            branch, draft_mtime_ns, draft_sha
        ):
            return branch
    return None


def _review_artifact_path(task: AnalysisTask) -> Path:
    return task.output_dir / "artifacts" / "review_findings.json"


def _review_snapshot_path(task: AnalysisTask, branch: dict[str, Any]) -> Path:
    return _branch_dir(task, str(branch["branch_id"])) / "report_draft.json"


def _review_prompt_path(task: AnalysisTask, branch_id: str) -> Path:
    return task.output_dir / "prompts" / f"daisy-reviewer-{branch_id}.md"


def _citation_keys(value: Any) -> set[str]:
    found: set[str] = set()

    def walk(item: Any) -> None:
        if isinstance(item, str):
            for match in CITATION_RE.finditer(item):
                suffix = f":{match.group(2)}"
                if match.group(3):
                    suffix += f"-{match.group(3)}"
                found.add(f"{match.group(1)}{suffix}")
        elif isinstance(item, list):
            for child in item:
                walk(child)
        elif isinstance(item, dict):
            for child in item.values():
                walk(child)

    walk(value)
    return found


def _review_scope(
    previous_data: dict[str, Any] | None,
    current_data: dict[str, Any],
    *,
    base_branch_id: str | None,
    base_draft_snapshot: Path | None,
    previous_findings_snapshot: Path | None,
) -> dict[str, Any]:
    """计算本轮 review 的范围；只有证据/结论范围整体变化才升级全量。"""
    if previous_data is None or base_draft_snapshot is None:
        return {
            "mode": "full",
            "reason": "首次审核或上一轮缺少草案快照，执行全量语义审核",
        }
    changed_fields = sorted(
        key for key in set(previous_data) | set(current_data)
        if previous_data.get(key) != current_data.get(key)
        and key != "sections"
    )
    prev_sections = previous_data.get("sections")
    curr_sections = current_data.get("sections")
    if not isinstance(prev_sections, dict):
        prev_sections = {}
    if not isinstance(curr_sections, dict):
        curr_sections = {}
    changed_sections = sorted(
        key for key in set(prev_sections) | set(curr_sections)
        if prev_sections.get(key) != curr_sections.get(key)
    )
    previous_citations = _citation_keys(previous_data)
    current_citations = _citation_keys(current_data)
    changed_citations = sorted(previous_citations ^ current_citations)
    if (
        previous_data.get("component") != current_data.get("component")
        or previous_data.get("confidence") != current_data.get("confidence")
    ):
        return {
            "mode": "full",
            "base_branch_id": base_branch_id,
            "base_draft_snapshot": str(base_draft_snapshot),
            "previous_findings_snapshot": (
                str(previous_findings_snapshot)
                if previous_findings_snapshot is not None else None
            ),
            "changed_fields": changed_fields,
            "changed_sections": changed_sections,
            "changed_citations": changed_citations,
            "reason": "归属组件或置信度变化，升级为全量语义审核",
        }
    previous_text = json.dumps(
        previous_data, ensure_ascii=False, indent=2, sort_keys=True
    ).splitlines(keepends=True)
    current_text = json.dumps(
        current_data, ensure_ascii=False, indent=2, sort_keys=True
    ).splitlines(keepends=True)
    diff = "".join(
        difflib.unified_diff(
            previous_text,
            current_text,
            fromfile="previous_report_draft.json",
            tofile="current_report_draft.json",
            n=2,
        )
    )
    diff_limit = 6000
    if len(diff) > diff_limit:
        diff = diff[:diff_limit] + "\n...（diff 已截断，完整内容请读取两个快照）"
    return {
        "mode": "incremental",
        "reason": "同一组件与置信度下的修订，执行增量语义复核",
        "base_branch_id": base_branch_id,
        "base_draft_snapshot": str(base_draft_snapshot),
        "previous_findings_snapshot": (
            str(previous_findings_snapshot)
            if previous_findings_snapshot is not None else None
        ),
        "changed_fields": changed_fields,
        "changed_sections": changed_sections,
        "changed_citations": changed_citations,
        "diff_excerpt": diff,
    }


def _ensure_reviewer_prompt(
    task: AnalysisTask,
    branch: dict[str, Any],
) -> Path:
    branch_id = str(branch["branch_id"])
    path = _review_prompt_path(task, branch_id)
    if not _nonempty(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        snapshot = branch.get("draft_snapshot_path")
        path.write_text(
            render_reviewer_prompt(
                task,
                branch_id=branch_id,
                scope=branch.get("scope"),
                draft_path=Path(snapshot) if snapshot else None,
            ),
            encoding="utf-8",
        )
    return path


def _review_action(
    task: AnalysisTask,
    branch: dict[str, Any],
    *,
    budget: dict[str, float | int | None],
) -> dict[str, Any]:
    spec = dynamic_role_spec("reviewer")
    artifact = _review_artifact_path(task)
    prompt_path = _ensure_reviewer_prompt(task, branch)
    branch_id = str(branch["branch_id"])
    remaining = float(budget["remaining_seconds"] or 0.0)
    max_seconds = min(int(spec["max_seconds"]), int(remaining))
    return {
        "kind": "spawn",
        "role": "reviewer",
        "stage": "branch",
        "preset": spec["preset"],
        "agent_name": spec["agent_name"],
        "name": spec["agent_name"],
        "prompt_path": str(prompt_path),
        "prompt_file": f"prompts/{prompt_path.name}",
        "max_steps": spec["max_steps"],
        "max_seconds": max(1, max_seconds),
        "phase_max_seconds": REVIEW_PHASE_MAX_SECONDS,
        "phase_elapsed_seconds": round(float(budget["elapsed_seconds"] or 0.0), 3),
        "phase_remaining_seconds": round(remaining, 3),
        "artifact": "artifacts/review_findings.json",
        "artifact_path": str(artifact),
        "branch_id": branch_id,
        "scope_mode": (branch.get("scope") or {}).get("mode", "full"),
        "reason": "report_draft 需要 reviewer 审核后才能 finalize",
    }


def _review_extension_records(state: dict[str, Any]) -> list[dict[str, Any]]:
    records = state.get("review_extensions", [])
    if not isinstance(records, list):
        return []
    return [item for item in records if isinstance(item, dict)]


def _extend_review_budget(
    task: AnalysisTask,
    state: dict[str, Any],
    draft: Path,
    reviews: list[dict[str, Any]],
    *,
    source: str,
    reason: str,
) -> tuple[int, int]:
    policy = state.setdefault("policies", {}).setdefault(REVIEW_POLICY, {})
    old = int(policy.get("max_reviews", 4))
    new = max(old, len(reviews) + 1)
    if new <= old:
        return old, old
    policy["max_reviews"] = new
    now_iso, now_ns = _now()
    state.setdefault("review_extensions", []).append(
        {
            "at": now_iso,
            "at_ns": now_ns,
            "source": source,
            "reason": reason,
            "previous_max_reviews": old,
            "max_reviews": new,
            "reviews_at_extension": len(reviews),
            "draft_path": str(draft),
            "draft_mtime_ns": draft.stat().st_mtime_ns,
            "draft_sha256": _sha256(draft),
        }
    )
    save_state(task, state)
    return old, new


def _rework_result(
    task: AnalysisTask,
    branch: dict[str, Any],
) -> dict[str, Any]:
    findings_path = task.output_dir / "artifacts" / "review_findings.json"
    blocking = list(branch.get("blocking_findings", []))
    return {
        "status": "needs_rework",
        "branch": branch,
        "actions": [
            {
                "kind": "write_draft",
                "path": str(task.output_dir / "report_draft.json"),
                "reason": "reviewer 发现 blocking findings，需修改草案后重新审核",
                "review_findings": str(findings_path),
                "blocking_findings": blocking,
            }
        ],
        "attention": [
            f"reviewer 发现 {len(blocking)} 条 blocking findings；"
            f"查看 {findings_path} 并修改 report_draft.json"
        ],
        "blocking": [],
    }


def review_next(task: AnalysisTask, state: dict[str, Any]) -> dict[str, Any]:
    """推进 reviewer 门禁：needs_spawn / needs_rework / passed / blocked。"""
    draft = task.output_dir / "report_draft.json"
    policy = state.get("policies", {}).get(REVIEW_POLICY, {})
    if not policy.get("enabled", True):
        return {"status": "disabled", "actions": [], "attention": [], "blocking": []}
    if not _nonempty(draft):
        return {"status": "no_draft", "actions": [], "attention": [], "blocking": []}
    draft_mtime_ns = draft.stat().st_mtime_ns
    draft_sha = _sha256(draft)
    branch = _find_review_branch(state, draft_mtime_ns, draft_sha)
    if branch is not None:
        status = branch.get("status")
        if status == "passed":
            return {
                "status": "passed",
                "branch": branch,
                "actions": [],
                "attention": _attention_notices(branch),
                "blocking": [],
            }
        if status == "needs_rework":
            return _rework_result(task, branch)
        if status in {"failed", "exhausted"}:
            return {
                "status": "blocked",
                "branch": branch,
                "actions": [],
                "attention": [],
                "blocking": [
                    branch.get("failure_reason")
                    or f"review 分支 {branch.get('branch_id')} 未通过"
                ],
            }
        artifact = _review_artifact_path(task)
        artifact_stale = not _nonempty(artifact)
        if not artifact_stale and branch.get("previous_review_mtime_ns") is not None:
            artifact_stale = (
                artifact.stat().st_mtime_ns
                <= int(branch["previous_review_mtime_ns"])
                and _sha256(artifact) == branch.get("previous_review_sha256")
            )
        if artifact_stale:
            budget = _review_phase_budget(state)
            if budget["remaining_seconds"] < REVIEW_PHASE_MIN_SPAWN_SECONDS:
                return {
                    "status": "blocked",
                    "branch": branch,
                    "actions": [],
                    "attention": [],
                    "blocking": [_review_phase_blocking(budget)],
                }
            return {
                "status": "needs_spawn",
                "branch": branch,
                "actions": [_review_action(task, branch, budget=budget)],
                "attention": [],
                "blocking": [],
            }
        try:
            data = json.loads(artifact.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors = [f"无法读取或解析 review_findings.json：{exc}"]
        else:
            errors = validate_review_findings(data)
            if (
                not errors
                and isinstance(data, dict)
                and data.get("branch_id") is not None
                and str(data.get("branch_id")) != str(branch.get("branch_id"))
            ):
                errors.append(
                    f"review_findings.branch_id={data.get('branch_id')!r} "
                    f"与当前审核分支 {branch.get('branch_id')!r} 不匹配"
                )
        if errors:
            branch["status"] = "failed"
            branch["validation_errors"] = errors
            branch["failure_reason"] = (
                "review_findings.json 结构无效：" + "；".join(errors)
            )
            _write_json(_branch_dir(task, branch["branch_id"]) / "branch.json", branch)
            save_state(task, state)
            return {
                "status": "blocked",
                "branch": branch,
                "actions": [],
                "attention": [],
                "blocking": [branch["failure_reason"]],
            }
        findings = list(data.get("findings", []))
        blocking = [
            item for item in findings if item.get("severity") == "blocking"
        ]
        _, now_ns = _now()
        branch["reviewed_at"] = datetime.fromtimestamp(
            now_ns / 1_000_000_000, timezone.utc
        ).isoformat()
        branch["findings_count"] = len(findings)
        branch["blocking_findings"] = blocking
        branch["attention_findings"] = [
            item for item in findings if item.get("severity") == "attention"
        ]
        branch["status"] = "needs_rework" if blocking else "passed"
        findings_snapshot = (
            _branch_dir(task, str(branch["branch_id"])) / "review_findings.json"
        )
        try:
            findings_snapshot.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(artifact, findings_snapshot)
            branch["findings_snapshot"] = str(findings_snapshot)
        except OSError as exc:
            raise TaskError(f"保存 review findings 快照失败：{exc}") from exc
        budget = _review_phase_budget(state, now_ns=now_ns)
        if budget["elapsed_seconds"] > REVIEW_PHASE_MAX_SECONDS:
            branch["status"] = "failed"
            branch["failure_reason"] = _review_phase_blocking(budget)
            _write_json(_branch_dir(task, branch["branch_id"]) / "branch.json", branch)
            save_state(task, state)
            return {
                "status": "blocked",
                "branch": branch,
                "actions": [],
                "attention": [],
                "blocking": [branch["failure_reason"]],
            }
        _write_json(_branch_dir(task, branch["branch_id"]) / "branch.json", branch)
        save_state(task, state)
        if blocking:
            return _rework_result(task, branch)
        return {
            "status": "passed",
            "branch": branch,
            "actions": [],
            "attention": _attention_notices(branch),
            "blocking": [],
        }

    reviews = [
        item
        for item in state.get("branches", [])
        if isinstance(item, dict) and item.get("type") == "review"
    ]
    # 草案发生变化后，尚未被流程消费的旧 proposed 分支不再有效；
    # 不能让它一直占着唯一活跃分支或阻塞后续审核。
    superseded_changed = False
    for item in reviews:
        if (
            item.get("status") == "proposed"
            and item.get("draft_sha256") != draft_sha
        ):
            item["status"] = "superseded"
            item["superseded_at"] = _now()[0]
            item["superseded_reason"] = (
                "report_draft 在该 reviewer 产出被消费前发生变化"
            )
            _write_json(
                _branch_dir(task, str(item["branch_id"])) / "branch.json",
                item,
            )
            superseded_changed = True
    if superseded_changed:
        save_state(task, state)
    phase_budget = _review_phase_budget(state)
    if reviews and phase_budget["remaining_seconds"] < REVIEW_PHASE_MIN_SPAWN_SECONDS:
        return {
            "status": "blocked",
            "actions": [],
            "attention": [],
            "blocking": [_review_phase_blocking(phase_budget)],
        }
    max_reviews = int(policy.get("max_reviews", 4))
    if len(reviews) >= max_reviews:
        last_review = reviews[-1] if reviews else None
        auto_extensions = sum(
            1
            for record in _review_extension_records(state)
            if record.get("source") == "auto"
        )
        if (
            policy.get("auto_extend_after_pass", True)
            and auto_extensions < int(policy.get("max_auto_extensions", 2))
            and isinstance(last_review, dict)
            and last_review.get("status") in {"passed", "superseded"}
        ):
            _extend_review_budget(
                task,
                state,
                draft,
                reviews,
                source="auto",
                reason=(
                    "report_draft 在 reviewer 通过后发生变化，"
                    "自动追加一次审核"
                ),
            )
        else:
            command = (
                "python3 -m daisy_fault_localization review-extend --task "
                + shlex.quote(str(task.output_dir / "task.json"))
                + " --confirm"
            )
            return {
                "status": "exhausted",
                "actions": [],
                "attention": [],
                "blocking": [
                    f"report_draft 审核预算耗尽（已使用 {len(reviews)} 次）；"
                    f"如已人工确认需在当前草案上原地续审，请运行：{command}"
                ],
            }
    branch_id = _next_branch_id(state, "review")
    created_at, created_at_ns = _now()
    review_artifact = _review_artifact_path(task)
    previous_review_mtime_ns = (
        review_artifact.stat().st_mtime_ns
        if review_artifact.is_file()
        else None
    )
    previous_branch = reviews[-1] if reviews else None
    current_draft_data: dict[str, Any] | None = None
    try:
        loaded = json.loads(draft.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            current_draft_data = loaded
    except (OSError, json.JSONDecodeError):
        current_draft_data = None
    previous_data: dict[str, Any] | None = None
    previous_draft_snapshot: Path | None = None
    previous_findings_snapshot: Path | None = None
    if isinstance(previous_branch, dict):
        snapshot_value = previous_branch.get("draft_snapshot_path")
        if snapshot_value:
            candidate = Path(str(snapshot_value))
            if candidate.is_file():
                previous_draft_snapshot = candidate
                try:
                    loaded_previous = json.loads(
                        candidate.read_text(encoding="utf-8")
                    )
                    if isinstance(loaded_previous, dict):
                        previous_data = loaded_previous
                except (OSError, json.JSONDecodeError):
                    previous_data = None
        findings_value = previous_branch.get("findings_snapshot")
        if findings_value and Path(str(findings_value)).is_file():
            previous_findings_snapshot = Path(str(findings_value))
    branch_dir = _branch_dir(task, branch_id)
    branch_dir.mkdir(parents=True, exist_ok=True)
    draft_snapshot = branch_dir / "report_draft.json"
    try:
        shutil.copy2(draft, draft_snapshot)
    except OSError as exc:
        raise TaskError(f"保存 report_draft 审核快照失败：{exc}") from exc
    scope = (
        _review_scope(
            previous_data,
            current_draft_data or {},
            base_branch_id=(
                str(previous_branch.get("branch_id"))
                if isinstance(previous_branch, dict) else None
            ),
            base_draft_snapshot=previous_draft_snapshot,
            previous_findings_snapshot=previous_findings_snapshot,
        )
        if current_draft_data is not None
        else {
            "mode": "full",
            "reason": "当前 report_draft 无法解析，升级为全量审核",
        }
    )
    branch = {
        "branch_id": branch_id,
        "type": "review",
        "checkpoint": "report_draft",
        "status": "proposed",
        "created_at": created_at,
        "created_at_ns": created_at_ns,
        "draft_path": str(draft),
        "draft_mtime_ns": draft_mtime_ns,
        "draft_sha256": draft_sha,
        "draft_snapshot_path": str(draft_snapshot),
        "scope": scope,
        "base_branch_id": (
            str(previous_branch.get("branch_id"))
            if isinstance(previous_branch, dict) else None
        ),
        "previous_findings_snapshot": (
            str(previous_findings_snapshot)
            if previous_findings_snapshot is not None else None
        ),
        "artifact_path": str(review_artifact),
        "previous_review_mtime_ns": previous_review_mtime_ns,
        "previous_review_sha256": _sha256(review_artifact),
    }
    state.setdefault("branches", []).append(branch)
    _write_json(branch_dir / "branch.json", branch)
    save_state(task, state)
    phase_budget = _review_phase_budget(state)
    return {
        "status": "needs_spawn",
        "branch": branch,
        "actions": [_review_action(task, branch, budget=phase_budget)],
        "attention": [],
        "blocking": [],
    }


def extend_review_budget(
    task: AnalysisTask,
    *,
    confirm: bool = False,
) -> dict[str, Any]:
    """人工确认后在当前草案上追加一次 reviewer 审核。

    只增加 ``max_reviews`` 预算，不重建工作流状态、不删除历史分支或产物。
    """
    if not confirm:
        raise TaskError("review 扩容需要人工确认：请显式传入 --confirm")
    state = load_state(task)
    policy = state.setdefault("policies", {}).setdefault(REVIEW_POLICY, {})
    if not policy.get("enabled", True):
        raise TaskError("review 已禁用，无需扩容")
    draft = task.output_dir / "report_draft.json"
    if not _nonempty(draft):
        raise TaskError(f"report_draft.json 缺失或为空：{draft}")
    draft_mtime_ns = draft.stat().st_mtime_ns
    draft_sha = _sha256(draft)
    branch = _find_review_branch(state, draft_mtime_ns, draft_sha)
    max_reviews = int(policy.get("max_reviews", 4))
    if branch is not None:
        status = branch.get("status")
        if status == "passed":
            return {
                "status": "passed",
                "extended": False,
                "previous_max_reviews": max_reviews,
                "max_reviews": max_reviews,
                "branch": branch,
                "actions": [],
                "attention": [],
                "blocking": [],
            }
        if status == "needs_rework":
            result = _rework_result(task, branch)
            result["extended"] = False
            result["previous_max_reviews"] = max_reviews
            result["max_reviews"] = max_reviews
            return result
        if status in {"failed", "exhausted"}:
            message = (
                branch.get("failure_reason")
                or f"review 分支 {branch.get('branch_id')} 未通过"
            )
            return {
                "status": "blocked",
                "extended": False,
                "previous_max_reviews": max_reviews,
                "max_reviews": max_reviews,
                "branch": branch,
                "actions": [],
                "attention": [],
                "blocking": [message],
            }
    reviews = [
        item
        for item in state.get("branches", [])
        if isinstance(item, dict) and item.get("type") == "review"
    ]
    phase_budget = _review_phase_budget(state)
    if (
        branch is None
        and reviews
        and phase_budget["remaining_seconds"] < REVIEW_PHASE_MIN_SPAWN_SECONDS
    ):
        return {
            "status": "blocked",
            "extended": False,
            "previous_max_reviews": max_reviews,
            "max_reviews": max_reviews,
            "actions": [],
            "attention": [],
            "blocking": [_review_phase_blocking(phase_budget)],
        }
    old_max = max_reviews
    new_max = max_reviews
    if branch is None and len(reviews) >= max_reviews:
        old_max, new_max = _extend_review_budget(
            task,
            state,
            draft,
            reviews,
            source="manual",
            reason="人工确认后原地续审当前 report_draft",
        )
    result = review_next(task, state)
    result = dict(result)
    result["extended"] = new_max > old_max
    result["previous_max_reviews"] = old_max
    result["max_reviews"] = new_max
    return result


def review_gate(task: AnalysisTask, state: dict[str, Any]) -> list[str]:
    """finalize 门禁：只要存在 reviewer 分支，当前草案就必须有通过的审核。"""
    policy = state.get("policies", {}).get(REVIEW_POLICY, {})
    if not policy.get("enabled", True):
        return []
    reviews = [
        item
        for item in state.get("branches", [])
        if isinstance(item, dict) and item.get("type") == "review"
    ]
    if not reviews:
        # 兼容没有启用 reviewer 的旧任务/直接 finalize 调用。
        return []
    draft = task.output_dir / "report_draft.json"
    if not _nonempty(draft):
        return [f"report_draft.json 缺失或为空：{draft}"]
    branch = _find_review_branch(
        state, draft.stat().st_mtime_ns, _sha256(draft)
    )
    if branch and branch.get("status") == "passed":
        return []
    if branch and branch.get("status") == "needs_rework":
        return [
            f"report_draft 未通过当前 reviewer 审核：{_review_artifact_path(task)}"
        ]
    return [
        "report_draft 当前版本尚未通过 reviewer 审核；"
        "请运行 next 并按返回的 reviewer action 完成审核"
    ]


def _attention_notices(branch: dict[str, Any]) -> list[str]:
    notices: list[str] = []
    for item in branch.get("attention_findings", []):
        if not isinstance(item, dict):
            continue
        location = str(item.get("location") or "report_draft.json")
        notices.append(
            f"reviewer attention {item.get('id', '')} @ {location}: "
            f"{item.get('issue', '')}（建议：{item.get('required_action', '')}）"
        )
    return notices


def review_attention_notices(
    task: AnalysisTask,
    state: dict[str, Any],
) -> list[str]:
    """返回当前已通过草案上的 reviewer attention，供 finalize 记录并告知 root。"""
    draft = task.output_dir / "report_draft.json"
    if not _nonempty(draft):
        return []
    branch = _find_review_branch(state, draft.stat().st_mtime_ns, _sha256(draft))
    if branch is None or branch.get("status") != "passed":
        return []
    return _attention_notices(branch)


# ---------------------------------------------------------------------------
# hypothesis fan-out + independent verification + deterministic join
# ---------------------------------------------------------------------------


def _valid_evidence(value: Any, prefix: str) -> list[str]:
    if not isinstance(value, list):
        return [f"{prefix} 必须是数组"]
    errors: list[str] = []
    for index, item in enumerate(value):
        item_prefix = f"{prefix}[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{item_prefix} 必须是对象")
            continue
        artifact = item.get("artifact")
        finding = item.get("finding")
        if not isinstance(artifact, str) or not artifact.strip():
            errors.append(f"{item_prefix}.artifact 必须是非空字符串")
        if not isinstance(finding, str) or not finding.strip():
            errors.append(f"{item_prefix}.finding 必须是非空字符串")
    return errors


def _evidence_reference_exists(task: AnalysisTask, value: str) -> bool:
    raw = Path(value).expanduser()
    if raw.is_absolute():
        candidates = [raw]
    else:
        candidates = [
            task.output_dir / raw,
            task.output_dir / "artifacts" / raw,
            task.daisy_root / raw,
            task.logs_dir / raw,
        ]
    return any(path.is_file() for path in candidates)


def _evidence_reference_errors(
    task: AnalysisTask,
    data: Any,
    prefix: str,
) -> list[str]:
    if not isinstance(data, dict):
        return []
    evidence = data.get("evidence")
    if not isinstance(evidence, list):
        return []
    errors: list[str] = []
    for index, item in enumerate(evidence):
        if not isinstance(item, dict):
            continue
        artifact = item.get("artifact")
        if isinstance(artifact, str) and not _evidence_reference_exists(task, artifact):
            errors.append(
                f"{prefix}.evidence[{index}].artifact 无法解析到实际文件：{artifact}"
            )
    return errors


def validate_hypothesis(
    data: Any,
    *,
    expected_id: str | None = None,
) -> list[str]:
    if not isinstance(data, dict):
        return ["hypothesis 顶层必须是对象"]
    errors: list[str] = []
    hid = data.get("hypothesis_id")
    if not isinstance(hid, str) or not HYPOTHESIS_ID_RE.fullmatch(hid):
        errors.append("hypothesis.hypothesis_id 必须是合法非空 ID")
    elif expected_id and hid != expected_id:
        errors.append(
            f"hypothesis.hypothesis_id 应为 {expected_id}，实际为 {hid}"
        )
    if not isinstance(data.get("claim"), str) or not data["claim"].strip():
        errors.append("hypothesis.claim 必须是非空字符串")
    status = data.get("status")
    if status not in HYPOTHESIS_STATUSES:
        errors.append(
            f"hypothesis.status 必须是 {', '.join(HYPOTHESIS_STATUSES)}"
        )
    if data.get("confidence") not in CONFIDENCES:
        errors.append(f"hypothesis.confidence 必须是 {', '.join(CONFIDENCES)}")
    evidence = data.get("evidence")
    errors.extend(_valid_evidence(evidence, "hypothesis.evidence"))
    if isinstance(evidence, list) and status in {"supported", "refuted"} and not evidence:
        errors.append(
            f"hypothesis.status={status} 时 evidence 至少需要一条可核对证据"
        )
    checks = data.get("checks", [])
    if not isinstance(checks, list):
        errors.append("hypothesis.checks 必须是数组")
    else:
        for index, item in enumerate(checks):
            if not isinstance(item, dict):
                errors.append(f"hypothesis.checks[{index}] 必须是对象")
                continue
            if not isinstance(item.get("name"), str) or not item["name"].strip():
                errors.append(f"hypothesis.checks[{index}].name 必须是非空字符串")
            if not isinstance(item.get("result"), str):
                errors.append(f"hypothesis.checks[{index}].result 必须是字符串")
    unresolved = data.get("unresolved", [])
    if not isinstance(unresolved, list):
        errors.append("hypothesis.unresolved 必须是数组")
    return errors


def validate_verification(
    data: Any,
    *,
    expected_id: str | None = None,
) -> list[str]:
    if not isinstance(data, dict):
        return ["verification 顶层必须是对象"]
    errors: list[str] = []
    hid = data.get("hypothesis_id")
    if not isinstance(hid, str) or not HYPOTHESIS_ID_RE.fullmatch(hid):
        errors.append("verification.hypothesis_id 必须是合法非空 ID")
    elif expected_id and hid != expected_id:
        errors.append(
            f"verification.hypothesis_id 应为 {expected_id}，实际为 {hid}"
        )
    verdict = data.get("verdict")
    if verdict not in VERIFICATION_VERDICTS:
        errors.append(
            f"verification.verdict 必须是 {', '.join(VERIFICATION_VERDICTS)}"
        )
    if data.get("confidence") not in CONFIDENCES:
        errors.append(f"verification.confidence 必须是 {', '.join(CONFIDENCES)}")
    evidence = data.get("evidence")
    errors.extend(_valid_evidence(evidence, "verification.evidence"))
    if isinstance(evidence, list) and verdict in {"supported", "refuted"} and not evidence:
        errors.append(
            f"verification.verdict={verdict} 时 evidence 至少需要一条可核对证据"
        )
    if not isinstance(data.get("reason"), str) or not data["reason"].strip():
        errors.append("verification.reason 必须是非空字符串")
    unresolved = data.get("unresolved", [])
    if not isinstance(unresolved, list):
        errors.append("verification.unresolved 必须是数组")
    return errors


def _has_code_explore_gate(state: dict[str, Any], mtime_ns: int) -> bool:
    for item in reversed(state.get("checks", [])):
        if not isinstance(item, dict):
            continue
        roles = set(item.get("checked_roles", []))
        if not {"kb", "code-explore"} <= roles:
            continue
        if not (roles & {"log", "log-key-facts"}):
            continue
        if item.get("status") not in {"ok", "partial"}:
            continue
        if item.get("status") == "partial" and not item.get("allow_partial"):
            continue
        checked_at_ns = item.get("checked_at_ns")
        if isinstance(checked_at_ns, int) and checked_at_ns >= mtime_ns:
            return True
    return False


def _hypothesis_dir(task: AnalysisTask, branch: dict[str, Any], hid: str) -> Path:
    return Path(branch["branch_dir"]) / "hypotheses" / hid


def propose_hypothesis_branch(
    task: AnalysisTask,
    plan_path: Path | str,
) -> dict[str, Any]:
    """root 提交受控 branch_plan.json；控制器校验后创建分支。"""
    path = Path(plan_path).expanduser().resolve()
    plan = _read_json(path, "branch plan")
    if not isinstance(plan, dict):
        raise TaskError("branch plan 顶层必须是对象")
    plan_type = plan.get("type", "hypothesis")
    if plan_type != "hypothesis":
        raise TaskError(f"当前只支持 hypothesis 分支类型：{plan_type!r}")
    checkpoint = plan.get("checkpoint", "component")
    if checkpoint not in {"component", "component_decision"}:
        raise TaskError(
            "hypothesis 分支只能放在 component 决策点："
            f"checkpoint={checkpoint!r}"
        )
    state = load_state(task)
    if state.get("component") is not None:
        raise TaskError("component 已确定，不再接受新的多假设分支")
    structured_path = task.output_dir / "artifacts" / CODE_EXPLORE_ARTIFACT
    if not structured_path.is_file():
        raise TaskError("code_explore.json 不存在，不能创建多假设分支")
    try:
        structured = json.loads(structured_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TaskError(f"无法读取 code_explore.json：{exc}") from exc
    errors = validate_code_explore(structured)
    if errors:
        raise TaskError("code_explore.json 无效，不能创建多假设分支：" + "；".join(errors))
    if not _has_code_explore_gate(state, structured_path.stat().st_mtime_ns):
        raise TaskError(
            "code-explore 阶段尚未通过 validate 门禁，不能创建多假设分支"
        )
    for branch in state.get("branches", []):
        if (
            isinstance(branch, dict)
            and branch.get("type") == "hypothesis"
            and branch.get("status") not in TERMINAL_BRANCH_STATUSES
        ):
            raise TaskError(
                f"已有活跃 hypothesis 分支：{branch.get('branch_id')}"
            )
    policy = state.get("policies", {}).get(HYPOTHESIS_POLICY, {})
    hypothesis_branches = [
        branch
        for branch in state.get("branches", [])
        if isinstance(branch, dict) and branch.get("type") == "hypothesis"
    ]
    max_branches = int(policy.get("max_branches", 2))
    if len(hypothesis_branches) >= max_branches:
        raise TaskError(
            f"hypothesis 分支数已达预算上限 {max_branches}；"
            "请使用已有结果或人工确认"
        )
    hypotheses = plan.get("hypotheses")
    max_hypotheses = int(policy.get("max_hypotheses", 3))
    if not isinstance(hypotheses, list) or not (2 <= len(hypotheses) <= max_hypotheses):
        raise TaskError(
            f"hypotheses 必须是 2..{max_hypotheses} 个对象的数组"
        )
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(hypotheses):
        if not isinstance(item, dict):
            raise TaskError(f"hypotheses[{index}] 必须是对象")
        hid = item.get("id")
        if not isinstance(hid, str) or not HYPOTHESIS_ID_RE.fullmatch(hid):
            raise TaskError(f"hypotheses[{index}].id 不合法")
        if hid in seen:
            raise TaskError(f"hypotheses id 重复：{hid}")
        seen.add(hid)
        claim = item.get("claim")
        if not isinstance(claim, str) or not claim.strip():
            raise TaskError(f"hypotheses[{index}].claim 不能为空")
        focus = item.get("focus", "")
        if not isinstance(focus, str):
            raise TaskError(f"hypotheses[{index}].focus 必须是字符串")
        component = item.get("component")
        if component is not None:
            from .report_validation import ALLOWED_COMPONENTS

            if component not in ALLOWED_COMPONENTS:
                raise TaskError(
                    f"hypotheses[{index}].component 未知：{component!r}"
                )
        normalized.append(
            {
                "id": hid,
                "claim": claim.strip(),
                "focus": focus.strip(),
                "component": component,
            }
        )
    max_agents = plan.get("max_agents", len(normalized) * 2)
    if not isinstance(max_agents, int) or isinstance(max_agents, bool):
        raise TaskError("max_agents 必须是整数")
    if max_agents < len(normalized) * 2:
        raise TaskError(
            f"max_agents={max_agents} 不足以完成 {len(normalized)} 个假设的"
            "取证+独立验证（需要至少 2*len(hypotheses)）"
        )
    max_agents_limit = int(policy.get("max_agents", 8))
    if max_agents > max_agents_limit:
        raise TaskError(f"max_agents 超过预算上限 {max_agents_limit}")
    max_seconds = plan.get("max_seconds", 1800)
    if (
        not isinstance(max_seconds, int)
        or isinstance(max_seconds, bool)
        or not (60 <= max_seconds <= 7200)
    ):
        raise TaskError("max_seconds 必须是 60..7200 的整数")
    question = plan.get("question", "")
    if not isinstance(question, str) or not question.strip():
        raise TaskError("question 不能为空")
    on_fail = plan.get("on_fail", "attention")
    if on_fail not in {"attention", "blocking"}:
        raise TaskError("on_fail 只能是 attention 或 blocking")
    success_criteria = plan.get("success_criteria", "")
    if not isinstance(success_criteria, str):
        raise TaskError("success_criteria 必须是字符串")

    branch_id = _next_branch_id(state, "hyp")
    branch_dir = _branch_dir(task, branch_id)
    branch_dir.mkdir(parents=True, exist_ok=True)
    plan_path = branch_dir / "branch_plan.json"
    _write_json(
        plan_path,
        {
            "branch_id": branch_id,
            "type": "hypothesis",
            "checkpoint": checkpoint,
            "question": question.strip(),
            "success_criteria": success_criteria,
            "on_fail": on_fail,
            "max_agents": max_agents,
            "max_seconds": max_seconds,
            "hypotheses": normalized,
        },
    )
    created_at, created_at_ns = _now()
    entries: list[dict[str, Any]] = []
    for item in normalized:
        hid = item["id"]
        hyp_dir = _hypothesis_dir(task, {"branch_dir": str(branch_dir)}, hid)
        hyp_dir.mkdir(parents=True, exist_ok=True)
        hyp_path = hyp_dir / "hypothesis.json"
        ver_path = hyp_dir / "verification.json"
        hyp_prompt = branch_dir / "prompts" / f"{hid}.md"
        ver_prompt = branch_dir / "prompts" / f"verify-{hid}.md"
        hyp_prompt.parent.mkdir(parents=True, exist_ok=True)
        hyp_prompt.write_text(
            render_hypothesis_prompt(
                task,
                branch_id=branch_id,
                hypothesis=item,
                plan_path=plan_path,
                output_path=hyp_path,
            ),
            encoding="utf-8",
        )
        ver_prompt.write_text(
            render_verifier_prompt(
                task,
                branch_id=branch_id,
                hypothesis=item,
                hypothesis_path=hyp_path,
                output_path=ver_path,
            ),
            encoding="utf-8",
        )
        entries.append(
            {
                **item,
                "hypothesis_path": str(hyp_path),
                "verification_path": str(ver_path),
                "prompt_path": str(hyp_prompt),
                "verifier_prompt_path": str(ver_prompt),
                "hypothesis_attempts": 0,
                "verification_attempts": 0,
            }
        )
    branch: dict[str, Any] = {
        "branch_id": branch_id,
        "type": "hypothesis",
        "checkpoint": checkpoint,
        "status": "proposed",
        "created_at": created_at,
        "created_at_ns": created_at_ns,
        "question": question.strip(),
        "success_criteria": success_criteria,
        "on_fail": on_fail,
        "max_agents": max_agents,
        "max_seconds": max_seconds,
        "deadline_at_ns": created_at_ns + max_seconds * 1_000_000_000,
        "plan_path": str(plan_path),
        "branch_dir": str(branch_dir),
        "hypotheses": entries,
        "result": None,
    }
    state.setdefault("branches", []).append(branch)
    _write_json(branch_dir / "branch.json", branch)
    save_state(task, state)
    return branch


def active_hypothesis_branch(state: dict[str, Any]) -> dict[str, Any] | None:
    for branch in reversed(state.get("branches", [])):
        if (
            isinstance(branch, dict)
            and branch.get("type") == "hypothesis"
            and branch.get("status") not in TERMINAL_BRANCH_STATUSES
        ):
            return branch
    return None


def _dynamic_action(
    task: AnalysisTask,
    branch: dict[str, Any],
    role: str,
    *,
    agent_name: str,
    prompt_path: Path,
    artifact_path: Path,
    hypothesis_id: str,
    reason: str,
    **extra: Any,
) -> dict[str, Any]:
    spec = dynamic_role_spec(role)
    action: dict[str, Any] = {
        "kind": "spawn",
        "role": role,
        "stage": "branch",
        "preset": spec["preset"],
        "agent_name": agent_name,
        "name": agent_name,
        "prompt_path": str(prompt_path),
        "max_steps": spec["max_steps"],
        "max_seconds": spec["max_seconds"],
        "artifact": str(artifact_path),
        "artifact_path": str(artifact_path),
        "branch_id": branch["branch_id"],
        "hypothesis_id": hypothesis_id,
        "reason": reason,
    }
    action.update(extra)
    return action


def _load_with_validator(
    path: Path,
    validator: Any,
    *,
    expected_id: str,
) -> tuple[Any | None, list[str]]:
    if not _nonempty(path):
        return None, [f"产物缺失或为空：{path}"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, [f"无法读取或解析 JSON：{exc}"]
    return data, validator(data, expected_id=expected_id)


def _fail_branch(
    task: AnalysisTask,
    state: dict[str, Any],
    branch: dict[str, Any],
    reason: str,
) -> dict[str, Any]:
    branch["status"] = "failed"
    branch["failure_reason"] = reason
    _write_json(_branch_dir(task, branch["branch_id"]) / "branch.json", branch)
    save_state(task, state)
    return {
        "status": "failed",
        "branch": branch,
        "actions": [],
        "attention": [],
        "blocking": [reason],
    }


def join_hypothesis_branch(
    task: AnalysisTask,
    state: dict[str, Any],
    branch: dict[str, Any],
) -> dict[str, Any]:
    """确定性合并：只有 hypothesis 与 verifier 都支持才算支持。"""
    supported: list[str] = []
    statuses: dict[str, str] = {}
    verdicts: dict[str, str] = {}
    conflicts: list[str] = []
    inconclusive = False
    for item in branch.get("hypotheses", []):
        hid = str(item["id"])
        hyp_path = Path(item["hypothesis_path"])
        ver_path = Path(item["verification_path"])
        hyp_data = _read_json(hyp_path, f"hypothesis {hid}")
        ver_data = _read_json(ver_path, f"verification {hid}")
        hyp_status = str(hyp_data.get("status"))
        verdict = str(ver_data.get("verdict"))
        statuses[hid] = hyp_status
        verdicts[hid] = verdict
        if hyp_status == "supported" and verdict == "supported":
            supported.append(hid)
        else:
            if hyp_status != verdict:
                conflicts.append(f"{hid}: hypothesis={hyp_status}, verification={verdict}")
            if hyp_status == "inconclusive" or verdict == "inconclusive":
                inconclusive = True
    if len(supported) == 1:
        decision = "resolved"
        recommended: str | None = supported[0]
    elif len(supported) > 1:
        decision = "ambiguous"
        recommended = None
    elif inconclusive:
        decision = "unresolved"
        recommended = None
    else:
        decision = "refuted"
        recommended = None
    recommended_component: str | None = None
    if recommended is not None:
        for item in branch.get("hypotheses", []):
            if item.get("id") == recommended:
                component = item.get("component")
                recommended_component = component if isinstance(component, str) else None
                break
    result = {
        "schema_version": "1.0",
        "branch_id": branch["branch_id"],
        "decision": decision,
        "recommended_hypothesis": recommended,
        "recommended_component": recommended_component,
        "supported_hypotheses": supported,
        "hypothesis_statuses": statuses,
        "verification_verdicts": verdicts,
        "conflicts": conflicts,
        "rationale": (
            "仅当 hypothesis.status 与 verification.verdict 同时为 supported 时计为支持；"
            "唯一支持者收敛，多个支持者标为 ambiguous，无支持且存在 inconclusive 标为 unresolved，"
            "其余标为 refuted。"
        ),
    }
    _write_json(
        _branch_dir(task, branch["branch_id"]) / "branch_result.json",
        result,
    )
    return result


def branch_next(
    task: AnalysisTask,
    state: dict[str, Any],
    branch: dict[str, Any],
) -> dict[str, Any]:
    """推进 hypothesis 分支：取证 worker → verifier → 确定性 join。"""
    branch_dir = Path(branch["branch_dir"])
    actions: list[dict[str, Any]] = []
    hypotheses = branch.get("hypotheses", [])
    if not isinstance(hypotheses, list) or not hypotheses:
        return _fail_branch(task, state, branch, "hypothesis 分支没有假设")
    deadline = branch.get("deadline_at_ns")
    if isinstance(deadline, int) and time.time_ns() > deadline:
        return _fail_branch(task, state, branch, "hypothesis 分支超出时间预算")

    for item in hypotheses:
        hid = str(item["id"])
        hyp_path = Path(item["hypothesis_path"])
        _, errors = _load_with_validator(
            hyp_path,
            validate_hypothesis,
            expected_id=hid,
        )
        if not errors:
            errors = _evidence_reference_errors(
                task, json.loads(hyp_path.read_text(encoding="utf-8")), "hypothesis"
            )
        if not hyp_path.is_file() or not hyp_path.stat().st_size:
            if int(item.get("hypothesis_attempts", 0)) < 1:
                item["hypothesis_attempts"] = 1
            actions.append(
                _dynamic_action(
                    task,
                    branch,
                    "hypothesis",
                    agent_name=f"hypothesis-{branch['branch_id']}-{hid}",
                    prompt_path=Path(item["prompt_path"]),
                    artifact_path=hyp_path,
                    hypothesis_id=hid,
                    reason=f"对假设 {hid} 独立取证",
                )
            )
            continue
        if errors:
            if int(item.get("hypothesis_attempts", 0)) < 2:
                item["hypothesis_attempts"] = 2
                actions.append(
                    _dynamic_action(
                        task,
                        branch,
                        "hypothesis",
                        agent_name=f"hypothesis-{branch['branch_id']}-{hid}",
                        prompt_path=Path(item["prompt_path"]),
                        artifact_path=hyp_path,
                        hypothesis_id=hid,
                        reason=f"假设 {hid} 产物结构无效，修复后重试",
                        retry=True,
                        structured_errors=errors,
                    )
                )
            else:
                return _fail_branch(
                    task,
                    state,
                    branch,
                    f"假设 {hid} 产物连续无效：" + "；".join(errors),
                )
    if actions:
        branch["status"] = "running_hypotheses"
        _write_json(branch_dir / "branch.json", branch)
        save_state(task, state)
        return {
            "status": "actions",
            "branch": branch,
            "actions": actions,
            "attention": [],
            "blocking": [],
        }

    for item in hypotheses:
        hid = str(item["id"])
        ver_path = Path(item["verification_path"])
        _, errors = _load_with_validator(
            ver_path,
            validate_verification,
            expected_id=hid,
        )
        if not errors:
            errors = _evidence_reference_errors(
                task, json.loads(ver_path.read_text(encoding="utf-8")), "verification"
            )
        if not ver_path.is_file() or not ver_path.stat().st_size:
            if int(item.get("verification_attempts", 0)) < 1:
                item["verification_attempts"] = 1
            actions.append(
                _dynamic_action(
                    task,
                    branch,
                    "verifier",
                    agent_name=f"verifier-{branch['branch_id']}-{hid}",
                    prompt_path=Path(item["verifier_prompt_path"]),
                    artifact_path=ver_path,
                    hypothesis_id=hid,
                    reason=f"独立验证假设 {hid}",
                )
            )
            continue
        if errors:
            if int(item.get("verification_attempts", 0)) < 2:
                item["verification_attempts"] = 2
                actions.append(
                    _dynamic_action(
                        task,
                        branch,
                        "verifier",
                        agent_name=f"verifier-{branch['branch_id']}-{hid}",
                        prompt_path=Path(item["verifier_prompt_path"]),
                        artifact_path=ver_path,
                        hypothesis_id=hid,
                        reason=f"验证 {hid} 产物结构无效，修复后重试",
                        retry=True,
                        structured_errors=errors,
                    )
                )
            else:
                return _fail_branch(
                    task,
                    state,
                    branch,
                    f"验证 {hid} 产物连续无效：" + "；".join(errors),
                )
    if actions:
        branch["status"] = "running_verification"
        _write_json(branch_dir / "branch.json", branch)
        save_state(task, state)
        return {
            "status": "actions",
            "branch": branch,
            "actions": actions,
            "attention": [],
            "blocking": [],
        }

    result = join_hypothesis_branch(task, state, branch)
    branch["result"] = result
    branch["status"] = "joined"
    _, joined_ns = _now()
    branch["joined_at"] = datetime.fromtimestamp(
        joined_ns / 1_000_000_000, timezone.utc
    ).isoformat()
    _write_json(branch_dir / "branch.json", branch)
    save_state(task, state)
    if result["decision"] != "resolved" and branch.get("on_fail") == "blocking":
        branch["status"] = "failed"
        branch["failure_reason"] = (
            f"多假设分支未能收敛：decision={result['decision']}"
        )
        _write_json(branch_dir / "branch.json", branch)
        save_state(task, state)
        return {
            "status": "failed",
            "branch": branch,
            "actions": [],
            "attention": [],
            "blocking": [branch["failure_reason"]],
        }
    attention = [branch_join_attention(branch)]
    return {
        "status": "joined",
        "branch": branch,
        "actions": [],
        "attention": attention,
        "blocking": [],
    }


def branch_join_attention(branch: dict[str, Any]) -> str:
    result = branch.get("result")
    if not isinstance(result, dict):
        return f"多假设分支 {branch.get('branch_id')} 已完成合并"
    decision = result.get("decision")
    branch_id = branch.get("branch_id")
    if decision == "resolved":
        return (
            f"多假设分支 {branch_id} 收敛到 "
            f"{result.get('recommended_hypothesis')}；"
            f"建议组件={result.get('recommended_component')}"
        )
    if decision == "ambiguous":
        return (
            f"多假设分支 {branch_id} 有多个 supported 假设："
            f"{', '.join(result.get('supported_hypotheses', []))}；需 root 判断"
        )
    return (
        f"多假设分支 {branch_id} 未收敛：decision={decision}；"
        "请结合产物谨慎判定组件"
    )
