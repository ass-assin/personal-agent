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
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, TypeVar

from ...core.interaction.inbox import AgentInbox, InboxMessage
from ..isolation.policy import MODES
from .agent import AgentDescriptor

if TYPE_CHECKING:
    from ...session.runlog import RunLog
    from ...session.session import Session

T = TypeVar("T")

STATE_IDLE = "idle"
STATE_RUNNING = "running"
STATE_STOPPED = "stopped"

_UNSET = object()
_MODE_RANK = {mode: index for index, mode in enumerate(MODES)}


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
        self.inbox = inbox if inbox is not None else AgentInbox()
        self._runtime: AgentRuntime | None = None
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._state = STATE_IDLE
        self._thread: threading.Thread | None = None
        self._result: Any = None
        self._error: BaseException | None = None
        self._cancel_event = threading.Event()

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
                self._state = STATE_IDLE
                self._cond.notify_all()
        else:
            with self._cond:
                self._result = result
                self._error = None
                # 如果期间被 stop()/dispose() 标成 stopped，保留停止状态。
                if self._state != STATE_STOPPED:
                    self._state = STATE_IDLE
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
    ``max_concurrent`` 并发槽位限制。不会自动把 Agent 身份注入模型历史。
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
        jobs: Any = _UNSET,
        tool_pipeline: Any = _UNSET,
        run_config: Any = _UNSET,
        model_settings: Any = _UNSET,
        prompt_spec: Any = _UNSET,
        approve: Any = _UNSET,
        ask_handler: Any = _UNSET,
    ) -> "AgentRuntime":
        """配置子 agent 继承的共享运行时依赖。

        显式传给 ``start_turn()`` 的参数优先；没有显式传入时使用这里的值。
        子 agent 的 approve 始终被覆盖为拒绝，不接受这里的配置。
        """
        values = {
            "mcp": mcp,
            "jobs": jobs,
            "tool_pipeline": tool_pipeline,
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
            if len(self._agents) >= self.max_agents:
                raise RuntimeError(f"agent 数量达到上限 {self.max_agents}")
            if descriptor.depth > self.max_depth:
                raise RuntimeError(f"agent depth={descriptor.depth} 超过上限 {self.max_depth}")
            if not descriptor.is_root:
                parent = self._agents.get(descriptor.parent_id or "")
                if parent is None:
                    raise ValueError(f"父 agent 未注册: {descriptor.parent_id}")
                if parent.state == STATE_STOPPED:
                    raise RuntimeError(f"父 agent {parent.agent_id} 已停止，不能注册子 agent")
                if parent.descriptor.root_id != descriptor.root_id:
                    raise ValueError(
                        f"子 agent root_id={descriptor.root_id} 与父 root_id="
                        f"{parent.descriptor.root_id} 不一致")
                if (self.max_children is not None
                        and len(self._children_locked(parent.agent_id)) >= self.max_children):
                    raise RuntimeError(
                        f"父 agent {parent.agent_id} 的子 agent 数量达到上限 "
                        f"{self.max_children}")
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
              model=None, prompt=None, tool_scope=None, policy=None) -> AgentHandle:
        """从已注册的父 agent 派生一个子 agent，并分配独立 session。

        ``parent`` 可以是父 agent 的 id、``AgentHandle`` 或 ``AgentDescriptor``。
        不传 ``descriptor`` 时用 ``AgentDescriptor.child(parent, ...)`` 生成；
        传 ``descriptor`` 时必须与父身份严格匹配（parent_id/root_id/depth）。

        session 选择优先级：
          * ``session=``：复用调用方提供的独立 session（身份必须与子 descriptor 一致）；
          * ``log=``：在调用方提供的 RunLog 上打开子 session（header 身份必须一致）；
          * ``log_dir=``：在 ``<log_dir>/sessions/`` 下创建新的子会话日志；
          * 都不传：创建独立内存 session，并分配新的 session_id。

        子 agent 必须已注册父 agent，受 ``max_agents``/``max_depth``/
        ``max_children`` 限制；实际并发 worker 数由 ``start()`` 按
        ``max_concurrent`` 限制。
        """
        if descriptor is not None:
            if not isinstance(descriptor, AgentDescriptor):
                raise TypeError("descriptor 必须是 AgentDescriptor")
            if any(value is not None for value in
                   (name, agent_id, session_id, model, prompt, tool_scope, policy)):
                raise ValueError(
                    "descriptor 与 name/agent_id/session_id/配置参数不能同时提供")
        if session is not None and (log is not None or log_dir is not None):
            raise ValueError("session 与 log/log_dir 不能同时提供")
        if log is not None and log_dir is not None:
            raise ValueError("log 与 log_dir 不能同时提供")

        with self._lock:
            parent_id = self._parent_id(parent)
            parent_handle = self._agents.get(parent_id)
            if parent_handle is None:
                raise KeyError(f"未知父 agent: {parent_id}")
            if parent_handle.state == STATE_STOPPED:
                raise RuntimeError(f"父 agent {parent_id} 已停止，不能 spawn")
            parent_desc = parent_handle.descriptor
            if session is not None:
                if session is parent_handle.session:
                    raise ValueError("子 agent 必须使用与父 agent 不同的独立 session")
                for existing in self._agents.values():
                    if existing.session is session:
                        raise ValueError(f"session 已归属 agent {existing.agent_id}")
            has_builder_args = any(value is not None for value in
                                   (name, agent_id, session_id, model, prompt,
                                    tool_scope, policy))
            if descriptor is None and session is not None and not has_builder_args:
                self._check_child_descriptor(parent_desc, session.agent)
                child_desc = session.agent
            elif descriptor is None:
                child_desc = AgentDescriptor.child(
                    parent_desc, name=name or "worker", agent_id=agent_id,
                    session_id=session_id, model=model, prompt=prompt,
                    tool_scope=tool_scope, policy=policy)
            else:
                self._check_child_descriptor(parent_desc, descriptor)
                child_desc = descriptor
            # 先在锁内做完轻量校验，避免拒绝时创建 session/日志文件。
            if child_desc.agent_id in self._agents:
                raise ValueError(f"agent 已注册: {child_desc.agent_id}")
            if len(self._agents) >= self.max_agents:
                raise RuntimeError(f"agent 数量达到上限 {self.max_agents}")
            if child_desc.depth > self.max_depth:
                raise RuntimeError(
                    f"agent depth={child_desc.depth} 超过上限 {self.max_depth}")
            if (self.max_children is not None
                    and len(self._children_locked(parent_id)) >= self.max_children):
                raise RuntimeError(
                    f"父 agent {parent_id} 的子 agent 数量达到上限 {self.max_children}")
        owned_session = False
        if session is None:
            from ...session.runlog import RunLog, new_session_id
            from ...session.session import Session

            if log is not None:
                session = Session(log=log, agent=child_desc)
            elif log_dir is not None:
                created_log = RunLog.create(
                    log_dir, session_id=child_desc.session_id, agent=child_desc)
                try:
                    session = Session(log=created_log)
                except BaseException:
                    created_log.close()
                    raise
                owned_session = True
            else:
                if child_desc.session_id is None:
                    child_desc = child_desc.with_session(new_session_id())
                session = Session(agent=child_desc)
                owned_session = True
        else:
            self._check_session_identity(session, child_desc)

        canonical = session.agent
        self._check_child_descriptor(parent_desc, canonical)
        try:
            return self.register(canonical, session=session, inbox=inbox)
        except BaseException:
            if owned_session:
                session.close()
            raise

    # 供调用方按语义选择的别名；当前只有进程内 spawn。
    create_child = spawn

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

    def start(self, agent_id: str, fn: Callable[[AgentHandle], T], *,
              name: str | None = None) -> AgentHandle:
        """在指定 agent 的 worker 线程启动一次工作（受并发槽位限制）。"""
        return self.require(agent_id).start(fn, name=name)

    def start_turn(self, agent_id: str | AgentHandle, task: str, *,
                   verbose: bool = False,
                   notify_parent: bool = True,
                   max_steps: int | None = None,
                   max_seconds: float | None = None,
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
        if isinstance(agent_id, AgentHandle):
            handle = agent_id
            if self._agents.get(handle.agent_id) is not handle:
                raise ValueError(f"agent {handle.agent_id} 不属于当前 runtime")
        else:
            handle = self.require(str(agent_id))
        if not isinstance(task, str) or not task.strip():
            raise ValueError("task 必须是非空字符串")
        desc = handle.descriptor
        shared = self._shared_dependencies_snapshot()
        is_child = not desc.is_root
        effective_policy = policy if policy is not None else desc.policy
        if is_child and policy is not None:
            parent = self.get(desc.parent_id) if desc.parent_id else None
            baseline = desc.policy or (parent.descriptor.policy if parent is not None else None)
            if baseline is not None:
                baseline_rank = _policy_mode_rank(baseline)
                policy_rank = _policy_mode_rank(policy)
                if (baseline_rank >= 0 and policy_rank >= 0
                        and policy_rank > baseline_rank):
                    raise ValueError(
                        f"子 agent 权限 {getattr(policy, 'mode', '?')} "
                        f"不能宽于父 agent {getattr(baseline, 'mode', '?')}")
        effective_model = model_settings if model_settings is not None else desc.model
        if effective_model is None:
            effective_model = shared.get("model_settings")
        effective_prompt = prompt_spec if prompt_spec is not None else desc.prompt
        if effective_prompt is None:
            effective_prompt = shared.get("prompt_spec")
        effective_mcp = mcp if mcp is not None else shared.get("mcp")
        effective_jobs = jobs if jobs is not None else shared.get("jobs")
        effective_pipeline = (
            tool_pipeline if tool_pipeline is not None else shared.get("tool_pipeline")
        )
        effective_run_config = (
            run_config if run_config is not None else shared.get("run_config")
        )
        effective_ask_handler = (
            ask_handler if ask_handler is not None else shared.get("ask_handler")
        )
        if is_child:
            effective_approve = _deny_child_approval
        else:
            effective_approve = (
                approve if approve is not None else shared.get("approve")
            )

        def work(h: AgentHandle) -> str:
            from ...loop.entry import run_turn

            kwargs: dict[str, Any] = {
                "turn_session": h.session,
                "inbox": h.inbox,
                "verbose": verbose,
                "max_steps": max_steps,
                "max_seconds": max_seconds,
                "mcp": effective_mcp,
                "jobs": effective_jobs,
                "tool_scope": desc.tool_scope,
                "tool_pipeline": effective_pipeline,
                "run_config": effective_run_config,
                "model_settings": effective_model,
                "prompt_spec": effective_prompt,
                "agents": self,
                "agent_id": h.agent_id,
                "cancel_event": h.cancel_event,
            }
            if effective_policy is not None:
                kwargs["policy"] = effective_policy
            if effective_approve is not None:
                kwargs["approve"] = effective_approve
            if effective_ask_handler is not None:
                kwargs["ask_handler"] = effective_ask_handler
            try:
                answer = run_turn(task, **kwargs)
            except BaseException as exc:
                if notify_parent:
                    try:
                        self._notify_parent(h, error=exc)
                    except BaseException:
                        pass
                raise
            else:
                if notify_parent:
                    try:
                        self._notify_parent(h, answer=answer)
                    except BaseException:
                        pass
                return answer
            finally:
                # 本轮结束时仍未注入的 steer 留作下一轮消息，避免投递丢失。
                if h.inbox.has_steering:
                    h.inbox.requeue_steering()

        return handle.start(work, name=f"agent-turn-{handle.agent_id}")

    def run_turn(self, agent_id: str | AgentHandle, task: str, **kwargs) -> str:
        """``start_turn`` 的阻塞便捷入口，等待并返回最终回答。"""
        handle = self.start_turn(agent_id, task, **kwargs)
        return handle.wait()  # type: ignore[return-value]

    def _notify_parent(self, child: AgentHandle, *, answer=None,
                       error: BaseException | None = None) -> InboxMessage | None:
        parent_id = child.descriptor.parent_id
        if not parent_id:
            return None
        parent = self.get(parent_id)
        if parent is None or parent.state == STATE_STOPPED:
            return None
        if error is not None:
            from ...loop.helpers import TurnCancelled

            if isinstance(error, TurnCancelled):
                text = f"子 agent {child.name}（{child.agent_id}）已被中断。"
            else:
                text = (f"子 agent {child.name}（{child.agent_id}）执行失败："
                        f"{type(error).__name__}: {error}")
        else:
            raw = "" if answer is None else str(answer)
            text = raw if raw.strip() else "子 agent 已完成，但没有返回文本"
        kind = "steer" if parent.is_running else "notice"
        message = InboxMessage(
            text=text,
            kind=kind,
            sender=child.name,
            source_type="agent",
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
