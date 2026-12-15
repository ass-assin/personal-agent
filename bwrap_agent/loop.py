"""一个 turn 的 step 循环（ReAct）：模型 → 工具 → 回填，直到给出最终回答。

分工：
    loop.py        本文件：控制循环、工具派发、熔断、步数兜底、上下文折叠时机
    llm.py         一次模型调用（含重试）
    core/tools.py  单个工具的执行与路径判定
    session/       事件怎么写、怎么折回 messages

一个 turn 的边界由一个 Session 记录：turn_start → 若干 step → turn_end。
"""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Callable

from . import config, llm, prompts
from .core import escalation, tools, write_intent
from .core.jobs import JobRegistry
from .core.budget import TimeBudget
from .memory.instructions import InstructionChain
from .memory.store import MemoryStore
from .core.policy import PROJECT_ROOT, Policy, build_policy
from .skills import SkillRegistry, render_catalog, render_skill_content
from .session import compaction, runlog, session
from .ui import console
from .ui.color import CYAN, MAGENTA, RED, YELLOW

# 审批回调：给一个升权请求，回答批不批（交互模式会注入自己的输入流）
Approve = Callable[[escalation.EscalationRequest], bool]


@dataclass(frozen=True)
class _ToolJob:
    """一个已经登记过事件、等着执行的工具调用。"""

    call_id: str
    name: str
    args: dict



# ---------------------------------------------------------------------------
# 小工具：判定与展平
# ---------------------------------------------------------------------------


class TurnStuck(Exception):
    """同一工具 + 同一参数反复调用：内容不会变，继续跑也没有进展。"""

    def __init__(self, tool: str, repeats: int):
        super().__init__(f"{tool} 连续 {repeats} 次")
        self.tool = tool
        self.repeats = repeats


class TurnBrokenArgs(Exception):
    """连续多次参数不是合法 JSON：模型没有按 schema 输出，再跑也是白烧步数。"""

    def __init__(self, times: int):
        super().__init__(f"连续 {times} 次工具参数不是合法 JSON")
        self.times = times


class TurnTruncated(Exception):
    """输出被 max_tokens 截断、补问一次仍没有正文：本轮没答完，不能标 completed。"""


def _is_denial_reply(text: str) -> bool:
    return text.startswith(("[sandbox: file access denied", "[sandbox: tool not granted",
                            "[sandbox: escalation denied]", "[sandbox: escalation invalid]"))


def _is_failed_reply(text: str) -> bool:
    return _is_denial_reply(text) or text.startswith("错误")


# 审计用：从结果文本认出「这是哪一类拒绝 / 升权有没有生效」。
# 只读前缀和固定短语，不改判定逻辑 —— 判定仍在 tools/escalation 里。
_ESCALATION_MARKS = (
    ("[sandbox: escalation granted]", "granted"),
    ("[sandbox: escalation denied]", "denied"),
    ("[sandbox: escalation invalid]", "invalid"),
    ("[sandbox: escalation ignored]", "ignored"),
)


def _denial_kind(text: str) -> str | None:
    """kernel（内核拒绝，可升权）/ fence / permission / escalation。

    内核与 fence 共用同一个 marker 前缀（这样熔断统计不用改），靠
    `KERNEL_DENIAL_FLAG` 区分 —— 不看「只读文件系统」这种会被 locale
    翻译的文本。
    """
    if text.startswith("[sandbox: file access denied"):
        return "kernel" if escalation.KERNEL_DENIAL_FLAG in text[:160] else "fence"
    if text.startswith("[sandbox: escalation denied]") or _escalation_of(text) == "denied":
        return "escalation"
    if text.startswith("[sandbox: tool not granted]"):
        return "permission"
    return None


def _escalation_of(text: str) -> str | None:
    for prefix, kind in _ESCALATION_MARKS:
        if text.startswith(prefix) or prefix in text[:160]:
            return kind
    return None


def _parse_tool_arguments(raw: object) -> dict | None:
    """空串/坏 JSON 都返回 None：调用方据此告诉模型「参数损坏」。

    不假定 provider 一定给字符串：有的把 ``arguments`` 直接给成对象。
    那是合法意图，不是「参数损坏」，先归一成 dict 再走后面的校验。
    """
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, list):
        return None
    try:
        args = json.loads(raw) if str(raw or "").strip() else {}
    except (json.JSONDecodeError, TypeError):
        return None
    return args if isinstance(args, dict) else None


def _abbreviate_arguments(args: dict) -> str:
    text = json.dumps(args, ensure_ascii=False)
    return text if len(text) <= 100 else text[:97] + "..."


def _subject_of_tool_call(name: str, args: dict) -> str:
    """事件里只留“操作对象”，不留完整参数（完整参数在 assistant 消息里）。"""
    key = "command" if name == "run_shell" else ("name" if name == "skill" else "path")
    value = args.get(key) or ""
    if not isinstance(value, str):
        value = str(value)
    limit = 120 if name == "run_shell" else 200
    return value if len(value) <= limit else value[:limit - 3] + "..."


def _step_outcome_for(exc: BaseException) -> str:
    """异常 → `step/end.outcome`：中断、截断、判定收口、真错误分开记。"""
    if isinstance(exc, KeyboardInterrupt):
        return "aborted"
    if isinstance(exc, TurnTruncated):
        return "truncated"
    if isinstance(exc, TurnStuck):
        return "completed"      # 不是错误，是一种「该收口了」的判定
    return "error"


def _take_finished_result(future) -> tuple[str, float] | None:
    """池排空后回头取一个已完成 future 的结果；取消/未完成/抛错都返回 None。"""
    if future.cancelled() or not future.done():
        return None
    try:
        return future.result()
    except BaseException:      # noqa: BLE001 —— body 自己抛了，没有结果可交
        return None


def _first_user_text(history: list[dict]) -> str:
    for message in history:
        if message.get("role") == "user":
            return message.get("content") or ""
    return ""


# ---------------------------------------------------------------------------
# TurnRunner：一个 turn 的执行器
# ---------------------------------------------------------------------------


class TurnRunner:
    """跑一个 turn。构造后调用 run(history)，返回模型最终回答。"""

    def __init__(self, sess: session.Session, policy: Policy, *,
                 mcp=None,
                 verbose: bool = True,
                 approve: Approve = escalation.ask_for_approval,
                 max_steps: int | None = None,
                 max_seconds: float | None = None,
                 instructions: InstructionChain | None = None,
                 skills: SkillRegistry | None = None):
        self.sess = sess
        self.policy = policy
        self.mcp = mcp
        # 工作区指令记忆：基线在 run() 注入，之后每步只看 digest 变没变
        self.instructions = instructions or InstructionChain(
            PROJECT_ROOT, policy.cwd,
            max_bytes=config.INSTRUCTIONS_MAX_BYTES, policy=policy)
        self.instructions_digest = ""
        self.instructions_files: dict[str, str] = {}
        # 长期记忆：每轮整份注入（按预算裁最旧的），本轮内 memory_add 改了就在下一步补
        self.memory = MemoryStore(policy.memory_path(),
                                  budget=config.MEMORY_BUDGET_BYTES)
        self.memory_digest = ""
        self.verbose = verbose
        self.approve = approve
        # 0 = 不限制（只靠时间/上下文/无进展检测兜底），None = 用默认预算
        self.max_steps = config.MAX_STEPS if max_steps is None else max_steps
        self.policy = self._attach_wall_clock(policy, max_seconds)
        # 技能目录：每步按 digest 检查是否变化；首次发布后变化时发完整替换目录。
        self.skills = skills or SkillRegistry(self.policy)
        self.skills_digest = ""
        self.skills_published = False
        self.skills_names: set[str] = set()
        self.user_skills = []
        self.budget = compaction.Budget.from_env()
        self.budget.restore_anchor(sess.events)   # --resume：把上一条 budget/observed 的锚点取回来
        self.messages: list[dict] = []
        self.finish_reason: str | None = None   # 最近一次响应的 finish_reason
        self.denials = 0
        # 本轮待办（todo_write 写、每步注入一次）。只在内存里，跨轮不保留。
        self.todos: dict = {"todos": []}
        self.todos_digest = ""
        # 后台任务：一轮之内有效，run() 结束时统一 killpg（不留孤儿）
        self.jobs = JobRegistry()
        self.step = 0
        self._init_progress_state()

    def _attach_wall_clock(self, policy: Policy, max_seconds: float | None) -> Policy:
        """建墙钟预算；有限时把绝对截止时刻挂到策略副本上。

        挂在 policy 上而不是逐层传参：每个工具都拿得到 policy，shell 与 HTTP
        就能就地读剩余时间，调用链不用多一个参数。
        """
        seconds = config.MAX_SECONDS if max_seconds is None else max_seconds
        self.time_budget = TimeBudget(float(seconds))
        if not self.time_budget.limited:
            return policy
        return replace(policy, deadline=self.time_budget.deadline)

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
        # 参数连坏：模型连续发不合法 JSON，既不算重复也不算拒绝，得单独计数
        self.invalid_args = 0
        self.invalid_noted = False
        self.budget_noted = False

    @property
    def specs(self) -> list[dict]:
        """当前该发给模型的工具数组。

        每次取都重新按授予集算：MCP 加载工具后注册表变了，下一步的请求要立刻
        带上新工具。代价是一次很小的列表过滤，比在加载处手动失效缓存可靠。
        """
        return tools.specs_for_granted(self.policy.permissions())

    @property
    def catalog(self) -> str:
        return self.mcp.catalog_text(self.policy) if self.mcp is not None else ""

    # -- 入口 ----------------------------------------------------------
    def run(self, history: list[dict], *, task: str = "",
            resumed: bool = False) -> str:
        self.messages = [prompts.system_message(self.policy, self.catalog), *history]
        self._inject_instructions()
        self._inject_memory()
        self._inject_skills(task=task, history_len=len(history))
        self._announce_run(history, task, resumed)
        try:
            return self._run_steps()
        finally:
            # 后台任务活不过一轮：不留孤儿进程
            self.jobs.close()

    def _run_steps(self) -> str:
        step = 1
        while not self.max_steps or step <= self.max_steps:
            self.step = step
            if self.time_budget.expired():
                return self._force_close_turn(
                    "turn_timeout", prompts.TIME_BUDGET_NOTE, "timeout",
                    seconds=round(self.time_budget.max_seconds, 1),
                    spent_s=round(self.time_budget.spent(), 1))
            self._maybe_warn_budget(step)
            self._maybe_warn_time(step)
            try:
                done, answer = self._run_step(step)
            except TurnStuck as exc:
                return self._force_close_turn(
                    "turn_stuck", prompts.stuck_note(exc.tool, exc.repeats),
                    "stuck", tool=exc.tool, repeats=exc.repeats)
            except TurnBrokenArgs as exc:
                return self._force_close_turn(
                    "turn_args_invalid", prompts.broken_args_note(exc.times),
                    "bad_args", times=exc.times)
            except TurnTruncated:
                return self._close_turn_truncated(step)
            if done:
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
        print(f"任务：{task or _first_user_text(history)}")
        console.rule()

    # -- 单步 ----------------------------------------------------------
    def _run_step(self, step: int) -> tuple[bool, str]:
        """跑一步；返回 (是否已给出最终回答, 回答内容)。"""
        self._maybe_compact_context(step)
        self._refresh_instructions(step)
        self._refresh_memory(step)
        self._refresh_skills(step)
        if self.verbose:
            console.heartbeat(f"[llm] 第 {step} 步：请求模型 …")
        started = time.monotonic()
        self.sess.step_start(step, n_messages=len(self.messages))
        calls: list[dict] = []
        results = [0]
        outcome = "completed"
        try:
            message = self._ask_model(step)
            calls = message.get("tool_calls") or []
            if not calls:
                return True, self._close_turn_with_answer(step, message)
            self.messages.append(message)
            self.sess.assistant(message, step=step)
            self._dispatch_calls(calls, step, results)
            return False, ""
        except BaseException as exc:      # 先定 outcome，再原样上抛
            outcome = _step_outcome_for(exc)
            raise
        finally:
            self.sess.step_end(step, outcome=outcome, tool_calls=len(calls),
                               tool_results=results[0],
                               n_messages=len(self.messages),
                               elapsed_s=round(time.monotonic() - started, 3))

    # -- 工作区指令记忆 --------------------------------------------------
    def _inject_instructions(self) -> None:
        """把 AGENTS.md 链作为基线插在 system 之后；没有指令文件就什么都不做。"""
        snap = self.instructions.snapshot()
        self._remember_instructions(snap)   # 空链也要记，否则下一步会误判「指令被删了」
        if not snap.text:
            return
        self.messages.insert(1, {"role": "user", "content": snap.text})
        self.sess.event("instructions_baseline", files=sorted(snap.files),
                        bytes=snap.bytes, digest=snap.digest,
                        dropped=snap.dropped, truncated=snap.truncated)
        if self.verbose:
            console.heartbeat(f"[instructions] 加载工作区指令：{', '.join(sorted(snap.files))}")

    def _inject_memory(self) -> None:
        """长期记忆基线：插在 system（和可能的指令基线）之后、本轮 history 之前。"""
        snap = self.memory.snapshot()
        self.memory_digest = snap.digest
        if not snap.entries:
            return
        index = 2 if any("system-reminder" in str(m.get("content", ""))
                         and "Instructions from:" in str(m.get("content", ""))
                         for m in self.messages[:2]) else 1
        self.messages.insert(index, {"role": "user", "content": snap.text})
        self.sess.event("memory_baseline", entries=snap.entries, bytes=snap.bytes,
                        digest=snap.digest, dropped=snap.dropped)
        if self.verbose:
            console.heartbeat(f"[memory] 带上长期记忆 {snap.entries} 条")

    def _refresh_memory(self, step: int) -> None:
        """本轮里 memory_add 改过文件，就把最新内容补一条消息（下一步可见）。"""
        snap = self.memory.snapshot()
        if snap.digest == self.memory_digest:
            return
        self.memory_digest = snap.digest
        if snap.entries:
            self.messages.append({"role": "user", "content": snap.text})
        else:
            # 文件被删/清空：必须告诉模型「别再引用刚才那份笔记」，否则旧基线还留在
            # 上下文里，它会当成还有效。
            self.messages.append({"role": "user", "content": prompts.MEMORY_REMOVED})
        self.sess.event("memory_refresh", step=step, entries=snap.entries,
                        bytes=snap.bytes, digest=snap.digest, dropped=snap.dropped)
        if self.verbose:
            console.heartbeat(f"[memory] 长期记忆已更新：{snap.entries} 条")

    def _refresh_instructions(self, step: int) -> None:
        """指令文件变了才补一条消息；digest 没变就一次盘读都不多做。"""
        snap = self.instructions.snapshot()
        if snap.digest == self.instructions_digest:
            return
        changed = snap.delta(self.instructions_files)
        self.messages.append({"role": "user",
                              "content": snap.text or prompts.INSTRUCTIONS_REMOVED})
        self._remember_instructions(snap)
        self.sess.event("instructions_refresh", step=step, changed=changed,
                        files=sorted(snap.files), bytes=snap.bytes,
                        digest=snap.digest, dropped=snap.dropped,
                        truncated=snap.truncated)
        if self.verbose:
            console.heartbeat(f"[instructions] 工作区指令已更新：{', '.join(changed)}")

    def _remember_instructions(self, snap) -> None:
        self.instructions_digest = snap.digest
        self.instructions_files = dict(snap.files)

    # -- 技能复用 --------------------------------------------------------
    def _inject_skills(self, *, task: str = "", history_len: int = 0) -> None:
        """把可用技能目录放在固定上下文之后、history 之前，并处理用户 /name。"""
        snap = self.skills.snapshot(self.policy)
        self.skills_digest = snap.digest
        self.skills_names = {name for name, _ in snap.entries}
        if snap.text:
            index = max(1, len(self.messages) - history_len)
            self.messages.insert(index, {"role": "user", "content": snap.text})
            self.skills_published = True
            self.sess.event(
                "skills_baseline", entries=[name for name, _ in snap.entries],
                bytes=len(snap.text.encode("utf-8")), digest=snap.digest,
                warnings=list(snap.warnings), incomplete=snap.incomplete)
            if self.verbose:
                names = ", ".join(name for name, _ in snap.entries) or "（空）"
                console.heartbeat(f"[skills] 加载技能目录：{names}")
        for skill in self.skills.resolve_user_invocations(task, self.policy):
            self.user_skills.append(skill)
            self._inject_user_skill(skill)

    def _inject_user_skill(self, skill, *, step: int | None = None) -> None:
        content = render_skill_content(skill)
        self.messages.append({"role": "user", "content": content})
        # notice 会进入事件日志并在恢复时重放；直接调用的技能正文不是每个 turn
        # 都要重新发现的目录，而是这段对话已经发生的内容。
        self.sess.notice(content, step=step)
        self.sess.event("skill_user_load", skill=skill.name, source=skill.source,
                        path=str(skill.path) if skill.path else "")
        if self.verbose:
            console.heartbeat(f"[skills] 用户直接调用技能：{skill.name}")

    def _refresh_skills(self, step: int, *, reason: str | None = None) -> None:
        """技能目录变了才注入一条完整替换目录；digest 没变就不注入。"""
        snap = self.skills.snapshot(self.policy)
        if snap.digest == self.skills_digest:
            return
        names = {name for name, _ in snap.entries}
        added = sorted(names - self.skills_names)
        removed = sorted(self.skills_names - names)
        self.skills_digest = snap.digest
        self.skills_names = names
        text = render_catalog(snap.entries, incomplete=snap.incomplete,
                              update=self.skills_published)
        if not text:
            return
        self.messages.append({"role": "user", "content": text})
        self.skills_published = True
        fields = dict(
            step=step, entries=[name for name, _ in snap.entries],
            added=added, removed=removed,
            bytes=len(text.encode("utf-8")), digest=snap.digest,
            warnings=list(snap.warnings), incomplete=snap.incomplete)
        if reason:
            fields["reason"] = reason
        self.sess.event("skills_refresh", **fields)
        if self.verbose:
            changes = ", ".join([f"+{n}" for n in added] + [f"-{n}" for n in removed])
            console.heartbeat(f"[skills] 技能目录已更新：{changes or '元数据变化'}")

    def _close_turn_with_answer(self, step: int, message: dict) -> str:
        """没有工具调用 = 本轮收口；正文被截断成空时补问一次再决定。"""
        answer = (message.get("content") or "").strip()
        if self.finish_reason == "length":
            # 截断是事实：哪怕这次有正文，日志也要记下「这段可能不完整」
            self.sess.event("output_truncated", step=step,
                            max_tokens=config.MAX_OUTPUT_TOKENS, empty=not answer)
            if not answer:
                # 正文为空 = 一个字都没写出来（reasoning 吃光了输出预算）。
                # 空回答不是「最终回答」：补问一次；仍空就如实标 max-tokens。
                self.sess.assistant(message, step=step)   # 留证据，但不进历史
                if self._retry_after_truncation(step):
                    answer = (self.messages[-1].get("content") or "").strip()
                    self.sess.event("final_answer", step=step, answer=answer,
                                    fallback=True)
                    return answer
                raise TurnTruncated()
        self.messages.append(message)
        self.sess.assistant(message, step=step)
        self.sess.event("final_answer", step=step, answer=answer)
        return answer

    def _ask_model(self, step: int) -> dict:
        """请求模型；provider 报上下文溢出就先强折一次再试。

        重试放在循环里而不是 except 分支里：否则「折完再试仍然溢出」会直接从
        except 分支抛出去，`MAX_FORCED_PER_TURN` 永远用不上，等于没有上限。
        """
        usage: dict = {}
        finish: dict = {}
        sent = list(self.messages)
        while True:
            try:
                # 只有设了墙钟预算才传 timeout：没设时保持旧调用形状，
                # 测试里那些 `def fake(messages, specs, **kw)` 的假实现才不会被搅动
                timeout = self._request_timeout()
                extra = {"timeout": timeout} if timeout is not None else {}
                message = llm.complete(self.messages, self.specs,
                                       log=self.sess.log,
                                       usage_out=usage, finish_out=finish, **extra)
                break
            except compaction.ContextOverflowError as exc:
                self.sess.event(
                    "compaction_forced", step=step, error=str(exc)[:300],
                    attempt=self.forced_compactions + 1,
                    limit=compaction.MAX_FORCED_PER_TURN)
                if not self._maybe_compact_context(step, force=True):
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
        return None if left is None else max(1.0, min(left, float(config.REQUEST_TIMEOUT)))

    # -- 工具 ----------------------------------------------------------
    def _dispatch_calls(self, calls: list[dict], step: int, results: list[int]) -> None:
        for batch in self._split_into_batches(calls):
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
        rendered = tools.render_todos(items)
        self.messages.append({"role": "user",
                              "content": f"{prompts.TODO_HEADER}\n{rendered}"})
        self.sess.event("todo", step=step, items=items, rendered=rendered,
                        **({"reason": reason} if reason else {}))
        # 不再把清单打印一遍：工具结果里已经有一份，重复打印只会刷屏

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

    # -- 并发分批 ------------------------------------------------------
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
        return args is not None and tools.may_run_concurrently(name, args, self.policy)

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

    def _warn_broken_arguments(self, step: int, *, final: bool = False) -> None:
        self.invalid_noted = True
        self._emit_no_progress(
            step, final=final, kind="invalid_args_warning", tag="参数损坏",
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
        self.invalid_args = 0   # 一次合法调用就把「参数连坏」的计数清掉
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
        self.sess.tool_result(job.call_id, job.name, text, step=step,
                              ok=not _is_failed_reply(text),
                              elapsed_s=round(elapsed, 3),
                              denial=_denial_kind(text),
                              escalation=_escalation_of(text))
        if job.name == "memory_add" and text.startswith("已记住"):
            self.sess.event("memory_write", step=step, text=str(job.args.get("text", "")))
        self.denials = self.denials + 1 if _is_denial_reply(text) else 0
        # 下一次同签名调用是「重复」还是「重试」，取决于这一次的成败
        self.last_ok = not _is_failed_reply(text)
        self.messages.append({"role": "tool", "tool_call_id": job.call_id,
                              "content": text})

    def _invoke_tool(self, name: str, args: dict) -> str:
        try:
            # 只有个别工具需要本轮状态/任务表；别的工具不传，测试里的假实现才不用改签名
            tool = tools.TOOL_REGISTRY.get(name)
            extra = {}
            if tool is not None and tool.needs_state:
                extra["state"] = self.todos
            if tool is not None and tool.needs_jobs:
                extra["jobs"] = self.jobs
            if tool is not None and tool.needs_skills:
                extra["skills"] = self.skills
            return tools.run_tool(name, args, self.policy,
                                  approve=self._ask_for_approval, **extra)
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
        """审批前后各落一条事件；即使 approve() 抛异常也留下 decision=error。"""
        step = self.step
        self.sess.approval_asked(req, step=step)
        try:
            granted = bool(self.approve(req))
        except BaseException as exc:
            self.sess.approval_decided(req, "error", step=step,
                                       error=f"{type(exc).__name__}: {exc}")
            raise
        self.sess.approval_decided(
            req, "granted" if granted else "denied", step=step)
        return granted

    # -- 上下文折叠 ----------------------------------------------------
    def _is_compaction_due(self, step: int) -> bool:
        if self.compactions >= compaction.MAX_PER_TURN:
            return False
        if step - self.last_compact_step < compaction.COOLDOWN_STEPS:
            return False
        if self.budget.count_chars(self.messages, self.specs) < self.budget.gate_chars:
            return False
        return self.budget.estimate_context(self.messages, self.specs) >= self.budget.high

    def _maybe_compact_context(self, step: int, *, force: bool = False) -> bool:
        """按预算折叠较早消息；返回是否真的折了。

        固定三步：**先挑边界并定价**（挑不出来一分钱不花）→ **再请模型写摘要**
        （拿不到摘要就整件事作废，绝不提交）→ **最后按实际净收益复判**。
        force（provider 报上下文溢出）跳过前两道闸门，但同样要求「折完真的更小」，
        并受 ``MAX_FORCED_PER_TURN`` 限制——强折是止血，不是循环重试。
        """
        if not force and not self._is_compaction_due(step):
            return False
        if force and self.forced_compactions >= compaction.MAX_FORCED_PER_TURN:
            return False
        plan = self._pick_fold(force)
        if plan is None:
            return False
        # before/after 都用「不带锚点」的算法：折叠会重排消息，锚点只对整段上下文
        # 成立，用它给子区间定价会得出不可比的净收益。
        before = self.budget.estimate_subrange(self.messages, self.specs)
        if self.verbose:
            console.heartbeat(
                f"[compact] 第 {step} 步：折叠 {plan['dropped']} 条较早消息"
                f"（约 {before} tokens，触发水位 {self.budget.high}）")
        result = self._ask_for_summary(plan, step, force)
        if result is None:
            return False
        return self._commit_fold(step, plan, result, before, force)

    def _pick_fold(self, force: bool) -> dict | None:
        """挑折叠边界；force 时折到只剩 1 个 step，且不设最小回收。"""
        return compaction.plan_compaction(
            self.messages, self.budget,
            keep_steps=1 if force else compaction.KEEP_STEPS,
            min_reclaim=0 if force else self.budget.min_reclaim,
            retain_tokens=0 if force else None,
        )

    def _ask_for_summary(self, plan: dict, step: int,
                         force: bool) -> compaction.SummaryResult | None:
        """请模型写摘要；拿不到就落一条 compaction_failed 并返回 None。

        摘要请求 = 会话 system + 真实前缀消息 + 追加的压缩指令：前缀与会话请求
        一致，provider 的 KV 缓存才可能命中；模型看到的也是原文而不是截断稿。
        """
        result = compaction.summarize_prefix(
            compaction.build_summary_request(
                compaction.system_text(self.messages),
                self.messages[1:plan["fold_to"]]),
            self._complete_summary, self.specs)
        if result is not None:
            return result
        # 摘要失败就**不折**：宁可超预算让下一道闸门（溢出强折 / 报错）接手，
        # 也不要用「摘要生成失败」这种空壳替换掉真实历史。
        self.sess.event("compaction_failed", step=step, at_step=step,
                        dropped=plan["dropped"], forced=force,
                        reason="summary-unavailable")
        if self.verbose:
            console.heartbeat(
                f"[compact] 第 {step} 步：摘要没生成出来，放弃折叠（上下文未变）")
        return None

    def _commit_fold(self, step: int, plan: dict, result: "compaction.SummaryResult",
                     before: int, force: bool) -> bool:
        """按实际净收益复判后提交折叠，并记账（含摘要自己花掉的 token）。"""
        summary_text = compaction.summary_as_message(result.text)["content"]
        # 被折的区间里可能正好有注入的 todo 清单：折掉之后 digest 没变，
        # _sync_todos 不会再注入，而 todo_write 只能整表重写——模型就再也
        # 读不到清单了。先记下来，提交成功后补一条。
        dropped = self.messages[plan["fold_from"]:plan["fold_to"]]
        swallowed_todo = any(
            m.get("role") == "user"
            and str(m.get("content") or "").startswith(prompts.TODO_HEADER)
            for m in dropped)
        swallowed_skills = any(
            m.get("role") == "user"
            and "<available_skills>" in str(m.get("content") or "")
            for m in dropped)
        swallowed_user_skills = any(
            m.get("role") == "user"
            and str(m.get("content") or "").startswith("<skill_content")
            for m in dropped)
        folded = compaction.apply_compaction(self.messages, plan, summary_text)
        after = self.budget.estimate_subrange(folded, self.specs)
        gain = before - after
        # 生成摘要之后按「实际净收益」再判一次：摘要本身可能比被折内容还大。
        # gain <= 0 时连 force 也不提交——折完更大等于白花一次调用。
        if gain <= 0 or (not force and gain < self.budget.min_reclaim):
            reason = "no-gain" if gain <= 0 else "net-gain-below-minimum"
            self._record_fold_skipped(step, plan, before, after, gain,
                                      summary_text, reason)
            return False
        self.messages = folded
        self.budget.clear_anchor()   # 折叠真的提交了，旧锚点的「前缀」假设失效
        self.compactions += 1
        if force:
            self.forced_compactions += 1
        self.last_compact_step = step
        self.sess.compaction(
            at_step=step, dropped=plan["dropped"], summary=summary_text,
            before_tokens=before, after_tokens=after,
            source="usage" if self.budget.observed else "estimate",
            keep_steps=plan["keep_steps"],      # 记实际用的下限，不是全局常量
            forced=force,
            summary_tokens=result.prompt_tokens + result.completion_tokens,
            start_index=plan["fold_from"] - plan["history_offset"],
            end_index=plan["fold_to"] - 1 - plan["history_offset"],
        )
        if swallowed_todo:
            # 摘要只降低了成本，没保住「模型还能读到清单」；补一条当前清单。
            # 放在 compaction 事件之后：日志顺序与「先折、再补」一致。
            self.todos_digest = ""
            self._sync_todos(step, reason="after-compaction")
        if swallowed_skills:
            # 目录被折掉后 digest 没变，不会自动重发；补一份当前完整替换目录。
            self.skills_digest = ""
            self._refresh_skills(step, reason="after-compaction")
        if swallowed_user_skills:
            # 用户直接调用的技能正文被折掉：补发当前正文，避免摘要替代完整指令。
            for skill in self.user_skills:
                self._inject_user_skill(skill, step=step)
        return True

    def _complete_summary(self, messages: list[dict],
                          tool_specs: list[dict] | None = None,
                          **kwargs) -> dict:
        """``compaction.summarize_prefix`` 的回调：只补上日志句柄，其余原样转发。"""
        return llm.complete(messages, tool_specs, log=self.sess.log, **kwargs)

    def _record_fold_skipped(self, step: int, plan: dict, before: int,
                             after: int, gain: int, summary_text: str,
                             reason: str = "net-gain-below-minimum") -> None:
        if self.verbose:
            console.heartbeat(
                f"[compact] 第 {step} 步：放弃折叠（净收益 {gain} tokens < "
                f"{self.budget.min_reclaim}，摘要 {len(summary_text)} 字符）")
        self.sess.compaction_skipped(
            at_step=step, dropped=plan["dropped"], before_tokens=before,
            after_tokens=after, net_gain=gain, reason=reason,
            summary_chars=len(summary_text),
        )

    # -- 收口 ----------------------------------------------------------
    def _close_turn_completed(self, answer: str, step: int) -> str:
        self.sess.turn_end("completed", steps=step, max_steps=self.max_steps)
        self._print_final_answer(answer)
        return answer

    def _print_final_answer(self, answer: str) -> None:
        if self.verbose:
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
        self.sess.event("turn_truncated", step=step, max_tokens=config.MAX_OUTPUT_TOKENS)
        self.sess.turn_end("max-tokens", steps=step, max_tokens=config.MAX_OUTPUT_TOKENS)
        if self.verbose:
            print(console.paint(
                f"\n[截断] 第 {step} 步：回答被 max_tokens={config.MAX_OUTPUT_TOKENS} 截断，"
                "补问一次仍没有正文；本轮按 max-tokens 结束（--resume 可继续）"))
        return ""

    def _ask_without_tools(self) -> dict:
        finish: dict = {}
        try:
            # 不带工具：逼模型只能回答，不能继续调工具
            message = llm.complete(self.messages, None, log=self.sess.log,
                               finish_out=finish)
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


# ---------------------------------------------------------------------------
# 对外入口：开 turn + 跑循环
# ---------------------------------------------------------------------------


def run_turn(
    task: str | None = None,
    *,
    messages: list[dict] | None = None,
    resumed_from: str | None = None,
    policy: Policy | None = None,
    verbose: bool = True,
    approve: Approve = escalation.ask_for_approval,
    log: runlog.RunLog | None = None,
    turn_session: session.Session | None = None,
    max_steps: int | None = None,
    max_seconds: float | None = None,
    mcp=None,
) -> str:
    """跑一个任务，返回模型最终回答（放弃时返回空串）。

    messages=None：新 turn，从 task 开始；
    messages=[...]：从事件日志渲染出来的历史继续（--resume 用）。续跑也会**新开
    一个 turn**，用 resumed_from 指向被续跑的 turn——一次运行恰好一进一出。
    """
    policy = policy or build_policy("workspace-write")
    sess = turn_session or session.Session(log=log)
    max_steps = config.MAX_STEPS if max_steps is None else max_steps
    if messages is None:
        if not task:
            raise ValueError("run_turn() 需要 task 或 messages 之一")
        sess.turn_start(task, mode=policy.mode, max_steps=max_steps)
        history = sess.render()
    else:
        history = list(messages)
        root = task or _first_user_text(history)
        sess.turn_start(root, mode=policy.mode, max_steps=max_steps,
                        resumed_from=resumed_from, record_input=False)
        # 网关不接受「最后一条是 tool 结果」的请求：续跑时补一句继续的输入，
        # 同时记进日志，保证 render 出来的历史与实际请求一致。
        if history and history[-1].get("role") != "user":
            history.append({"role": "user", "content": prompts.RESUME_CONTINUE})
            sess.user(prompts.RESUME_CONTINUE)
        sess.event("resume", n_messages=len(history), mode=policy.mode,
                   from_turn=resumed_from)
    runner = TurnRunner(sess, policy, mcp=mcp, verbose=verbose, approve=approve,
                        max_steps=max_steps, max_seconds=max_seconds)
    return runner.run(history, task=task or "", resumed=resumed_from is not None)
