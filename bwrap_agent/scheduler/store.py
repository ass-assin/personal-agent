"""定时任务持久化：tasks.json + 文件锁 + 历史账本。"""

from __future__ import annotations

import copy
import fcntl
import json
import os
import uuid
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

from .. import config
from ..task_modes import normalize_task_mode
from .timing import (
    ONE_SHOT,
    first_run_at,
    next_run_at,
    normalize_schedule,
    parse_dt,
    to_iso,
    utc_now,
)

_UNSET = object()
TARGETS = ("session", "new", "new_once")
RUNNERS = ("fault_fix", "agent")
DEFAULT_MAX_ROUNDS = 3
HISTORY_LIMIT = 200
HISTORY_DAYS = 30


def _now_dt(now: Any) -> Any:
    if now is None:
        return utc_now()
    return parse_dt(now)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        try:
            dir_fd = os.open(path.parent, os.O_DIRECTORY)
        except OSError:
            dir_fd = None
        if dir_fd is not None:
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _bump_updated_at(previous: str | None, now: Any) -> str:
    now_dt = _now_dt(now)
    if previous:
        prev_dt = parse_dt(previous)
        if now_dt <= prev_dt:
            now_dt = prev_dt + timedelta(microseconds=1)
    return to_iso(now_dt)


class SchedulerStore:
    """任务表的唯一入口；所有修改都在 flock 内完成。"""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root) if root is not None else Path(config.LOG_DIR) / "scheduler"
        self.tasks_path = self.root / "tasks.json"
        self.history_path = self.root / "history.jsonl"
        self.lock_path = self.root / "tasks.lock"

    @contextmanager
    def _locked(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def _read_tasks(self) -> list[dict]:
        if not self.tasks_path.is_file():
            return []
        try:
            raw = json.loads(self.tasks_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"{self.tasks_path} 不是合法 JSON：{exc}") from exc
        tasks = raw.get("tasks") if isinstance(raw, dict) else raw
        if not isinstance(tasks, list):
            raise ValueError(f"{self.tasks_path} 格式错误：tasks 必须是数组")
        return [task for task in tasks if isinstance(task, dict)]

    def _write_tasks(self, tasks: list[dict]) -> None:
        payload = {"version": 1, "tasks": tasks}
        _atomic_write_text(
            self.tasks_path,
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )

    @staticmethod
    def _normalize_target(target: str, session_id: str | None, schedule: dict) -> tuple[str, str | None]:
        if target not in TARGETS:
            raise ValueError("target 必须是 session / new / new_once")
        if target == "session":
            if not isinstance(session_id, str) or not session_id.strip():
                raise ValueError("target=session 需要 session_id")
            clean_id = session_id.strip()
        else:
            if session_id:
                raise ValueError(f"target={target} 不能提供 session_id")
            clean_id = None
        if target == "new_once" and schedule["kind"] not in ONE_SHOT:
            raise ValueError("target=new_once 只能配一次性计划（at/after）；循环计划请用 target=new")
        return target, clean_id

    @staticmethod
    def _validate_text(value: Any, field: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field} 不能为空")
        return value.strip() if field == "title" else value

    @staticmethod
    def _normalize_runner(value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("runner 必须是 fault_fix 或 agent")
        text = value.strip().lower().replace("-", "_")
        if text not in RUNNERS:
            raise ValueError("runner 必须是 fault_fix 或 agent")
        return text

    @staticmethod
    def _normalize_task_mode(value: Any) -> str:
        try:
            normalized = normalize_task_mode(value)
        except ValueError as exc:
            raise ValueError(f"task_mode 非法：{exc}") from exc
        return normalized or "generic"

    @staticmethod
    def _validate_int(value: Any, field: str, minimum: int) -> int:
        if (
            not isinstance(value, int)
            or isinstance(value, bool)
            or value < minimum
        ):
            qualifier = "正整数" if minimum == 1 else "非负整数"
            raise ValueError(f"{field} 必须是{qualifier}")
        return value

    def list_tasks(self) -> list[dict]:
        with self._locked():
            return copy.deepcopy(self._read_tasks())

    def get(self, schedule_id: str) -> dict | None:
        with self._locked():
            for task in self._read_tasks():
                if task.get("schedule_id") == schedule_id:
                    return copy.deepcopy(task)
        return None

    def create(
        self,
        *,
        title: str,
        prompt: str,
        schedule: Any,
        target: str = "session",
        session_id: str | None = None,
        enabled: bool = True,
        runner: str = "fault_fix",
        task_mode: str = "fix",
        max_steps: int = config.MAX_STEPS,
        max_rounds: int = DEFAULT_MAX_ROUNDS,
        now: Any = None,
    ) -> dict:
        title = self._validate_text(title, "title")
        prompt = self._validate_text(prompt, "prompt")
        now_dt = _now_dt(now)
        normalized = normalize_schedule(schedule, now=now_dt, require_future=True)
        target, session_id = self._normalize_target(target, session_id, normalized)
        runner = self._normalize_runner(runner)
        task_mode = self._normalize_task_mode(task_mode)
        max_steps = self._validate_int(max_steps, "max_steps", 0)
        max_rounds = self._validate_int(max_rounds, "max_rounds", 1)
        with self._locked():
            tasks = self._read_tasks()
            existing_ids = {task.get("schedule_id") for task in tasks}
            schedule_id = uuid.uuid4().hex[:12]
            while schedule_id in existing_ids:
                schedule_id = uuid.uuid4().hex[:12]
            stamp = to_iso(now_dt)
            created = parse_dt(stamp)
            task = {
                "schedule_id": schedule_id,
                "title": title,
                "prompt": prompt,
                "target": target,
                "session_id": session_id,
                "runner": runner,
                "task_mode": task_mode,
                "max_steps": max_steps,
                "max_rounds": max_rounds,
                "schedule": normalized,
                "enabled": bool(enabled),
                "created_at": stamp,
                "updated_at": stamp,
                "next_run_at": first_run_at(normalized, created_at=created, now=now_dt)
                if enabled
                else None,
                "last_run_at": None,
                "last_status": "",
                "last_error": "",
                "last_session_id": None,
                "run_count": 0,
            }
            tasks.append(task)
            self._write_tasks(tasks)
            return copy.deepcopy(task)

    def update(
        self,
        schedule_id: str,
        *,
        expected_updated_at: str | None = None,
        title: Any = _UNSET,
        prompt: Any = _UNSET,
        schedule: Any = _UNSET,
        target: Any = _UNSET,
        session_id: Any = _UNSET,
        enabled: Any = _UNSET,
        runner: Any = _UNSET,
        task_mode: Any = _UNSET,
        max_steps: Any = _UNSET,
        max_rounds: Any = _UNSET,
        now: Any = None,
    ) -> dict:
        now_dt = _now_dt(now)
        with self._locked():
            tasks = self._read_tasks()
            index = None
            for i, task in enumerate(tasks):
                if task.get("schedule_id") == schedule_id:
                    index = i
                    break
            if index is None:
                raise ValueError(f"没有这个 schedule_id：{schedule_id}")
            task = tasks[index]
            if expected_updated_at is not None and expected_updated_at != task.get("updated_at"):
                raise ValueError(
                    f"任务已被修改（expected_updated_at 过期）；最新 updated_at={task.get('updated_at')}，"
                    "请先 schedule_view 再重试"
                )
            schedule_changed = schedule is not _UNSET
            if schedule_changed:
                new_schedule = normalize_schedule(schedule, now=now_dt, require_future=True)
            else:
                new_schedule = task.get("schedule")
            if target is _UNSET:
                new_target = task.get("target", "session")
                if session_id is _UNSET:
                    new_session_id = task.get("session_id")
                else:
                    new_session_id = session_id
            else:
                new_target = target
                if session_id is _UNSET and new_target != "session":
                    new_session_id = None
                elif session_id is _UNSET:
                    new_session_id = task.get("session_id")
                else:
                    new_session_id = session_id
            new_target, new_session_id = self._normalize_target(
                new_target, new_session_id, new_schedule
            )
            new_enabled = bool(task.get("enabled")) if enabled is _UNSET else bool(enabled)
            if runner is not _UNSET:
                task["runner"] = self._normalize_runner(runner)
            if task_mode is not _UNSET:
                task["task_mode"] = self._normalize_task_mode(task_mode)
            if max_steps is not _UNSET:
                task["max_steps"] = self._validate_int(max_steps, "max_steps", 0)
            if max_rounds is not _UNSET:
                task["max_rounds"] = self._validate_int(max_rounds, "max_rounds", 1)
            if title is not _UNSET:
                task["title"] = self._validate_text(title, "title")
            if prompt is not _UNSET:
                task["prompt"] = self._validate_text(prompt, "prompt")
            task["schedule"] = new_schedule
            task["target"] = new_target
            task["session_id"] = new_session_id
            was_enabled = bool(task.get("enabled"))
            task["enabled"] = new_enabled
            if not new_enabled:
                task["next_run_at"] = None
            elif schedule_changed or not was_enabled or not task.get("next_run_at"):
                task["next_run_at"] = first_run_at(
                    new_schedule,
                    created_at=parse_dt(task.get("created_at") or to_iso(now_dt)),
                    now=now_dt,
                )
            task["updated_at"] = _bump_updated_at(task.get("updated_at"), now_dt)
            tasks[index] = task
            self._write_tasks(tasks)
            return copy.deepcopy(task)

    def delete(self, schedule_id: str, *, expected_updated_at: str | None = None) -> dict:
        with self._locked():
            tasks = self._read_tasks()
            index = None
            for i, task in enumerate(tasks):
                if task.get("schedule_id") == schedule_id:
                    index = i
                    break
            if index is None:
                raise ValueError(f"没有这个 schedule_id：{schedule_id}")
            task = tasks[index]
            if expected_updated_at is not None and expected_updated_at != task.get("updated_at"):
                raise ValueError(
                    f"任务已被修改（expected_updated_at 过期）；最新 updated_at={task.get('updated_at')}，"
                    "请先 schedule_view 再重试"
                )
            removed = tasks.pop(index)
            self._write_tasks(tasks)
            return copy.deepcopy(removed)

    def due(self, now: Any = None) -> list[dict]:
        now_dt = _now_dt(now)
        with self._locked():
            tasks = self._read_tasks()
        ready = []
        for task in tasks:
            if not task.get("enabled") or not task.get("next_run_at"):
                continue
            try:
                next_dt = parse_dt(task["next_run_at"])
            except ValueError:
                continue
            if next_dt <= now_dt:
                ready.append(task)
        ready.sort(key=lambda t: (t.get("next_run_at") or "", t.get("schedule_id") or ""))
        return copy.deepcopy(ready)

    def record_occurrence(
        self,
        schedule_id: str,
        occurrence_at: Any,
        *,
        status: str,
        session_id: str | None = None,
        error: str = "",
        answer: str | None = None,
        ticket_results: list[dict] | None = None,
        notification_status: str = "",
        notification: dict | None = None,
        now: Any = None,
    ) -> dict:
        now_dt = _now_dt(now)
        occurrence_iso = to_iso(parse_dt(occurrence_at))
        occurrence_dt = parse_dt(occurrence_iso)
        results = [
            copy.deepcopy(item)
            for item in (ticket_results or [])
            if isinstance(item, dict)
        ]
        notification_info = copy.deepcopy(notification) if isinstance(notification, dict) else {}
        notification = str(notification_status or "").strip()
        if not notification:
            notification = str(notification_info.get("status") or "").strip()
        if not notification:
            notification = (
                "pending"
                if any(item.get("notification_status") == "pending" for item in results)
                else "not_required"
            )
        with self._locked():
            tasks = self._read_tasks()
            index = None
            for i, task in enumerate(tasks):
                if task.get("schedule_id") == schedule_id:
                    index = i
                    break
            if index is None:
                raise ValueError(f"没有这个 schedule_id：{schedule_id}")
            task = tasks[index]
            task["run_count"] = int(task.get("run_count") or 0) + 1
            task["last_run_at"] = occurrence_iso
            task["last_status"] = str(status)
            task["last_error"] = str(error or "")[:1000]
            task["last_notification_status"] = notification
            if session_id is not None:
                task["last_session_id"] = session_id
            schedule = task.get("schedule") or {}
            if not task.get("enabled") or schedule.get("kind") in ONE_SHOT:
                task["next_run_at"] = None
                if schedule.get("kind") in ONE_SHOT:
                    task["enabled"] = False
            else:
                task["next_run_at"] = next_run_at(
                    schedule,
                    after=max(occurrence_dt, now_dt),
                    anchor=parse_dt(task.get("created_at") or occurrence_iso),
                )
            task["updated_at"] = _bump_updated_at(task.get("updated_at"), now_dt)
            tasks[index] = task
            self._write_tasks(tasks)
            history_entry = {
                "at": to_iso(now_dt),
                "schedule_id": schedule_id,
                "title": task.get("title"),
                "target": task.get("target"),
                "session_id": session_id or task.get("session_id"),
                "occurrence_at": occurrence_iso,
                "status": str(status),
                "error": str(error or "")[:1000],
                "answer_preview": (str(answer)[:1000] if answer is not None else ""),
                "runner": task.get("runner") or "fault_fix",
                "ticket_results": results,
                "notification_status": notification,
                "notification": notification_info,
            }
            self._append_history(history_entry, now_dt)
            return copy.deepcopy(task)

    def _append_history(self, entry: dict, now_dt) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        with self.history_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        self._prune_history(now_dt)

    def _prune_history(self, now_dt) -> None:
        try:
            lines = self.history_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        cutoff = now_dt - timedelta(days=HISTORY_DAYS)
        kept: list[str] = []
        for line in lines:
            try:
                entry = json.loads(line)
                at = parse_dt(entry.get("at"))
            except Exception:
                continue
            if at >= cutoff:
                kept.append(line)
        if len(kept) > HISTORY_LIMIT:
            kept = kept[-HISTORY_LIMIT:]
        if len(kept) < len(lines):
            _atomic_write_text(
                self.history_path,
                ("\n".join(kept) + "\n") if kept else "",
            )

    def history(self, limit: int = 50) -> list[dict]:
        try:
            lines = self.history_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out: list[dict] = []
        for line in lines[-max(1, int(limit)):]:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(entry, dict):
                out.append(entry)
        return out
