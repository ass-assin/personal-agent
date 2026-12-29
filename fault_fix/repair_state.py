"""故障修复任务状态（P0）：阶段、尝试记录与断点恢复。

状态文件放在 case 目录下，与 case.json / context.md 同级：

- repair_state.json：当前阶段、尝试次数、worktree、最近一次测试等；
- attempts.jsonl：每次修复尝试的追加式记录。

P0 只负责可靠落盘、原子更新和状态迁移校验；重试上限、产物完整性等
确定性 checker 在后续阶段接入。
"""
from __future__ import annotations

import contextlib
import datetime
import fcntl
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Iterator

TZ8 = datetime.timezone(datetime.timedelta(hours=8))
STATE_FILE = "repair_state.json"
ATTEMPTS_FILE = "attempts.jsonl"
LOCK_FILE = ".repair_state.lock"
STATE_VERSION = 1

PHASES = (
    "prepared",
    "analyzing",
    "impact",
    "patching",
    "testing",
    "review",
    "repairing",
    "passed",
    "submitting",
    "submitted",
    "blocked",
)

PATCH_STEPS = ("functional", "cleanup")

TRANSITIONS: dict[str, frozenset[str]] = {
    "prepared": frozenset({"analyzing", "blocked"}),
    "analyzing": frozenset({"impact", "blocked"}),
    "impact": frozenset({"patching", "blocked"}),
    "patching": frozenset({"testing", "blocked"}),
    "testing": frozenset({"review", "repairing", "blocked"}),
    "review": frozenset({"passed", "repairing", "blocked"}),
    "repairing": frozenset({"patching", "blocked"}),
    "passed": frozenset({"submitting", "blocked"}),
    "submitting": frozenset({"submitted", "blocked"}),
    "submitted": frozenset(),
    "blocked": frozenset({
        "analyzing", "impact", "patching", "testing", "review", "repairing",
        "passed", "submitting",
    }),
}

DEFAULT_NEXT_ACTION = {
    "prepared": "analyze",
    "analyzing": "impact",
    "impact": "patch",
    "patching": "patch",
    "testing": "check",
    "review": "review",
    "repairing": "patch",
    "passed": "submit",
    "submitting": "confirm_submit",
    "submitted": "done",
    "blocked": "wait_human",
}

PATCH_STEP_NEXT_ACTION = {
    "functional": "patch",
    "cleanup": "cleanup",
}

ATTEMPT_OUTCOMES = ("passed", "failed", "blocked", "note")


class RepairStateError(RuntimeError):
    """任务状态文件或状态迁移非法。"""


def _now() -> str:
    return datetime.datetime.now(TZ8).isoformat(timespec="seconds")


@contextlib.contextmanager
def _locked(directory: Path) -> Iterator[None]:
    directory.mkdir(parents=True, exist_ok=True)
    lock_path = directory / LOCK_FILE
    with lock_path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _validate(state: Any) -> dict:
    if not isinstance(state, dict):
        raise RepairStateError("任务状态必须是 JSON 对象")
    if state.get("version") != STATE_VERSION:
        raise RepairStateError(f"不支持的任务状态版本: {state.get('version')}")
    ticket = state.get("ticket")
    if not isinstance(ticket, str) or not ticket.strip():
        raise RepairStateError("任务状态缺少 ticket")
    if state.get("phase") not in PHASES:
        raise RepairStateError(f"未知任务阶段: {state.get('phase')}")
    patch_step = state.get("patch_step")
    if patch_step is not None and patch_step not in PATCH_STEPS:
        raise RepairStateError(f"未知 patch_step: {patch_step}")
    attempt = state.get("attempt")
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 0:
        raise RepairStateError(f"非法 attempt: {attempt}")
    max_attempts = state.get("max_attempts")
    if (
        not isinstance(max_attempts, int)
        or isinstance(max_attempts, bool)
        or max_attempts < 1
    ):
        raise RepairStateError(f"非法 max_attempts: {max_attempts}")
    if not isinstance(state.get("phase_history"), list):
        raise RepairStateError("phase_history 必须是数组")
    session_id = state.get("session_id")
    if session_id is not None and (
        not isinstance(session_id, str) or not session_id.strip()
    ):
        raise RepairStateError(f"非法 session_id: {session_id}")
    round_no = state.get("round", 0)
    if not isinstance(round_no, int) or isinstance(round_no, bool) or round_no < 0:
        raise RepairStateError(f"非法 round: {round_no}")
    for key in ("last_turn_reason", "next_retry_at"):
        value = state.get(key)
        if value is not None and not isinstance(value, str):
            raise RepairStateError(f"非法 {key}: {value}")
    return state


def _read_unlocked(directory: Path) -> dict:
    path = directory / STATE_FILE
    if not path.exists():
        raise FileNotFoundError(f"未找到任务状态: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RepairStateError(f"任务状态读取失败: {path}: {exc}") from exc
    return _validate(raw)


def _atomic_write(path: Path, state: dict) -> None:
    """同目录临时文件 + fsync + rename，避免中途写坏任务状态。"""
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            json.dump(state, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()


def load_state(directory: str | Path) -> dict:
    d = Path(directory)
    if not (d / STATE_FILE).exists():
        raise FileNotFoundError(f"未找到任务状态: {d / STATE_FILE}")
    with _locked(d):
        return _read_unlocked(d)


def _read_attempts_unlocked(directory: Path) -> list[dict]:
    path = directory / ATTEMPTS_FILE
    if not path.exists():
        return []
    records: list[dict] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise RepairStateError(f"尝试记录读取失败: {path}: {exc}") from exc
    for lineno, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise RepairStateError(
                f"尝试记录第 {lineno} 行不是合法 JSON: {path}: {exc}"
            ) from exc
        if not isinstance(record, dict):
            raise RepairStateError(f"尝试记录第 {lineno} 行必须是 JSON 对象: {path}")
        records.append(record)
    return records


def load_attempts(directory: str | Path) -> list[dict]:
    d = Path(directory)
    if not (d / ATTEMPTS_FILE).exists():
        return []
    with _locked(d):
        return _read_attempts_unlocked(d)


def init_state(
    directory: str | Path,
    ticket: str,
    *,
    worktree: dict | None = None,
    max_attempts: int = 3,
    reset: bool = False,
) -> dict:
    """初始化任务状态；已存在且未 reset 时保留原状态。"""
    if not isinstance(ticket, str) or not ticket.strip():
        raise ValueError("ticket 不能为空")
    if (
        not isinstance(max_attempts, int)
        or isinstance(max_attempts, bool)
        or max_attempts < 1
    ):
        raise ValueError("max_attempts 必须是正整数")
    d = Path(directory)
    with _locked(d):
        state_path = d / STATE_FILE
        if state_path.exists() and not reset:
            state = _read_unlocked(d)
            if state.get("ticket") != ticket:
                raise RepairStateError(
                    f"状态文件属于 {state.get('ticket')}，不能用于 {ticket}"
                )
            return state

        now = _now()
        wt = dict(worktree) if worktree else None
        state = {
            "version": STATE_VERSION,
            "ticket": ticket,
            "created_at": now,
            "updated_at": now,
            "phase": "prepared",
            "patch_step": "functional",
            "attempt": 0,
            "max_attempts": max_attempts,
            "worktree": wt,
            "base_commit": (wt or {}).get("base_commit"),
            "patch_hash": None,
            "last_test": None,
            "last_outcome": None,
            "last_attempt_at": None,
            "last_impact": None,
            "session_id": None,
            "round": 0,
            "last_turn_reason": None,
            "next_retry_at": None,
            "next_action": DEFAULT_NEXT_ACTION["prepared"],
            "blocked_reason": None,
            "artifacts": {
                "case": "case.json",
                "context": "context.md",
                "analysis": "analysis.md",
                "fix_notes": "fix_notes.md",
            },
            "phase_history": [],
        }
        _validate(state)
        attempts_path = d / ATTEMPTS_FILE
        if reset:
            attempts_path.write_text("", encoding="utf-8")
        else:
            attempts_path.touch(exist_ok=True)
        _atomic_write(state_path, state)
        return state


def update_state(directory: str | Path, **fields) -> dict:
    """更新非阶段字段（如 worktree、patch_hash）；阶段必须走 transition。"""
    if "phase" in fields:
        raise ValueError("修改 phase 请使用 transition()")
    for reserved in ("version", "ticket", "created_at"):
        if reserved in fields:
            raise ValueError(f"不能通过 update_state 修改 {reserved}")
    d = Path(directory)
    with _locked(d):
        state = _read_unlocked(d)
        state.update(fields)
        state["updated_at"] = _now()
        _validate(state)
        _atomic_write(d / STATE_FILE, state)
        return state


def set_worktree(directory: str | Path, worktree: dict) -> dict:
    """记录隔离 worktree 信息及基线 commit。"""
    return update_state(
        directory,
        worktree=dict(worktree),
        base_commit=worktree.get("base_commit"),
    )


def set_patch_step(directory: str | Path, step: str) -> dict:
    """设置 patching 内部子步骤：functional 修故障，cleanup 修静态问题。"""
    if step not in PATCH_STEPS:
        raise ValueError(f"未知 patch_step: {step}")
    d = Path(directory)
    with _locked(d):
        state = _read_unlocked(d)
        if state["phase"] != "patching":
            raise RepairStateError(
                f"只有 patching 阶段可以设置 patch_step，当前阶段: {state['phase']}"
            )
        state["patch_step"] = step
        state["next_action"] = PATCH_STEP_NEXT_ACTION[step]
        state["updated_at"] = _now()
        _validate(state)
        _atomic_write(d / STATE_FILE, state)
        return state


def transition(
    directory: str | Path,
    target_phase: str,
    *,
    reason: str | None = None,
    next_action: str | None = None,
    force: bool = False,
    **updates,
) -> dict:
    if target_phase not in PHASES:
        raise ValueError(f"未知任务阶段: {target_phase}")
    for reserved in ("version", "ticket", "created_at", "phase"):
        if reserved in updates:
            raise ValueError(f"不能通过 transition 修改 {reserved}")
    d = Path(directory)
    with _locked(d):
        state = _read_unlocked(d)
        current = state["phase"]
        if target_phase == current:
            if not force:
                raise RepairStateError(f"当前已是阶段 {current}")
            if target_phase == "blocked":
                blocked_reason = (
                    reason
                    or updates.get("blocked_reason")
                    or state.get("blocked_reason")
                    or ""
                ).strip()
                if not blocked_reason:
                    raise ValueError("进入 blocked 阶段必须提供原因")
                updates["blocked_reason"] = blocked_reason
            state.update(updates)
            state["next_action"] = next_action or DEFAULT_NEXT_ACTION[target_phase]
            state["updated_at"] = _now()
            _validate(state)
            _atomic_write(d / STATE_FILE, state)
            return state

        if not force and target_phase not in TRANSITIONS[current]:
            allowed = ", ".join(sorted(TRANSITIONS[current])) or "无"
            raise RepairStateError(
                f"非法状态迁移: {current} -> {target_phase}（允许: {allowed}）"
            )
        if target_phase == "blocked":
            blocked_reason = (
                reason or updates.get("blocked_reason") or ""
            ).strip()
            if not blocked_reason:
                raise ValueError("进入 blocked 阶段必须提供原因")
            updates["blocked_reason"] = blocked_reason
        else:
            updates.setdefault("blocked_reason", None)

        state.update(updates)
        state["phase"] = target_phase
        if target_phase == "patching" and "patch_step" not in state:
            state["patch_step"] = "functional"
        state["next_action"] = next_action or DEFAULT_NEXT_ACTION[target_phase]
        entry = {"from": current, "to": target_phase, "at": _now()}
        if reason:
            entry["reason"] = str(reason)
        history = list(state.get("phase_history") or [])
        history.append(entry)
        state["phase_history"] = history[-100:]
        state["updated_at"] = entry["at"]
        _validate(state)
        _atomic_write(d / STATE_FILE, state)
        return state


def record_attempt(
    directory: str | Path,
    *,
    outcome: str,
    test: dict | None = None,
    patch_hash: str | None = None,
    failure_signature: str | None = None,
    note: str = "",
    next_action: str | None = None,
    static_check: dict | None = None,
    impact: dict | None = None,
) -> dict:
    """追加一次尝试记录，并同步 state 中的 attempt/last_test。"""
    if outcome not in ATTEMPT_OUTCOMES:
        raise ValueError(f"未知 attempt outcome: {outcome}")
    d = Path(directory)
    with _locked(d):
        state = _read_unlocked(d)
        now = _now()
        attempt_no = int(state.get("attempt", 0)) + 1
        record = {
            "ts": now,
            "ticket": state["ticket"],
            "attempt": attempt_no,
            "phase": state["phase"],
            "patch_step": state.get("patch_step"),
            "outcome": outcome,
            "patch_hash": (
                patch_hash if patch_hash is not None else state.get("patch_hash")
            ),
            "failure_signature": failure_signature,
            "test": test,
            "static_check": static_check,
            "impact": impact,
            "note": note,
        }
        attempts_path = d / ATTEMPTS_FILE
        with attempts_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

        state["attempt"] = attempt_no
        state["last_outcome"] = outcome
        state["last_attempt_at"] = now
        state["last_test"] = test
        if static_check is not None:
            state["last_static_check"] = static_check
        if impact is not None:
            state["last_impact"] = impact
        if patch_hash is not None:
            state["patch_hash"] = patch_hash
        if next_action is not None:
            state["next_action"] = next_action
        elif outcome == "passed":
            state["next_action"] = "submit"
        elif outcome == "failed":
            state["next_action"] = "repair"
        elif outcome == "blocked":
            state["next_action"] = "wait_human"
        state["updated_at"] = now
        _validate(state)
        _atomic_write(d / STATE_FILE, state)
        return record
