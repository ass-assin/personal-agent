"""TurnRunner 生命周期与入口。"""

from __future__ import annotations

import json
import copy
import dataclasses
import threading
import time
from typing import Callable, TYPE_CHECKING

from .. import config, llm
from ..llm import prompts
from ..core import tools
from ..core.isolation import escalation
from ..core.interaction import ask_user as ask_user_mod
from ..core.interaction import inbox as inbox_mod
from ..core.runtime import jobs as jobs_mod
from ..core.runtime import budget as budget_mod
from ..core.runtime import validators as validators_mod
from ..memory import instructions as instructions_mod
from ..memory import store as memory_mod
from ..core.isolation import policy as policy_mod
from .. import skills as skills_mod
from ..config import settings as settings_mod
from ..session import compaction, runlog, session
from ..ui import console
from ..ui.color import CYAN, MAGENTA, RED, YELLOW

from . import helpers
from .execution import ExecutionMixin
from .context import ContextMixin

if TYPE_CHECKING:
    from ..core.runtime.runtime import AgentRuntime


class TurnRunner(ExecutionMixin, ContextMixin):
    """跑一个 turn。构造后调用 run(history)，返回模型最终回答。"""

    def __init__(self, sess: session.Session, policy: policy_mod.Policy, *,
                 mcp=None,
                 verbose: bool = True,
                 approve: helpers.Approve = escalation.ask_for_approval,
                 ask_handler: ask_user_mod.AskUserHandler = ask_user_mod.prompt_user,
                 max_steps: int | None = None,
                 max_seconds: float | None = None,
                 checkpoint_fraction: float | None = None,
                 checkpoint_artifact: str | None = None,
                 instructions: instructions_mod.InstructionChain | None = None,
                 skills: skills_mod.SkillRegistry | None = None,
                 steering: Callable[[], list[str | inbox_mod.InboxMessage]] | None = None,
                 inbox: inbox_mod.AgentInbox | None = None,
                 jobs: jobs_mod.JobRegistry | None = None,
                 agents: "AgentRuntime | None" = None,
                 agent_id: str | None = None,
                 cancel_event: threading.Event | None = None,
                 tool_scope: tools.ToolScope | None = None,
                 tool_pipeline: tools.ToolPipeline | None = None,
                 run_config: settings_mod.RunConfig | None = None,
                 model_settings: settings_mod.ModelSettings | None = None,
                 prompt_spec: prompts.PromptSpec | None = None,
                 output_schema: dict | None = None,
                 validators: list[dict] | None = None):
        self.sess = sess
        self.policy = policy
        self.mcp = mcp
        self._run_config = run_config
        # 显式传入的配置对象；None 表示默认路径，仍按调用时的 env/config 解析。
        self._explicit_model_settings = (
            model_settings if model_settings is not None
            else (run_config.model if run_config is not None else None)
        )
        self._prompt_spec = (
            prompt_spec if prompt_spec is not None
            else (run_config.prompt if run_config is not None else None)
        )
        raw_validators = (validators if validators is not None
                          else (run_config.validators
                                if run_config is not None else None))
        self.validators = validators_mod.normalize_validators(
            raw_validators, label="validators")
        self._init_output_schema(output_schema)
        self._init_instruction_and_memory(instructions, run_config, policy)
        self._init_turn_settings(
            verbose=verbose, approve=approve, ask_handler=ask_handler,
            steering=steering, inbox=inbox, agents=agents,
            agent_id=agent_id, cancel_event=cancel_event,
            tool_scope=tool_scope, tool_pipeline=tool_pipeline,
            max_steps=max_steps, max_seconds=max_seconds,
            checkpoint_fraction=checkpoint_fraction,
            checkpoint_artifact=checkpoint_artifact, policy=policy,
            run_config=run_config)
        self._init_skills(skills, policy)
        self._init_compaction(run_config, sess)
        self._init_runtime_state(jobs, sess)
        self._init_progress_state()

    def _init_output_schema(self, output_schema: dict | None) -> None:
        self.output_schema = copy.deepcopy(output_schema)
        self._structured_capture = (
            {"schema": self.output_schema, "called": False, "value": None,
             "session": self.sess,
             "validators": copy.deepcopy(self.validators)}
            if self.output_schema is not None else None
        )

    def _init_instruction_and_memory(
            self, instructions: instructions_mod.InstructionChain | None,
            run_config: settings_mod.RunConfig | None,
            policy: policy_mod.Policy) -> None:
        instructions_max_bytes = (
            run_config.instructions_max_bytes if run_config is not None
            else config.INSTRUCTIONS_MAX_BYTES
        )
        memory_budget_bytes = (
            run_config.memory_budget_bytes if run_config is not None
            else config.MEMORY_BUDGET_BYTES
        )
        # 工作区指令记忆：基线在 run() 注入，之后每步只看 digest 变没变
        self.instructions = instructions or instructions_mod.InstructionChain(
            policy_mod.PROJECT_ROOT, policy.cwd,
            max_bytes=instructions_max_bytes, policy=policy)
        self.instructions_digest = ""
        self.instructions_files: dict[str, str] = {}
        # 长期记忆：每轮整份注入（按预算裁最旧的），本轮内 memory_add 改了就在下一步补
        self.memory = memory_mod.MemoryStore(
            policy.memory_path(), budget=memory_budget_bytes)
        self.memory_digest = ""

    def _init_turn_settings(
            self, *, verbose: bool, approve: helpers.Approve,
            ask_handler: ask_user_mod.AskUserHandler,
            steering: Callable[[], list[str | inbox_mod.InboxMessage]] | None,
            inbox: inbox_mod.AgentInbox | None, agents: "AgentRuntime | None",
            agent_id: str | None, cancel_event: threading.Event | None,
            tool_scope: tools.ToolScope | None,
            tool_pipeline: tools.ToolPipeline | None,
            max_steps: int | None, max_seconds: float | None,
            checkpoint_fraction: float | None,
            checkpoint_artifact: str | None,
            policy: policy_mod.Policy,
            run_config: settings_mod.RunConfig | None) -> None:
        self.verbose = verbose
        self.approve = approve
        self.ask_handler = ask_handler
        self.steering = steering
        self.inbox = inbox
        self.agents = agents
        self.agent_id = agent_id
        self.cancel_event = cancel_event
        self._pending_steering: list[inbox_mod.InboxMessage] = []
        self.tool_pipeline = tool_pipeline
        # 0 = 不限制（只靠时间/上下文/无进展检测兜底），None = 用默认预算
        default_max_steps = (
            run_config.max_steps if run_config is not None else config.MAX_STEPS
        )
        self.max_steps = default_max_steps if max_steps is None else max_steps
        # 产物断点提示：预算用到 checkpoint_fraction 时由 harness 主动注入一次
        # 硬提醒（而不是依赖 worker 自己判断 70% 到了没有）。
        self.checkpoint_fraction = checkpoint_fraction
        self.checkpoint_artifact = checkpoint_artifact
        self.policy = self._attach_wall_clock(policy, max_seconds)
        self.tool_scope = (
            tool_scope if tool_scope is not None
            else tools.ToolScope.from_policy(self.policy)
        )

    def _init_skills(
            self, skills: skills_mod.SkillRegistry | None,
            policy: policy_mod.Policy) -> None:
        # 技能目录：每步按 digest 检查是否变化；首次发布后变化时发完整替换目录。
        self.skills = skills or skills_mod.SkillRegistry(self.policy)
        self.skills_digest = ""
        self.skills_published = False
        self.skills_names: set[str] = set()
        self.user_skills = []

    def _init_compaction(
            self, run_config: settings_mod.RunConfig | None,
            sess: session.Session) -> None:
        self.compaction_settings = (
            run_config.compaction if run_config is not None
            else compaction.CompactionSettings.from_env()
        )
        self.budget = self.compaction_settings.make_budget()
        self.budget.restore_anchor(sess.events)   # --resume：把上一条 budget/observed 的锚点取回来

    def _init_runtime_state(
            self, jobs: jobs_mod.JobRegistry | None,
            sess: session.Session) -> None:
        self.messages: list[dict] = []
        self.finish_reason: str | None = None   # 最近一次响应的 finish_reason
        # 流式正文：仅 verbose 模式下把增量内容实时打印；打印过的不再在收口时重复。
        self._streamed_this_response = False
        self._current_stream_text = ""
        self._last_streamed_text = ""
        self._stream_line_open = False
        self._answer_fallback = False
        self.denials = 0
        # 本轮待办（todo_write 写、每步注入一次）；从会话事件恢复上一份快照，
        # 使计划跨 turn/resume 保留。快照结构事件是 todo/write。
        restored_todos = (sess.current_todos()
                          if hasattr(sess, "current_todos") else [])
        self.todos: dict = {"todos": restored_todos}
        self.todos_digest = ""
        self._restored_todos_pending = bool(restored_todos)
        # 后台任务归 session/runtime 所有；turn 结束时不停，session.close() 才回收。
        self.jobs = jobs or sess.jobs
        self.step = 0
        # 上一条模型可见消息（工具结果/助手输出）的时刻；首步为 None。
        # 每步时间提醒用它计算「距上一条模型可见消息」的间隔。
        self._last_visible_at: float | None = None

    def _attach_wall_clock(
            self, policy: policy_mod.Policy,
            max_seconds: float | None) -> policy_mod.Policy:
        """建墙钟预算；有限时把绝对截止时刻挂到策略副本上。

        挂在 policy 上而不是逐层传参：每个工具都拿得到 policy，shell 与 HTTP
        就能就地读剩余时间，调用链不用多一个参数。
        """
        if max_seconds is None:
            seconds = (
                self._run_config.max_seconds if self._run_config is not None
                else config.MAX_SECONDS
            )
        else:
            seconds = max_seconds
        self.time_budget = budget_mod.TimeBudget(float(seconds))
        if not self.time_budget.limited:
            return policy
        return dataclasses.replace(policy, deadline=self.time_budget.deadline)

    @property
    def model_settings(self) -> settings_mod.ModelSettings:
        """本次运行的模型配置；未显式传入时按当前 env/config 解析。"""
        if self._explicit_model_settings is not None:
            return self._explicit_model_settings
        return settings_mod.ModelSettings.from_env()

    def _max_output_tokens(self) -> int:
        """当前生效的输出上限：显式配置看对象，默认路径看全局 config。"""
        settings = self._explicit_model_settings
        return (settings.max_output_tokens if settings is not None
                else config.MAX_OUTPUT_TOKENS)

    def _init_progress_state(self) -> None:
        """无进展检测与预算提醒的那一堆计数器（放在 __init__ 之后单独列出）。"""
        self.compactions = 0
        self.forced_compactions = 0      # 本轮因「上下文溢出」强制折叠的次数
        self.last_compact_step = -compaction.COOLDOWN_STEPS
        # 无进展检测：连续相同的工具+参数。是否「重试」取决于上一次的成败：
        # 上一次成功还重复 → 真·原地打转；上一次失败还重复 → 这是重试，阈值放宽。
        self.repeat_sig: str | None = None
        self.repeat_tool = ""
        self.same_count = 0        # 连续「同工具 + 同参数」的次数（含第一次）
        self.last_ok = True        # 最近一次调用的结果是否成功
        self.repeat_noted = False
        self.retry_noted = False
        # 同类错误：不同参数/工具也可能撞上同一个根因（如 token 失效）。
        # 按签名累计整轮次数，提醒阈值低、停止阈值高；换参数不能绕过。
        self.error_signatures: dict[str, int] = {}
        self.error_sig: str | None = None
        self.error_display = ""
        self.error_tool = ""
        self.same_error_noted = False
        # 参数连坏：模型连续发不合法 JSON，既不算重复也不算拒绝，得单独计数
        self.invalid_args = 0
        self.invalid_noted = False
        self.budget_noted = False
        self.checkpoint_noted = False

    @property
    def specs(self) -> list[dict]:
        """当前该发给模型的工具数组。

        每次取都重新按授予集算：MCP 加载工具后注册表变了，下一步的请求要立刻
        带上新工具。代价是一次很小的列表过滤，比在加载处手动失效缓存可靠。
        """
        specs = tools.specs_for_scope(self.tool_scope, is_root=self._is_root)
        if self.output_schema is None:
            return [spec for spec in specs
                    if spec.get("function", {}).get("name") != "structured_output"]
        rendered: list[dict] = []
        for spec in specs:
            name = spec.get("function", {}).get("name")
            if name != "structured_output":
                rendered.append(spec)
                continue
            item = copy.deepcopy(spec)
            item["function"]["parameters"] = copy.deepcopy(self.output_schema)
            rendered.append(item)
        return rendered

    @property
    def catalog(self) -> str:
        return (self.mcp.catalog_text(self.policy, scope=self.tool_scope)
                if self.mcp is not None else "")

    @property
    def _is_root(self) -> bool:
        """工具可见性按 agent 身份区分：部分工具只给根 agent。"""
        agent = getattr(self.sess, "agent", None)
        return bool(getattr(agent, "is_root", True))

    def _agent_identity(self) -> str:
        """当前 agent 的稳定身份段；没有运行时身份时返回空串。"""
        if self.agents is None or not self.agent_id:
            return ""
        handle = self.agents.get(self.agent_id)
        if handle is None:
            return ""
        descriptor = handle.descriptor
        parent_name = None
        root_name = None
        if descriptor.parent_id:
            parent = self.agents.get(descriptor.parent_id)
            if parent is not None:
                parent_name = parent.name
        if descriptor.root_id:
            root = self.agents.get(descriptor.root_id)
            if root is not None:
                root_name = root.name
        return prompts.agent_identity_context(
            descriptor, parent_name=parent_name, root_name=root_name)

    def run(self, history: list[dict], *, task: str = "",
            resumed: bool = False) -> str:
        system_msg = prompts.system_message(
            self.policy, self.catalog, spec=self._prompt_spec,
            identity=self._agent_identity(),
            guidances=tools.guidance_for_scope(self.tool_scope,
                                               is_root=self._is_root))
        if self.output_schema is not None:
            system_msg = {
                **system_msg,
                "content": (system_msg.get("content") or "")
                + prompts.STRUCTURED_OUTPUT_INSTRUCTION,
            }
            validator_prompt = validators_mod.render_validator_prompt(
                self.validators)
            if validator_prompt:
                system_msg = {
                    **system_msg,
                    "content": (system_msg.get("content") or "")
                    + "\n\n"
                    + validator_prompt,
                }
        self.messages = [
            compaction.ephemeral_message(system_msg),
            *history,
        ]
        self._inject_instructions()
        self._inject_memory()
        self._inject_skills(task=task, history_len=len(history))
        self._inject_restored_todos()
        # 时间不在轮首统一注入：由 `_run_step()` 每步在末尾追加带 elapsed 的
        # ephemeral 提醒，既保持历史前缀稳定，也让长 turn 中时间保持新鲜。
        self._announce_run(history, task, resumed)
        try:
            return self._run_steps()
        except helpers.TurnCancelled:
            self.sess.turn_end("aborted", steps=self.step)
            raise

    def _run_steps(self) -> str:
        step = 1
        while not self.max_steps or step <= self.max_steps:
            self.step = step
            if self.cancel_event is not None and self.cancel_event.is_set():
                raise helpers.TurnCancelled("agent 已请求中断")
            if self.time_budget.expired():
                return self._force_close_turn(
                    "turn_timeout", prompts.TIME_BUDGET_NOTE, "timeout",
                    seconds=round(self.time_budget.max_seconds, 1),
                    spent_s=round(self.time_budget.spent(), 1))
            self._maybe_warn_budget(step)
            self._maybe_warn_time(step)
            self._maybe_checkpoint(step)
            try:
                done, answer = self._run_step(step)
            except helpers.TurnStuck as exc:
                return self._force_close_turn(
                    "turn_stuck", prompts.stuck_note(exc.tool, exc.repeats),
                    "stuck", tool=exc.tool, repeats=exc.repeats)
            except helpers.TurnSameError as exc:
                return self._force_close_turn(
                    "turn_same_error",
                    prompts.same_error_note(exc.tool, exc.error, exc.times, final=True),
                    "stuck", tool=exc.tool, error=exc.error, repeats=exc.times)
            except helpers.TurnBrokenArgs as exc:
                return self._force_close_turn(
                    "turn_args_invalid", prompts.broken_args_note(exc.times),
                    "bad_args", times=exc.times)
            except helpers.TurnTruncated:
                return self._close_turn_truncated(step)
            if done:
                if self.cancel_event is not None and self.cancel_event.is_set():
                    raise helpers.TurnCancelled("agent 已请求中断")
                # DSH 语义：最终回答之后若用户已经插话，插话属于同一 turn 的
                # 下一个 step，不先收口；预算也已用尽时仍按本轮收口，剩余插话
                # 由交互层留到下一轮。
                if ((self.steering is not None or self.inbox is not None)
                        and (not self.max_steps or step < self.max_steps)
                        and not self.time_budget.expired()):
                    messages = self._claim_steering()
                    if messages:
                        # 留到下一步的 _inject_steering 统一注入，保持
                        # budget/time 提醒与插话的原有消息顺序。
                        self._pending_steering.extend(messages)
                        step += 1
                        continue
                return self._close_turn_completed(answer, step)
            step += 1
        return self._force_close_turn("step_budget_exhausted", prompts.BUDGET_NOTE,
                              "give_up")

    def _maybe_warn_budget(self, step: int) -> None:
        """预算用到 80% 时提醒一次：让模型主动收口，而不是被硬截断。"""
        if self.budget_noted or not self.max_steps:
            return
        trigger = max(1, int(self.max_steps * config.STEP_WARN_RATIO))
        if step < trigger:
            return
        self.budget_noted = True
        left = self.max_steps - step + 1
        note = prompts.step_budget_note(left)
        self.messages.append({"role": "user", "content": note})
        self.sess.notice(note, step=step)
        self.sess.event("budget_warning", step=step, max_steps=self.max_steps,
                        left=left)
        if self.verbose:
            console.heartbeat(f"[budget] 第 {step} 步：还剩 {left} 步预算")

    def _maybe_warn_time(self, step: int) -> None:
        """墙钟快用完时提醒一次：让模型自己收口，而不是被硬截断。"""
        tb = self.time_budget
        left = tb.remaining()
        if left is None or tb.warned or left > tb.warn_at():
            return
        tb.warned = True
        note = prompts.time_budget_note(int(left))
        self.messages.append({"role": "user", "content": note})
        self.sess.notice(note, step=step)
        self.sess.event("time_warning", step=step, left_s=round(left, 1),
                        max_seconds=round(tb.max_seconds, 1))
        if self.verbose:
            console.heartbeat(f"[budget] 第 {step} 步：墙钟还剩 {left:.0f}s")

    def _maybe_checkpoint(self, step: int) -> None:
        """预算消耗到 checkpoint_fraction 时注入一次产物落盘硬提醒。"""
        fraction = self.checkpoint_fraction
        if self.checkpoint_noted or fraction is None:
            return
        if not (0 < float(fraction) < 1):
            return
        step_trigger = (
            max(1, int(self.max_steps * fraction)) if self.max_steps else None
        )
        time_trigger = (
            self.time_budget.max_seconds * fraction
            if self.time_budget.max_seconds else None
        )
        step_due = step_trigger is not None and step >= step_trigger
        time_due = (
            time_trigger is not None
            and self.time_budget.spent() >= time_trigger
        )
        if not (step_due or time_due):
            return
        self.checkpoint_noted = True
        remaining = self.time_budget.remaining()
        remaining_s = int(remaining) if remaining is not None else 0
        artifact = (self.checkpoint_artifact or "").strip() or "本任务产物"
        note = prompts.checkpoint_reminder_note(
            artifact=artifact,
            fraction=int(round(float(fraction) * 100)),
            step=step,
            max_steps=self.max_steps,
            remaining_s=remaining_s,
        )
        self.messages.append({"role": "user", "content": note})
        self.sess.notice(note, step=step)
        self.sess.event(
            "checkpoint_reminder", step=step,
            fraction=float(fraction), artifact=artifact,
            remaining_s=remaining_s, max_steps=self.max_steps,
        )
        if self.verbose:
            console.heartbeat(
                f"[checkpoint] 第 {step} 步：预算消耗约 "
                f"{int(round(float(fraction) * 100))}%，提醒落盘 {artifact}"
            )

    def _announce_run(self, history: list[dict], task: str, resumed: bool) -> None:
        sess = self.sess
        sess.event("run_start", task=task, mode=self.policy.mode, resumed=resumed,
                   tools=[s["function"]["name"] for s in self.specs],
                   max_steps=self.max_steps,
                   max_seconds=round(self.time_budget.max_seconds, 1))
        if sess.log.path and self.verbose:
            console.heartbeat(f"[log] {sess.log.path}")
        if not self.verbose:
            return
        print(f"策略：{self.policy.describe()}")
        print(f"工具：{', '.join(s['function']['name'] for s in self.specs)}")
        print(f"任务：{task or helpers._first_user_text(history)}")
        console.rule()

    def _close_turn_with_answer(self, step: int, message: dict) -> str:
        """记录一条最终回答候选；真正收口由 _close_turn_completed 完成。"""
        self._answer_fallback = False
        answer = (message.get("content") or "").strip()
        if self.finish_reason == "length":
            # 截断是事实：哪怕这次有正文，日志也要记下「这段可能不完整」
            self.sess.event("output_truncated", step=step,
                            max_tokens=self._max_output_tokens(), empty=not answer)
            if not answer:
                # 正文为空 = 一个字都没写出来（reasoning 吃光了输出预算）。
                # 空回答不是「最终回答」：补问一次；仍空就如实标 max-tokens。
                self.sess.assistant(message, step=step)   # 留证据，但不进历史
                if self._retry_after_truncation(step):
                    answer = (self.messages[-1].get("content") or "").strip()
                    self._answer_fallback = True
                    return answer
                raise helpers.TurnTruncated()
        self.messages.append(message)
        self.sess.assistant(message, step=step)
        return answer

    def _close_turn_completed(self, answer: str, step: int) -> str:
        if self._answer_fallback:
            self.sess.event("final_answer", step=step, answer=answer,
                            fallback=True)
        else:
            self.sess.event("final_answer", step=step, answer=answer)
        self.sess.turn_end("completed", steps=step, max_steps=self.max_steps)
        self._print_final_answer(answer)
        return answer

    def _print_final_answer(self, answer: str) -> None:
        if self.verbose:
            if answer and answer.strip() == self._last_streamed_text.strip():
                return
            console.heading("最终回答")
            print(answer)

    def _retry_after_truncation(self, step: int) -> bool:
        """截断且正文为空：注入收口提示，不带工具再问一次。返回是否拿到正文。"""
        note = prompts.TRUNCATED_NOTE
        self.messages.append({"role": "user", "content": note})
        self.sess.notice(note, step=step)
        message = self._ask_without_tools()
        if not message:
            return False
        self.messages.append(message)
        self.sess.assistant(message, step=step)
        return bool((message.get("content") or "").strip())

    def _close_turn_truncated(self, step: int) -> str:
        """补问后仍无正文：如实收口为 max-tokens，而不是假装「答完了」。"""
        max_tokens = self._max_output_tokens()
        self.sess.event("turn_truncated", step=step, max_tokens=max_tokens)
        self.sess.turn_end("max-tokens", steps=step, max_tokens=max_tokens)
        if self.verbose:
            print(console.paint(
                f"\n[截断] 第 {step} 步：回答被 max_tokens={max_tokens} 截断，"
                "补问一次仍没有正文；本轮按 max-tokens 结束（--resume 可继续）"))
        return ""

    def _ask_without_tools(self) -> dict:
        finish: dict = {}
        self._streamed_this_response = False
        self._current_stream_text = ""
        extra: dict = {}
        if self.verbose:
            extra["on_text"] = self._stream_text
        if self._explicit_model_settings is not None:
            extra["settings"] = self._explicit_model_settings
        try:
            # 不带工具：逼模型只能回答，不能继续调工具
            try:
                message = llm.complete(self.messages, None, log=self.sess.log,
                                       finish_out=finish, **extra)
            finally:
                self._finish_stream_line()
            self._last_streamed_text = (
                self._current_stream_text if self._streamed_this_response else ""
            )
        except RuntimeError as exc:
            self.sess.event("final_answer_failed", error=str(exc))
            return {}
        self.finish_reason = finish.get("reason")
        return message

    def _force_close_turn(self, event: str, note: str, reason: str, **fields) -> str:
        """收口：注入提示 → 再问一次（不带工具）→ 有回答算 completed，否则按 reason 结束。

        步数用尽和「原地打转」都走这里：不要因为预算到了就丢掉已经做完的工作。
        """
        step = self.step
        self.sess.event(event, step=step, max_steps=self.max_steps, **fields)
        if self.verbose:
            console.heartbeat(f"\n[收口] 第 {step} 步：{event}，请求模型给出最终回答 …")
        self.messages.append({"role": "user", "content": note})
        self.sess.notice(note, step=step)
        message = self._ask_without_tools()
        if message:
            self.messages.append(message)
            self.sess.assistant(message)
        answer = (message.get("content") or "").strip()
        if answer:
            self.sess.event("final_answer", step=step, answer=answer, fallback=True)
            self.sess.turn_end("completed", steps=step, fallback=True,
                               max_steps=self.max_steps)
            self._print_final_answer(answer)
            return answer
        self.sess.event("give_up", step=step, reason=reason, **fields)
        self.sess.turn_end(reason, steps=step, max_steps=self.max_steps, **fields)
        if self.verbose:
            print(console.paint(f"\n[放弃] 第 {step} 步结束（{reason}），未给出最终结论",
                                MAGENTA))
            if self.sess.log.path:
                print(f"      复盘看日志：{self.sess.log.path}")
        return ""
