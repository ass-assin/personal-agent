"""上下文注入（instructions/memory/skills）与压缩相关方法。"""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Callable

from .. import config, llm
from ..llm import prompts
from ..core import tools
from ..core.isolation import escalation
from ..core.runtime import write_intent
from ..core.interaction.ask_user import AskRequest, AskResult, AskUserHandler, prompt_user
from ..core.runtime.jobs import JobRegistry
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
Approve, _is_denial_reply, _is_failed_reply, _is_argument_error_reply,
_error_signature, _denial_kind, _escalation_of, _parse_tool_arguments,
_abbreviate_arguments, _subject_of_tool_call, _step_outcome_for,
_take_finished_result, _first_user_text,
)


class ContextMixin:
    sess: session.Session
    policy: Policy
    verbose: bool
    messages: list[dict]
    budget: compaction.Budget
    time_budget: TimeBudget
    model_settings: ModelSettings
    _explicit_model_settings: ModelSettings | None

    instructions: InstructionChain
    instructions_digest: str
    instructions_files: dict[str, str]

    memory: MemoryStore
    memory_digest: str

    skills: SkillRegistry
    skills_digest: str
    skills_published: bool
    skills_names: set[str]
    user_skills: list

    todos_digest: str
    compactions: int
    forced_compactions: int
    last_compact_step: int
    prune_config: compaction.ToolResultPruneConfig

    specs: list[dict]

    def _inject_instructions(self) -> None:
        """把 AGENTS.md 链作为基线插在 system 之后；没有指令文件就什么都不做。"""
        snap = self.instructions.snapshot()
        self._remember_instructions(snap)   # 空链也要记，否则下一步会误判「指令被删了」
        if not snap.text:
            return
        self.messages.insert(1, compaction.ephemeral_user(snap.text))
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
        self.messages.insert(index, compaction.ephemeral_user(snap.text))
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
            self.messages.append(compaction.ephemeral_user(snap.text))
        else:
            # 文件被删/清空：必须告诉模型「别再引用刚才那份笔记」，否则旧基线还留在
            # 上下文里，它会当成还有效。
            self.messages.append(compaction.ephemeral_user(prompts.MEMORY_REMOVED))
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
        self.messages.append(compaction.ephemeral_user(
            snap.text or prompts.INSTRUCTIONS_REMOVED))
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

    def _inject_skills(self, *, task: str = "", history_len: int = 0) -> None:
        """把可用技能目录放在固定上下文之后、history 之前，并处理用户 /name。"""
        snap = self.skills.snapshot(self.policy)
        self.skills_digest = snap.digest
        self.skills_names = {name for name, _ in snap.entries}
        if snap.text:
            index = max(1, len(self.messages) - history_len)
            self.messages.insert(index, compaction.ephemeral_user(snap.text))
            self.skills_published = True
            self.sess.event(
                "skills_baseline", count=len(snap.entries), digest=snap.digest,
                warnings=list(snap.warnings), incomplete=snap.incomplete,
                revision=snap.revision)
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
        self.sess.event(
            "skill_user_load", skill=skill.name, source=skill.source,
            path=str(skill.path) if skill.path else "",
            provider=getattr(skill, "provider", ""),
            revision=getattr(skill, "revision", ""))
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
        self.messages.append(compaction.ephemeral_user(text))
        self.skills_published = True
        fields = dict(
            step=step, count=len(snap.entries),
            added=added, removed=removed,
            digest=snap.digest,
            warnings=list(snap.warnings), incomplete=snap.incomplete,
            revision=snap.revision)
        if reason:
            fields["reason"] = reason
        self.sess.event("skills_refresh", **fields)
        if self.verbose:
            changes = ", ".join([f"+{n}" for n in added] + [f"-{n}" for n in removed])
            console.heartbeat(f"[skills] 技能目录已更新：{changes or '元数据变化'}")

    def _extend_wall_clock_for_wait(self, waited: float) -> None:
        if waited <= 0 or not self.time_budget.limited:
            return
        self.time_budget.extend(waited)
        self.policy = replace(self.policy, deadline=self.time_budget.deadline)

    def _is_compaction_due(self, step: int) -> bool:
        if self.compactions >= compaction.MAX_PER_TURN:
            return False
        if step - self.last_compact_step < compaction.COOLDOWN_STEPS:
            return False
        if self.budget.count_chars(self.messages, self.specs) < self.budget.gate_chars:
            return False
        return self.budget.estimate_context(self.messages, self.specs) >= self.budget.high

    def _maybe_prune_tool_results(self, step: int) -> int:
        """确定性裁剪过长的 tool 结果；返回裁剪条数（0 表示没动）。"""
        config = self.prune_config
        touched = 0
        for live_index, message in enumerate(self.messages):
            if message.get("role") != "tool" or compaction.is_ephemeral(message):
                continue
            content = message.get("content")
            if not isinstance(content, str):
                continue
            pruned = compaction.prune_tool_content(content, config)
            if pruned is None:
                continue
            surface = compaction.surface_index(self.messages, live_index)
            replacement = dict(message)
            replacement["content"] = pruned
            self.messages[live_index] = replacement
            self.sess.compaction_prune(
                at_step=step,
                tool_call_id=str(message.get("tool_call_id") or ""),
                content=pruned,
                chars_before=len(content),
                chars_after=len(pruned),
                start_index=surface,
                end_index=surface,
                shadowed_tokens=max(
                    0,
                    compaction.estimate_text(content)
                    - compaction.estimate_text(pruned)),
            )
            touched += 1
        if touched:
            # 原地缩短了已有消息，旧 usage 锚点的「前缀未变」前提失效。
            self.budget.clear_anchor()
            if self.verbose:
                console.heartbeat(
                    f"[prune] 第 {step} 步：裁剪 {touched} 条过长工具结果")
        return touched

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
        compaction_id = session.new_compaction_id()
        self.sess.compaction_start(
            compaction_id=compaction_id, at_step=step,
            dropped=plan["dropped"], forced=force)
        # before/after 都用「不带锚点」的算法：折叠会重排消息，锚点只对整段上下文
        # 成立，用它给子区间定价会得出不可比的净收益。
        before = self.budget.estimate_subrange(self.messages, self.specs)
        if self.verbose:
            console.heartbeat(
                f"[compact] 第 {step} 步：折叠 {plan['dropped']} 条较早消息"
                f"（约 {before} tokens，触发水位 {self.budget.high}）")
        result = self._ask_for_summary(plan, step, force)
        if result is None:
            self.sess.compaction_end(
                compaction_id=compaction_id, at_step=step,
                error="summary-unavailable")
            return False
        return self._commit_fold(
            step, plan, result, before, force, compaction_id=compaction_id)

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
                     before: int, force: bool, *, compaction_id: str) -> bool:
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
            self.sess.compaction_end(
                compaction_id=compaction_id, at_step=step, error=reason)
            return False
        start_index = compaction.surface_index(self.messages, plan["fold_from"])
        end_index = compaction.surface_index(
            self.messages, plan["fold_to"]) - 1
        dropped_surface = end_index - start_index + 1
        self.messages = folded
        self.budget.clear_anchor()   # 折叠真的提交了，旧锚点的「前缀」假设失效
        self.compactions += 1
        if force:
            self.forced_compactions += 1
        self.last_compact_step = step
        self.sess.compaction(
            at_step=step, dropped=dropped_surface, summary=summary_text,
            before_tokens=before, after_tokens=after,
            source="usage" if self.budget.observed else "estimate",
            keep_steps=plan["keep_steps"],      # 记实际用的下限，不是全局常量
            forced=force,
            summary_tokens=result.prompt_tokens + result.completion_tokens,
            start_index=start_index, end_index=end_index,
            compaction_id=compaction_id,
        )
        self.sess.compaction_end(compaction_id=compaction_id, at_step=step)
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
        if self._explicit_model_settings is not None:
            kwargs = {**kwargs, "settings": self._explicit_model_settings}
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
