"""Agent 运行时：进程内注册表、父子树、spawn、turn 与单 agent 后台工作线程。

这一层管理 agent 的生命周期、父子关系与单 agent 串行执行，并支持在程序内
用 ``spawn()`` 从父 agent 派生独立 session 的子 agent；不改变现有 root/CLI
行为。每个 ``AgentHandle`` 绑定一个独立的 ``Session`` 和一个 ``AgentInbox``；
同一时刻最多只有一个 worker 在执行该 agent 的 turn，并发运行中的 agent 数由
``max_concurrent`` 限制。``start_turn()`` 在 worker 线程里调用真实
``run_turn()``；子 agent 完成后把回答或失败摘要投递到父 agent 的 inbox。

线程约定：
  * ``start(fn)`` 在当前 agent 的 worker 线程里调用 ``fn(handle)``，状态变为
    ``running``；完成后回到 ``idle``，异常保存在 handle 上并由 ``wait()`` 重新抛出；
  * ``interrupt()`` 只设置协作式取消事件 ``cancel_event``，不强行杀线程；
  * ``stop()``/``dispose()`` 后状态为 ``stopped``，不能再 ``start()``；
  * 所有状态读写由每-agent 的 Condition 与 runtime 的 RLock 保护。
"""

from __future__ import annotations

import threading
import time
import dataclasses
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, TypeVar

from ...core.interaction.inbox import AgentInbox, InboxMessage
from ..isolation import policy as policy_mod
from .agent import AgentDescriptor
from . import validators as validators_mod

if TYPE_CHECKING:
    from ...session.runlog import RunLog
    from ...session.session import Session

T = TypeVar("T")

STATE_IDLE = "idle"
STATE_RUNNING = "running"
STATE_STOPPED = "stopped"

_UNSET = object()
_MODE_RANK = {mode: index for index, mode in enumerate(policy_mod.MODES)}


@dataclasses.dataclass(frozen=True)
class _TurnConfig:
    """一次 ``start_turn`` 解析后的有效依赖集合。"""

    policy: Any
    model: Any
    prompt: Any
    tool_scope: Any
    mcp: Any
    jobs: Any
    tool_pipeline: Any
    run_config: Any
    approve: Any
    ask_handler: Any
    validators: Any = None


def _has_any_value(*values: Any) -> bool:
    return any(value is not None for value in values)


def _validate_spawn_arguments(
        descriptor: AgentDescriptor | None, *,
        name, agent_id, session_id, session, log, log_dir,
        model, prompt, tool_scope, policy,
        output_schema, preset,
        validators=None) -> None:
    """校验 spawn 的入参组合；不涉及运行时状态。"""
    builder_values = (name, agent_id, session_id, model, prompt, tool_scope,
                      policy, output_schema, preset, validators)
    if descriptor is not None:
        if not isinstance(descriptor, AgentDescriptor):
            raise TypeError("descriptor 必须是 AgentDescriptor")
        if _has_any_value(*builder_values):
            raise ValueError(
                "descriptor 与 name/agent_id/session_id/配置参数不能同时提供")
    if session is not None and (log is not None or log_dir is not None):
        raise ValueError("session 与 log/log_dir 不能同时提供")
    if log is not None and log_dir is not None:
        raise ValueError("log 与 log_dir 不能同时提供")


def _descriptor_with_overrides(
        base: AgentDescriptor, *,
        model=None, prompt=None, tool_scope=None, policy=None,
        output_schema=None, preset=None,
        validators=None) -> AgentDescriptor:
    """用非 None 的覆盖值更新 descriptor，保留其余字段。"""
    return dataclasses.replace(
        base,
        model=model if model is not None else base.model,
        prompt=prompt if prompt is not None else base.prompt,
        tool_scope=tool_scope if tool_scope is not None else base.tool_scope,
        policy=policy if policy is not None else base.policy,
        output_schema=(output_schema if output_schema is not None
                       else base.output_schema),
        validators=(validators if validators is not None
                    else base.validators),
        preset=preset if preset is not None else base.preset,
    )


def _policy_mode_rank(policy: Any) -> int:
    return _MODE_RANK.get(getattr(policy, "mode", ""), -1)


def _deny_child_approval(req: Any, **_kwargs: Any) -> bool:
    """子 agent 不能请求交互式升权；统一按拒绝处理。"""
    return False


class AgentHandle:
    """一个已注册 agent 的运行时句柄。"""

    def __init__(self, descriptor: AgentDescriptor, session: Session,
                 inbox: AgentInbox | None = None):
        self.descriptor = descriptor
        self.session = session
        if inbox is None:
            self.inbox = AgentInbox(session=session)
        else:
            self.inbox = inbox
            self.inbox.bind_session(session, restore=False)
            if not self.inbox.has_pending:
                self.inbox.restore_from_session()
        self._runtime: AgentRuntime | None = None
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._state = STATE_IDLE
        self._thread: threading.Thread | None = None
        self._result: Any = None
        self._error: BaseException | None = None
        self._cancel_event = threading.Event()
        self._completed = False

    def __repr__(self) -> str:
        return (f"AgentHandle(agent_id={self.descriptor.agent_id!r}, "
                f"name={self.descriptor.name!r}, state={self.state!r})")

    @property
    def agent_id(self) -> str:
        return self.descriptor.agent_id

    @property
    def name(self) -> str:
        return self.descriptor.name

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._state == STATE_RUNNING

    @property
    def is_finished(self) -> bool:
        """是否至少完成过一次工作，且当前空闲、线程已退出。"""
        with self._lock:
            return self._is_reclaimable_locked()

    def _is_reclaimable_locked(self) -> bool:
        return (
            self._completed
            and self._state == STATE_IDLE
            and (self._thread is None or not self._thread.is_alive())
            and not self.inbox.has_pending
        )

    @property
    def cancel_event(self) -> threading.Event:
        """传给 worker 的协作式取消事件；每次新的 start 会重置。"""
        with self._lock:
            return self._cancel_event

    @contextmanager
    def active(self):
        """把 handle 标记为 running，供直接在调用线程跑 turn 的宿主使用。

        这样子 agent 完成时 `_notify_parent` 能看到父 agent 正在运行，把通知
        投递为 steer，在下一次 step 边界注入；退出时回到 idle。
        """
        with self._cond:
            if self._state != STATE_IDLE:
                raise RuntimeError(
                    f"agent {self.agent_id} 当前状态为 {self._state}，不能进入 active")
            self._state = STATE_RUNNING
            self._cond.notify_all()
        try:
            yield self
        finally:
            with self._cond:
                if self._state == STATE_RUNNING:
                    self._state = STATE_IDLE
                    self._completed = True
                    self._cond.notify_all()

    @property
    def last_error(self) -> BaseException | None:
        with self._lock:
            return self._error

    @property
    def last_result(self) -> Any:
        with self._lock:
            return self._result

    def start(self, fn: Callable[["AgentHandle"], T], *,
              name: str | None = None) -> "AgentHandle":
        """在后台线程启动一次工作；同一 agent 不能并发执行多个 turn。"""
        runtime = self._runtime
        if runtime is not None:
            return runtime._start_handle(self, fn, name=name)
        return self._start_direct(fn, name=name)

    def _start_direct(self, fn: Callable[["AgentHandle"], T], *,
                      name: str | None = None) -> "AgentHandle":
        """实际创建 worker 线程；并发槽位由所属 runtime 在调用前后管理。"""
        with self._lock:
            if self._state == STATE_RUNNING:
                raise RuntimeError(f"agent {self.agent_id} 正在运行，不能重复 start")
            if self._state == STATE_STOPPED:
                raise RuntimeError(f"agent {self.agent_id} 已停止，不能 start")
            self._state = STATE_RUNNING
            self._result = None
            self._error = None
            self._completed = False
            self._cancel_event = threading.Event()
            thread = threading.Thread(
                target=self._worker,
                args=(fn, self._cancel_event),
                name=name or f"agent-{self.agent_id}",
                daemon=True,
            )
            self._thread = thread
            thread.start()
        return self

    def _worker(self, fn: Callable[["AgentHandle"], T],
                cancel_event: threading.Event) -> None:
        try:
            result = fn(self)
        except BaseException as exc:  # noqa: BLE001 - 交给 wait() 按原异常抛出
            with self._cond:
                self._error = exc
                self._result = None
                # 如果期间已被 stop()/dispose() 标成 stopped，保留停止状态。
                if self._state != STATE_STOPPED:
                    self._state = STATE_IDLE
                self._completed = True
                self._cond.notify_all()
        else:
            with self._cond:
                self._result = result
                self._error = None
                # 如果期间被 stop()/dispose() 标成 stopped，保留停止状态。
                if self._state != STATE_STOPPED:
                    self._state = STATE_IDLE
                self._completed = True
                self._cond.notify_all()
                _ = cancel_event  # 事件对象由调用方持有，worker 不修改状态

    def _wait_done(self, timeout: float | None = None) -> None:
        with self._cond:
            if self._state == STATE_RUNNING:
                finished = self._cond.wait_for(
                    lambda: self._state != STATE_RUNNING, timeout=timeout)
                if not finished:
                    raise TimeoutError(f"等待 agent {self.agent_id} 完成超时")
            thread = self._thread
        # worker 在 notify 前已经写好 result/error/state；再 join 一下确保线程退出。
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)

    def wait(self, timeout: float | None = None) -> T | None:
        """等待当前工作结束，返回结果；worker 异常会原样重新抛出。"""
        self._wait_done(timeout=timeout)
        with self._lock:
            error = self._error
            result = self._result
        if error is not None:
            raise error
        return result

    def interrupt(self) -> bool:
        """请求取消当前工作；返回是否确实有正在运行的任务。"""
        with self._lock:
            if self._state != STATE_RUNNING:
                return False
            self._cancel_event.set()
            return True

    def stop(self, *, wait: bool = True, timeout: float | None = None) -> None:
        """停止 agent；运行中需先等待（或调用 interrupt 协作式退出）。"""
        with self._lock:
            running = self._state == STATE_RUNNING
            if running and not wait:
                raise RuntimeError(f"agent {self.agent_id} 仍在运行，无法立即 stop")
            self._cancel_event.set()
        if running:
            self._wait_done(timeout=timeout)
        with self._cond:
            self._state = STATE_STOPPED
            self._cond.notify_all()


class AgentRuntime:
    """进程内 agent 注册表与父子树。

    默认允许根 agent + 一层子 agent（``max_depth=1``）；``spawn()`` 负责派生
    子 agent 和独立 session，``start()``/``AgentHandle.start()`` 统一受
    ``max_concurrent`` 并发槽位限制。身份段由 TurnRunner 拼入稳定 system
    消息，不写入逐事件模型历史。
    """

    def __init__(self, *, max_agents: int = 8, max_depth: int = 1,
                 max_children: int | None = None,
                 max_concurrent: int | None = None):
        if not isinstance(max_agents, int) or isinstance(max_agents, bool) or max_agents < 1:
            raise ValueError("max_agents 必须是 >= 1 的整数")
        if not isinstance(max_depth, int) or isinstance(max_depth, bool) or max_depth < 0:
            raise ValueError("max_depth 必须是非负整数")
        if (max_children is not None
                and (not isinstance(max_children, int) or isinstance(max_children, bool)
                     or max_children < 1)):
            raise ValueError("max_children 必须为 >= 1 的整数或 None")
        if (max_concurrent is not None
                and (not isinstance(max_concurrent, int) or isinstance(max_concurrent, bool)
                     or max_concurrent < 1)):
            raise ValueError("max_concurrent 必须为 >= 1 的整数或 None")
        self.max_agents = max_agents
        self.max_depth = max_depth
        self.max_children = max_children
        # None 表示把并发上界等同于注册上界；仍显式限制同时运行的 worker 数。
        self.max_concurrent = max_agents if max_concurrent is None else max_concurrent
        self._lock = threading.RLock()
        self._agents: dict[str, AgentHandle] = {}
        self._running_count = 0
        self._shared_dependencies: dict[str, Any] = {}

    def configure_dependencies(
        self,
        *,
        mcp: Any = _UNSET,
        tool_pipeline: Any = _UNSET,
        tool_scope: Any = _UNSET,
        run_config: Any = _UNSET,
        model_settings: Any = _UNSET,
        prompt_spec: Any = _UNSET,
        approve: Any = _UNSET,
        ask_handler: Any = _UNSET,
    ) -> "AgentRuntime":
        """配置子 agent 继承的共享运行时依赖。

        显式传给 ``start_turn()`` 的参数优先；没有显式传入时使用这里的值。
        子 agent 的 approve 始终被覆盖为拒绝，不接受这里的配置。
        jobs 不属于共享依赖：每个 agent 始终使用自己 Session 的 jobs。
        """
        values = {
            "mcp": mcp,
            "tool_pipeline": tool_pipeline,
            "tool_scope": tool_scope,
            "run_config": run_config,
            "model_settings": model_settings,
            "prompt_spec": prompt_spec,
            "approve": approve,
            "ask_handler": ask_handler,
        }
        with self._lock:
            for key, value in values.items():
                if value is not _UNSET:
                    self._shared_dependencies[key] = value
        return self

    def _shared_dependencies_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._shared_dependencies)

    def __len__(self) -> int:
        with self._lock:
            return len(self._agents)

    def __contains__(self, agent_id: object) -> bool:
        with self._lock:
            return agent_id in self._agents

    @property
    def running_count(self) -> int:
        """当前通过 ``start()`` 正在运行的 agent worker 数量。"""
        with self._lock:
            return self._running_count

    def get(self, agent_id: str) -> AgentHandle | None:
        with self._lock:
            return self._agents.get(str(agent_id))

    def require(self, agent_id: str) -> AgentHandle:
        handle = self.get(agent_id)
        if handle is None:
            raise KeyError(f"未知 agent: {agent_id}")
        return handle

    def list(self) -> list[AgentHandle]:
        with self._lock:
            return list(self._agents.values())

    def roots(self) -> list[AgentHandle]:
        with self._lock:
            return [h for h in self._agents.values()
                    if h.descriptor.is_root]

    def children(self, parent_id: str) -> list[AgentHandle]:
        with self._lock:
            return [h for h in self._agents.values()
                    if h.descriptor.parent_id == parent_id]

    def tree(self, root_id: str | None = None) -> dict | list[dict]:
        """返回一个 root 的嵌套树（节点是只读摘要，不含 Session 对象）。"""
        with self._lock:
            def node(handle: AgentHandle) -> dict:
                return {
                    "agent_id": handle.agent_id,
                    "name": handle.name,
                    "session_id": handle.descriptor.session_id,
                    "parent_id": handle.descriptor.parent_id,
                    "root_id": handle.descriptor.root_id,
                    "depth": handle.descriptor.depth,
                    "state": handle.state,
                    "children": [node(child) for child in self._children_locked(handle.agent_id)],
                }

            if root_id is not None:
                handle = self._agents.get(str(root_id))
                if handle is None:
                    raise KeyError(f"未知 agent: {root_id}")
                return node(handle)
            return [node(root) for root in self._agents.values()
                    if root.descriptor.is_root]

    def _children_locked(self, parent_id: str) -> list[AgentHandle]:
        return [h for h in self._agents.values()
                if h.descriptor.parent_id == parent_id]

    def _ancestor_ids_locked(self, agent_id: str | None) -> set[str]:
        """新 agent 的父链；容量回收时绝不能回收这些节点。"""
        protected: set[str] = set()
        current = agent_id
        while current:
            protected.add(current)
            handle = self._agents.get(current)
            if handle is None:
                break
            current = handle.descriptor.parent_id
        return protected

    def create_root(self, *, session: Session | None = None,
                    log: RunLog | None = None,
                    descriptor: AgentDescriptor | None = None,
                    inbox: AgentInbox | None = None) -> AgentHandle:
        """创建一个根 agent 并注册。

        传 ``session`` 时复用该 session（要求身份一致）；传 ``log`` 时在其上打开/
        创建 session 并恢复已有身份；都不传时创建内存 session 和随机根身份。
        """
        from ...session.session import Session

        if session is not None:
            if descriptor is not None:
                self._check_session_identity(session, descriptor)
            return self.register(session.agent if descriptor is None else descriptor,
                                 session=session, inbox=inbox,
                                 allow_existing_identity=True)
        if log is not None:
            session = Session(log=log, agent=descriptor)
            return self.register(session.agent, session=session, inbox=inbox,
                                 allow_existing_identity=True)
        desc = descriptor or AgentDescriptor.root()
        session = Session(agent=desc)
        return self.register(session.agent, session=session, inbox=inbox,
                             allow_existing_identity=True)

    def register(self, descriptor: AgentDescriptor, *,
                 session: Session | None = None,
                 inbox: AgentInbox | None = None,
                 allow_existing_identity: bool = False) -> AgentHandle:
        """注册一个 agent；子 agent 必须已有已注册的父 agent。"""
        if not isinstance(descriptor, AgentDescriptor):
            raise TypeError("descriptor 必须是 AgentDescriptor")
        if session is None:
            from ...session.session import Session

            session = Session(agent=descriptor)
        else:
            if not allow_existing_identity:
                self._check_session_identity(session, descriptor)
            elif session.agent.agent_id != descriptor.agent_id:
                raise ValueError("session 身份与 descriptor 不一致")
        with self._lock:
            if descriptor.agent_id in self._agents:
                raise ValueError(f"agent 已注册: {descriptor.agent_id}")
            if descriptor.depth > self.max_depth:
                raise RuntimeError(
                    f"agent depth={descriptor.depth} 超过上限 {self.max_depth}")
            parent_id = descriptor.parent_id
            if not descriptor.is_root:
                parent = self._agents.get(descriptor.parent_id or "")
                if parent is None:
                    raise ValueError(f"父 agent 未注册: {descriptor.parent_id}")
                if parent.state == STATE_STOPPED:
                    raise RuntimeError(
                        f"父 agent {parent.agent_id} 已停止，不能注册子 agent")
                if parent.descriptor.root_id != descriptor.root_id:
                    raise ValueError(
                        f"子 agent root_id={descriptor.root_id} 与父 root_id="
                        f"{parent.descriptor.root_id} 不一致")
            if len(self._agents) >= self.max_agents:
                raise RuntimeError(
                    f"agent 数量达到上限 {self.max_agents}；请先显式释放 "
                    "dispose() 一个 agent")
            if (not descriptor.is_root and self.max_children is not None
                    and len(self._children_locked(parent_id or "")) >= self.max_children):
                raise RuntimeError(
                    f"父 agent {parent_id} 的子 agent 数量达到上限 "
                    f"{self.max_children}；请先显式释放 dispose() 一个子 agent")
            # 同一个 Session 不能挂到两个 agent 上。
            for existing in self._agents.values():
                if existing.session is session:
                    raise ValueError(f"session 已归属 agent {existing.agent_id}")
            handle = AgentHandle(descriptor, session, inbox=inbox)
            handle._runtime = self
            self._agents[descriptor.agent_id] = handle
            return handle

    def spawn(self, parent: str | AgentHandle | AgentDescriptor,
              descriptor: AgentDescriptor | None = None, *,
              name: str | None = None,
              agent_id: str | None = None,
              session_id: str | None = None,
              session: Session | None = None,
              log: RunLog | None = None,
              log_dir: Path | str | None = None,
              inbox: AgentInbox | None = None,
              model=None, prompt=None, tool_scope=None, policy=None,
              output_schema=None, preset=None,
              validators=None) -> AgentHandle:
        """从已注册的父 agent 派生一个子 agent，并分配独立 session。

        ``parent`` 可以是父 agent 的 id、``AgentHandle`` 或 ``AgentDescriptor``。
        不传 ``descriptor`` 时用 ``AgentDescriptor.child(parent, ...)`` 生成；
        传 ``descriptor`` 时必须与父身份严格匹配（parent_id/root_id/depth）。

         session 选择优先级：
          * ``session=``：复用调用方提供的独立 session（身份必须与子 descriptor 一致）；
          * ``log=``：在调用方提供的 RunLog 上打开子 session（header 身份必须一致）；
          * ``log_dir=``：在 ``<log_dir>/sessions/`` 下创建新的子会话日志；
          * 都不传但父 session 已持久化：从父日志推导日志根并创建新的子会话日志；
          * 都不传且父 session 在内存中：创建独立内存 session，并分配新的 session_id。

        子 agent 必须已注册父 agent，受 ``max_agents``/``max_depth``/
        ``max_children`` 限制；容量不足时直接报错，不会静默回收已有 agent，
        需调用方显式 ``dispose()`` 释放。实际并发 worker 数由 ``start()`` 按
        ``max_concurrent`` 限制。
        """
        builder_values = (name, agent_id, session_id, model, prompt,
                          tool_scope, policy, output_schema, preset,
                          validators)
        _validate_spawn_arguments(
            descriptor, name=name, agent_id=agent_id, session_id=session_id,
            session=session, log=log, log_dir=log_dir, model=model,
            prompt=prompt, tool_scope=tool_scope, policy=policy,
            output_schema=output_schema, preset=preset,
            validators=validators)
        with self._lock:
            parent_handle = self._require_parent_locked(parent, "spawn")
            parent_desc = parent_handle.descriptor
            parent_id = parent_handle.agent_id
            parent_session_path = parent_handle.session.path
            if session is not None:
                self._check_spawn_session_locked(parent_handle, session)
            child_desc = self._resolve_spawn_descriptor(
                parent_desc, descriptor,
                session=session,
                has_builder_args=_has_any_value(*builder_values),
                name=name, agent_id=agent_id, session_id=session_id,
                model=model, prompt=prompt, tool_scope=tool_scope,
                policy=policy, output_schema=output_schema,
                preset=preset,
                validators=validators)
            # 先在锁内做完轻量校验，避免拒绝时创建 session/日志文件。
            if child_desc.agent_id in self._agents:
                raise ValueError(f"agent 已注册: {child_desc.agent_id}")
            if child_desc.depth > self.max_depth:
                raise RuntimeError(
                    f"agent depth={child_desc.depth} 超过上限 {self.max_depth}")
            if len(self._agents) >= self.max_agents:
                raise RuntimeError(
                    f"agent 数量达到上限 {self.max_agents}；请先显式释放 "
                    "dispose() 一个 agent")
            if (self.max_children is not None
                    and len(self._children_locked(parent_id)) >= self.max_children):
                raise RuntimeError(
                    f"父 agent {parent_id} 的子 agent 数量达到上限 "
                    f"{self.max_children}；请先显式释放 dispose() 一个子 agent")
        session, child_desc, owned_session = self._create_child_session(
            child_desc, session=session, log=log, log_dir=log_dir,
            parent_session_path=parent_session_path)
        canonical = self._merge_child_config(session, child_desc)
        self._check_child_descriptor(parent_desc, canonical)
        try:
            return self.register(canonical, session=session, inbox=inbox)
        except BaseException:
            if owned_session:
                session.close()
            raise

    def _require_parent_locked(
            self, parent: str | AgentHandle | AgentDescriptor,
            action: str) -> AgentHandle:
        parent_id = self._parent_id(parent)
        handle = self._agents.get(parent_id)
        if handle is None:
            raise KeyError(f"未知父 agent: {parent_id}")
        if handle.state == STATE_STOPPED:
            raise RuntimeError(f"父 agent {parent_id} 已停止，不能 {action}")
        return handle

    def _check_spawn_session_locked(
            self, parent: AgentHandle, session: Session) -> None:
        if session is parent.session:
            raise ValueError("子 agent 必须使用与父 agent 不同的独立 session")
        for existing in self._agents.values():
            if existing.session is session:
                raise ValueError(f"session 已归属 agent {existing.agent_id}")

    def _resolve_spawn_descriptor(
            self, parent_desc: AgentDescriptor,
            descriptor: AgentDescriptor | None, *,
            session: Session | None, has_builder_args: bool,
            name, agent_id, session_id, model, prompt, tool_scope,
            policy, output_schema, preset,
            validators=None) -> AgentDescriptor:
        if descriptor is None and session is not None and not has_builder_args:
            self._check_child_descriptor(parent_desc, session.agent)
            return session.agent
        if descriptor is None:
            if preset is not None:
                from .presets import resolve_preset

                resolved = resolve_preset(parent_desc, preset, policy=policy)
                if tool_scope is not None and resolved.tool_scope is not None:
                    parent_mode = resolved.tool_scope.permission_mode
                    child_mode = tool_scope.permission_mode
                    if (_MODE_RANK.get(child_mode, 999)
                            > _MODE_RANK.get(parent_mode, 999)):
                        raise ValueError(
                            f"子 agent 工具权限 {child_mode} 不能宽于 preset 的 "
                            f"{parent_mode}")
                    parent_allowed = resolved.tool_scope.allowed_names
                    if parent_allowed is not None:
                        child_allowed = tool_scope.allowed_names
                        if child_allowed is None:
                            raise ValueError("子 agent 工具白名单不能宽于 preset")
                        extra = child_allowed - parent_allowed
                        if extra:
                            raise ValueError(
                                "子 agent 工具白名单超出 preset："
                                + ", ".join(sorted(extra)))
                model = model if model is not None else resolved.model
                prompt = prompt if prompt is not None else resolved.prompt
                tool_scope = (tool_scope if tool_scope is not None
                              else resolved.tool_scope)
                output_schema = (output_schema if output_schema is not None
                                 else resolved.output_schema)
                if validators is None:
                    validators = resolved.validators
                if (policy is None and parent_desc.policy is not None
                        and resolved.tool_scope is not None):
                    scope_mode = resolved.tool_scope.permission_mode
                    if (_MODE_RANK.get(scope_mode, 999)
                            < _policy_mode_rank(parent_desc.policy)):
                        policy = dataclasses.replace(
                            parent_desc.policy, mode=scope_mode, deadline=None)
            return AgentDescriptor.child(
                parent_desc, name=name or "worker", agent_id=agent_id,
                session_id=session_id, model=model, prompt=prompt,
                tool_scope=tool_scope, policy=policy,
                output_schema=output_schema, preset=preset,
                validators=validators)
        self._check_child_descriptor(parent_desc, descriptor)
        return descriptor

    def _create_child_session(
            self, child_desc: AgentDescriptor, *,
            session: Session | None, log: RunLog | None,
            log_dir: Path | str | None,
            parent_session_path: Path | None
            ) -> tuple[Session, AgentDescriptor, bool]:
        if session is not None:
            self._check_session_identity(session, child_desc)
            return session, child_desc, False
        from ...session import runlog as runlog_mod
        from ...session import session as session_mod

        if log is not None:
            return session_mod.Session(log=log, agent=child_desc), child_desc, False
        if log_dir is None and parent_session_path is not None:
            log_dir = (runlog_mod.log_dir_of_session(parent_session_path)
                       or Path(parent_session_path).parent)
        if log_dir is not None:
            created_log = runlog_mod.RunLog.create(
                log_dir, session_id=child_desc.session_id, agent=child_desc)
            try:
                return session_mod.Session(log=created_log), child_desc, True
            except BaseException:
                created_log.close()
                raise
        if child_desc.session_id is None:
            child_desc = child_desc.with_session(runlog_mod.new_session_id())
        return session_mod.Session(agent=child_desc), child_desc, True

    def _merge_child_config(
            self, session: Session, child_desc: AgentDescriptor
            ) -> AgentDescriptor:
        canonical = session.agent
        if canonical.identity() != child_desc.identity():
            return canonical
        canonical = dataclasses.replace(
            canonical,
            model=child_desc.model if child_desc.model is not None else canonical.model,
            prompt=(child_desc.prompt if child_desc.prompt is not None
                    else canonical.prompt),
            tool_scope=(child_desc.tool_scope if child_desc.tool_scope is not None
                        else canonical.tool_scope),
            policy=child_desc.policy if child_desc.policy is not None else canonical.policy,
            output_schema=(child_desc.output_schema
                           if child_desc.output_schema is not None
                           else canonical.output_schema),
            validators=(child_desc.validators
                        if child_desc.validators is not None
                        else canonical.validators),
            preset=child_desc.preset if child_desc.preset is not None else canonical.preset,
        )
        session.agent = canonical
        return canonical

    # 供调用方按语义选择的别名；当前只有进程内 spawn。
    create_child = spawn

    def resume(self, path: "RunLog | Path | str | None" = None, *,
               session_id: str | None = None,
               agent_id: str | None = None,
               parent: str | AgentHandle | AgentDescriptor | None = None,
               inbox: AgentInbox | None = None,
               model=None, prompt=None, tool_scope=None, policy=None,
               output_schema=None, preset=None,
               validators=None) -> AgentHandle:
        """冷恢复一个已持久化的 agent 会话并重新注册。

        可以传 ``path``（会话文件或 RunLog），也可以传 ``session_id``/``agent_id``
        由父 agent 的日志目录里定位；三者必须恰好提供一个。恢复根 agent 时
        ``parent`` 必须为空，恢复子 agent 时必须提供已注册的父 agent。

        恢复前会补齐未闭合 turn（``repair_open_turn``）并做事件校验；子 agent
        的身份链、root/depth、policy 与工具范围不宽于父都会重新校验。配置字段
        （preset/model/prompt/tool_scope/policy/output_schema）会从日志 header
        恢复，缺失时回退继承父的配置；api_key 不落盘，恢复后从父 agent 或当前
        环境补齐。日志在恢复成功后才会追加收口事件，校验或注册失败不会污染原文件。
        """
        if sum(value is not None for value in (path, session_id, agent_id)) != 1:
            raise ValueError("path、session_id、agent_id 必须恰好提供一个")
        parent_handle = self._resolve_resume_parent(parent)
        opened_own = False
        log = None
        try:
            log, opened_own = self._open_resume_log(
                path, session_id=session_id, agent_id=agent_id,
                parent_handle=parent_handle)
            session, events, recovered = self._load_resumed_session(log)
            base = session.agent
            if parent_handle is None:
                canonical = self._build_resumed_root_descriptor(
                    base, events, policy=policy, model=model,
                    prompt=prompt, tool_scope=tool_scope,
                    output_schema=output_schema, preset=preset,
                    validators=validators)
            else:
                canonical = self._build_resumed_child_descriptor(
                    base, events, parent_handle,
                     policy=policy, model=model, prompt=prompt,
                     tool_scope=tool_scope, output_schema=output_schema,
                     preset=preset,
                     validators=validators)
            canonical = self._with_api_key_fallback(canonical, parent_handle)
            session.agent = canonical
            session.log.agent_id = canonical.agent_id
            handle = self.register(canonical, session=session, inbox=inbox)
            if recovered:
                log.append_many(recovered)
            return handle
        except BaseException:
            if opened_own and log is not None:
                try:
                    log.close()
                except BaseException:
                    pass
            raise

    def _resolve_resume_parent(
            self, parent: str | AgentHandle | AgentDescriptor | None
            ) -> AgentHandle | None:
        if parent is None:
            return None
        parent_id = self._parent_id(parent)
        with self._lock:
            parent_handle = self._agents.get(parent_id)
        if parent_handle is None:
            raise KeyError(f"未知父 agent: {parent_id}")
        if parent_handle.state == STATE_STOPPED:
            raise RuntimeError(f"父 agent {parent_id} 已停止，不能恢复子 agent")
        return parent_handle

    def _open_resume_log(
            self, path: "RunLog | Path | str | None", *,
            session_id: str | None, agent_id: str | None,
            parent_handle: AgentHandle | None) -> tuple[RunLog, bool]:
        from ...session import runlog as runlog_mod

        if isinstance(path, runlog_mod.RunLog):
            return path, False
        if path is None:
            identifier = session_id if session_id is not None else agent_id
            if parent_handle is None:
                raise ValueError(
                    "按 session_id/agent_id 恢复时必须提供已注册的 parent")
            parent_path = parent_handle.session.path
            log_dir = (runlog_mod.log_dir_of_session(parent_path)
                       if parent_path else None)
            if log_dir is None:
                raise ValueError("父 agent 没有持久化日志，无法按标识定位子会话")
            found = runlog_mod.find_session(log_dir, identifier or "")
            if found is None:
                raise FileNotFoundError(
                    f"在 {log_dir} 下找不到会话：{identifier}")
            path = found
        return runlog_mod.RunLog.open(Path(path)), True

    def _load_resumed_session(
            self, log: RunLog
            ) -> tuple[Session, list[dict], list[dict]]:
        from ...session import session as session_mod

        file_path = log.path
        events = (session_mod.load(file_path) if file_path is not None
                  else list(log.records))
        recovered = session_mod.repair_open_turn(events)
        candidate_events = events + recovered
        if candidate_events:
            errors = [issue for issue in session_mod.validate_events(candidate_events)
                      if issue.get("severity") == "error"]
            if errors:
                detail = "；".join(
                    f"{issue.get('turn_id') or 'session'}: {issue.get('msg')}"
                    for issue in errors[:5])
                raise ValueError(f"会话日志校验失败：{detail}")
        turns = session_mod.group_turns(candidate_events)
        start_turn = max(
            (int(turn.get("turn") or 0) for turn in turns
             if isinstance(turn.get("turn"), int)), default=0)
        session = session_mod.Session(log=log, start_turn=start_turn)
        session.seed_history(events)
        return session, events, recovered

    def _build_resumed_root_descriptor(
            self, base: AgentDescriptor, events: list[dict], *,
            policy=None, model=None, prompt=None,
            tool_scope=None, output_schema=None,
            preset=None, validators=None) -> AgentDescriptor:
        from ...session import session as session_mod

        if not base.is_root:
            raise ValueError(
                f"会话 {base.session_id or base.agent_id} 属于子 agent，"
                "恢复时必须提供已注册的 parent")
        final_policy = policy if policy is not None else base.policy
        if final_policy is None:
            final_policy = policy_mod.build_policy(
                session_mod.effective_mode(events))
        return _descriptor_with_overrides(
            base, model=model, prompt=prompt, tool_scope=tool_scope,
            policy=final_policy, output_schema=output_schema,
            preset=preset, validators=validators)

    def _build_resumed_child_descriptor(
            self, base: AgentDescriptor, events: list[dict],
            parent_handle: AgentHandle, *,
            policy=None, model=None, prompt=None, tool_scope=None,
            output_schema=None, preset=None,
            validators=None) -> AgentDescriptor:
        if base.is_root:
            raise ValueError(f"根 agent 不能指定 parent: {base.agent_id}")
        parent_desc = parent_handle.descriptor
        self._check_child_descriptor(parent_desc, base)
        final_policy = policy if policy is not None else base.policy
        if (final_policy is not None and parent_desc.policy is not None
                and final_policy == parent_desc.policy):
            final_policy = parent_desc.policy
        if final_policy is None:
            final_policy = self._inherit_child_policy(
                base, events, parent_desc)
        resolved_model = (model if model is not None else
                          (base.model if base.model is not None
                           else parent_desc.model))
        resolved_prompt = (prompt if prompt is not None else
                           (base.prompt if base.prompt is not None
                            else parent_desc.prompt))
        inherited_scope = (base.tool_scope if base.tool_scope is not None
                           else parent_desc.tool_scope)
        if (base.tool_scope is not None and parent_desc.tool_scope is not None
                and base.tool_scope == parent_desc.tool_scope):
            inherited_scope = parent_desc.tool_scope
        resolved_scope = (tool_scope if tool_scope is not None
                          else inherited_scope)
        resolved_preset = (preset if preset is not None else
                           (base.preset if base.preset is not None
                            else parent_desc.preset))
        if validators is not None:
            resolved_validators = validators
        elif base.validators is not None:
            resolved_validators = base.validators
        else:
            resolved_validators = parent_desc.validators
        canonical = _descriptor_with_overrides(
            base, model=resolved_model, prompt=resolved_prompt,
            tool_scope=resolved_scope, policy=final_policy,
            output_schema=output_schema,
            preset=resolved_preset,
            validators=resolved_validators)
        self._check_child_descriptor(parent_desc, canonical)
        return canonical

    def _inherit_child_policy(
            self, base: AgentDescriptor, events: list[dict],
            parent_desc: AgentDescriptor):
        from ...session import session as session_mod

        if parent_desc.policy is not None:
            parent_policy = parent_desc.policy
            child_mode = session_mod.effective_mode(
                events, default=parent_policy.mode)
            if (_MODE_RANK.get(child_mode, 999)
                    < _policy_mode_rank(parent_policy)):
                return parent_policy.with_mode(child_mode)
            return parent_policy
        return policy_mod.build_policy(session_mod.effective_mode(events))

    def _with_api_key_fallback(
            self, canonical: AgentDescriptor,
            parent_handle: AgentHandle | None) -> AgentDescriptor:
        if canonical.model is None or canonical.model.api_key:
            return canonical
        fallback_key = ""
        if (parent_handle is not None
                and parent_handle.descriptor.model is not None):
            fallback_key = parent_handle.descriptor.model.api_key
        if not fallback_key:
            from ...config import settings as settings_mod

            fallback_key = settings_mod.ModelSettings.from_env().api_key
        if not fallback_key:
            return canonical
        return dataclasses.replace(
            canonical,
            model=dataclasses.replace(canonical.model, api_key=fallback_key),
        )

    def resume_persisted_child(
            self, parent: str | AgentHandle | AgentDescriptor,
            identifier: str) -> AgentHandle | None:
        """按标识查找并冷恢复 parent 持久化日志下的直接子 agent。

        只匹配 ``parent_id == parent.agent_id`` 的会话，避免恢复无关 agent；
        如果同名子 agent 多于一个，抛 ValueError 要求调用方改用 agent_id。
        """
        parent_id = self._parent_id(parent)
        with self._lock:
            parent_handle = self._agents.get(parent_id)
        if parent_handle is None:
            return None
        parent_path = parent_handle.session.path
        if parent_path is None:
            return None
        from ...session.runlog import (
            _read_header_record, list_sessions, log_dir_of_session,
        )

        log_dir = log_dir_of_session(parent_path) or Path(parent_path).parent
        target = str(identifier or "").strip()
        if not target:
            return None
        matches: list[Path] = []
        for path in reversed(list_sessions(log_dir)):
            try:
                header = _read_header_record(path)
            except OSError:
                continue
            if not isinstance(header, dict) or header.get("parent_id") != parent_id:
                continue
            if (header.get("agent_id") == target
                    or header.get("session_id") == target
                    or header.get("name") == target
                    or path.stem == target):
                matches.append(path)
        if not matches:
            return None
        if len(matches) > 1:
            ids = ", ".join(str(_read_header_record(p).get("agent_id") or p.stem)
                            for p in matches)
            raise ValueError(
                f"存在多个名为 {target!r} 的子 agent，请改用 agent_id（{ids}）")
        return self.resume(matches[0], parent=parent_handle)

    @staticmethod
    def _parent_id(parent: str | AgentHandle | AgentDescriptor) -> str:
        if isinstance(parent, AgentHandle):
            return parent.agent_id
        if isinstance(parent, AgentDescriptor):
            return parent.agent_id
        if isinstance(parent, str) and parent.strip():
            return parent
        raise TypeError("parent 必须是 agent_id、AgentHandle 或 AgentDescriptor")

    @staticmethod
    def _check_child_descriptor(parent: AgentDescriptor,
                                child: AgentDescriptor) -> None:
        if not isinstance(child, AgentDescriptor):
            raise TypeError("descriptor 必须是 AgentDescriptor")
        if child.is_root:
            raise ValueError("子 agent 的 parent_id 不能为空")
        if child.parent_id != parent.agent_id:
            raise ValueError(
                f"子 agent parent_id={child.parent_id!r} 与父 agent_id="
                f"{parent.agent_id!r} 不一致")
        if child.root_id != parent.root_id:
            raise ValueError(
                f"子 agent root_id={child.root_id!r} 与父 root_id="
                f"{parent.root_id!r} 不一致")
        if child.depth != parent.depth + 1:
            raise ValueError(
                f"子 agent depth={child.depth} 必须等于父 depth+1 ({parent.depth + 1})")
        if parent.policy is not None and child.policy is not None:
            parent_rank = _policy_mode_rank(parent.policy)
            child_rank = _policy_mode_rank(child.policy)
            if parent_rank >= 0 and child_rank >= 0 and child_rank > parent_rank:
                raise ValueError(
                    f"子 agent 权限 {getattr(child.policy, 'mode', '?')} "
                    f"不能宽于父 agent {getattr(parent.policy, 'mode', '?')}")
        if parent.tool_scope is not None and child.tool_scope is not None:
            parent_scope = parent.tool_scope
            child_scope = child.tool_scope
            parent_mode = getattr(parent_scope, "permission_mode", None)
            child_mode = getattr(child_scope, "permission_mode", None)
            if (parent_mode is not None and child_mode is not None
                    and _MODE_RANK.get(child_mode, 999)
                    > _MODE_RANK.get(parent_mode, 999)):
                raise ValueError(
                    f"子 agent 工具权限 {child_mode} "
                    f"不能宽于父 agent {parent_mode}")
            parent_allowed = getattr(parent_scope, "allowed_names", None)
            if parent_allowed is not None:
                child_allowed = getattr(child_scope, "allowed_names", None)
                if child_allowed is None:
                    raise ValueError("子 agent 的工具白名单不能宽于父 agent")
                extra = child_allowed - parent_allowed
                if extra:
                    raise ValueError(
                        "子 agent 的工具白名单超出父 agent："
                        + ", ".join(sorted(extra)))

    def start(self, agent_id: str, fn: Callable[[AgentHandle], T], *,
              name: str | None = None) -> AgentHandle:
        """在指定 agent 的 worker 线程启动一次工作（受并发槽位限制）。"""
        return self.require(agent_id).start(fn, name=name)

    def start_turn(self, agent_id: str | AgentHandle, task: str, *,
                   verbose: bool = False,
                   notify_parent: bool = True,
                   max_steps: int | None = None,
                   max_seconds: float | None = None,
                   checkpoint_fraction: float | None = None,
                   checkpoint_artifact: str | None = None,
                   mcp=None,
                   jobs=None,
                   policy=None,
                   model_settings=None,
                   prompt_spec=None,
                   run_config=None,
                   approve=None,
                   ask_handler=None,
                   tool_pipeline=None) -> AgentHandle:
        """在指定 agent 的 worker 线程里执行一个真实 turn。

        使用该 agent 自己的 ``Session`` 和 ``AgentInbox``；默认从 descriptor
        继承 ``policy``/``model``/``prompt``/``tool_scope``。返回 ``AgentHandle``，
        最终回答通过 ``handle.wait()`` 获取，异常会由 ``wait()`` 原样抛出。

        子 agent 完成或失败时，若 ``notify_parent=True``，把结果作为
        ``InboxMessage`` 投递到父 agent 的 inbox：父 agent 正在运行时以
        ``steer`` 在 step 边界注入，空闲时以 ``notice`` 进入下一轮队列。
        投递本身不阻塞 worker 的返回值，也不影响子 agent 的异常传播。
        """
        handle = self._resolve_turn_handle(agent_id)
        self._validate_turn_task(task)
        desc = handle.descriptor
        shared = self._shared_dependencies_snapshot()
        if not desc.is_root and policy is not None:
            self._check_child_policy_narrowing(desc, policy)
        config = self._resolve_turn_config(
            handle, shared, mcp=mcp, jobs=jobs, policy=policy,
            model_settings=model_settings, prompt_spec=prompt_spec,
            run_config=run_config, approve=approve,
            ask_handler=ask_handler, tool_pipeline=tool_pipeline)
        desc = self._sync_effective_turn_config(handle, desc, config)
        work = self._make_turn_work(
            handle, task, verbose=verbose, notify_parent=notify_parent,
            max_steps=max_steps, max_seconds=max_seconds,
            checkpoint_fraction=checkpoint_fraction,
            checkpoint_artifact=checkpoint_artifact,
            desc=desc, config=config)
        return handle.start(work, name=f"agent-turn-{handle.agent_id}")

    def _resolve_turn_handle(self, agent_id: str | AgentHandle) -> AgentHandle:
        if isinstance(agent_id, AgentHandle):
            if self._agents.get(agent_id.agent_id) is not agent_id:
                raise ValueError(f"agent {agent_id.agent_id} 不属于当前 runtime")
            return agent_id
        return self.require(str(agent_id))

    @staticmethod
    def _validate_turn_task(task: object) -> None:
        if not isinstance(task, str) or not task.strip():
            raise ValueError("task 必须是非空字符串")

    def _check_child_policy_narrowing(
            self, desc: AgentDescriptor, policy: Any) -> None:
        parent = self.get(desc.parent_id) if desc.parent_id else None
        baseline = desc.policy or (
            parent.descriptor.policy if parent is not None else None)
        if baseline is None:
            return
        baseline_rank = _policy_mode_rank(baseline)
        policy_rank = _policy_mode_rank(policy)
        if (baseline_rank >= 0 and policy_rank >= 0
                and policy_rank > baseline_rank):
            raise ValueError(
                f"子 agent 权限 {getattr(policy, 'mode', '?')} "
                f"不能宽于父 agent {getattr(baseline, 'mode', '?')}")

    def _resolve_turn_config(
            self, handle: AgentHandle, shared: dict[str, Any], *,
            mcp, jobs, policy, model_settings, prompt_spec,
            run_config, approve, ask_handler,
            tool_pipeline) -> _TurnConfig:
        desc = handle.descriptor
        effective_policy = policy if policy is not None else desc.policy
        effective_model = (
            model_settings if model_settings is not None else desc.model)
        if effective_model is None:
            effective_model = shared.get("model_settings")
        effective_prompt = (
            prompt_spec if prompt_spec is not None else desc.prompt)
        if effective_prompt is None:
            effective_prompt = shared.get("prompt_spec")
        effective_scope = desc.tool_scope
        if effective_scope is None:
            effective_scope = shared.get("tool_scope")
        effective_mcp = mcp if mcp is not None else shared.get("mcp")
        if jobs is not None:
            job_owner = str(getattr(jobs, "agent_id", "") or "")
            if job_owner and job_owner != desc.agent_id:
                raise ValueError(
                    f"jobs 属于 agent {job_owner}，不能注入 agent "
                    f"{desc.agent_id}")
            job_session = str(getattr(jobs, "session_id", "") or "")
            if (job_session and handle.session.session_id
                    and job_session != handle.session.session_id):
                raise ValueError(
                    f"jobs 属于 session {job_session}，不能注入 session "
                    f"{handle.session.session_id}")
            effective_jobs = jobs
        else:
            effective_jobs = handle.session.jobs
        effective_pipeline = (
            tool_pipeline if tool_pipeline is not None
            else shared.get("tool_pipeline"))
        effective_run_config = (
            run_config if run_config is not None
            else shared.get("run_config"))
        if desc.validators is not None:
            raw_validators = desc.validators
        elif effective_run_config is not None:
            raw_validators = getattr(effective_run_config, "validators", None)
        else:
            raw_validators = None
        effective_validators = validators_mod.normalize_validators(
            raw_validators, label="validators")
        effective_ask_handler = (
            ask_handler if ask_handler is not None
            else shared.get("ask_handler"))
        if not desc.is_root:
            effective_approve = _deny_child_approval
        else:
            effective_approve = (
                approve if approve is not None else shared.get("approve"))
        return _TurnConfig(
            policy=effective_policy,
            model=effective_model,
            prompt=effective_prompt,
            tool_scope=effective_scope,
            mcp=effective_mcp,
            jobs=effective_jobs,
            tool_pipeline=effective_pipeline,
            run_config=effective_run_config,
            approve=effective_approve,
            ask_handler=effective_ask_handler,
            validators=effective_validators,
        )

    def _sync_effective_turn_config(
            self, handle: AgentHandle, desc: AgentDescriptor,
            config: _TurnConfig) -> AgentDescriptor:
        """把本轮解析出的有效配置补进 descriptor/session，供继承与恢复。"""
        needs_update = (
            desc.model is None and config.model is not None
            or desc.prompt is None and config.prompt is not None
            or desc.tool_scope is None and config.tool_scope is not None
            or desc.policy is None and config.policy is not None
            or (desc.validators is None and config.validators is not None))
        if not needs_update:
            return desc
        handle.descriptor = dataclasses.replace(
            desc,
            model=desc.model if desc.model is not None else config.model,
            prompt=desc.prompt if desc.prompt is not None else config.prompt,
            tool_scope=(
                desc.tool_scope if desc.tool_scope is not None
                else config.tool_scope),
            policy=(
                desc.policy if desc.policy is not None else config.policy),
            validators=(
                desc.validators
                if desc.validators is not None
                else config.validators),
        )
        desc = handle.descriptor
        current = handle.session.agent
        if current.identity() == desc.identity():
            handle.session.agent = dataclasses.replace(
                current,
                model=(
                    current.model if current.model is not None
                    else desc.model),
                prompt=(
                    current.prompt if current.prompt is not None
                    else desc.prompt),
                tool_scope=(
                    current.tool_scope if current.tool_scope is not None
                    else desc.tool_scope),
                policy=(
                    current.policy if current.policy is not None
                    else desc.policy),
                validators=(
                    current.validators
                    if current.validators is not None
                    else desc.validators),
            )
        return desc

    def _make_turn_work(
            self, handle: AgentHandle, task: str, *,
            verbose: bool, notify_parent: bool,
            max_steps: int | None, max_seconds: float | None,
            checkpoint_fraction: float | None,
            checkpoint_artifact: str | None,
            desc: AgentDescriptor, config: _TurnConfig):
        from ...loop import entry as entry_mod

        def work(h: AgentHandle) -> str:
            event_start = len(h.session.events)
            started_at = time.monotonic()
            kwargs = self._build_turn_kwargs(
                h, verbose=verbose, max_steps=max_steps,
                max_seconds=max_seconds,
                checkpoint_fraction=checkpoint_fraction,
                checkpoint_artifact=checkpoint_artifact,
                desc=desc, config=config)
            try:
                answer = entry_mod.run_turn(task, **kwargs)
            except BaseException as exc:
                if notify_parent:
                    try:
                        self._notify_parent(
                            h, error=exc, event_start=event_start,
                            elapsed_s=time.monotonic() - started_at)
                    except BaseException:
                        pass
                raise
            else:
                if notify_parent:
                    try:
                        self._notify_parent(
                            h, answer=answer, event_start=event_start,
                            elapsed_s=time.monotonic() - started_at)
                    except BaseException:
                        pass
                return answer
            finally:
                # 本轮结束时仍未注入的 steer 留作下一轮消息，避免投递丢失。
                if h.inbox.has_steering:
                    h.inbox.requeue_steering()

        return work

    def _build_turn_kwargs(
            self, handle: AgentHandle, *,
            verbose: bool, max_steps: int | None,
            max_seconds: float | None,
            checkpoint_fraction: float | None,
            checkpoint_artifact: str | None,
            desc: AgentDescriptor,
            config: _TurnConfig) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "turn_session": handle.session,
            "inbox": handle.inbox,
            "verbose": verbose,
            "max_steps": max_steps,
            "max_seconds": max_seconds,
            "checkpoint_fraction": checkpoint_fraction,
            "checkpoint_artifact": checkpoint_artifact,
            "mcp": config.mcp,
            "jobs": config.jobs,
            "tool_scope": desc.tool_scope,
            "tool_pipeline": config.tool_pipeline,
            "run_config": config.run_config,
            "model_settings": config.model,
            "prompt_spec": config.prompt,
            "agents": self,
            "agent_id": handle.agent_id,
            "cancel_event": handle.cancel_event,
        }
        if config.policy is not None:
            kwargs["policy"] = config.policy
        if config.approve is not None:
            kwargs["approve"] = config.approve
        if config.ask_handler is not None:
            kwargs["ask_handler"] = config.ask_handler
        if desc.output_schema is not None:
            kwargs["output_schema"] = desc.output_schema
        if config.validators is not None:
            kwargs["validators"] = config.validators
        return kwargs

    def run_turn(self, agent_id: str | AgentHandle, task: str, **kwargs) -> str:
        """``start_turn`` 的阻塞便捷入口，等待并返回最终回答。"""
        handle = self.start_turn(agent_id, task, **kwargs)
        return handle.wait()  # type: ignore[return-value]

    @staticmethod
    def _turn_metrics(events: list[dict]) -> tuple[str | None, int, int, dict, float | None]:
        """从一轮事件计算 stop_reason/steps/steps_run/usage/elapsed_s。"""
        turn_events: list[dict] = []
        for index in range(len(events) - 1, -1, -1):
            if events[index].get("kind") == "turn/start":
                turn_events = events[index:]
                break
        end = None
        for event in reversed(turn_events):
            if event.get("kind") == "turn/end":
                end = event
                break
        step_starts = [event for event in turn_events
                       if event.get("kind") == "step/start"]
        steps = end.get("steps") if isinstance(end, dict) else None
        if not isinstance(steps, int) or isinstance(steps, bool):
            steps = max((event.get("step", 0) for event in step_starts
                         if isinstance(event.get("step", 0), int)), default=0)
        steps_run = end.get("steps_run") if isinstance(end, dict) else None
        if not isinstance(steps_run, int) or isinstance(steps_run, bool):
            steps_run = len(step_starts)
        usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        for event in turn_events:
            if event.get("kind") != "llm_response":
                continue
            item = event.get("usage")
            if not isinstance(item, dict):
                continue
            for key in usage:
                value = item.get(key, 0)
                if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    usage[key] += value
        stop_reason = end.get("reason") if isinstance(end, dict) else None
        elapsed = end.get("elapsed_s") if isinstance(end, dict) else None
        if not isinstance(elapsed, (int, float)) or isinstance(elapsed, bool):
            elapsed = None
        return (
            stop_reason if isinstance(stop_reason, str) and stop_reason else None,
            steps, steps_run, usage, float(elapsed) if elapsed is not None else None,
        )

    def _notify_parent(self, child: AgentHandle, *, answer=None,
                       error: BaseException | None = None,
                       event_start: int | None = None,
                       elapsed_s: float | None = None) -> InboxMessage | None:
        parent_id = child.descriptor.parent_id
        if not parent_id:
            return None
        parent = self.get(parent_id)
        if parent is None or parent.state == STATE_STOPPED:
            return None
        from ...loop.helpers import TurnCancelled

        cancelled = isinstance(error, TurnCancelled)
        if error is not None:
            if cancelled:
                status = "cancelled"
                text = f"子 agent {child.name}（{child.agent_id}）已被中断。"
            else:
                status = "failed"
                text = (f"子 agent {child.name}（{child.agent_id}）执行失败："
                        f"{type(error).__name__}: {error}")
        else:
            status = "completed"
            raw = "" if answer is None else str(answer)
            text = raw if raw.strip() else "子 agent 已完成，但没有返回文本"
        events = list(child.session.events)
        if event_start is not None:
            events = events[event_start:]
        stop_reason, steps, steps_run, usage, turn_elapsed = self._turn_metrics(events)
        if stop_reason is None:
            stop_reason = "aborted" if cancelled else (
                "completed" if error is None else "error")
        elapsed = elapsed_s if elapsed_s is not None else (turn_elapsed or 0.0)
        metadata: dict[str, Any] = {
            "type": "agent_result",
            "agent_id": child.agent_id,
            "agent_name": child.name,
            "parent_id": parent_id,
            "root_id": child.descriptor.root_id,
            "session_id": child.descriptor.session_id,
            "log_path": str(child.session.path) if child.session.path is not None else None,
            "status": status,
            "stop_reason": stop_reason,
            "error_type": type(error).__name__ if error is not None else None,
            "elapsed_s": round(max(0.0, float(elapsed)), 3),
            "steps": steps,
            "steps_run": steps_run,
            "usage": usage,
        }
        structured = None
        for event in reversed(events):
            if event.get("kind") == "structured_output":
                structured = event.get("value")
                break
        if structured is not None:
            metadata["structured_output"] = structured
            if error is None:
                text = (f"子 agent {child.name}（{child.agent_id}）已完成结构化输出，"
                        "结果见 metadata.structured_output。")
        kind = "steer" if parent.is_running else "notice"
        message = InboxMessage(
            text=text,
            kind=kind,
            sender=child.name,
            source_type="agent",
            metadata=metadata,
        )
        parent.inbox.put(message)
        return message

    def _start_handle(self, handle: AgentHandle, fn: Callable[[AgentHandle], T], *,
                      name: str | None = None) -> AgentHandle:
        """同时运行的 worker 数量受 ``max_concurrent`` 限制；满额立即抛错不排队。"""
        with self._lock:
            if self._running_count >= self.max_concurrent:
                raise RuntimeError(f"并发 agent 数达到上限 {self.max_concurrent}")
            self._running_count += 1

        def release() -> None:
            with self._lock:
                self._running_count = max(0, self._running_count - 1)

        def wrapped(h: AgentHandle) -> T:
            try:
                return fn(h)
            finally:
                release()

        try:
            return handle._start_direct(wrapped, name=name)
        except BaseException:
            release()
            raise

    def wait(self, agent_id: str, timeout: float | None = None) -> Any:
        return self.require(agent_id).wait(timeout=timeout)

    def interrupt(self, agent_id: str) -> bool:
        return self.require(agent_id).interrupt()

    def dispose(self, agent_id: str, *, recursive: bool = False,
                wait: bool = True, timeout: float | None = None) -> None:
        """移除并关闭一个 agent；有子 agent 时必须显式 recursive=True。"""
        with self._lock:
            handle = self._agents.get(str(agent_id))
            if handle is None:
                return
            kids = self._children_locked(handle.agent_id)
            if kids and not recursive:
                raise ValueError(
                    f"agent {agent_id} 还有 {len(kids)} 个子 agent，"
                    "请先销毁子 agent 或传 recursive=True")
            # 先子后父，避免关闭父 session 时子 agent 还在引用它。
            ordered = self._descendants_locked(handle.agent_id) + [handle]
            if any(h.is_running for h in ordered) and not wait:
                raise RuntimeError("仍有 agent 在运行，无法立即 dispose")
        for item in ordered:
            item.stop(wait=wait, timeout=timeout)
            item.session.close()
        with self._lock:
            for item in ordered:
                self._agents.pop(item.agent_id, None)

    def _descendants_locked(self, agent_id: str) -> list[AgentHandle]:
        out: list[AgentHandle] = []
        for child in self._children_locked(agent_id):
            out.extend(self._descendants_locked(child.agent_id))
            out.append(child)
        return out

    def close(self, *, wait: bool = True, timeout: float | None = None) -> None:
        """关闭 runtime 管理的所有 agent（子 agent 先于父 agent）。"""
        with self._lock:
            handles = sorted(self._agents.values(),
                             key=lambda h: h.descriptor.depth, reverse=True)
            if any(h.is_running for h in handles) and not wait:
                raise RuntimeError("仍有 agent 在运行，无法立即 close")
        for handle in handles:
            handle.stop(wait=wait, timeout=timeout)
            handle.session.close()
        with self._lock:
            self._agents.clear()

    def __enter__(self) -> "AgentRuntime":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
        return None

    @staticmethod
    def _check_session_identity(session: Session, descriptor: AgentDescriptor) -> None:
        actual = session.agent
        for field in ("agent_id", "parent_id", "root_id", "name", "depth"):
            if getattr(actual, field) != getattr(descriptor, field):
                raise ValueError(
                    f"session 身份与 descriptor 不一致：{field} "
                    f"session={getattr(actual, field)!r} "
                    f"descriptor={getattr(descriptor, field)!r}")
        if (actual.session_id and descriptor.session_id
                and actual.session_id != descriptor.session_id):
            raise ValueError("session_id 不一致")
