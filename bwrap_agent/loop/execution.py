"""工具执行、并发批次、审批与用户提问相关方法。"""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Callable, TYPE_CHECKING

from .. import config, llm
from ..llm import prompts
from ..core import tools
from ..core.isolation import escalation
from ..core.runtime import write_intent
from ..core.interaction.ask_user import AskRequest, AskResult, AskUserHandler, prompt_user
from ..core.interaction.inbox import AgentInbox, InboxMessage, render_inbox_content
from ..core.runtime.jobs import JobRegistry, job_notification_message
from ..core.runtime.budget import TimeBudget
from ..memory.instructions import InstructionChain
from ..memory.store import MemoryStore
from ..core.isolation.policy import PROJECT_ROOT, Policy, build_policy
from ..skills import SkillRegistry, render_catalog, render_skill_content
from ..config.settings import ModelSettings
from ..session import compaction, runlog, session
from ..ui import console
from ..ui.color import CYAN, MAGENTA, RED, YELLOW

from .helpers import (
    _ToolJob, TurnStuck, TurnSameError, TurnBrokenArgs, TurnTruncated,
    TurnCancelled,
    Approve, _is_denial_reply, _is_failed_reply, _is_argument_error_result,
    _error_signature, _denial_kind, _escalation_of, _parse_tool_arguments,
    _abbreviate_arguments, _subject_of_tool_call, _step_outcome_for,
    _take_finished_result, _first_user_text,
)
from .context import ContextMixin

if TYPE_CHECKING:
    from ..core.runtime.runtime import AgentRuntime


class ExecutionMixin:
    sess: session.Session
    policy: Policy
    verbose: bool
    messages: list[dict]
    skills: SkillRegistry
    jobs: JobRegistry
    todos: dict
    todos_digest: str
    approve: Approve
    ask_handler: AskUserHandler
    steering: Callable[[], list[str | InboxMessage]] | None
    inbox: AgentInbox | None
    agents: "AgentRuntime | None"
    agent_id: str | None
    cancel_event: threading.Event | None
    tool_pipeline: tools.ToolPipeline | None
    step: int
    finish_reason: str | None
    budget: compaction.Budget
    time_budget: TimeBudget
    model_settings: ModelSettings
    _explicit_model_settings: ModelSettings | None

    compactions: int
    forced_compactions: int
    last_compact_step: int

    repeat_sig: str | None
    repeat_tool: str
    same_count: int
    last_ok: bool
    repeat_noted: bool
    retry_noted: bool

    error_signatures: dict[str, int]
    error_sig: str | None
    error_display: str
    error_tool: str
    same_error_noted: bool

    invalid_args: int
    invalid_noted: bool
    denials: int

    specs: list[dict]

    def _stream_text(self, text: str) -> None:
        """把模型流式正文直接写到 stdout，并记录本轮响应已流式输出。"""
        if not text:
            return
        self._streamed_this_response = True
        self._current_stream_text += text
        print(text, end="", flush=True)
        self._stream_line_open = not text.endswith("\n")

    def _finish_stream_line(self) -> None:
        """一次流式响应结束后补齐换行，避免下一条进度/工具输出粘在正文末尾。"""
        if self._stream_line_open:
            print(flush=True)
            self._stream_line_open = False

    def _inject_steering(self, step: int) -> None:
        """在上一步收尾、下一步请求模型前，注入用户排队的普通文本。"""
        messages = self._claim_steering()
        if not messages:
            return
        try:
            self._append_steering(step, messages)
        except BaseException:
            if self.inbox is not None:
                self.inbox.release(messages)
            raise
        if self.inbox is not None:
            self.inbox.commit(messages)

    def _inject_job_notifications(self, step: int) -> None:
        """在 step 边界注入已完成的后台任务通知（模型下一步可见）。

        通知先作为统一 ``InboxMessage`` 进入本 agent 的收件箱，再 claim 并
        写入模型上下文；成功后 commit，异常时 release，确保信封和 metadata
        与用户输入走同一条持久化生命周期。
        """
        notes = self.jobs.drain_notifications()
        if not notes:
            return
        messages = [job_notification_message(note) for note in notes]
        if self.inbox is not None:
            for message in messages:
                self.inbox.put_steering(message)
            claimed = self.inbox.claim_steering()
            try:
                self._append_steering(step, claimed)
            except BaseException:
                self.inbox.release(claimed)
                raise
            self.inbox.commit(claimed)
        else:
            self._append_steering(step, messages)
        for note in notes:
            self.sess.event(
                "job/finished",
                turn=self.sess.turn_no,
                turn_id=self.sess.turn_id,
                step=step,
                job_id=note.get("job_id"),
                exit_code=note.get("exit_code"),
                killed=note.get("killed", False),
                kill_reason=note.get("kill_reason"),
                elapsed_s=note.get("elapsed_s"),
                log_path=note.get("display_log") or note.get("log_path"),
            )
            if self.verbose:
                console.heartbeat(
                    f"[job] 第 {step} 步注入后台任务完成通知：{note.get('job_id')}"
                )

    def _claim_steering(self) -> list[InboxMessage]:
        """取走当前排队的插话；兼容旧字符串回调和新的 InboxMessage。"""
        messages = list(self._pending_steering)
        self._pending_steering.clear()
        if self.inbox is not None:
            messages.extend(self.inbox.claim_steering())
        if self.steering is not None:
            for item in self.steering():
                if isinstance(item, InboxMessage):
                    messages.append(item)
                    continue
                content = str(item).strip()
                if content:
                    messages.append(InboxMessage(
                        text=content, kind="steer", sender="user"))
        return messages

    def _append_steering(self, step: int, messages: list[InboxMessage]) -> None:
        """把取出的插话作为 user 消息追加到下一步上下文。"""
        for message in messages:
            content = render_inbox_content(message)
            self.messages.append({"role": "user", "content": content})
            self.sess.user_inject(
                content, step=step,
                sender=message.sender,
                message_kind=message.kind,
                source_type=message.source_type,
                message_id=message.message_id,
                raw_content=message.text,
                metadata=message.metadata,
            )
            if self.verbose:
                if message.sender == "user" and message.kind in ("user", "steer"):
                    label = "用户补充"
                else:
                    label = f"{message.kind} 消息（{message.sender}）"
                console.heartbeat(f"[steering] 第 {step} 步注入{label}：{content[:80]}")

    def _run_step(self, step: int) -> tuple[bool, str]:
        """跑一步；返回 (是否已给出最终回答, 回答内容)。"""
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise TurnCancelled("agent 已请求中断")
        self._inject_job_notifications(step)
        ContextMixin._maybe_compact_context(self, step)
        ContextMixin._refresh_instructions(self, step)
        ContextMixin._refresh_memory(self, step)
        ContextMixin._refresh_skills(self, step)
        self._inject_time(step)
        self._inject_steering(step)
        if self.verbose:
            console.heartbeat(f"[llm] 第 {step} 步：请求模型 …")
        started = time.monotonic()
        self.sess.step_start(step, n_messages=len(self.messages))
        calls: list[dict] = []
        results = [0]
        outcome = "completed"
        try:
            if self.cancel_event is not None and self.cancel_event.is_set():
                raise TurnCancelled("agent 已请求中断")
            message = self._ask_model(step)
            if self.cancel_event is not None and self.cancel_event.is_set():
                raise TurnCancelled("agent 已请求中断")
            calls = message.get("tool_calls") or []
            if calls and self.finish_reason == "length":
                # 输出被截断时工具参数可能不完整（常见于长 content 变成 {}）。
                # 不执行这些调用，也不把带 tool_calls 的 assistant 消息写进历史：
                # 否则会留下一个没有结果的 tool call，并让模型误以为调用已发生。
                names = [
                    ((call.get("function") or {}).get("name") or "?")
                    for call in calls
                ]
                self.sess.event(
                    "output_truncated", step=step,
                    max_tokens=self._max_output_tokens(),
                    empty=not bool(str(message.get("content") or "").strip()),
                    truncated_tool_calls=len(calls),
                    tools=names,
                )
                note = prompts.TRUNCATED_TOOL_CALL_NOTE
                self.messages.append({"role": "user", "content": note})
                self.sess.notice(note, step=step)
                calls = []
                return False, ""
            if not calls:
                if (self._structured_capture is not None
                        and not self._structured_capture.get("called")):
                    if self.finish_reason == "length":
                        self.sess.event(
                            "output_truncated", step=step,
                            max_tokens=self._max_output_tokens(),
                            empty=not bool(
                                str(message.get("content") or "").strip()))
                    self.messages.append(message)
                    self.sess.assistant(message, step=step)
                    note = prompts.STRUCTURED_OUTPUT_REQUIRED
                    self.messages.append({"role": "user", "content": note})
                    self.sess.notice(note, step=step)
                    return False, ""
                return True, self._close_turn_with_answer(step, message)
            self.messages.append(message)
            self.sess.assistant(message, step=step)
            self._dispatch_calls(calls, step, results)
            if (self._structured_capture is not None
                    and self._structured_capture.get("called")):
                value = self._structured_capture["value"]
                answer = json.dumps(value, ensure_ascii=False, sort_keys=True)
                self._answer_fallback = False
                self.messages.append({"role": "assistant", "content": answer})
                self.sess.assistant({"role": "assistant", "content": answer},
                                    step=step)
                validator_results = self._structured_capture.get(
                    "validator_results")
                self.sess.event("structured_output", step=step, value=value,
                                answer=answer, validators=validator_results)
                return True, self._close_turn_completed(answer, step)
            return False, ""
        except BaseException as exc:      # 先定 outcome，再原样上抛
            outcome = _step_outcome_for(exc)
            raise
        finally:
            self.sess.step_end(step, outcome=outcome, tool_calls=len(calls),
                               tool_results=results[0],
                               n_messages=len(self.messages),
                               elapsed_s=round(time.monotonic() - started, 3))
            self._last_visible_at = time.monotonic()

    def _inject_time(self, step: int) -> None:
        """每步末尾追加当前时间提醒（带距上一条模型可见消息的间隔）。

        ephemeral 消息不落 session 事件，只在本次请求的尾部出现；已有消息前缀
        不修改，provider 的前缀 KV cache 仍可复用。
        """
        now = time.monotonic()
        elapsed = (None if self._last_visible_at is None
                   else max(0.0, now - self._last_visible_at))
        self.messages.append(
            compaction.ephemeral_message(prompts.time_message(elapsed_s=elapsed)))

    def _ask_model(self, step: int) -> dict:
        """请求模型；provider 报上下文溢出就先强折一次再试。

        重试放在循环里而不是 except 分支里：否则「折完再试仍然溢出」会直接从
        except 分支抛出去，`MAX_FORCED_PER_TURN` 永远用不上，等于没有上限。
        """
        usage: dict = {}
        finish: dict = {}
        sent = list(self.messages)
        while True:
            self._streamed_this_response = False
            self._current_stream_text = ""
            try:
                # 只有设了墙钟预算才传 timeout：没设时保持旧调用形状，
                # 测试里那些 `def fake(messages, specs, **kw)` 的假实现才不会被搅动
                timeout = self._request_timeout()
                # 剩余墙钟还高于默认单次超时时，不改变旧调用形状（timeout 缺省
                # 就是 REQUEST_TIMEOUT），既省参数也兼容测试里的假实现。
                request_timeout = float(self.model_settings.request_timeout)
                if timeout is not None and timeout < request_timeout:
                    extra = {"timeout": timeout}
                else:
                    extra = {}
                if self.verbose:
                    extra["on_text"] = self._stream_text
                if self._explicit_model_settings is not None:
                    extra["settings"] = self._explicit_model_settings
                try:
                    message = llm.complete(self.messages, self.specs,
                                           log=self.sess.log,
                                           usage_out=usage, finish_out=finish, **extra)
                finally:
                    self._finish_stream_line()
                self._last_streamed_text = (
                    self._current_stream_text if self._streamed_this_response else ""
                )
                break
            except compaction.ContextOverflowError as exc:
                self.sess.event(
                    "compaction_forced", step=step, error=str(exc)[:300],
                    attempt=self.forced_compactions + 1,
                    limit=compaction.MAX_FORCED_PER_TURN)
                if not ContextMixin._maybe_compact_context(self, step, force=True):
                    # 强折额度用完（或折不出净收益）：不要再撞同一个必然失败的
                    # 请求，把原因讲清楚抛给上层（cli 会记 turn/end error）。
                    if self.forced_compactions >= compaction.MAX_FORCED_PER_TURN:
                        raise RuntimeError(
                            f"上下文仍然超限：本轮已强制折叠 "
                            f"{self.forced_compactions} 次，不再继续"
                            f"（原始错误：{exc}）") from exc
                    raise
                sent, usage, finish = list(self.messages), {}, {}
        self.finish_reason = finish.get("reason")
        actual = int(usage.get("prompt_tokens") or 0)
        # 调用前的估算值：有锚点时它应当贴着 actual，日志里能一眼看出校准是否还在工作
        est_before = self.budget.estimate_context(sent, self.specs)
        if self.budget.observe_usage(actual, sent, self.specs):
            # 校准审计：只有数字、没有正文；--resume 靠它把锚点带回来
            self.sess.event("budget/observed", step=step, tokens=actual,
                            est=est_before, est_raw=self.budget.last_raw,
                            factor=round(self.budget.factor, 3))
        return message

    def _request_timeout(self) -> float | None:
        """单次模型调用的 HTTP 超时：不超剩余墙钟。"""
        left = self.time_budget.remaining()
        timeout = float(self.model_settings.request_timeout)
        return None if left is None else max(1.0, min(left, timeout))

    def _dispatch_calls(self, calls: list[dict], step: int, results: list[int]) -> None:
        for batch in self._split_into_batches(calls):
            if (self._structured_capture is not None
                    and self._structured_capture.get("called")):
                for call in batch:
                    self._skip_after_structured(call, step)
                    results[0] += 1
                continue
            try:
                if len(batch) == 1:
                    self._run_single_call(batch[0], step)
                else:
                    self._run_parallel_batch(batch, step)
            finally:
                # 中断也要记账：每段的调用都有配对结果（真实结果或中断占位）
                results[0] += len(batch)
        if self.denials >= config.MAX_DENIALS:
            self._trip_denial_breaker(step)
        # 提示放在整批结果之后：tool_calls 与 tool 消息必须紧挨着，不能在中间插 user
        self._sync_todos(step)
        self._check_for_no_progress(step)

    def _skip_after_structured(self, call: dict, step: int) -> None:
        """结构化结果已提交后，同响应剩余调用只记配对，不再执行。"""
        function = call.get("function") or {}
        name = function.get("name") or ""
        raw = function.get("arguments") or ""
        call_id = call.get("id") or ""
        args = _parse_tool_arguments(raw)
        if args is None:
            self._record_broken_arguments(call_id, name, raw, step)
            return
        self._track_call_signature(name, args)
        self.sess.tool_call(call_id, name, step=step,
                            subject=_subject_of_tool_call(name, args),
                            args_chars=len(raw))
        text = prompts.STRUCTURED_OUTPUT_CLOSED
        self.sess.tool_result(call_id, name, text, step=step, ok=False)
        self.messages.append({"role": "tool", "tool_call_id": call_id,
                              "content": text})

    def _sync_todos(self, step: int, *, reason: str | None = None) -> None:
        """清单变了才注入一次（和指令/记忆一样按 digest 比），没变就一个 token 都不花。

        ``reason`` 只进日志：折叠吞掉旧清单后的补注入标 ``after-compaction``，
        复盘时能和普通的「清单更新」区分开。
        """
        items = self.todos.get("todos") or []
        digest = json.dumps(items, ensure_ascii=False, sort_keys=True)
        if not items or digest == self.todos_digest:
            return
        self.todos_digest = digest
        # 结构事件：把最新快照写进会话日志，跨 turn/resume 可恢复。
        self.sess.todo_write(items, step=step, reason=reason)
        rendered = tools.render_todos(items)
        self.messages.append(compaction.ephemeral_user(
            f"{prompts.TODO_HEADER}\n{rendered}"))

    def _check_for_no_progress(self, step: int) -> None:
        """三种「没有进展」的形态，阈值与文案都不同。

        「重复」与「重试」共用同一个连续计数 `same_count`，区别只在最近一次
        结果的成败：成功还重发 = 原地打转（3 提醒 / 5 停）；失败后重发 = 重试
        （5 提醒 / 8 停，给网络抖动留余量）。判定放在整批跑完之后，所以同一批
        里重复的失败调用不会被误当成「重试」。
        """
        if self.invalid_args >= config.INVALID_STOP:
            self._warn_broken_arguments(step, final=True)
            raise TurnBrokenArgs(self.invalid_args)
        if self.invalid_args >= config.INVALID_WARN and not self.invalid_noted:
            self._warn_broken_arguments(step)
        same_error_count = (self.error_signatures.get(self.error_sig, 0)
                            if self.error_sig else 0)
        if same_error_count >= config.SAME_ERROR_STOP:
            self._warn_same_error(step, final=True)
            raise TurnSameError(self.error_tool, self.error_display, same_error_count)
        if (same_error_count >= config.SAME_ERROR_WARN
                and not self.same_error_noted):
            self.same_error_noted = True
            self._warn_same_error(step)
        if self.last_ok:
            reprise = (config.REPEAT_WARN, config.REPEAT_STOP, self.repeat_noted)
            note = self._warn_repeat
        else:
            reprise = (config.RETRY_WARN, config.RETRY_STOP, self.retry_noted)
            note = self._warn_retry
        warn, stop, noted = reprise
        if self.same_count >= stop:
            note(step, final=True)      # 停之前也留一条痕迹给人看
            raise TurnStuck(self.repeat_tool, self.same_count)
        if self.same_count >= warn and not noted:
            note(step)

    def _split_into_batches(self, calls: list[dict]) -> list[list[dict]]:
        """把一次响应里的调用切成执行段。

        相邻的只读调用合成一段并发跑；写文件、跑命令、会弹审批的调用单独成段，
        并把它当成屏障——前一段必须全部落地，它才开始。
        """
        segments: list[list[dict]] = []
        batch: list[dict] = []
        for call in calls:
            if not self._can_join_batch(call):
                if batch:
                    segments.append(batch)
                    batch = []
                segments.append([call])
                continue
            batch.append(call)
            if len(batch) >= config.MAX_PARALLEL_CALLS:
                segments.append(batch)
                batch = []
        if batch:
            segments.append(batch)
        return segments

    def _can_join_batch(self, call: dict) -> bool:
        """这一个调用能不能进并发段（只看声明，不看结果）。"""
        function = call.get("function") or {}
        name = function.get("name") or ""
        args = _parse_tool_arguments(function.get("arguments") or "")
        permission = tools.TOOL_PERMISSIONS.get(name)
        if permission is None or not self.tool_scope.allows(name, permission):
            return False
        return (args is not None
                and tools.may_run_concurrently(name, args, self.policy))

    def _run_parallel_batch(self, batch: list[dict], step: int) -> None:
        """并发跑一段只读调用；结果按调用序回填，与串行语义完全一致。

        中断时**不能丢已经算出来的结果**：body 一开跑就撤不回来（线程无法被
        外部打断），所以先把池排空，再按调用序把能收的都收掉，没跑起来的补
        一条「未执行」，最后才把中断抛出去。这样日志在中断那一刻就是可重放的，
        `repair_open_turn` 退化成「进程崩了」才用的兜底。
        """
        jobs = [job for job in (self._prepare_call(c, step) for c in batch) if job]
        if not jobs:
            return
        if len(jobs) == 1:
            self._execute_prepared_call(jobs[0], step)
            return
        if self.verbose:
            names = ", ".join(job.name for job in jobs)
            console.heartbeat(f"[parallel] {len(jobs)} 个只读工具并发：{names}")
        started = time.monotonic()
        pool = ThreadPoolExecutor(max_workers=len(jobs))
        futures = [pool.submit(self._time_tool_call, job.name, job.args) for job in jobs]
        settled: list[tuple[str, float] | None] = [None] * len(jobs)
        failure = self._await_in_call_order(futures, settled)
        # 中断后照样等 body 跑完：批里只有只读工具（写操作和 shell 是屏障，
        # 根本不进批），排队的那几次也是毫秒级，等它交结果比造一条「未执行」
        # 占位有用。真卡住还有第二次 Ctrl+C 直接退出。
        pool.shutdown(wait=True)
        self.sess.event("parallel_batch", step=step, size=len(jobs),
                        tools=[job.name for job in jobs],
                        elapsed_s=round(time.monotonic() - started, 3),
                        aborted=None if failure is None else "interrupted")
        self._settle_batch_in_order(jobs, futures, settled, step)
        if failure is not None:
            raise failure

    def _await_in_call_order(self, futures, settled: list) -> BaseException | None:
        """按调用序等结果；被打断就把中断对象带出去，剩下的留给 `_settle_batch_in_order` 处理。"""
        for index, future in enumerate(futures):
            try:
                settled[index] = future.result()
            except BaseException as exc:      # noqa: BLE001 —— 中断/取消都要原样带出
                if not future.cancelled():
                    return exc
        return None

    def _settle_batch_in_order(self, jobs: list[_ToolJob], futures, settled: list, step: int) -> None:
        """按调用序结算：算完的用真实结果，没跑起来的补占位，绝不留下孤立的 tool/call。

        池已经 shutdown(wait=True)，所以「还没收」不等于「没算完」——先回头
        捡一次，捡到就是真实结果，捡不到才是真的没有结果。
        """
        for job, future, done in zip(jobs, futures, settled):
            picked = done if done is not None else _take_finished_result(future)
            if picked is not None:
                self._settle_call(job, picked[0], picked[1], step)
            else:
                self._settle_interrupted_call(job, step, not future.cancelled())

    def _settle_interrupted_call(self, job: _ToolJob, step: int, started: bool) -> None:
        """中断时补的占位结果：写操作和只读操作的可信度不一样，文案要分开。"""
        if not started:
            text, mark = session.INTERRUPT_MARK, "before-start"
        elif job.name in session.WRITE_TOOLS:
            text, mark = session.INTERRUPT_MARK_WRITE, "unknown"
        else:
            text, mark = session.INTERRUPT_MARK_STARTED, "unknown"
        self.sess.tool_result(job.call_id, job.name, text, step=step, ok=False,
                              aborted=mark)
        # 配对不能只落在事件里：本轮 messages 也要有对应的 tool 消息
        self.messages.append({"role": "tool", "tool_call_id": job.call_id,
                              "content": text})
        if self.verbose:
            console.heartbeat(f"[abort] {job.name} 未完成：{text}")

    def _time_tool_call(self, name: str, args: dict) -> tuple[str, float]:
        started = time.monotonic()
        return self._invoke_tool(name, args), time.monotonic() - started

    def _warn_repeat(self, step: int, *, final: bool = False) -> None:
        self.repeat_noted = True
        self._emit_no_progress(
            step, final=final, kind="repeat_warning", tag="无进展",
            note=prompts.repeat_note(self.repeat_tool, self.same_count),
            repeats=self.same_count)

    def _warn_retry(self, step: int, *, final: bool = False) -> None:
        self.retry_noted = True
        self._emit_no_progress(
            step, final=final, kind="retry_warning", tag="反复重试",
            note=prompts.retry_note(self.repeat_tool, self.same_count),
            repeats=self.same_count)

    def _warn_same_error(self, step: int, *, final: bool = False) -> None:
        count = self.error_signatures.get(self.error_sig or "", 0)
        note = prompts.same_error_note(
            self.error_tool, self.error_display, count, final=final)
        if not final:
            self.messages.append({"role": "user", "content": note})
            self.sess.notice(note, step=step)
        self.sess.event(
            "same_error_warning", step=step, tool=self.error_tool,
            error=self.error_display, repeats=count, final=final or None)
        if self.verbose:
            tag = "同类错误" if not final else "同类错误·收口"
            print(f"\n[{tag}] {note}")

    def _warn_broken_arguments(self, step: int, *, final: bool = False) -> None:
        self.invalid_noted = True
        self._emit_no_progress(
            step, final=final, kind="invalid_args_warning", tag="参数不合法",
            note=prompts.invalid_note(self.invalid_args),
            repeats=self.invalid_args)

    def _emit_no_progress(self, step: int, *, final: bool, kind: str, tag: str,
                          note: str, repeats: int) -> None:
        """`final=True` 只留事件与终端痕迹：马上要收口，注入的消息没人会读到。"""
        if not final:
            self.messages.append({"role": "user", "content": note})
            self.sess.notice(note, step=step)
        self.sess.event(kind, step=step, tool=self.repeat_tool,
                        repeats=repeats, final=final or None)
        if self.verbose:
            print(f"\n[{tag}] {note}")

    def _track_call_signature(self, name: str, args: dict) -> None:
        """记一次「工具 + 参数」签名；与上一次相同就累加次数。

        参数为空对象（无参工具）同样成立：签名是 `名字\x00{}`，不会因为
        「没有参数」而被当成「不重复」。
        """
        # 用规范化 JSON 比较：模型两次给出的参数格式可能不同，语义相同即算重复
        sig = name + "\x00" + json.dumps(args, sort_keys=True, ensure_ascii=False)
        if sig == self.repeat_sig:
            self.same_count += 1
            return
        self.repeat_sig = sig
        self.repeat_tool = name
        self.same_count = 1
        self.repeat_noted = False
        self.retry_noted = False

    def _run_single_call(self, call: dict, step: int) -> None:
        job = self._prepare_call(call, step)
        if job is not None:
            self._execute_prepared_call(job, step)

    def _execute_prepared_call(self, job: _ToolJob, step: int) -> None:
        try:
            text, elapsed = self._time_tool_call(job.name, job.args)
        except BaseException:      # noqa: BLE001 —— 中断先补配对结果，再把中断抛出去
            self._settle_interrupted_call(job, step, started=True)
            raise
        self._settle_call(job, text, elapsed, step)

    def _prepare_call(self, call: dict, step: int) -> _ToolJob | None:
        """登记事件、打印标题、记重复；参数不合法就当场回错，不进执行。"""
        function = call.get("function") or {}
        name = function.get("name") or ""
        raw = function.get("arguments") or ""
        call_id = call.get("id") or ""
        args = _parse_tool_arguments(raw)
        if args is None:
            self._record_broken_arguments(call_id, name, raw, step)
            return None
        # 「参数连坏」的清零放到 _settle_call：schema 违规要等工具返回后才知道，
        # 在这里清掉会把它和坏 JSON 混在一起时算错连续次数。
        self._track_call_signature(name, args)
        if self.verbose:
            print(console.paint(f"\n--- 第 {step} 步：{name}({_abbreviate_arguments(args)}) ---", CYAN))
        # 先标「已派发」再进审批/执行：中断时不会把已经落盘的 write_file
        # 误判成「未执行」。
        self.sess.tool_call(call_id, name, step=step,
                            subject=_subject_of_tool_call(name, args), args_chars=len(raw))
        self._record_write_intent(call_id, name, args, step)
        return _ToolJob(call_id=call_id, name=name, args=args)

    def _record_write_intent(self, call_id: str, name: str, args: dict, step: int) -> None:
        """写工具在动手前先记指纹：中断后靠它核对现场，而不是让模型猜。"""
        if not call_id:
            return
        described = write_intent.fingerprint_write(name, args, self.policy)
        if described:
            self.sess.tool_intent(call_id, name, described, step=step)

    def _settle_call(self, job: _ToolJob, text: str, elapsed: float, step: int) -> None:
        """打印结果、落事件、回填 messages；一律在主线程按调用序执行。"""
        if self.verbose:
            print(self._colorize_result(text))
        failed = _is_failed_reply(text) or _error_signature(text) is not None
        self.sess.tool_result(job.call_id, job.name, text, step=step,
                              ok=not failed,
                              elapsed_s=round(elapsed, 3),
                              denial=_denial_kind(text),
                              escalation=_escalation_of(text))
        if job.name == "memory_add" and text.startswith("已记住"):
            self.sess.event("memory_write", step=step, text=str(job.args.get("text", "")))
        if job.name == "skill":
            self._record_skill_load(job, text, step)
        if _is_argument_error_result(text):
            self.invalid_args += 1
        else:
            self.invalid_args = 0
        call_sig = job.name + "\x00" + json.dumps(
            job.args, sort_keys=True, ensure_ascii=False)
        exact_retry = self.same_count > 1 and call_sig == self.repeat_sig
        self._track_error(job.name, text, exact_retry=exact_retry)
        self.denials = self.denials + 1 if _is_denial_reply(text) else 0
        # 下一次同签名调用是「重复」还是「重试」，取决于这一次的成败
        self.last_ok = not failed
        self.messages.append({"role": "tool", "tool_call_id": job.call_id,
                              "content": text})

    def _record_skill_load(self, job: _ToolJob, text: str, step: int) -> None:
        """技能加载结果单独落诊断事件，便于复盘「模型到底加载了哪个技能」。"""
        requested = str(job.args.get("name") or "")
        if text.startswith("<skill_content"):
            skill = self.skills.resolve(requested, self.policy)
            self.sess.event(
                "skill_load", step=step, requested=requested,
                skill=skill.name if skill else requested,
                source=skill.source if skill else "",
                path=str(skill.path) if skill and skill.path else "",
                provider=getattr(skill, "provider", "") if skill else "",
                revision=getattr(skill, "revision", "") if skill else "")
        else:
            self.sess.event("skill_load_failed", step=step, requested=requested,
                            reason=text[:500])

    def _track_error(self, tool: str, text: str, *, exact_retry: bool = False) -> None:
        """累计同类错误；完全相同参数的连续重试交给 repeat/retry 闸门。"""
        parsed = _error_signature(text)
        if parsed is None:
            # 成功结果清零同类错误状态，避免旧错误在下一步误触发收口。
            self.error_signatures.clear()
            self.error_sig = None
            self.error_display = ""
            self.error_tool = ""
            self.same_error_noted = False
            return
        if exact_retry:
            return
        signature, display = parsed
        self.error_signatures[signature] = self.error_signatures.get(signature, 0) + 1
        self.error_sig = signature
        self.error_display = display
        self.error_tool = tool

    def _invoke_tool(self, name: str, args: dict) -> str:
        try:
            runtime = tools.ToolRuntime(
                state=self.todos,
                jobs=self.jobs,
                skills=self.skills,
                scope=self.tool_scope,
                ask_handler=self._ask_user,
                agents=self.agents,
                agent_id=self.agent_id,
                output_capture=self._structured_capture,
                session=self.sess,
            )
            return tools.run_tool(name, args, self.policy,
                                  approve=self._ask_for_approval, runtime=runtime,
                                  pipeline=self.tool_pipeline,
                                  scope=self.tool_scope)
        except Exception as exc:  # 工具层理论上不抛；兜住也保住配对
            return f"错误：工具执行异常：{type(exc).__name__}: {exc}"

    def _colorize_result(self, text: str) -> str:
        if _is_denial_reply(text):
            return console.paint(text[:1000], RED)
        if text.startswith("错误"):
            return console.paint(text[:1000], YELLOW)
        return text[:1000]

    def _record_broken_arguments(self, call_id: str, name: str, raw: str, step: int) -> None:
        self.sess.event("tool_args_invalid", step=step, name=name, args=raw)
        self.sess.tool_result(call_id, name, prompts.INVALID_ARGS_HINT, step=step,
                              ok=False, invalid=True)
        self.messages.append({"role": "tool", "tool_call_id": call_id,
                              "content": prompts.INVALID_ARGS_HINT})
        self.denials = 0
        self.invalid_args += 1
        self.last_ok = False

    def _trip_denial_breaker(self, step: int) -> None:
        note = prompts.breaker_note(self.denials)
        self.messages.append({"role": "user", "content": note})
        self.sess.notice(note, step=step)
        if self.verbose:
            print(f"\n[熔断] {note}")
        self.sess.event("breaker", step=step, denials=self.denials)
        self.denials = 0

    def _ask_for_approval(self, req) -> bool:
        """审批前后各落一条事件；等待审批的时间不计入墙钟预算。"""
        step = self.step
        self.sess.approval_asked(req, step=step)
        started = time.monotonic()
        try:
            granted = bool(self.approve(req))
        except BaseException as exc:
            waited = time.monotonic() - started
            self._extend_wall_clock_for_wait(waited)
            self.sess.approval_decided(
                req, "error", step=step,
                error=f"{type(exc).__name__}: {exc}",
                elapsed_s=round(waited, 3))
            raise
        waited = time.monotonic() - started
        self._extend_wall_clock_for_wait(waited)
        self.sess.approval_decided(
            req, "granted" if granted else "denied", step=step,
            elapsed_s=round(waited, 3))
        return granted

    def _ask_user(self, req: AskRequest) -> AskResult:
        """结构化提问前后落审计事件；等待用户的时间不计入墙钟预算。"""
        step = self.step
        self.sess.event(
            "ask_user/asked", step=step, question=req.question,
            options=[{"label": option.label, "description": option.description}
                     for option in req.options],
            multi_select=req.multi_select)
        started = time.monotonic()
        try:
            result = self.ask_handler(req)
        except BaseException as exc:
            waited = time.monotonic() - started
            self._extend_wall_clock_for_wait(waited)
            self.sess.event(
                "ask_user/answered", step=step, status="error",
                error=f"{type(exc).__name__}: {exc}",
                elapsed_s=round(waited, 3))
            raise
        waited = time.monotonic() - started
        self._extend_wall_clock_for_wait(waited)
        self.sess.event(
            "ask_user/answered", step=step, status=result.status,
            answer=result.answer[:500], source=result.source,
            reason=result.reason, elapsed_s=round(waited, 3))
        return result
