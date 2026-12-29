"""公开的 turn 入口。"""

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
from ..core.interaction.inbox import AgentInbox, InboxMessage
from ..core.runtime.jobs import JobRegistry
from ..core.runtime.budget import TimeBudget
from ..memory.instructions import InstructionChain
from ..memory.store import MemoryStore
from ..core.isolation.policy import PROJECT_ROOT, Policy, build_policy
from ..skills import SkillRegistry, render_catalog, render_skill_content
from ..config.settings import ModelSettings, RunConfig
from ..session import compaction, runlog, session
from ..ui import console
from ..ui.color import CYAN, MAGENTA, RED, YELLOW

from .helpers import _first_user_text
from .runner import TurnRunner

if TYPE_CHECKING:
    from ..core.runtime.runtime import AgentRuntime


def run_turn(
    task: str | None = None,
    *,
    messages: list[dict] | None = None,
    resumed_from: str | None = None,
    policy: Policy | None = None,
    verbose: bool = True,
    approve: Approve = escalation.ask_for_approval,
    ask_handler: AskUserHandler = prompt_user,
    log: runlog.RunLog | None = None,
    turn_session: session.Session | None = None,
    max_steps: int | None = None,
    max_seconds: float | None = None,
    checkpoint_fraction: float | None = None,
    checkpoint_artifact: str | None = None,
    mcp=None,
    steering: Callable[[], list[str | InboxMessage]] | None = None,
    inbox: AgentInbox | None = None,
    jobs: JobRegistry | None = None,
    agents: "AgentRuntime | None" = None,
    agent_id: str | None = None,
    cancel_event: threading.Event | None = None,
    tool_scope: tools.ToolScope | None = None,
    tool_pipeline: tools.ToolPipeline | None = None,
    run_config: RunConfig | None = None,
    model_settings: ModelSettings | None = None,
    prompt_spec: prompts.PromptSpec | None = None,
    output_schema: dict | None = None,
    validators: list[dict] | None = None,
    resume_prompt: str | None = None,
) -> str:
    """跑一个任务，返回模型最终回答（放弃时返回空串）。

    messages=None：新 turn，从 task 开始；
    messages=[...]：从事件日志渲染出来的历史继续（--resume 用）。续跑也会**新开
    一个 turn**，用 resumed_from 指向被续跑的 turn——一次运行恰好一进一出。
    """
    policy = policy or build_policy("workspace-write")
    sess = turn_session or session.Session(log=log)
    if max_steps is None:
        max_steps = (run_config.max_steps if run_config is not None
                     else config.MAX_STEPS)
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
        explicit_continue = (resume_prompt or "").strip()
        if history and (history[-1].get("role") != "user" or explicit_continue):
            continuation = (resume_prompt or "").strip() or prompts.RESUME_CONTINUE
            history.append({"role": "user", "content": continuation})
            sess.user(continuation, source_type="resume")
        sess.event("resume", n_messages=len(history), mode=policy.mode,
                   from_turn=resumed_from)
    turn_task = task or (root if messages is not None else "")

    def _make_runner() -> TurnRunner:
        return TurnRunner(
            sess, policy, mcp=mcp, verbose=verbose, approve=approve,
            ask_handler=ask_handler, max_steps=max_steps,
            max_seconds=max_seconds, steering=steering,
            checkpoint_fraction=checkpoint_fraction,
            checkpoint_artifact=checkpoint_artifact,
            inbox=inbox,
            jobs=jobs,
            agents=agents,
            agent_id=agent_id,
            cancel_event=cancel_event,
            tool_scope=tool_scope,
            tool_pipeline=tool_pipeline, run_config=run_config,
            model_settings=model_settings, prompt_spec=prompt_spec,
            output_schema=output_schema,
            validators=validators)

    return _make_runner().run(history, task=turn_task,
                              resumed=resumed_from is not None)
