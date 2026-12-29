"""Minimal scheduled runner for the fault-fix workflow (phase 1).

The runner owns the loop around one bwrap agent session:
prepare/reuse case -> run a fix-mode turn -> inspect turn/end and
repair_state -> resume up to ``max_resume_rounds`` times -> record a
final status. Submission is intentionally left to a later phase.
"""
from __future__ import annotations

import datetime
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import ispace, rdc, repair_state, workflow
from .locks import TicketBusy, ticket_lock

ROOT = workflow.ROOT
AGENT_ENTRY = ROOT / "agent.py"

RUNNER_STATE_FILE = "runner_state.json"
RUNNER_LAST_FILE = "runner_last_run.json"
RUNNER_LOG_FILE = "runner.log"
RESUME_PROMPT_FILE = "runner_resume_prompt.txt"
AGENT_SESSION_FILE = "agent_session.jsonl"

FINAL_STATUSES = ("passed", "blocked", "waiting_human", "failed")
RESUMABLE_TURN_REASONS = frozenset({
    "completed",
    "step_budget_exhausted",
    "turn_timeout",
    "max-tokens",
})
WAITING_DECISIONS = frozenset({
    "manual_evidence_review",
    "manual_ispace_review",
    "no_human_conclusion",
    "no_ispace_page",
    "needs_page_selection",
})
PASSED_DECISIONS = frozenset({"already_submitted", "already_merged"})
TZ8 = datetime.timezone(datetime.timedelta(hours=8))
SUBPROCESS_GRACE_SECONDS = 120


def _now() -> str:
    return datetime.datetime.now(TZ8).isoformat(timespec="seconds")


def _read_json(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    tmp.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)


def _tail(path: Path, limit: int = 1200) -> str:
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - limit * 2))
            data = fh.read()
    except OSError:
        return ""
    text = data.decode("utf-8", errors="replace").strip()
    return text[-limit:]


def _result(
    ticket: str,
    status: str,
    reason: str,
    *,
    rounds: int = 0,
    resume_rounds: int = 0,
    last_turn_reason: str | None = None,
    state: dict | None = None,
    session_log: Path | str | None = None,
    started_at: str | None = None,
    prepared: bool = True,
    session_id: str | None = None,
    decision: str | None = None,
    skipped: bool = False,
    skip_reason: str | None = None,
    busy: bool = False,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ticket": ticket,
        "status": status,
        "reason": reason,
        "rounds": rounds,
        "resume_rounds": resume_rounds,
        "last_turn_reason": last_turn_reason,
        "phase": state.get("phase") if state else None,
        "next_action": state.get("next_action") if state else None,
        "blocked_reason": state.get("blocked_reason") if state else None,
        "last_test": state.get("last_test") if state else None,
        "attempt": state.get("attempt") if state else None,
        "prepared": prepared,
        "session_id": session_id or (state.get("session_id") if state else None),
        "session_log": str(session_log) if session_log else None,
        "started_at": started_at or _now(),
    }
    if decision:
        out["decision"] = decision
    if skipped:
        out["skipped"] = True
    if skip_reason:
        out["skip_reason"] = skip_reason
    if busy:
        out["busy"] = True
    return out


def _write_final(directory: Path, result: dict) -> dict:
    result["finished_at"] = _now()
    _write_json(directory / RUNNER_STATE_FILE, result)
    if result.get("status") in FINAL_STATUSES:
        session_path = Path(
            result.get("session_log")
            or (directory / AGENT_SESSION_FILE)
        )
        if session_path.is_file():
            consumption_record = None
            extra = {
                "reason": result.get("reason"),
                "rounds": result.get("rounds"),
                "resume_rounds": result.get("resume_rounds"),
                "last_turn_reason": result.get("last_turn_reason"),
            }
            try:
                from bwrap_agent.commands.consumption import record_consumption

                consumption_record = record_consumption(
                    session_path,
                    kind="fault-fix",
                    task_id=str(result.get("ticket") or directory.name),
                    title=str(result.get("ticket") or directory.name),
                    status=str(result.get("status") or ""),
                    output_dir=directory,
                    extra=extra,
                )
            except Exception as exc:  # 消耗记录不能破坏 runner 终态落盘
                print(
                    f"warning: 记录消耗台账失败（ticket={result.get('ticket')}）：{exc}",
                    file=sys.stderr,
                )
            if consumption_record is not None:
                try:
                    from bwrap_agent.commands.task_review import (
                        review_enabled,
                        review_task_completion,
                    )

                    if review_enabled():
                        review_task_completion(
                            consumption_record,
                            kind="fault-fix",
                            task_id=str(result.get("ticket") or directory.name),
                            title=str(result.get("ticket") or directory.name),
                            status=str(result.get("status") or ""),
                            output_dir=directory,
                            extra=extra,
                        )
                except Exception as exc:  # 复盘不能破坏 runner 终态落盘
                    print(
                        f"warning: 生成任务复盘失败（ticket={result.get('ticket')}）：{exc}",
                        file=sys.stderr,
                    )
    return result


def _final_runner_state(directory: Path) -> dict | None:
    if not directory.is_dir():
        return None
    previous = _read_json(directory / RUNNER_STATE_FILE)
    if previous and previous.get("status") in FINAL_STATUSES:
        return previous
    return None


def _status_for_state(state: dict) -> str | None:
    phase = state.get("phase")
    if phase in ("passed", "submitted"):
        return "passed"
    if phase == "blocked":
        next_action = state.get("next_action") or "wait_human"
        return "waiting_human" if next_action == "wait_human" else "blocked"
    return None


def _status_for_decision(decision: str | None) -> str:
    if decision in WAITING_DECISIONS:
        return "waiting_human"
    if decision in PASSED_DECISIONS:
        return "passed"
    if decision == "error":
        return "failed"
    return "blocked"


def _session_info(path: Path) -> dict:
    info = {
        "exists": path.is_file(),
        "session_id": None,
        "has_turn_start": False,
        "turn_ends": 0,
        "last_end": None,
    }
    if not info["exists"]:
        return info
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return info
    for line in lines:
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("kind")
        if kind == "session/start":
            if not info["session_id"]:
                info["session_id"] = event.get("session_id")
        elif kind == "turn/start":
            info["has_turn_start"] = True
        elif kind == "turn/end":
            info["turn_ends"] += 1
            info["last_end"] = event
    return info


def _initial_prompt(ticket: str, directory: Path) -> str:
    return f"""自动修复工单 {ticket}（第一阶段：本地修复与验证）。

请先阅读 {directory / 'context.md'}，以及 case 目录下的 repair_state.json、
attempts.jsonl、analysis.md、fix_notes.md（如已存在），严格按 context.md 的规则执行。

要求：
1. 在 context.md 指定的隔离 worktree 内独立定位、做最小修复并完成本地验证，维护
   repair_state.json、analysis.md、fix_notes.md 等产物。
2. 当前阶段只做本地修改和验证：不要提交 Gerrit，不要执行 fault_fix.cli submit，
   不要直接 push，也不要修改故障单状态。
3. 完成后把 repair_state.json 更新到 passed；确实无法继续或需要人工时进入
   blocked 并写清 blocked_reason。若预算内未完成，保持当前阶段和 next_action 准确，
   下一轮会自动续跑。
"""


def _resume_prompt(
    ticket: str,
    directory: Path,
    state: dict,
    last_reason: str | None,
    resume_round: int,
) -> str:
    phase = state.get("phase") or "unknown"
    next_action = (
        state.get("next_action")
        or repair_state.DEFAULT_NEXT_ACTION.get(phase)
        or ""
    )
    return f"""自动续跑（第 {resume_round} 次）：工单 {ticket}。

上一轮 turn/end.reason={last_reason}，当前 repair_state.phase={phase}，
next_action={next_action}，attempt={state.get('attempt')}。
请先读取 {directory / 'repair_state.json'}、{directory / 'attempts.jsonl'}、
{directory / 'analysis.md'} 和隔离 worktree 的实际改动，确认已完成步骤后从
next_action 继续；不要重复已完成步骤，不要丢弃已有修改。
遵守 {directory / 'context.md'} 的规则；仍只做本地修改和验证，不要提交 Gerrit、
不要执行 submit。完成后把 repair_state.json 更新到 passed，或按真实情况进入
blocked 并写清原因。
"""


def _build_agent_command(
    session_path: Path,
    prompt: str,
    *,
    resume: bool,
    prompt_file: Path | None,
    mode: str,
    max_steps: int,
    max_seconds: float,
    task_mode: str,
    mcp_config: str | None,
    agent_entry: str | Path,
) -> list[str]:
    cmd = [
        sys.executable,
        str(agent_entry),
        "--mode",
        str(mode),
        "--task-mode",
        str(task_mode or "fix"),
        "--max-steps",
        str(max_steps),
        "--max-seconds",
        str(max_seconds),
        "--quiet",
    ]
    if mcp_config:
        cmd.extend(["--mcp-config", str(mcp_config)])
    else:
        cmd.append("--no-mcp")
    if resume:
        if prompt_file is None:
            raise ValueError("续跑必须提供 resume prompt 文件")
        cmd.extend([
            "--resume",
            str(session_path),
            "--resume-prompt-file",
            str(prompt_file),
        ])
    else:
        cmd.extend(["--log", str(session_path), "--", prompt])
    return cmd


def _invoke_agent(
    directory: Path,
    session_path: Path,
    prompt: str,
    *,
    resume: bool,
    prompt_file: Path | None,
    mode: str,
    max_steps: int,
    max_seconds: float,
    task_mode: str,
    mcp_config: str | None,
    agent_entry: str | Path,
) -> int:
    cmd = _build_agent_command(
        session_path,
        prompt,
        resume=resume,
        prompt_file=prompt_file,
        mode=mode,
        max_steps=max_steps,
        max_seconds=max_seconds,
        task_mode=task_mode,
        mcp_config=mcp_config,
        agent_entry=agent_entry,
    )
    log_path = directory / RUNNER_LOG_FILE
    log_path.parent.mkdir(parents=True, exist_ok=True)
    timeout = (
        float(max_seconds) + SUBPROCESS_GRACE_SECONDS
        if float(max_seconds) > 0
        else None
    )
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    display = cmd[:-1] + ["<initial prompt>"] if not resume else cmd
    with log_path.open("ab") as logf:
        logf.write(
            f"\n=== runner agent {'resume' if resume else 'initial'} {_now()} ===\n"
            f"{shlex.join(display)}\n".encode("utf-8")
        )
        logf.flush()
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(ROOT),
                env=env,
                stdout=logf,
                stderr=subprocess.STDOUT,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            logf.write(
                f"\n[runner] agent 子进程超时（timeout={timeout}s）\n".encode("utf-8")
            )
            return 124
        except OSError as exc:
            logf.write(f"\n[runner] 启动 agent 失败：{exc}\n".encode("utf-8"))
            return 127
        return int(proc.returncode)


def _record_round(
    directory: Path,
    ticket: str,
    *,
    rounds: int,
    resume_rounds: int,
    resume: bool,
    reason: str | None,
    state: dict | None,
    status: str | None,
) -> None:
    _write_json(
        directory / RUNNER_LAST_FILE,
        {
            "ticket": ticket,
            "round": rounds,
            "resume_round": resume_rounds,
            "invocation": "resume" if resume else "initial",
            "turn_end_reason": reason,
            "phase": state.get("phase") if state else None,
            "next_action": state.get("next_action") if state else None,
            "status": status,
            "timestamp": _now(),
        },
    )


def _run_ticket_locked(
    ticket: str,
    *,
    space_id: str,
    page_id: str | None,
    max_pages: int,
    repo: str | None,
    base_branch: str | None,
    worktree_path: str | None,
    fetch: bool,
    remote: str,
    mode: str,
    max_steps: int,
    max_seconds: float,
    max_resume_rounds: int,
    task_mode: str,
    force: bool,
    mcp_config: str | None,
    agent_entry: str | Path,
) -> dict[str, Any]:
    started = _now()
    directory = workflow.case_dir(ticket)
    session_path = directory / AGENT_SESSION_FILE
    prompt_file = directory / RESUME_PROMPT_FILE

    if directory.is_dir():
        previous = _final_runner_state(directory)
        if previous and not force:
            return {
                **previous,
                "skipped": True,
                "skip_reason": (
                    f"已有最终 runner 状态 {previous.get('status')}，"
                    "跳过（使用 --force 可重跑）"
                ),
            }
        if (directory / repair_state.STATE_FILE).is_file():
            try:
                state = repair_state.load_state(directory)
            except Exception as exc:
                return _write_final(
                    directory,
                    _result(
                        ticket,
                        "failed",
                        f"读取 repair_state 失败：{type(exc).__name__}: {exc}",
                        started_at=started,
                        session_log=session_path,
                    ),
                )
            terminal = _status_for_state(state)
            if terminal:
                return _write_final(
                    directory,
                    _result(
                        ticket,
                        terminal,
                        f"repair_state 已终态（phase={state.get('phase')}）",
                        state=state,
                        session_log=session_path,
                        started_at=started,
                    ),
                )

    prepared = workflow.prepare_ticket(
        ticket,
        space_id=space_id,
        page_id=page_id,
        max_pages=max_pages,
        repo=repo,
        base_branch=base_branch,
        worktree_path=worktree_path,
        fetch=fetch,
        remote=remote,
        reuse_existing=True,
    )
    if not prepared.get("prepared"):
        evaluation = prepared.get("evaluation") or {}
        decision = evaluation.get("decision")
        status = _status_for_decision(decision)
        reason = evaluation.get("reason") or f"prepare 未通过（decision={decision}）"
        result = _result(
            ticket,
            status,
            reason,
            started_at=started,
            prepared=False,
            decision=decision,
        )
        # A blocked gate must not create a case directory, but when the case
        # already exists we still persist the final runner decision so the
        # scheduler can see why this ticket was not run.
        if directory.is_dir():
            return _write_final(directory, result)
        return result

    directory = workflow.case_dir(ticket)
    session_path = directory / AGENT_SESSION_FILE
    prompt_file = directory / RESUME_PROMPT_FILE
    try:
        state = repair_state.load_state(directory)
    except Exception as exc:
        return _write_final(
            directory,
            _result(
                ticket,
                "failed",
                f"读取 repair_state 失败：{type(exc).__name__}: {exc}",
                started_at=started,
                session_log=session_path,
            ),
        )
    terminal = _status_for_state(state)
    if terminal:
        return _write_final(
            directory,
            _result(
                ticket,
                terminal,
                f"repair_state 已终态（phase={state.get('phase')}）",
                state=state,
                session_log=session_path,
                started_at=started,
            ),
        )

    info = _session_info(session_path)
    if info["exists"] and not info["has_turn_start"]:
        return _write_final(
            directory,
            _result(
                ticket,
                "failed",
                "session 日志存在但没有 turn/start，无法安全续跑",
                state=state,
                started_at=started,
                session_log=session_path,
            ),
        )
    session_exists = bool(info["has_turn_start"])
    rounds = 0
    resume_rounds = 0
    last_reason: str | None = None

    while True:
        if session_exists:
            if resume_rounds >= max_resume_rounds:
                return _write_final(
                    directory,
                    _result(
                        ticket,
                        "blocked",
                        (
                            f"已达到最大续跑轮数 {max_resume_rounds}，"
                            f"repair_state 仍未终态（phase={state.get('phase')}）"
                        ),
                        rounds=rounds,
                        resume_rounds=resume_rounds,
                        last_turn_reason=last_reason,
                        state=state,
                        session_log=session_path,
                        started_at=started,
                    ),
                )
            resume_rounds += 1
            prompt = _resume_prompt(
                ticket, directory, state, last_reason, resume_rounds
            )
            prompt_file.write_text(prompt, encoding="utf-8")
            resume = True
            resume_file: Path | None = prompt_file
        else:
            prompt = _initial_prompt(ticket, directory)
            resume = False
            resume_file = None

        before = _session_info(session_path)
        rc = _invoke_agent(
            directory,
            session_path,
            prompt,
            resume=resume,
            prompt_file=resume_file,
            mode=mode,
            max_steps=max_steps,
            max_seconds=max_seconds,
            task_mode=task_mode,
            mcp_config=mcp_config,
            agent_entry=agent_entry,
        )
        rounds += 1
        after = _session_info(session_path)
        new_end = (
            after.get("last_end")
            if after.get("turn_ends", 0) > before.get("turn_ends", 0)
            else None
        )
        last_reason = (new_end or {}).get("reason")
        updates: dict[str, Any] = {
            "round": rounds,
            "last_turn_reason": last_reason,
        }
        if after.get("session_id"):
            updates["session_id"] = after["session_id"]
        try:
            state = repair_state.update_state(directory, **updates)
        except Exception:
            # Keep the previously loaded state for error classification.
            pass
        if rc != 0:
            reason = f"bwrap agent 退出码 {rc}"
            if last_reason:
                reason += f"，turn/end.reason={last_reason}"
            tail = _tail(directory / RUNNER_LOG_FILE)
            if tail:
                reason += f"；日志尾部：{tail}"
            _record_round(
                directory,
                ticket,
                rounds=rounds,
                resume_rounds=resume_rounds,
                resume=resume,
                reason=last_reason,
                state=state,
                status="failed",
            )
            return _write_final(
                directory,
                _result(
                    ticket,
                    "failed",
                    reason,
                    rounds=rounds,
                    resume_rounds=resume_rounds,
                    last_turn_reason=last_reason,
                    state=state,
                    session_log=session_path,
                    started_at=started,
                ),
            )
        if new_end is None:
            reason = "bwrap agent 正常退出但未产生新的 turn/end 事件"
            _record_round(
                directory,
                ticket,
                rounds=rounds,
                resume_rounds=resume_rounds,
                resume=resume,
                reason=None,
                state=state,
                status="failed",
            )
            return _write_final(
                directory,
                _result(
                    ticket,
                    "failed",
                    reason,
                    rounds=rounds,
                    resume_rounds=resume_rounds,
                    state=state,
                    session_log=session_path,
                    started_at=started,
                ),
            )
        try:
            state = repair_state.load_state(directory)
        except Exception as exc:
            _record_round(
                directory,
                ticket,
                rounds=rounds,
                resume_rounds=resume_rounds,
                resume=resume,
                reason=last_reason,
                state=None,
                status="failed",
            )
            return _write_final(
                directory,
                _result(
                    ticket,
                    "failed",
                    f"读取 repair_state 失败：{type(exc).__name__}: {exc}",
                    rounds=rounds,
                    resume_rounds=resume_rounds,
                    last_turn_reason=last_reason,
                    session_log=session_path,
                    started_at=started,
                ),
            )
        terminal = _status_for_state(state)
        _record_round(
            directory,
            ticket,
            rounds=rounds,
            resume_rounds=resume_rounds,
            resume=resume,
            reason=last_reason,
            state=state,
            status=terminal or "running",
        )
        if terminal:
            return _write_final(
                directory,
                _result(
                    ticket,
                    terminal,
                    (
                        f"repair_state 已终态（phase={state.get('phase')}，"
                        f"next_action={state.get('next_action')}）"
                    ),
                    rounds=rounds,
                    resume_rounds=resume_rounds,
                    last_turn_reason=last_reason,
                    state=state,
                    session_log=session_path,
                    started_at=started,
                ),
            )
        if last_reason not in RESUMABLE_TURN_REASONS:
            return _write_final(
                directory,
                _result(
                    ticket,
                    "failed",
                    (
                        f"turn/end.reason={last_reason} 不可安全续跑，"
                        f"repair_state 仍为 {state.get('phase')}"
                    ),
                    rounds=rounds,
                    resume_rounds=resume_rounds,
                    last_turn_reason=last_reason,
                    state=state,
                    session_log=session_path,
                    started_at=started,
                ),
            )
        session_exists = bool(after.get("has_turn_start"))
        if not session_exists:
            return _write_final(
                directory,
                _result(
                    ticket,
                    "failed",
                    "session 日志丢失，无法继续续跑",
                    rounds=rounds,
                    resume_rounds=resume_rounds,
                    last_turn_reason=last_reason,
                    state=state,
                    session_log=session_path,
                    started_at=started,
                ),
            )


def run_ticket(
    ticket: str,
    *,
    space_id: str = ispace.DEFAULT_SPACE_ID,
    page_id: str | None = None,
    max_pages: int = 5,
    repo: str | None = None,
    base_branch: str | None = None,
    worktree_path: str | None = None,
    fetch: bool = True,
    remote: str = "origin",
    mode: str = "workspace-write",
    max_steps: int = 100,
    max_seconds: float = 1800,
    max_resume_rounds: int = 3,
    max_rounds: int | None = None,
    task_mode: str = "fix",
    force: bool = False,
    mcp_config: str | None = None,
    agent_entry: str | Path | None = None,
) -> dict[str, Any]:
    """Run one ticket through prepare + agent + resume loop."""
    directory = workflow.case_dir(ticket)
    started = _now()
    if max_rounds is not None:
        if (
            not isinstance(max_rounds, int)
            or isinstance(max_rounds, bool)
            or max_rounds < 1
        ):
            raise ValueError("max_rounds 必须是正整数")
        max_resume_rounds = max(0, max_rounds - 1)
    try:
        with ticket_lock(directory):
            try:
                return _run_ticket_locked(
                    ticket,
                    space_id=space_id,
                    page_id=page_id,
                    max_pages=max_pages,
                    repo=repo,
                    base_branch=base_branch,
                    worktree_path=worktree_path,
                    fetch=fetch,
                    remote=remote,
                    mode=mode,
                    max_steps=max_steps,
                    max_seconds=max_seconds,
                    max_resume_rounds=max_resume_rounds,
                    task_mode=task_mode,
                    force=force,
                    mcp_config=mcp_config,
                    agent_entry=agent_entry or AGENT_ENTRY,
                )
            except Exception as exc:
                result = _result(
                    ticket,
                    "failed",
                    f"runner 异常：{type(exc).__name__}: {exc}",
                    started_at=started,
                )
                if directory.is_dir():
                    return _write_final(directory, result)
                return result
    except TicketBusy as exc:
        return _result(
            ticket,
            "blocked",
            str(exc),
            started_at=started,
            busy=True,
        )


def run_once(
    *,
    tickets: list[str] | None = None,
    limit: int = 1,
    states: tuple[str, ...] | None = None,
    role: str = "all",
    **ticket_options: Any,
) -> dict[str, Any]:
    """Run one discovery pass (or explicit tickets) and return a report."""
    started = _now()
    if tickets:
        ids = [str(t) for t in tickets]
    else:
        candidates = rdc.query_my_candidates(
            states=states or rdc.STATES,
            role=role,
        )
        ids = []
        force = bool(ticket_options.get("force"))
        for candidate in candidates:
            ticket_id = candidate.get("id")
            if not ticket_id:
                continue
            ticket_id = str(ticket_id)
            if not force:
                directory = workflow.case_dir(ticket_id)
                if _final_runner_state(directory):
                    # Skip already-finished tickets before applying --limit,
                    # otherwise the same top ticket can starve other work.
                    continue
            ids.append(ticket_id)
            if len(ids) >= max(1, int(limit)):
                break
    items: list[dict[str, Any]] = []
    for ticket in ids:
        try:
            items.append(run_ticket(ticket, **ticket_options))
        except Exception as exc:
            items.append(
                _result(
                    ticket,
                    "failed",
                    f"runner 异常：{type(exc).__name__}: {exc}",
                )
            )
    counts = {
        status: sum(1 for item in items if item.get("status") == status)
        for status in FINAL_STATUSES
    }
    return {
        "ok": counts["failed"] == 0,
        "once": True,
        "started_at": started,
        "finished_at": _now(),
        "tickets": ids,
        "items": items,
        "counts": counts,
    }
