"""会话事件日志：messages 不再只活在内存里，而是从事件日志重建。

v1 的 runlog 是「观察用」的：run_start / step_start / assistant / tool_result /
final_answer … 够 jq 复盘，但重建不出发给模型的 messages。v2 把日志升格成
**唯一真相**，一次运行 = 一个 turn：

    结构/生命周期事件（不截断，带 turn 序号 + turn_id）
        turn/start    {"turn": 1, "turn_id": "20261210T103000-a1b2",
                       "resumed_from": null, "task": "...", "mode": "workspace-write",
                       "max_steps": 12}
        step/start    {"turn": 1, "step": 1, "n_messages": 3}
        assistant     {"turn": 1, "step": 1,
                       "message": {"role": "assistant", "content": "", "tool_calls": [...]}}
        tool/call     {"turn": 1, "step": 1, "tool_call_id": "call_x",
                       "name": "write_file", "subject": "work/x.md", "args_chars": 1752}
        tool/result   {"turn": 1, "step": 1, "tool_call_id": "call_x",
                       "name": "read_file", "content": "..."}
        notice        {"turn": 1, "step": 2, "content": "..."}   ← 运行时注入的 user 提示
        user/inject   {"turn": 1, "step": 2, "content": "..."}   ← 运行中用户插话（step 边界）
        job/notify    {"turn": 1, "content": "..."}              ← 系统注入的后台任务通知（非用户输入）
        step/end      {"turn": 1, "step": 1, "outcome": "completed|error|aborted", ...}
        turn/end      {"turn": 1, "reason": "completed" | "aborted" | "give_up" | "error",
                       "steps": 3, "steps_run": 3, "elapsed_s": 1.2}

    turn 是会话内从 1 递增的序号；step 是 turn 内从 1 递增的序号（不再沿链累计）；
    `steps` = 本 turn 走到的最大步号，`steps_run` = 实际执行的 step/start 条数
    （纯统计字段：步数预算兜底时二者可能不同）。

    审批事件（审计用，不进 messages）
        approval/asked   {"tool": "write_file", "subject": "...", "from_mode": ...}
        approval/decided {"decision": "granted|denied|error", ...}

    模式事件（只记录模式变更，不进入 messages）
        sandbox/mode     {"mode": "read-only", "from_mode": "workspace-write",
                          "source": "user|cli|turn-start"}

    诊断事件（只给人看，可以截断，不强制带 turn_id）
        run_start / llm_response / llm_retry / tool_args_invalid /
        breaker / step_budget_exhausted / final_answer / resume / fatal …

每次 CLI 运行写**恰好一个** turn/start 和**恰好一个** turn/end。续跑（--resume）
不是把事件插回上一个 turn，而是新开一个 turn（turn 序号 +1、step 重新从 1 数），
用 `resumed_from` 指向被续跑的 turn。这样「一次运行」和「一个 turn」一一对应，
步数预算按 turn 独立计算，恢复逻辑不再依赖「全局第几步」。

一条会话 = turn 链：root turn（resumed_from=null）→ … → tip turn。render 沿链
把事件折回 OpenAI messages：

    user(任务) → assistant(+tool_calls) → tool(结果) → … → 最终 assistant

三条铁律（对应 DSH 的 tool-pairing 与事件日志）：

  1. assistant 里每个 tool_call_id 必须有对应的 tool 消息。运行被打断时补一条
     占位结果——否则续跑时网关直接 400（tool 消息必须逐个配对）。
  2. 结构事件**不截断**（runlog.MAX_FIELD_CHARS 只作用于诊断事件）。截断过的内容
     恢复不回来，续跑就是拿坏历史问模型。
  3. **`tool/call` 是「已派发」的分界线**。只有 assistant 事件时，模型只是
     「请求」了工具；写了 `tool/call` 才表示进程已经进入执行。中断恢复时二者
     不能混为一谈：没有 `tool/call` 的调用可以安全重试；有 `tool/call`、没有
     `tool/result` 的调用结果未知，写文件可能已经落盘，必须先检查现场。

schema 版本：每个事件带 `v`（当前 3）。没有 `v` 的旧日志不再兼容，`validate_events()`
会直接报 error；v2 日志可继续读取，Agent 身份字段视为可选（旧会话按根 agent 归属）。

落盘布局：一 session 一文件 `logs/sessions/<日期>/<session_id>.jsonl`，第一行是
`session/start` header；`--resume` 在原文件里追加新 turn。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from ..core.isolation.policy import MODES, Mode
from ..core.runtime.agent import AgentDescriptor, new_agent_id
from . import compaction as _compaction
from .runlog import SCHEMA_VERSION, RunLog

STRUCTURAL_EVENTS = (
    "turn/start",
    "user",
    "user/inject",
    "job/notify",
    "inbox/enqueued",
    "inbox/claimed",
    "inbox/committed",
    "inbox/discarded",
    "inbox/released",
    "agent/created",
    "step/start",
    "assistant",
    "tool/call",
    "tool/result",
    "notice",
    "todo/write",
    "step/end",
    "turn/end",
)

# 只有这些工具会改文件/产生外部副作用。中断时若已派发但没结果，不能假设
# 「没执行」——尤其 write_file 可能已经落盘，续跑前必须先看目标文件。
WRITE_TOOLS = frozenset({"write_file", "edit_file", "run_shell"})

INTERRUPT_MARK = "（这次工具调用在运行中断时还没有开始执行，未执行）"
INTERRUPT_MARK_STARTED = (
    "（这次工具调用已经开始执行，但结果没有落盘；可能已生效，续跑前请先检查现场）"
)
INTERRUPT_MARK_WRITE = (
    "（这次写操作已经开始执行，但结果没有落盘；目标文件可能已被修改，"
    "续跑前请先检查目标文件）"
)
JOB_NOTIFY_HEADER = "[系统注入的后台任务通知，不是用户输入]"


def new_turn_id() -> str:
    """turn_id：时间戳 + 随机后缀。人类可读，又不依赖进程内计数。"""
    return time.strftime("%Y%m%dT%H%M%S-") + os.urandom(2).hex()


def new_compaction_id() -> str:
    """compaction 生命周期 id：关联 start / compaction / end 与 checkpoint。"""
    return "cmp-" + time.strftime("%Y%m%dT%H%M%S-") + os.urandom(3).hex()


def effective_mode(events: list[dict],
                   default: Mode = "workspace-write") -> Mode:
    """按事件日志恢复生效模式：最后一条 sandbox/mode 生效。"""
    mode: Mode = default
    for event in events:
        if event.get("kind") != "sandbox/mode":
            continue
        value = event.get("mode")
        if value in MODES:
            mode = value  # type: ignore[assignment]
    return mode


def _agent_from_header(header: dict | None,
                       session_id: str | None) -> AgentDescriptor | None:
    """从 session/start header 读 Agent 身份；旧 header 没有身份字段返回 None。"""
    if not header or header.get("agent_id") is None:
        return None
    try:
        return AgentDescriptor.from_mapping(header, session_id=session_id)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"session/start 的 Agent 身份无效：{exc}") from exc


def _agent_from_events(events: list[dict],
                       session_id: str | None) -> AgentDescriptor | None:
    """从已有事件链恢复 Agent 身份（header > agent/created > 首个事件 agent_id）。"""
    if not events:
        return None
    first = events[0]
    if first.get("kind") == "session/start" and first.get("agent_id") is not None:
        try:
            return AgentDescriptor.from_mapping(first, session_id=session_id)
        except (TypeError, ValueError):
            return None
    for event in events:
        if event.get("kind") == "agent/created" and event.get("agent_id") is not None:
            try:
                return AgentDescriptor.from_mapping(event, session_id=session_id)
            except (TypeError, ValueError):
                return None
    for event in events:
        aid = event.get("agent_id")
        if isinstance(aid, str) and aid.strip():
            if any(key in event for key in ("parent_id", "root_id", "depth", "name")):
                try:
                    return AgentDescriptor.from_mapping(event, session_id=session_id)
                except (TypeError, ValueError):
                    pass
            try:
                return AgentDescriptor.root(session_id=session_id, agent_id=aid)
            except (TypeError, ValueError):
                return None
    return None


def _agent_conflict(header_agent: AgentDescriptor,
                    explicit: AgentDescriptor) -> str:
    """比较 header 与显式传入的身份，返回不一致说明（空串表示一致）。"""
    for field in ("agent_id", "parent_id", "root_id", "name", "depth"):
        left = getattr(header_agent, field)
        right = getattr(explicit, field)
        if left != right:
            return f"{field}: header={left!r} / 当前={right!r}"
    if (header_agent.session_id and explicit.session_id
            and header_agent.session_id != explicit.session_id):
        return ("session_id: "
                f"header={header_agent.session_id!r} / 当前={explicit.session_id!r}")
    return ""


class Session:
    """写事件；path/log 二选一。path=None 时只记内存（测试、--no-log）。"""

    def __init__(self, path: Path | str | None = None, *,
                 log: RunLog | None = None, start_turn: int = 0,
                 agent: AgentDescriptor | None = None,
                 agent_id: str | None = None, name: str | None = None,
                 parent_id: str | None = None, root_id: str | None = None,
                 depth: int | None = None,
                 record_agent: bool | None = None):
        self.log = log if log is not None else RunLog(path)
        self.path = self.log.path
        self.turn_no = start_turn   # 会话内序号；新 turn 从 turn_no + 1 开始
        self.turn_id: str | None = None
        self._turn_started_at: float | None = None
        self._turn_ended = False
        self._last_step = 0
        self._step_open = False
        self._step_count = 0
        # 后台任务归 session 所有，跨 turn 存活；只有 session.close() 才统一回收。
        self._jobs = None
        self._session_id = self.log.session_id or ""
        if not self._session_id and self.path is not None:
            self._session_id = Path(self.path).stem
        header_agent = _agent_from_header(self.log.header,
                                         self._session_id or None)
        shorthand = any(value is not None
                        for value in (agent_id, name, parent_id, root_id, depth))
        if agent is not None and shorthand:
            raise ValueError("agent 与简写身份字段不能同时提供")
        explicit: AgentDescriptor | None = None
        if agent is not None:
            if not isinstance(agent, AgentDescriptor):
                raise TypeError("agent 必须是 AgentDescriptor")
            explicit = agent
        elif shorthand:
            if parent_id is None:
                if depth is not None and depth != 0:
                    raise ValueError("根 agent 的 depth 必须为 0")
                aid = agent_id or (self._session_id or new_agent_id("root"))
                if root_id is not None and root_id != aid:
                    raise ValueError("根 agent 的 root_id 必须等于 agent_id")
                explicit = AgentDescriptor.root(
                    session_id=self._session_id or None,
                    agent_id=aid, name=name or "root")
            else:
                aid = agent_id or new_agent_id("agent")
                explicit = AgentDescriptor(
                    agent_id=aid, parent_id=parent_id,
                    root_id=root_id, name=name or aid,
                    depth=1 if depth is None else depth,
                    session_id=self._session_id or None)
        self._agent_explicit = explicit is not None
        if explicit is not None:
            if self._session_id:
                if explicit.session_id not in (None, self._session_id):
                    raise ValueError(
                        f"agent 归属 session {explicit.session_id}，"
                        f"但当前会话是 {self._session_id}")
                explicit = explicit.with_session(self._session_id)
            elif explicit.session_id is not None:
                self._session_id = explicit.session_id
            if header_agent is not None:
                conflict = _agent_conflict(header_agent, explicit)
                if conflict:
                    raise ValueError(f"Agent 身份与日志 header 不一致：{conflict}")
            self.agent = explicit
        elif header_agent is not None:
            if self._session_id and header_agent.session_id is None:
                header_agent = header_agent.with_session(self._session_id)
            self.agent = header_agent
        else:
            self.agent = AgentDescriptor.root(session_id=self._session_id or None)
        # RunLog 用它给直接写日志的路径（如 llm_response）补默认归属；
        # Session._emit 仍会逐条显式写入当前身份。
        self.log.agent_id = self.agent.agent_id

        # 显式指定身份且日志 header 没写身份时落一条 agent/created；
        # 默认隐式 root（内存日志/旧测试）不额外插事件，保证 turn/start 仍是首条。
        if header_agent is None and record_agent is not False:
            if record_agent is True or explicit is not None:
                self.log.event("agent/created", **self.agent.identity())

    @property
    def session_id(self) -> str | None:
        """本会话 id；只有内存且未指定 session_id 时为 None。"""
        return self._session_id or None

    @property
    def agent_id(self) -> str:
        return self.agent.agent_id

    @property
    def agent_name(self) -> str:
        return self.agent.name

    @property
    def jobs(self):
        """惰性创建本会话的 JobRegistry；同一 session 的所有 turn 共用。"""
        if self._jobs is None:
            from ..core.runtime.jobs import JobRegistry

            root = None
            if self.log.path is not None:
                # 每个 agent 的 jobs 目录独立，避免同 session 下不同 agent 的
                # j1/j2 日志文件与 manifest 互相覆盖。
                root = (Path(self.log.path).parent / "jobs" /
                        (self.agent.agent_id or self._session_id))
            self._jobs = JobRegistry(
                root=root,
                session_id=self._session_id,
                agent_id=self.agent.agent_id,
            )
        return self._jobs

    def existing_jobs(self):
        """已创建的后台任务表；不主动创建，供空闲唤醒探测使用。"""
        return self._jobs

    def seed_history(self, events: list[dict]) -> None:
        """续跑：把文件里已有的整条事件链装进内存视图。

        只替换 ``log.records``（内存），不重写文件——``append`` 仍然只写本进程
        新增的事件。没有这一步，``--resume`` 时 ``sess.events`` 是空的，校准锚点
        （``budget/observed``）和审计都看不到前一个 turn 发生过什么。
        """
        self.log.records = list(events)
        if self.log.header is None and self.log.records \
                and self.log.records[0].get("kind") == "session/start":
            self.log.header = self.log.records[0]
        if not self._session_id and self.log.header:
            sid = self.log.header.get("session_id")
            if isinstance(sid, str) and sid.strip():
                self._session_id = sid
        if not self._agent_explicit:
            discovered = _agent_from_events(self.log.records,
                                            self._session_id or None)
            if discovered is not None:
                if not self._session_id and discovered.session_id:
                    self._session_id = discovered.session_id
                self.agent = discovered
                self.log.agent_id = self.agent.agent_id

    # -- 诊断事件（runlog 原有形状，jq 复盘继续可用）------------------------
    def event(self, kind: str, **fields):
        fields["agent_id"] = self.agent.agent_id
        self.log.event(kind, **fields)

    # -- 结构事件 ----------------------------------------------------------
    def record_mode(self, mode: str, *, source: str = "user") -> Mode:
        """记录一次模式变更，立即落盘，返回生效模式。"""
        if mode not in MODES:
            raise ValueError(f"未知模式：{mode}")
        current = effective_mode(self.events)
        has_record = any(event.get("kind") == "sandbox/mode"
                         for event in self.events)
        if has_record and current == mode:
            return current
        self._emit("sandbox/mode", mode=mode, from_mode=current, source=source)
        return mode  # type: ignore[return-value]

    def _emit(self, kind: str, **fields):
        """结构事件带 turn 序号与 turn_id；字段顺序固定为二者在前。"""
        payload = {**fields, "agent_id": self.agent.agent_id}
        if self.turn_id:
            self.log.event(kind, truncate=False, turn=self.turn_no,
                           turn_id=self.turn_id, **payload)
        else:
            self.log.event(kind, truncate=False, turn=self.turn_no, **payload)

    def turn_start(self, task: str, *, mode: str = "", max_steps: int = 0,
                   resumed_from: str | None = None, record_input: bool | None = None,
                   turn_id: str | None = None, turn: int | None = None):
        """开始一个 turn：turn 序号默认 +1，--resume 时由调用方指定为链尾 +1。

        `record_input` 决定是否紧接着写一条 `user` 事件（这一轮用户说的话，
        render 靠它逐轮还原对话）。默认：fresh turn 写、续跑 turn 不写——
        续跑只是把旧历史重新发给模型，没有新的输入。交互模式每轮都算新输入，
        所以显式传 `record_input=True`，让日志里有完整的对话。
        `task` 同时写进 turn/start：给人和统计看「这一轮为什么开始」。
        """
        self.turn_no = turn if turn is not None else self.turn_no + 1
        self.turn_id = turn_id or new_turn_id()
        self._turn_started_at = time.monotonic()
        self._turn_ended = False
        self._last_step = 0
        self._step_open = False
        self._step_count = 0
        # turn/start 不走 _emit：turn 序号与 turn_id 是本事件自己定义的
        self.log.event("turn/start", truncate=False, turn=self.turn_no,
                       turn_id=self.turn_id, resumed_from=resumed_from,
                       task=task, mode=mode, max_steps=max_steps,
                       agent_id=self.agent.agent_id)
        if mode:
            self.record_mode(mode, source="turn-start")
        if record_input is None:
            record_input = resumed_from is None
        if record_input:
            self.user(task)

    def user(self, content: str, *, step: int | None = None,
             sender: str | None = None,
             message_kind: str | None = None,
             source_type: str = "",
             message_id: str | None = None,
             raw_content: str | None = None,
             metadata: dict | None = None):
        """这一轮用户说的话；必须在任何 step/start 之前。

        交互式输入也可以带完整信封（sender/kind/metadata）；旧的纯文本调用
        保持只写 content，兼容历史日志。
        """
        fields: dict = {"step": step, "content": content}
        if sender is not None:
            fields["sender"] = sender
        if message_kind is not None:
            fields["message_kind"] = message_kind
        if source_type:
            fields["source_type"] = source_type
        if message_id is not None:
            fields["message_id"] = message_id
        if raw_content is not None and raw_content != content:
            fields["raw_content"] = raw_content
        if metadata:
            fields["metadata"] = dict(metadata)
        self._emit("user", **fields)

    def user_inject(self, content: str, *, step: int | None = None,
                    sender: str | None = None,
                    message_kind: str | None = None,
                    source_type: str = "",
                    message_id: str | None = None,
                    raw_content: str | None = None,
                    metadata: dict | None = None):
        """运行中注入的消息，在 step 边界进入上下文（不占原有 user 事件）。

        默认的旧调用形式只写 content/step；新调用可附加来源信封字段。
        `content` 是模型实际看到的内容（可能带来源前缀），`raw_content` 保存
        原始文本，`message_kind` 避免与事件自身的 `kind` 字段冲突。
        """
        fields: dict = {"step": step, "content": content}
        if sender is not None:
            fields["sender"] = sender
        if message_kind is not None:
            fields["message_kind"] = message_kind
        if source_type:
            fields["source_type"] = source_type
        if message_id is not None:
            fields["message_id"] = message_id
        if raw_content is not None and raw_content != content:
            fields["raw_content"] = raw_content
        if metadata:
            fields["metadata"] = dict(metadata)
        self._emit("user/inject", **fields)

    def job_notify(self, content: str, *, job_id: str | None = None,
                   step: int | None = None):
        """系统注入的后台任务通知（不是用户输入），render 时带来源标记折叠。"""
        self._emit("job/notify", step=step, job_id=job_id, content=content)

    # -- 待办与目标 ---------------------------------------------------------
    def todo_write(self, items: list[dict], *, step: int | None = None,
                   reason: str | None = None):
        """记录一份待办快照；最新快照跨 turn/resume 恢复。"""
        if not isinstance(items, list):
            raise TypeError("items 必须是列表")
        clean = [
            {"content": str(item.get("content") or ""),
             "status": str(item.get("status") or "")}
            if isinstance(item, dict) else item
            for item in items
        ]
        fields: dict = {"step": step, "items": clean}
        if reason:
            fields["reason"] = reason
        self._emit("todo/write", **fields)

    def current_todos(self) -> list[dict]:
        """从事件日志取最近一份待办快照。"""
        for event in reversed(self.events):
            if event.get("kind") != "todo/write":
                continue
            items = event.get("items")
            if not isinstance(items, list):
                return []
            clean: list[dict] = []
            for item in items:
                if not isinstance(item, dict):
                    return []
                content = item.get("content")
                status = item.get("status")
                if not isinstance(content, str) or not content.strip():
                    return []
                if status not in ("pending", "in_progress", "completed"):
                    return []
                clean.append({"content": content, "status": status})
            return clean
        return []

    def step_start(self, step: int, *, n_messages: int = 0):
        """记录一步开始。step/start 与 step/end 必须成对，哪怕这一步抛异常。"""
        self._last_step = step
        self._step_open = True
        self._step_count += 1
        self._emit("step/start", step=step, n_messages=n_messages)

    def step_end(self, step: int | None = None, *, outcome: str = "completed",
                 tool_calls: int = 0, tool_results: int = 0,
                 n_messages: int = 0, elapsed_s: float | None = None) -> bool:
        """关闭当前 step；重复调用是 no-op（turn_end 可能已经兜底关闭）。"""
        if not self._step_open:
            return False
        self._step_open = False
        self._emit(
            "step/end",
            step=self._last_step if step is None else step,
            outcome=outcome,
            tool_calls=tool_calls,
            tool_results=tool_results,
            n_messages=n_messages,
            elapsed_s=elapsed_s,
        )
        return True

    def assistant(self, message: dict, *, step: int | None = None):
        self._emit("assistant", step=step, message=message)

    def tool_call(self, tool_call_id: str, name: str, *, step: int | None = None,
                  subject: str = "", args_chars: int = 0):
        """工具即将执行（在审批和实际 open() 之前）。

        这里不存完整 arguments：assistant 事件里已经有一份原文，再存一份会让
        write_file 的 1MiB content 在日志里翻倍。这里只存配对 id、工具名和
        目标预览，够恢复和排错。
        """
        self._emit(
            "tool/call",
            step=step, tool_call_id=tool_call_id, name=name,
            subject=subject, args_chars=args_chars,
        )

    def tool_result(self, tool_call_id: str, name: str, content: str, *,
                    step: int | None = None, ok: bool = True,
                    elapsed_s: float | None = None, invalid: bool = False,
                    aborted: str | None = None,
                    denial: str | None = None,
                    escalation: str | None = None):
        """`aborted` 标记这条结果是中断时补的：`before-start` 是没跑，
        `unknown` 是跑起来但没等到结果。正常执行时它是 None。

        `denial`/`escalation` 是审计字段，不影响 render：
        `denial` 取 `permission|fence|kernel|escalation`，
        `escalation` 取 `granted|denied|invalid|ignored`。"""
        self._emit("tool/result",
                   step=step, tool_call_id=tool_call_id, name=name,
                   content=content, ok=ok, elapsed_s=elapsed_s,
                   invalid=invalid or None, aborted=aborted,
                   denial=denial, escalation=escalation)

    def tool_intent(self, tool_call_id: str, name: str, intent: dict, *,
                    step: int | None = None):
        """执行**之前**记下「准备把文件改成什么样」（见 `core/runtime/write_intent.py`）。

        中断后 `tool/result` 可能永远不出现，只看日志无法判断写入是否落盘；
        有了这份指纹，resume 时对一眼现场就能给出结论，而不是让模型去猜。
        """
        self._emit("tool/intent", step=step, call_id=tool_call_id, name=name,
                   **intent)

    def notice(self, content: str, *, step: int | None = None):
        """运行时注入的 user 消息（熔断提醒等），恢复时要能原样重放。"""
        self._emit("notice", step=step, content=content)

    # -- 审批事件（只审计，不参与 render）----------------------------------
    def approval_asked(self, req, *, step: int | None = None):
        """升权弹窗出现之前写一条；崩溃时能看出「卡在等人批准」。"""
        self._emit(
            "approval/asked",
            step=step, tool=req.tool, subject=req.subject,
            from_mode=req.from_mode, to_mode=req.to_mode,
            justification=req.justification,
        )

    def approval_decided(self, req, decision: str, *, step: int | None = None,
                         error: str | None = None,
                         elapsed_s: float | None = None):
        """granted / denied / error；无论批准与否都要落一条。"""
        fields = dict(
            tool=req.tool, subject=req.subject,
            from_mode=req.from_mode, to_mode=req.to_mode,
            decision=decision, error=error,
        )
        if elapsed_s is not None:
            fields["elapsed_s"] = elapsed_s
        self._emit("approval/decided", step=step, **fields)

    def compaction(self, *, at_step: int, dropped: int, summary: str,
                   before_tokens: int, after_tokens: int, source: str,
                   start_index: int, end_index: int,
                   keep_steps: int | None = None,
                   forced: bool = False,
                   summary_tokens: int = 0,
                   compaction_id: str | None = None):
        """上下文折叠：把较早的一段消息换成一段摘要（render 时同样回放）。

        start_index / end_index（闭区间、0 基）是被折段在「render 视图」（首条
        为任务消息）里的下标，--resume/复盘时能精确指出折掉了哪几条；与
        dropped 必须自洽（end - start + 1 == dropped）。旧日志不再兼容：
        缺区间的 compaction 事件在 render 时直接报错。

        forced 标记这次是「provider 报溢出后的强制折叠」；summary_tokens 是
        写摘要那次调用自己花掉的 prompt+completion（摘要成本要能被看见，否则
        「折一次省多少」永远只能靠估）。
        """
        if end_index - start_index + 1 != dropped:
            raise ValueError(
                f"compaction 区间与 dropped 不自洽："
                f"[{start_index}, {end_index}] 是 {end_index - start_index + 1} 条，"
                f"dropped={dropped}")
        compaction_id = compaction_id or new_compaction_id()
        self._emit(
            "compaction", step=at_step, at_step=at_step, dropped=dropped,
            summary=summary, before_tokens=before_tokens,
            after_tokens=after_tokens, source=source,
            keep_steps=keep_steps, start_index=start_index,
            end_index=end_index,
            forced=forced, summary_tokens=summary_tokens,
            compaction_id=compaction_id,
            checkpoint={"kind": "compact-checkpoint",
                        "compaction_id": compaction_id},
        )

    def compaction_start(self, *, compaction_id: str, at_step: int,
                         dropped: int | None = None, forced: bool = False,
                         **extra):
        """一次压缩尝试开始（模型调用摘要之前落盘，崩溃后可见卡在哪）。"""
        fields = dict(compaction_id=compaction_id, step=at_step,
                      at_step=at_step, forced=forced, **extra)
        if dropped is not None:
            fields["dropped"] = dropped
        self._emit("compaction/start", **fields)

    def compaction_end(self, *, compaction_id: str, at_step: int,
                       error: str | None = None, **extra):
        """一次压缩尝试结束；error 非空表示未提交（摘要失败/无净收益等）。"""
        self._emit("compaction/end", compaction_id=compaction_id,
                   step=at_step, at_step=at_step, error=error, **extra)

    def compaction_skipped(self, *, at_step: int, dropped: int,
                           before_tokens: int, after_tokens: int,
                           net_gain: int, reason: str,
                           summary_chars: int | None = None):
        """折了但净收益不够：消息保持原样，记一条事件方便复盘。"""
        self._emit(
            "compaction_skipped", step=at_step, at_step=at_step,
            dropped=dropped, before_tokens=before_tokens,
            after_tokens=after_tokens, net_gain=net_gain,
            reason=reason, summary_chars=summary_chars,
        )

    def turn_end(self, reason: str, *, steps: int | None = None, **extra) -> bool:
        """关闭 turn；每个 turn 只允许一条 turn/end（重复调用是 no-op）。

        若还有 step 没关，先补一条 step/end，保证边界成对。
        """
        if self._turn_ended:
            return False
        self._turn_ended = True
        if self._step_open:
            outcome = {
                "aborted": "aborted",
                "error": "error",
            }.get(reason, "completed")
            self.step_end(self._last_step, outcome=outcome)
        extra.setdefault("steps", self._last_step)
        extra.setdefault("steps_run", self._step_count)  # 纯统计：实际 step/start 条数
        if self._turn_started_at is not None:
            extra.setdefault("elapsed_s", round(time.monotonic() - self._turn_started_at, 3))
            self._turn_started_at = None
        self._emit("turn/end", reason=reason, **extra)
        return True

    # -- 读 ----------------------------------------------------------------
    @property
    def events(self) -> list[dict]:
        return self.log.records

    def render(self) -> list[dict]:
        return render(self.events)

    def close(self):
        if self._jobs is not None:
            self._jobs.close()
        self.log.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


# ---------------------------------------------------------------------------
# 纯函数：从事件列表重建 messages（不碰文件，方便单测和复用）
# ---------------------------------------------------------------------------

def job_notify_message(content: str) -> str:
    """给后台任务通知加来源标记，避免命令输出被当成用户发言。"""
    text = str(content or "")
    if text.startswith(JOB_NOTIFY_HEADER):
        return text
    return f"{JOB_NOTIFY_HEADER}\n{text}"


def group_turns(events: list[dict]) -> list[dict]:
    """按 turn/start 切分会话，返回 [{turn_id, turn, resumed_from, task, events}]。"""
    out: list[dict] = []
    current: dict | None = None
    for event in events:
        if event.get("kind") == "turn/start":
            current = {"events": [event]}
            out.append(current)
        elif current is not None:
            current["events"].append(event)
    for i, turn in enumerate(out):
        head = turn["events"][0]
        # turn_id 缺失时合成一个稳定 id，render 能跑；validate 会把它报成 error
        turn["turn_id"] = head.get("turn_id") or f"turn-{i}"
        turn["turn"] = head.get("turn") if head.get("turn") is not None else i + 1
        turn["resumed_from"] = head.get("resumed_from") or None
        turn["task"] = head.get("task") or ""
    return out


def last_turn(events: list[dict]) -> list[dict]:
    """取最后一个 turn 的事件；日志里可能叠着很多次运行。"""
    turn = group_turns(events)
    return turn[-1]["events"] if turn else []


def last_turn_end(events: list[dict]) -> dict | None:
    """最后一个 turn 的 turn/end；没有就返回 None。"""
    for event in reversed(last_turn(events)):
        if event.get("kind") == "turn/end":
            return event
    return None


def turn_chain(events: list[dict], turn_id: str | None = None) -> list[dict]:
    """沿 resumed_from 回溯到 root，返回 root→tip 的 turn 列表。

    不传 turn_id 时取日志里最后一个 turn。断链（引用了不存在的 turn）就停在
    断点，validate_events() 会报 error。
    """
    all_turns = group_turns(events)
    if not all_turns:
        return []
    by_id = {t["turn_id"]: t for t in all_turns}
    current = by_id.get(turn_id) if turn_id else all_turns[-1]
    out: list[dict] = []
    seen: set[str] = set()
    while current is not None:
        if current["turn_id"] in seen:
            break
        out.append(current)
        seen.add(current["turn_id"])
        current = by_id.get(current["resumed_from"]) if current["resumed_from"] else None
    out.reverse()
    return out


def calls_without_result(events: list[dict]) -> list[dict]:
    """最后一个 turn 里「已派发但没有结果」的 tool/call 事件。

    resume 用它提醒用户：这些调用可能已经产生了副作用，不能当成没执行。
    """
    calls: dict[str, dict] = {}
    results: set[str] = set()
    for event in last_turn(events):
        kind = event.get("kind")
        if kind == "tool/call":
            calls[event.get("tool_call_id") or ""] = event
        elif kind == "tool/result":
            results.add(event.get("tool_call_id") or "")
    return [event for call_id, event in calls.items() if call_id not in results]


def _interrupt_mark_for(call: dict) -> str:
    """给「已派发但没有结果」的调用挑占位文案。"""
    if call.get("name") in WRITE_TOOLS:
        return INTERRUPT_MARK_WRITE
    return INTERRUPT_MARK_STARTED if call.get("name") else INTERRUPT_MARK


def repair_open_turn(events: list[dict], *, cause: str = "recovered",
                    now: str | None = None,
                    verdicts: dict[str, tuple[str, str]] | None = None) -> list[dict]:
    """把最后一个 turn 里「缺的收口事件」生成出来（不写盘，调用方负责落盘）。

    对应 DSH 的 `openTurnClosers`：日志必须自己收敛，而不是只靠 render 补占位。
    补的事件自带 `synthetic: true`，validate 知道它们不是真实执行结果。

    返回需要追加的事件（可能为空）：
      - 每个「已派发但没有 tool/result」的调用补一条 synthetic tool/result（占位文案）；
      - 未闭合的 step 补 step/end（outcome=aborted）；
      - 没有 turn/end 的 turn 补 turn/end（reason=aborted）。

    `verdicts`（call_id → (verdict, 文案)）来自 `core/runtime/write_intent.py`：能核对现场时，
    占位文案换成「已生效 / 没有生效 / 无法判定」，并带上 `verdict` 字段。

    注意：如果 turn/end 已经写过（例如 KeyboardInterrupt 时 turn_end 兜底），
    缺结果时补的 tool/result 会排在 turn/end 之后；turn 的切分只看 turn/start，
    所以它们仍属于同一个 turn，校验和渲染都能正确配对。
    """
    turn_rows = group_turns(events)
    if not turn_rows:
        return []
    last = turn_rows[-1]
    state = _open_state(last["events"])
    if not state["missing"] and not _open_steps(state) and state["ends"]:
        return []   # 已经平衡

    base = {"ts": now or time.strftime("%Y-%m-%dT%H:%M:%S"), "v": SCHEMA_VERSION,
            "turn": last["turn"], "turn_id": last["turn_id"],
            "synthetic": True, "cause": cause}
    agent_id = last["events"][0].get("agent_id")
    if agent_id is None:
        agent_id = next((event.get("agent_id")
                         for event in last["events"] if event.get("agent_id")),
                        None)
    if agent_id is not None:
        base["agent_id"] = agent_id
    out = [_finish_tool_result(base, call, state, verdicts or {})
           for call in state["missing"]]
    out += [_finish_step(base, st) for st in _open_steps(state)]
    if not state["ends"]:
        out.append(_finish_turn(base, state))
    return out


def _open_state(events: list[dict]) -> dict:
    """扫一遍 turn：谁已派发、谁有结果、哪些 step 还没闭合。"""
    state: dict = {"calls": {}, "requested": {}, "results": set(),
                   "open_steps": {}, "ends": [], "steps_run": 0, "max_step": 0}
    for event in events:
        kind = event.get("kind")
        if kind == "tool/call":
            state["calls"][event.get("tool_call_id") or ""] = event
        elif kind == "tool/result":
            state["results"].add(event.get("tool_call_id") or "")
        elif kind == "assistant":
            state["requested"].update(_requested_calls(event))
        elif kind in ("step/start", "step/end"):
            _count_steps(state, event)
        elif kind == "turn/end":
            state["ends"].append(event)
    # 两类缺口都要补：已派发无结果（结果未知）；只请求未派发（可以安全重试）。
    state["missing"] = [call for call_id, call in state["calls"].items()
                        if call_id not in state["results"]]
    state["missing"] += [req for call_id, req in state["requested"].items()
                         if call_id not in state["results"]
                         and call_id not in state["calls"]]
    return state


def _requested_calls(event: dict) -> dict[str, dict]:
    """assistant 消息里声明过、但可能还没派发的调用。"""
    out: dict[str, dict] = {}
    for call in (event.get("message") or {}).get("tool_calls") or []:
        call_id = call.get("id") or ""
        out[call_id] = {"tool_call_id": call_id,
                        "name": (call.get("function") or {}).get("name") or "",
                        "step": event.get("step")}
    return out


def _count_steps(state: dict, event: dict) -> None:
    st = event.get("step") or 0
    if event.get("kind") == "step/start":
        state["steps_run"] += 1
        state["max_step"] = max(state["max_step"], st)
        state["open_steps"][st] = state["open_steps"].get(st, 0) + 1
    elif state["open_steps"].get(st):
        state["open_steps"][st] -= 1


def _open_steps(state: dict) -> list[int]:
    return [st for st, n in state["open_steps"].items() if n > 0]


def _finish_tool_result(base: dict, call: dict, state: dict,
                        verdicts: dict[str, tuple[str, str]]) -> dict:
    call_id = call.get("tool_call_id") or ""
    verdict, text = verdicts.get(call_id, ("", ""))
    if not text:
        text = INTERRUPT_MARK if call_id not in state["calls"] else _interrupt_mark_for(call)
    return {**base, "kind": "tool/result", "step": call.get("step"),
            "tool_call_id": call_id, "name": call.get("name") or "",
            "content": text, "ok": verdict == "applied", "verdict": verdict or None}


def _finish_step(base: dict, step: int) -> dict:
    return {**base, "kind": "step/end", "step": step, "outcome": "aborted",
            "tool_calls": 0, "tool_results": 0, "n_messages": 0, "elapsed_s": None}


def _finish_turn(base: dict, state: dict) -> dict:
    return {**base, "kind": "turn/end", "reason": "aborted",
            "steps": state["max_step"], "steps_run": state["steps_run"],
            "elapsed_s": None}


def _fold_turn(turn: dict) -> list[dict]:
    """把一个 turn 的事件折成 messages 片段（含 user 消息）。"""
    out: list[dict] = []
    pending: list[str] = []
    started: set[str] = set()
    names: dict[str, str] = {}
    if turn["resumed_from"] is None and not any(
            event.get("kind") in ("user", "job/notify")
            for event in turn["events"]):
        # v2.7 之前的 turn 没写 user 事件，用 turn/start.task 顶上
        out.append({"role": "user", "content": turn["task"]})
    for event in turn["events"][1:]:
        kind = event.get("kind")
        if kind == "assistant":
            pending, names = _fold_assistant(event, out, names)
        elif kind in ("user", "user/inject"):
            out.append({"role": "user", "content": event.get("content") or ""})
        elif kind == "tool/call":
            started.add(event.get("tool_call_id") or "")
        elif kind == "notice":
            out.append({"role": "user", "content": event.get("content") or ""})
        elif kind == "job/notify":
            out.append({"role": "user",
                        "content": job_notify_message(event.get("content") or "")})
        elif kind == "tool/result":
            _fold_tool_result(event, out, pending)
    out.extend(_gap_fillers(pending, started, names))
    return out


def _fold_assistant(event: dict, out: list[dict],
                    names: dict[str, str]) -> tuple[list[str], dict[str, str]]:
    """assistant 事件 → 一条消息；返回这批调用待配对的 id 与名字表。"""
    message = event.get("message") or {}
    content = message.get("content") or ""
    calls = message.get("tool_calls") or []
    if not calls and not content:
        # 空回答（典型：输出被 max_tokens 截断）不进历史：
        # 否则下一轮 / --resume 会看到一条什么都不说的 assistant 消息。
        return [], names
    item: dict = {"role": "assistant", "content": content}
    if not calls:
        out.append(item)
        return [], names
    item["tool_calls"] = calls
    for call in calls:
        names[call.get("id") or ""] = (call.get("function") or {}).get("name") or ""
    out.append(item)
    return [call.get("id") or "" for call in calls], names


def _fold_tool_result(event: dict, out: list[dict], pending: list[str]) -> None:
    """tool/result → 一条 role=tool 消息，并把它从待配对集合里划掉。"""
    call_id = event.get("tool_call_id") or ""
    out.append({"role": "tool", "tool_call_id": call_id,
                "content": event.get("content") or ""})
    if call_id in pending:
        pending.remove(call_id)


def _gap_fillers(pending: list[str], started: set[str],
                 names: dict[str, str]) -> list[dict]:
    """中断时缺的 tool 结果补占位，保证 tool_calls / tool 消息严格配对。"""
    fills: list[dict] = []
    for call_id in pending:
        name = names.get(call_id, "")
        if call_id in started:
            content = (INTERRUPT_MARK_WRITE if name in WRITE_TOOLS
                       else INTERRUPT_MARK_STARTED)
        else:
            content = INTERRUPT_MARK
        fills.append({"role": "tool", "tool_call_id": call_id, "content": content})
    return fills


def render(events: list[dict], turn_id: str | None = None) -> list[dict]:
    """事件 → messages：沿 turn 链拼接，每轮的 user 消息来自该轮的 `user` 事件。"""
    chain_turns = turn_chain(events, turn_id)
    if not chain_turns:
        return []
    messages: list[dict] = []
    replayed: list[dict] = []
    for turn in chain_turns:
        messages.extend(_fold_turn(turn))
        replayed.extend(event for event in turn["events"]
                        if event.get("kind") == "compaction")
    # 按事件顺序回放折叠：每次替换「[start_index, end_index]」这段，与 agent
    # 当时的 messages 状态一致。区间是必填字段（旧日志已不再支持）：缺失就报错，
    # 避免静默折错位置。
    for event in replayed:
        kind = event.get("kind")
        start = event.get("start_index")
        end = event.get("end_index")
        if not isinstance(start, int) or not isinstance(end, int):
            raise ValueError(
                f"{kind} 事件缺少 start_index/end_index（v2.5 起必填）："
                f"at_step={event.get('at_step')}")
        if start < 0 or end < start:
            raise ValueError(
                f"compaction 区间非法：[{start}, {end}]（at_step={event.get('at_step')}）")
        if end >= len(messages):
            raise ValueError(
                f"compaction 区间越界：[{start}, {end}]，当前只有 {len(messages)} 条"
                f"（at_step={event.get('at_step')}）")
        _compaction.require_tool_pairing_at(messages, start)
        _compaction.require_tool_pairing_at(messages, end + 1)
        summary_msg = {"role": "user", "content": event.get("summary") or ""}
        messages = messages[:start] + [summary_msg] + messages[end + 1:]
    if _compaction.tool_pairing_balance(messages) != 0:
        raise ValueError(
            "render surface is not tool-pairing balanced (pending tool call "
            "without result)")
    return messages


# ---------------------------------------------------------------------------
# 检索与导出（纯函数，logview 复用）
# ---------------------------------------------------------------------------

# 这些字段是元数据，不是正文；检索时跳过，避免搜 "assistant" 命中一堆事件
_SEARCH_SKIP_KEYS = frozenset({
    "ts", "kind", "turn", "turn_id", "v", "step", "tool_call_id",
    "resumed_from", "session_id", "schema", "pid",
})


def _iter_searchable_strings(value: object):
    """递归产出事件里的可搜索字符串（跳过元数据键）。"""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            if key in _SEARCH_SKIP_KEYS:
                continue
            yield from _iter_searchable_strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_searchable_strings(item)


def _make_snippet(text: str, position: int, match_length: int,
                  snippet_chars: int) -> str:
    half = max(1, snippet_chars // 2)
    start = max(0, position - half)
    end = min(len(text), position + match_length + half)
    snippet = " ".join(text[start:end].split())
    if start > 0:
        snippet = "…" + snippet
    if end < len(text):
        snippet = snippet + "…"
    return snippet


def find_text(events: list[dict], query: str, *, case_sensitive: bool = False,
              snippet_chars: int = 120) -> list[dict]:
    """在事件链里搜索关键词，返回匹配事件与命中片段。

    每个事件最多返回一条命中（按事件内字段出现顺序取第一处）；结果供
    `logview --grep` 跨会话检索使用，也方便测试/脚本直接调用。
    """
    if not query:
        return []
    needle = query if case_sensitive else query.lower()
    hits: list[dict] = []
    for index, event in enumerate(events):
        for text in _iter_searchable_strings(event):
            haystack = text if case_sensitive else text.lower()
            position = haystack.find(needle)
            if position < 0:
                continue
            hits.append({
                "index": index,
                "turn": event.get("turn"),
                "step": event.get("step"),
                "kind": event.get("kind"),
                "ts": event.get("ts", ""),
                "snippet": _make_snippet(
                    text, position, len(query), snippet_chars),
            })
            break
    return hits


def _markdown_fence(content: str) -> str:
    return "````" if "```" in content else "```"


def export_markdown(events: list[dict], *, title: str = "") -> str:
    """把会话事件导出成可读 Markdown（按 turn 分组，保留工具调用与结果）。"""
    lines: list[str] = []
    if title:
        lines += [f"# {title}", ""]
    for turn in group_turns(events):
        task = turn.get("task") or "（无任务）"
        lines += [f"## Turn {turn.get('turn')} · {task}", ""]
        for event in turn["events"]:
            kind = event.get("kind")
            if kind in ("user", "user/inject"):
                content = str(event.get("content") or "").strip()
                if content:
                    sender = str(event.get("sender") or "user")
                    message_kind = str(event.get("message_kind") or "")
                    if sender != "user" or (
                            kind == "user/inject" and message_kind not in ("", "steer", "user")):
                        heading = f"### 消息（{message_kind or 'user'} · {sender}）"
                        raw = event.get("raw_content")
                        if isinstance(raw, str) and raw:
                            content = raw.strip()
                    else:
                        heading = "### 用户补充" if kind == "user/inject" else "### 用户"
                    lines += [heading, "", content, ""]
            elif kind == "job/notify":
                content = str(event.get("content") or "").strip()
                if content:
                    lines += ["### 后台任务通知", "", content, ""]
            elif kind == "assistant":
                message = event.get("message") or {}
                content = str(message.get("content") or "").strip()
                if content:
                    lines += ["### 助手", "", content, ""]
                calls = message.get("tool_calls") or []
                if calls:
                    for call in calls:
                        function = call.get("function") or {}
                        name = function.get("name") or "?"
                        arguments = function.get("arguments") or ""
                        lines.append(f"- 调用工具 `{name}`：`{arguments}`")
                    lines.append("")
            elif kind == "tool/result":
                name = event.get("name") or "?"
                content = str(event.get("content") or "")
                fence = _markdown_fence(content)
                lines += [
                    f"### 工具结果 `{name}`", "",
                    f"{fence}text", content, fence, "",
                ]
            elif kind == "turn/end":
                reason = event.get("reason") or ""
                steps = event.get("steps")
                tail = f"，steps={steps}" if steps is not None else ""
                lines += [f"_turn {turn.get('turn')} 结束：{reason}{tail}_", ""]
    return "\n".join(lines).rstrip() + "\n"


def is_turn_closed(messages: list[dict]) -> bool:
    """最后一条是「不调工具的 assistant」= 这个 turn 已经收口。"""
    return bool(messages) and messages[-1].get("role") == "assistant" \
        and not messages[-1].get("tool_calls")


# ---------------------------------------------------------------------------
# 校验器：结构不变量不靠肉眼，跑一遍就知道日志坏没坏
# ---------------------------------------------------------------------------


class _IssueCollector:
    """收集校验问题，免得每个检查函数都摆弄同一份 list。"""

    def __init__(self) -> None:
        self.items: list[dict] = []

    def add_issue(self, severity: str, turn_id: str, message: str) -> None:
        self.items.append({"severity": severity, "turn_id": turn_id, "msg": message})


def validate_events(events: list[dict]) -> list[dict]:
    """检查事件日志的结构不变量，返回 issue 列表（severity=turn_id/msg）。

    检查项：
      - 每个 turn 恰好一条 turn/end；turn/end.steps 不小于该 turn 最大 step；
      - 每个 step/start 有 step/end，序号是 1..n；
      - 每个 turn 至多一条 user，且排在第一个 step/start 之前；
      - user/inject 只能出现在 step 边界，不能位于未闭合 step 内或 turn/end 后；
      - 已派发的 tool/call 有 tool/result（completed 的 turn 里缺失算 error，
        中断的 turn 里算 warning）；
      - turn_id 唯一，resumed_from 指向更早的 turn。
    """
    all_turns = group_turns(events)
    if not all_turns:
        if events:
            # 会话可能只有 header / sandbox/mode 等会话级事件，还没有任何 turn。
            issues = _IssueCollector()
            _check_agents(issues, events)
            _check_modes(issues, events)
            _check_todos(issues, events)
            _check_compaction_lifecycle(issues, events)
            try:
                render(events)
            except ValueError as exc:
                issues.add_issue("error", "", f"render 校验失败：{exc}")
            return issues.items
        return [{"severity": "error", "turn_id": "",
                 "msg": "没有任何 turn/start，无法校验"}]
    issues = _IssueCollector()
    _check_agents(issues, events)
    _check_modes(issues, events)
    _check_todos(issues, events)
    _check_compaction_lifecycle(issues, events)
    index = {turn["turn_id"]: i for i, turn in enumerate(all_turns)}
    seen: set[str] = set()
    for i, turn in enumerate(all_turns):
        state, warnings = _scan_turn(turn)
        _check_head(issues, turn, i, seen)
        for msg in warnings:
            issues.add_issue("warning", turn["turn_id"], msg)
        _check_steps(issues, turn, state)
        _check_user(issues, turn)
        _check_injections(issues, turn)
        _check_calls(issues, turn, state)
        _check_end(issues, turn, state)
        _check_resumed(issues, turn, i, index)
    try:
        render(events)
    except ValueError as exc:
        issues.add_issue("error", "", f"render 校验失败：{exc}")
    return issues.items


def _check_compaction_lifecycle(issues: _IssueCollector, events: list[dict]) -> None:
    """校验 compaction/start ↔ compaction/end 成对；旧式单独 compaction 仍允许。"""
    open_ids: set[str] = set()
    for event in events:
        kind = event.get("kind")
        if kind not in ("compaction/start", "compaction/end"):
            continue
        compaction_id = event.get("compaction_id")
        turn_id = event.get("turn_id") or ""
        if not isinstance(compaction_id, str) or not compaction_id:
            issues.add_issue("error", turn_id,
                             f"{kind} 缺少 compaction_id")
            continue
        if kind == "compaction/start":
            if compaction_id in open_ids:
                issues.add_issue("error", turn_id,
                                 f"compaction/start 重复或嵌套：{compaction_id}")
                continue
            open_ids.add(compaction_id)
        else:
            if compaction_id not in open_ids:
                issues.add_issue("error", turn_id,
                                 f"compaction/end 没有对应的 start：{compaction_id}")
                continue
            open_ids.discard(compaction_id)
    for compaction_id in sorted(open_ids):
        issues.add_issue("error", "", f"compaction/start 未闭合：{compaction_id}")


def _check_modes(issues: _IssueCollector, events: list[dict]) -> None:
    """校验 sandbox/mode 事件：模式必须合法，from_mode 可缺省。"""
    for event in events:
        if event.get("kind") != "sandbox/mode":
            continue
        if event.get("mode") not in MODES:
            issues.add_issue("error", event.get("turn_id") or "",
                             f"sandbox/mode 模式非法：{event.get('mode')!r}")
        from_mode = event.get("from_mode")
        if from_mode is not None and from_mode not in MODES:
            issues.add_issue("error", event.get("turn_id") or "",
                             f"sandbox/mode from_mode 非法：{from_mode!r}")


def _check_todos(issues: _IssueCollector, events: list[dict]) -> None:
    """校验 todo/write 快照：非空列表、每项 content/status 合法且不重复。"""
    for event in events:
        if event.get("kind") != "todo/write":
            continue
        turn_id = event.get("turn_id") or ""
        items = event.get("items")
        if not isinstance(items, list) or not items:
            issues.add_issue("error", turn_id, "todo/write 的 items 必须是非空列表")
            continue
        seen: set[str] = set()
        valid = True
        for i, item in enumerate(items, 1):
            if not isinstance(item, dict):
                issues.add_issue("error", turn_id, f"todo/write 第 {i} 项不是对象")
                valid = False
                continue
            content = item.get("content")
            if not isinstance(content, str) or not content.strip():
                issues.add_issue("error", turn_id, f"todo/write 第 {i} 项缺 content")
                valid = False
                continue
            if content in seen:
                issues.add_issue("error", turn_id,
                                 f"todo/write 第 {i} 项 content 重复：{content}")
                valid = False
            seen.add(content)
            if item.get("status") not in ("pending", "in_progress", "completed"):
                issues.add_issue(
                    "error", turn_id,
                    f"todo/write 第 {i} 项 status 非法：{item.get('status')!r}")
                valid = False
        if not valid:
            continue


def _check_agents(issues: _IssueCollector, events: list[dict]) -> None:
    """校验会话的 Agent 归属与事件归属字段的一致性。

    v2/无身份 header 的旧日志保持兼容：没有归属信息时不额外报错。
    """
    header = events[0] if events and events[0].get("kind") == "session/start" else None
    owner: AgentDescriptor | None = None
    header_sid = header.get("session_id") if header else None
    if header is not None and header.get("agent_id") is not None:
        try:
            owner = AgentDescriptor.from_mapping(header, session_id=header_sid)
        except (TypeError, ValueError) as exc:
            issues.add_issue("error", "", f"session/start 的 Agent 身份无效：{exc}")
    created: set[str] = set()
    for event in events:
        if event.get("kind") != "agent/created":
            continue
        try:
            desc = AgentDescriptor.from_mapping(event, session_id=header_sid)
        except (TypeError, ValueError) as exc:
            issues.add_issue("error", "", f"agent/created 的 Agent 身份无效：{exc}")
            continue
        if desc.agent_id in created:
            issues.add_issue("error", "", f"agent/created 重复：{desc.agent_id}")
        created.add(desc.agent_id)
        if owner is None:
            owner = desc
        elif desc.agent_id != owner.agent_id:
            issues.add_issue(
                "error", "",
                f"会话只能归属一个 Agent：已有 {owner.agent_id}，"
                f"agent/created 又声明 {desc.agent_id}")
        if header_sid and desc.session_id and desc.session_id != header_sid:
            issues.add_issue(
                "error", "",
                f"agent/created 的 session_id={desc.session_id} 与 header={header_sid} 不一致")
    if owner is None:
        return
    for event in events:
        kind = event.get("kind")
        if kind in ("session/start", "agent/created"):
            continue
        aid = event.get("agent_id")
        if aid is None:
            issues.add_issue(
                "error", "",
                f"{kind} 缺少 agent_id（会话归属 {owner.agent_id}）")
        elif aid != owner.agent_id:
            issues.add_issue(
                "error", "",
                f"{kind} 的 agent_id={aid} 不属于会话归属 {owner.agent_id}")


def _scan_turn(turn: dict) -> tuple[dict, list[str]]:
    """扫一遍 turn 的事件：step 序号、未闭合 step、tool 调用与结果。"""
    state: dict = {"seq": [], "max_step": 0, "open": {},
                   "calls": set(), "results": set(), "ends": []}
    warnings: list[str] = []
    for event in turn["events"]:
        kind = event.get("kind")
        if kind == "step/start":
            st = event.get("step") or 0
            state["seq"].append(st)
            state["max_step"] = max(state["max_step"], st)
            state["open"][st] = state["open"].get(st, 0) + 1
        elif kind == "step/end":
            st = event.get("step")
            if state["open"].get(st):
                state["open"][st] -= 1
            else:
                warnings.append(f"step {st} 有 step/end 没有 step/start")
        elif kind == "tool/call":
            state["calls"].add(event.get("tool_call_id") or "")
        elif kind == "tool/result":
            state["results"].add(event.get("tool_call_id") or "")
        elif kind == "turn/end":
            state["ends"].append(event)
    return state, warnings


def _check_head(issues: _IssueCollector, turn: dict, i: int, seen: set[str]) -> None:
    tid = turn["turn_id"]
    if tid in seen:
        issues.add_issue("error", tid, "turn_id 重复")
    seen.add(tid)
    head = turn["events"][0]
    if not head.get("turn_id"):
        issues.add_issue("error", tid, "turn/start 缺 turn_id")
    head_turn = head.get("turn")
    if head_turn is None:
        issues.add_issue("error", tid, "turn/start 缺 turn 序号")
    elif head_turn != i + 1:
        issues.add_issue("error", tid, f"turn 序号应为 {i + 1}，实际 {head_turn}")


def _check_steps(issues: _IssueCollector, turn: dict, state: dict) -> None:
    tid = turn["turn_id"]
    for st, n in state["open"].items():
        if n > 0:
            issues.add_issue("error", tid, f"step {st} 未闭合（缺 step/end）")
    seq = state["seq"]
    if seq != list(range(1, len(seq) + 1)):
        issues.add_issue("error", tid, f"step 序号不是 1..n：{seq}")


def _check_user(issues: _IssueCollector, turn: dict) -> None:
    tid = turn["turn_id"]
    events = turn["events"]
    users = [i for i, e in enumerate(events) if e.get("kind") == "user"]
    first_step = next((i for i, e in enumerate(events) if e.get("kind") == "step/start"), None)
    if len(users) > 1:
        issues.add_issue("error", tid, f"user 事件出现 {len(users)} 次（每个 turn 只允许一次）")
    has_notify = any(e.get("kind") == "job/notify" for e in events)
    if not users and not has_notify and turn["resumed_from"] is None:
        issues.add_issue("warning", tid, "fresh turn 没有 user 事件（v2.7 之前的日志）")
    if users and first_step is not None and users[0] > first_step:
        issues.add_issue("error", tid, "user 事件排在 step/start 之后")


def _check_injections(issues: _IssueCollector, turn: dict) -> None:
    """user/inject 只能出现在 step 边界（不能在未闭合的 step 内或 turn/end 后）。

    插话只有进过上下文才算数：`user/inject` 是 messages 的一条 user 消息，必须
    有一条 `step/start` 排在它之后，否则日志回放会重建出一个模型从未见过的
    turn（比如 max_steps=1 时排队、收口后才落库的补充）。这类事件宁可丢弃，
    也不能写进日志。
    """
    tid = turn["turn_id"]
    open_steps = 0
    ended = False
    for index, event in enumerate(turn["events"]):
        kind = event.get("kind")
        if kind == "step/start":
            open_steps += 1
        elif kind == "step/end":
            open_steps = max(0, open_steps - 1)
        elif kind == "turn/end":
            ended = True
        elif kind == "user/inject":
            if open_steps:
                issues.add_issue("error", tid, "user/inject 事件位于未闭合的 step 内")
            if ended:
                issues.add_issue("error", tid, "user/inject 事件排在 turn/end 之后")
            if not any(e.get("kind") == "step/start"
                       for e in turn["events"][index + 1:]):
                issues.add_issue("error", tid,
                                 "user/inject 事件之后没有 step/start（消息从未进入上下文）")


def _check_calls(issues: _IssueCollector, turn: dict, state: dict) -> None:
    missing = sorted(state["calls"] - state["results"])
    if not missing:
        return
    reason = state["ends"][0].get("reason") if state["ends"] else None
    severity = "error" if reason == "completed" else "warning"
    shown = ", ".join(missing[:3])
    more = f" 等 {len(missing)} 个" if len(missing) > 3 else ""
    issues.add_issue(severity, turn["turn_id"],
               f"tool/call 未落结果：{shown}{more}（turn/end.reason={reason}）")


def _check_end(issues: _IssueCollector, turn: dict, state: dict) -> None:
    tid = turn["turn_id"]
    ends = state["ends"]
    if not ends:
        issues.add_issue("error", tid, "缺少 turn/end")
        return
    if len(ends) > 1:
        issues.add_issue("error", tid, f"turn/end 出现 {len(ends)} 次（每个 turn 只允许一次）")
    end = ends[0]
    steps = end.get("steps")
    if steps is not None and steps < state["max_step"]:
        issues.add_issue("error", tid, f"turn/end.steps={steps} 小于最大 step={state['max_step']}")
    if "steps_run" not in end:
        issues.add_issue("warning", tid, "turn/end 缺 steps_run（旧数据或手工日志）")
    elif end["steps_run"] != len(state["seq"]):
        issues.add_issue("warning", tid,
                   f"turn/end.steps_run={end['steps_run']} 与 step/start 数 "
                   f"{len(state['seq'])} 不一致（纯统计字段，不影响恢复）")


def _check_resumed(issues: _IssueCollector, turn: dict, i: int, index: dict) -> None:
    src = turn["resumed_from"]
    if not src:
        return
    if src not in index:
        issues.add_issue("error", turn["turn_id"], f"resumed_from={src} 不存在")
    elif index[src] >= i:
        issues.add_issue("error", turn["turn_id"], f"resumed_from={src} 不是更早的 turn")


def format_validation_report(issues: list[dict]) -> str:
    """给人看的校验报告；空列表表示通过。"""
    if not issues:
        return "校验通过：事件链完整，没有发现问题。"
    lines: list[str] = []
    errors = sum(1 for i in issues if i["severity"] == "error")
    warnings = len(issues) - errors
    lines.append(f"共 {len(issues)} 条问题（error {errors} / warning {warnings}）")
    for severity in ("error", "warning"):
        picked = [i for i in issues if i["severity"] == severity]
        if not picked:
            continue
        lines.append(f"\n[{severity}]")
        for issue in picked:
            prefix = f"{issue['turn_id']}: " if issue["turn_id"] else ""
            lines.append(f"  - {prefix}{issue['msg']}")
    return "\n".join(lines)


def _parse_file(path: Path) -> list[dict]:
    """解析单个文件；坏行（崩溃时写了一半）跳过。"""
    events: list[dict] = []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                events.append(record)
    return events


def load_dir(dir_path: Path) -> list[dict]:
    """目录：取最近写入的父/根 agent 会话（mtime 最新；子 agent 日志不参与）。"""
    from .runlog import newest_session

    newest = newest_session(dir_path)
    if newest is None:
        raise FileNotFoundError(f"目录里没有会话文件：{dir_path}")
    return _parse_file(newest)


def load(path: Path | str) -> list[dict]:
    """读事件：文件读该文件；目录取最新会话。

    header（kind=session/start）会原样出现在返回值里，`group_turns()` 会忽略 turn/start
    之前的事件，所以渲染/校验不受影响；logview 可以把它当成一条普通事件显示。
    """
    path = Path(path)
    if path.is_dir():
        return load_dir(path)
    return _parse_file(path)
