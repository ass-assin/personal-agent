"""定时任务执行器：轮询到期任务并投递/启动新会话。"""

from __future__ import annotations

import fcntl
import os
import re
import time
from typing import Any

from .. import config, loop, mcp
from ..core.interaction.inbox import InboxMessage
from ..core.isolation.policy import Policy, build_policy
from ..core.isolation.run_scope import apply_run_scope
from ..core.runtime.agent import AgentDescriptor
from ..core.runtime.runtime import AgentRuntime
from ..llm import prompts
from ..session import runlog
from ..session import session as session_mod
from .spool import Spool
from .store import SchedulerStore
from .timing import parse_dt, to_iso, utc_now

AGENT_RESUME_REASONS = frozenset({
    "step_budget_exhausted",
    "turn_timeout",
    "max-tokens",
})


class SchedulerAlreadyRunning(RuntimeError):
    """已经有 scheduler daemon 持有单实例锁。"""


class SchedulerRuntime:
    def __init__(
        self,
        *,
        store: SchedulerStore | None = None,
        spool: Spool | None = None,
        policy: Policy | None = None,
        max_steps: int | None = None,
        max_seconds: float | None = None,
        verbose: bool = True,
        mcp_config: str | None = None,
        no_mcp: bool = False,
        prompt_spec: prompts.PromptSpec | None = None,
    ) -> None:
        self.store = store or SchedulerStore()
        self.spool = spool or Spool(self.store.root / "inbox")
        self.policy = policy
        self.max_steps = config.MAX_STEPS if max_steps is None else max_steps
        self.max_seconds = config.MAX_SECONDS if max_seconds is None else max_seconds
        self.verbose = verbose
        self.mcp_config = mcp_config
        self.no_mcp = no_mcp
        self.prompt_spec = prompt_spec

    # -- 单次轮询 ------------------------------------------------------
    def tick(self, now: Any = None) -> list[dict]:
        now_dt = parse_dt(now) if now is not None else utc_now()
        due = self.store.due(now_dt)
        results: list[dict] = []
        for task in due:
            occurrence = task["next_run_at"]
            try:
                outcome = self._dispatch(task, occurrence)
            except Exception as exc:
                outcome = {
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            record_error = ""
            updated = None
            try:
                updated = self.store.record_occurrence(
                    task["schedule_id"],
                    occurrence,
                    status=outcome.get("status", "failed"),
                    session_id=outcome.get("session_id"),
                    error=outcome.get("error", ""),
                    answer=outcome.get("answer"),
                    ticket_results=outcome.get("ticket_results"),
                    notification_status=outcome.get("notification_status", ""),
                    notification=outcome.get("notification"),
                    now=now_dt,
                )
            except Exception as exc:
                record_error = f"{type(exc).__name__}: {exc}"
            if self.verbose:
                sid = outcome.get("session_id") or "-"
                err = outcome.get("error") or record_error
                print(
                    f"[schedule] {task.get('schedule_id')} {task.get('title')!r} "
                    f"触发 → {outcome.get('status')} session={sid}"
                    + (f" error={err}" if err else ""),
                    flush=True,
                )
            results.append(
                {"task": updated, "outcome": outcome, "record_error": record_error}
            )
        return results

    def _dispatch(self, task: dict, occurrence: str) -> dict:
        target = task.get("target") or "session"
        if target == "session":
            session_id = task.get("session_id")
            if not isinstance(session_id, str) or not session_id:
                return {"status": "failed", "error": "target=session 但没有 session_id"}
            occurrence_dt = parse_dt(occurrence)
            message_id = (
                f"sched-{task.get('schedule_id')}-"
                f"{int(occurrence_dt.timestamp() * 1000)}"
            )
            message = InboxMessage(
                text=(
                    f"[SCHEDULE REMINDER] {task.get('title') or '定时任务'}\n\n"
                    f"{task.get('prompt') or ''}"
                ),
                kind="user",
                sender="scheduler",
                source_type="scheduler",
                message_id=message_id,
                created_at=occurrence_dt.timestamp(),
                metadata={
                    "schedule_id": task.get("schedule_id"),
                    "occurrence_at": to_iso(occurrence_dt),
                    "title": task.get("title"),
                    "target": "session",
                },
            )
            try:
                self.spool.put(session_id, message)
            except Exception as exc:
                return {
                    "status": "failed",
                    "session_id": session_id,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            return {"status": "queued", "session_id": session_id}
        if target in ("new", "new_once"):
            if (task.get("runner") or "fault_fix") == "fault_fix":
                return self._run_fault_fix(task, occurrence)
            return self._run_new_session(task, occurrence)
        return {"status": "failed", "error": f"未知 target：{target}"}

    # -- target=new / new_once -----------------------------------------
    @staticmethod
    def _ticket_ids(prompt: str) -> list[str]:
        seen: set[str] = set()
        ids: list[str] = []
        for match in re.finditer(
            r"(?<![A-Za-z0-9])TCF-\d+(?![A-Za-z0-9])",
            prompt,
            flags=re.IGNORECASE,
        ):
            ticket = match.group(0).upper()
            if ticket not in seen:
                seen.add(ticket)
                ids.append(ticket)
        return ids

    @staticmethod
    def _ticket_result(item: dict) -> dict:
        keys = (
            "ticket",
            "status",
            "reason",
            "phase",
            "next_action",
            "blocked_reason",
            "last_test",
            "attempt",
            "rounds",
            "resume_rounds",
            "last_turn_reason",
            "session_id",
            "session_log",
            "decision",
            "prepared",
            "skipped",
            "skip_reason",
            "busy",
            "started_at",
            "finished_at",
        )
        result = {key: item.get(key) for key in keys if key in item}
        result.setdefault("ticket", item.get("ticket"))
        result.setdefault("status", item.get("status"))
        needs_notification = (
            item.get("status") in ("passed", "waiting_human", "blocked", "failed")
            and not item.get("busy")
            and not item.get("skipped")
        )
        result["notification_status"] = (
            "pending" if needs_notification else "not_required"
        )
        return result

    def _run_fault_fix(self, task: dict, occurrence: str) -> dict:
        try:
            from fault_fix import runner as fault_fix_runner
        except Exception as exc:
            return {
                "status": "failed",
                "error": f"无法加载 fault_fix runner：{type(exc).__name__}: {exc}",
            }
        prompt = str(task.get("prompt") or "")
        tickets = self._ticket_ids(prompt)
        base_policy = self.policy or build_policy("workspace-write")
        mcp_config = None
        if not self.no_mcp:
            if self.mcp_config:
                mcp_config = str(self.mcp_config)
            else:
                from ..mcp.config import DEFAULT_CONFIG_PATH

                default_mcp = DEFAULT_CONFIG_PATH
                if default_mcp.is_file():
                    mcp_config = str(default_mcp)
        max_steps = task.get("max_steps")
        if max_steps is None:
            max_steps = self.max_steps
        max_rounds = task.get("max_rounds")
        if max_rounds is None:
            max_rounds = 3
        try:
            report = fault_fix_runner.run_once(
                tickets=tickets or None,
                limit=1,
                max_steps=int(max_steps),
                max_seconds=self.max_seconds,
                max_rounds=int(max_rounds),
                task_mode=str(task.get("task_mode") or "fix"),
                mode=base_policy.mode,
                mcp_config=mcp_config,
            )
        except Exception as exc:
            return {
                "status": "failed",
                "error": f"fault_fix runner 异常：{type(exc).__name__}: {exc}",
            }
        items = report.get("items") or []
        ticket_results = [
            self._ticket_result(item)
            for item in items
            if isinstance(item, dict)
        ]
        notification: dict[str, Any] = {
            "status": "not_required",
            "receivers": "",
            "tickets": [],
            "message": "",
            "error": "",
            "sent_at": None,
        }
        if any(
            result.get("notification_status") == "pending"
            for result in ticket_results
        ):
            try:
                from fault_fix import notify as fault_fix_notify

                notification = fault_fix_notify.send_results(ticket_results)
            except Exception as exc:
                notification = {
                    **notification,
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            for result in ticket_results:
                if result.get("notification_status") == "pending":
                    result["notification_status"] = str(
                        notification.get("status") or "failed"
                    )
        notification_status = str(notification.get("status") or "failed")
        statuses = [str(result.get("status") or "") for result in ticket_results]
        if not ticket_results:
            status = "skipped"
        elif any(item.get("status") == "failed" for item in ticket_results):
            status = "failed"
        else:
            status = "completed"
        failed_reasons = [
            str(item.get("reason") or item.get("status"))
            for item in ticket_results
            if item.get("status") == "failed"
        ]
        session_id = next(
            (
                item.get("session_id")
                for item in ticket_results
                if item.get("session_id")
            ),
            None,
        )
        answer = (
            "fault_fix: "
            + (", ".join(
                f"{item.get('ticket')}={item.get('status')}"
                for item in ticket_results
            ) or "没有符合条件的故障单")
        )
        return {
            "status": status,
            "session_id": session_id,
            "answer": answer,
            "error": "；".join(failed_reasons)[:1000],
            "ticket_results": ticket_results,
            "notification_status": notification_status,
            "notification": notification,
            "content": {
                "occurrence": occurrence,
                "runner": "fault_fix",
                "tickets": tickets,
                "statuses": statuses,
            },
        }

    def _open_mcp(self, sess: session_mod.Session):
        if self.no_mcp:
            return mcp.McpRuntime({})
        try:
            servers = mcp.load_servers(self.mcp_config)
        except ValueError as exc:
            if self.verbose:
                print(f"[mcp] 配置不可用，本次不接 MCP：{exc}", flush=True)
            return mcp.McpRuntime({})
        if not servers:
            return mcp.McpRuntime({})
        runtime = mcp.McpRuntime(servers, verbose=self.verbose, session=sess)
        runtime.start()
        if runtime.errors and self.verbose:
            detail = "；".join(
                f"{name}（{err}）" for name, err in sorted(runtime.errors.items())
            )
            print(f"[mcp] 以下服务器没有启动：{detail}", flush=True)
        return runtime

    def _run_new_session(self, task: dict, occurrence: str) -> dict:
        task_prompt = str(task.get("prompt") or "")
        base_policy = self.policy or build_policy("workspace-write")
        policy = apply_run_scope(base_policy, task_prompt)
        prompt_spec = self._prompt_spec_for_task(task)
        descriptor = AgentDescriptor.root(prompt=prompt_spec)
        log = runlog.RunLog.create(config.LOG_DIR, agent=descriptor)
        sess = session_mod.Session(log=log)
        agents = AgentRuntime()
        runtime = None
        max_steps = task.get("max_steps")
        if max_steps is None:
            max_steps = self.max_steps
        max_steps = int(max_steps)
        max_rounds = task.get("max_rounds")
        if max_rounds is None:
            max_rounds = 3
        max_rounds = int(max_rounds)
        if max_rounds < 1:
            raise ValueError("max_rounds 必须是正整数")
        try:
            runtime = self._open_mcp(sess)
            root = agents.create_root(session=sess)
            prompt_spec = root.descriptor.prompt or prompt_spec
            agents.configure_dependencies(
                mcp=runtime,
                model_settings=root.descriptor.model,
                prompt_spec=prompt_spec,
                tool_scope=root.descriptor.tool_scope,
            )
            with root.active():
                rounds = 0
                answer = ""
                last_reason: str | None = None
                while True:
                    turn_kwargs: dict[str, Any] = {}
                    if rounds:
                        turn_kwargs = {
                            "messages": sess.render(),
                            "resumed_from": sess.turn_id,
                            "resume_prompt": self._agent_resume_prompt(
                                last_reason, rounds + 1
                            ),
                        }
                    answer = loop.run_turn(
                        task_prompt,
                        **turn_kwargs,
                        policy=policy,
                        verbose=self.verbose,
                        turn_session=sess,
                        max_steps=max_steps,
                        max_seconds=self.max_seconds,
                        mcp=runtime,
                        agents=agents,
                        agent_id=root.agent_id,
                        inbox=root.inbox,
                        cancel_event=root.cancel_event,
                        model_settings=root.descriptor.model,
                        prompt_spec=prompt_spec,
                        tool_scope=root.descriptor.tool_scope,
                        output_schema=root.descriptor.output_schema,
                        validators=root.descriptor.validators,
                    )
                    rounds += 1
                    end = session_mod.last_turn_end(sess.events)
                    last_reason = (end or {}).get("reason")
                    if last_reason not in AGENT_RESUME_REASONS:
                        break
                    if rounds >= max_rounds:
                        break
            if last_reason == "completed":
                status = "completed"
                error = ""
            else:
                status = "failed"
                if last_reason in AGENT_RESUME_REASONS and rounds >= max_rounds:
                    error = (
                        f"已达到最大轮次 {max_rounds}，"
                        f"最后 turn/end.reason={last_reason}"
                    )
                else:
                    error = f"turn/end.reason={last_reason}"
            return {
                "status": status,
                "session_id": sess.session_id,
                "answer": answer,
                "error": error,
                "rounds": rounds,
                "last_turn_reason": last_reason,
            }
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            try:
                end = session_mod.last_turn_end(sess.events)
                if sess.turn_id and (not end or end.get("turn_id") != sess.turn_id):
                    sess.turn_end("error", error=error)
            except Exception:
                pass
            return {
                "status": "failed",
                "session_id": sess.session_id,
                "error": error,
            }
        finally:
            try:
                if runtime is not None:
                    runtime.close()
            except Exception:
                pass
            try:
                agents.close()
            except Exception:
                pass
            try:
                sess.close()
            except Exception:
                pass

    def _prompt_spec_for_task(self, task: dict) -> prompts.PromptSpec | None:
        raw = task.get("task_mode")
        if raw is None:
            return self.prompt_spec
        try:
            mode = prompts.normalize_task_mode(raw)
        except ValueError as exc:
            raise ValueError(f"task_mode 非法：{exc}") from exc
        base = self.prompt_spec or prompts.PromptSpec.from_env()
        return prompts.PromptSpec(
            base=base.base, suffix=base.suffix, task_mode=mode
        )

    @staticmethod
    def _agent_resume_prompt(last_reason: str | None, round_no: int) -> str:
        return (
            f"自动续跑第 {round_no} 轮：上一轮因 turn/end.reason="
            f"{last_reason} 结束。请从中断处继续完成原任务，不要重复已完成"
            "的步骤；完成后给出最终答案。"
        )

    # -- daemon --------------------------------------------------------
    def _acquire_daemon_lock(self):
        self.store.root.mkdir(parents=True, exist_ok=True)
        path = self.store.root / "daemon.lock"
        fh = path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            raise SchedulerAlreadyRunning(
                f"已有 scheduler daemon 在运行（锁：{path}）"
            ) from exc
        try:
            fh.seek(0)
            fh.truncate()
            fh.write(str(os.getpid()))
            fh.flush()
        except OSError:
            pass
        return fh

    def run_forever(
        self,
        *,
        poll_seconds: float = 1.0,
        stop_event: Any = None,
        max_iterations: int | None = None,
    ) -> int:
        fh = self._acquire_daemon_lock()
        interval = max(0.05, float(poll_seconds))
        try:
            if self.verbose:
                print(f"[schedule] daemon 已启动（tasks={self.store.tasks_path}）", flush=True)
            iterations = 0
            while True:
                if stop_event is not None and stop_event.is_set():
                    break
                self.tick()
                iterations += 1
                if max_iterations is not None and iterations >= max_iterations:
                    break
                if stop_event is not None:
                    if stop_event.wait(interval):
                        break
                else:
                    time.sleep(interval)
        except KeyboardInterrupt:
            pass
        finally:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                fh.close()
            except OSError:
                pass
        return 0
