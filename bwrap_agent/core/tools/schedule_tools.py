"""定时任务工具：schedule_create / schedule_list / schedule_view / schedule_edit。"""

from __future__ import annotations

import json
from typing import Any

from ..isolation.policy import Policy
from ... import config
from ...session import runlog


def _error(exc: Exception) -> str:
    return f"错误：{exc}"


def _validate_session_id(session: Any, session_id: str | None, target: str) -> str | None:
    if target != "session":
        return session_id
    current_id = getattr(session, "session_id", None) if session is not None else None
    if session_id is None:
        if not current_id:
            raise ValueError("当前会话没有 session_id；请显式提供 session_id 或改用 target=new")
        return current_id
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("session_id 不能为空")
    clean = session_id.strip()
    if clean != current_id and runlog.find_session(config.LOG_DIR, clean) is None:
        raise ValueError(f"找不到会话 {clean}（可用当前会话或 target=new）")
    return clean


def schedule_create(
    policy: Policy,
    scheduler,
    session,
    title: str,
    prompt: str,
    schedule: dict,
    target: str = "session",
    session_id: str | None = None,
    runner: str = "fault_fix",
    task_mode: str = "fix",
    max_steps: int | None = None,
    max_rounds: int = 3,
) -> str:
    """创建一个定时任务；默认在当前会话空闲时投递提醒。"""
    try:
        if target == "session":
            session_id = _validate_session_id(session, session_id, target)
        elif session_id is not None:
            raise ValueError(f"target={target} 不能提供 session_id")
        task = scheduler.create(
            title=title,
            prompt=prompt,
            schedule=schedule,
            target=target,
            session_id=session_id,
            runner=runner,
            task_mode=task_mode,
            max_steps=config.MAX_STEPS if max_steps is None else max_steps,
            max_rounds=max_rounds,
        )
    except ValueError as exc:
        return _error(exc)
    return json.dumps({"task": task}, ensure_ascii=False)


def _task_summary(task: dict) -> dict:
    return {
        key: task.get(key)
        for key in (
            "schedule_id",
            "title",
            "enabled",
            "target",
            "session_id",
            "runner",
            "task_mode",
            "max_steps",
            "max_rounds",
            "schedule",
            "next_run_at",
            "last_run_at",
            "last_status",
            "last_error",
            "last_session_id",
            "run_count",
        )
    }


def schedule_list(policy: Policy, scheduler) -> str:
    """列出全部定时任务（不含 prompt 全文）。"""
    try:
        tasks = scheduler.list_tasks()
    except ValueError as exc:
        return _error(exc)
    return json.dumps(
        {"tasks": [_task_summary(task) for task in tasks], "count": len(tasks)},
        ensure_ascii=False,
    )


def schedule_view(policy: Policy, scheduler, schedule_id: str) -> str:
    """查看一个定时任务的完整定义与最近历史。"""
    try:
        task = scheduler.get(schedule_id)
    except ValueError as exc:
        return _error(exc)
    if task is None:
        return f"错误：没有这个 schedule_id：{schedule_id}"
    try:
        history = [
            entry
            for entry in scheduler.history(limit=50)
            if entry.get("schedule_id") == schedule_id
        ][-10:]
    except Exception:
        history = []
    return json.dumps({"task": task, "history": history}, ensure_ascii=False)


def schedule_edit(
    policy: Policy,
    scheduler,
    session,
    schedule_id: str,
    expected_updated_at: str,
    title: str | None = None,
    prompt: str | None = None,
    schedule: dict | None = None,
    target: str | None = None,
    session_id: str | None = None,
    enabled: bool | None = None,
    runner: str | None = None,
    task_mode: str | None = None,
    max_steps: int | None = None,
    max_rounds: int | None = None,
) -> str:
    """修改一个定时任务（必须带最新的 expected_updated_at）。"""
    changes: dict[str, Any] = {}
    if title is not None:
        changes["title"] = title
    if prompt is not None:
        changes["prompt"] = prompt
    if schedule is not None:
        changes["schedule"] = schedule
    if target is not None:
        changes["target"] = target
    if session_id is not None:
        changes["session_id"] = session_id
    if enabled is not None:
        changes["enabled"] = enabled
    if runner is not None:
        changes["runner"] = runner
    if task_mode is not None:
        changes["task_mode"] = task_mode
    if max_steps is not None:
        changes["max_steps"] = max_steps
    if max_rounds is not None:
        changes["max_rounds"] = max_rounds
    if not changes:
        return (
            "错误：至少提供一个要修改的字段"
            "（title/prompt/schedule/target/session_id/enabled/"
            "runner/task_mode/max_steps/max_rounds）"
        )
    try:
        if "session_id" in changes:
            existing = scheduler.get(schedule_id)
            effective_target = changes.get("target") or (
                existing.get("target") if existing else "session")
            if effective_target == "session":
                changes["session_id"] = _validate_session_id(
                    session, changes["session_id"], "session")
        elif changes.get("target") == "session":
            existing = scheduler.get(schedule_id)
            if existing is not None and not existing.get("session_id"):
                if session is None or not getattr(session, "session_id", None):
                    return _error(ValueError("target=session 需要 session_id"))
                changes["session_id"] = session.session_id
        task = scheduler.update(
            schedule_id,
            expected_updated_at=expected_updated_at,
            **changes,
        )
    except ValueError as exc:
        return _error(exc)
    return json.dumps({"task": task}, ensure_ascii=False)
