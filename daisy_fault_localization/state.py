"""daisy 工作流的单一持久化状态。

worker 状态事件、全部校验历史、阶段门禁和最终定稿摘要都只保存在
`artifacts/workflow_state.json`，避免多份状态文件各自漂移。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .tasks import AnalysisTask, TaskError


WORKFLOW_STATE_FILE = "workflow_state.json"
WORKFLOW_STATE_VERSION = 3
LEGACY_WORKER_STATE_FILE = "worker_state.json"
LEGACY_CHECK_HISTORY_FILE = "artifact_check_history.json"


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8")
    temp.replace(path)


def state_path(task: AnalysisTask) -> Path:
    return task.output_dir / "artifacts" / WORKFLOW_STATE_FILE


def initial_state(issue_id: str | None = None) -> dict[str, Any]:
    return {
        "version": WORKFLOW_STATE_VERSION,
        "issue_id": issue_id,
        "workers": {},
        "checks": [],
        "branches": [],
        "policies": {
            "retry": {"max_retries": 1},
            "review": {
                "enabled": True,
                "max_reviews": 4,
                "auto_extend_after_pass": True,
                "max_auto_extensions": 2,
            },
            "hypothesis": {
                "max_hypotheses": 3,
                "max_agents": 8,
                "max_branches": 2,
            },
        },
        "branch_seq": 0,
        "review_extensions": [],
        "component": None,
        "allow_partial": False,
        "validation_cache": {},
        "finalize": None,
    }


def _read_json(path: Path, label: str) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TaskError(f"无法读取 {label}：{path}：{exc}") from exc


def _migrate_legacy(task: AnalysisTask) -> dict[str, Any]:
    state = initial_state(task.issue_id)
    artifacts = task.output_dir / "artifacts"
    worker_path = artifacts / LEGACY_WORKER_STATE_FILE
    if worker_path.is_file():
        data = _read_json(worker_path, LEGACY_WORKER_STATE_FILE)
        if not isinstance(data, dict) or not isinstance(data.get("workers"), dict):
            raise TaskError(f"{LEGACY_WORKER_STATE_FILE} 结构无效：{worker_path}")
        state["workers"] = data["workers"]
    history_path = artifacts / LEGACY_CHECK_HISTORY_FILE
    if history_path.is_file():
        data = _read_json(history_path, LEGACY_CHECK_HISTORY_FILE)
        if not isinstance(data, dict) or not isinstance(data.get("checks"), list):
            raise TaskError(
                f"{LEGACY_CHECK_HISTORY_FILE} 结构无效：{history_path}"
            )
        checks = []
        for item in data["checks"]:
            if isinstance(item, dict):
                record = dict(item)
                record.setdefault("kind", "artifact")
                checks.append(record)
        state["checks"] = checks
    return state


def _normalize_state(task: AnalysisTask, data: Any, path: Path) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise TaskError(f"{WORKFLOW_STATE_FILE} 结构无效：{path}")
    state = initial_state(task.issue_id)
    state.update(data)
    if not isinstance(state.get("workers"), dict):
        raise TaskError(f"{WORKFLOW_STATE_FILE}.workers 结构无效：{path}")
    if not isinstance(state.get("checks"), list):
        raise TaskError(f"{WORKFLOW_STATE_FILE}.checks 结构无效：{path}")
    if not isinstance(state.get("validation_cache"), dict):
        state["validation_cache"] = {}
    branches = state.get("branches")
    if branches is None:
        state["branches"] = []
    elif not isinstance(branches, list):
        raise TaskError(f"{WORKFLOW_STATE_FILE}.branches 结构无效：{path}")
    else:
        state["branches"] = [item for item in branches if isinstance(item, dict)]
    policies = state.get("policies")
    if not isinstance(policies, dict):
        policies = {}
    defaults = initial_state(task.issue_id)["policies"]
    for name, default in defaults.items():
        current = policies.get(name)
        policies[name] = (
            {**default, **current}
            if isinstance(current, dict)
            else dict(default)
        )
    state["policies"] = policies
    if not isinstance(state.get("branch_seq"), int):
        state["branch_seq"] = 0
    numeric_suffixes = []
    for item in state.get("branches", []):
        branch_id = item.get("branch_id")
        if isinstance(branch_id, str) and "-" in branch_id:
            suffix = branch_id.rsplit("-", 1)[-1]
            if suffix.isdigit():
                numeric_suffixes.append(int(suffix))
    state["branch_seq"] = max(
        [state["branch_seq"], len(state.get("branches", [])), *numeric_suffixes]
    )
    if not isinstance(state.get("review_extensions"), list):
        state["review_extensions"] = []
    state.setdefault("component", None)
    state.setdefault("allow_partial", False)
    state.setdefault("finalize", None)
    state.setdefault("issue_id", task.issue_id)
    state["version"] = WORKFLOW_STATE_VERSION
    return state


def load_state(task: AnalysisTask) -> dict[str, Any]:
    """读取唯一状态文件；不存在时从旧文件迁移，损坏时显式报错。"""
    path = state_path(task)
    if path.is_file():
        return _normalize_state(task, _read_json(path, WORKFLOW_STATE_FILE), path)
    return _migrate_legacy(task)


def save_state(task: AnalysisTask, state: dict[str, Any]) -> None:
    _write_text(
        state_path(task),
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
    )


def init_state(task: AnalysisTask) -> dict[str, Any]:
    """prepare 时创建初始状态；已存在则保留，不覆盖历史。"""
    path = state_path(task)
    if path.is_file():
        return load_state(task)
    state = initial_state(task.issue_id)
    save_state(task, state)
    return state


def append_check(task: AnalysisTask, record: dict[str, Any]) -> None:
    state = load_state(task)
    state.setdefault("checks", []).append(record)
    save_state(task, state)


def load_check_history(task: AnalysisTask) -> list[dict[str, Any]]:
    return list(load_state(task).get("checks", []))


def load_worker_state(task: AnalysisTask) -> dict[str, Any]:
    """兼容旧调用名：worker 状态现在是 workflow_state 的一部分。"""
    return load_state(task)


def save_worker_state(task: AnalysisTask, state: dict[str, Any]) -> None:
    save_state(task, state)
