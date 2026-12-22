"""AgentRuntime + 单 agent worker 线程测试。"""

from __future__ import annotations

import threading
import time

import pytest

from bwrap_agent.core.runtime import (
    STATE_IDLE,
    STATE_RUNNING,
    STATE_STOPPED,
    AgentDescriptor,
    AgentHandle,
    AgentRuntime,
)
from bwrap_agent.session.runlog import RunLog
from bwrap_agent.session.session import Session


def _root(agent_id: str = "root-1", name: str = "root") -> AgentDescriptor:
    return AgentDescriptor.root(agent_id=agent_id, name=name)


def test_create_root_registers_and_builds_tree() -> None:
    runtime = AgentRuntime(max_agents=4, max_depth=1)
    desc = _root("root-1", "orchestrator")
    handle = runtime.create_root(descriptor=desc)
    assert isinstance(handle, AgentHandle)
    assert runtime.get("root-1") is handle
    assert runtime.require("root-1") is handle
    assert len(runtime) == 1
    assert "root-1" in runtime
    assert runtime.get("missing") is None
    assert runtime.roots() == [handle]
    assert runtime.children("root-1") == []
    assert handle.agent_id == "root-1"
    assert handle.name == "orchestrator"
    assert handle.state == STATE_IDLE
    assert handle.session.agent.agent_id == "root-1"
    tree = runtime.tree()
    assert tree == [{
        "agent_id": "root-1",
        "name": "orchestrator",
        "session_id": None,
        "parent_id": None,
        "root_id": "root-1",
        "depth": 0,
        "state": "idle",
        "children": [],
    }]
    assert runtime.tree("root-1") == tree[0]
    with pytest.raises(KeyError, match="未知 agent"):
        runtime.tree("missing")
    runtime.close()


def test_register_child_tree_and_validation() -> None:
    runtime = AgentRuntime(max_agents=5, max_depth=2)
    root = runtime.create_root(descriptor=_root("root-1"))
    child_desc = AgentDescriptor.child(root.descriptor, name="worker", agent_id="worker-1")
    child = runtime.register(child_desc)
    assert child.session.agent.agent_id == "worker-1"
    assert runtime.children("root-1") == [child]
    assert runtime.tree("root-1")["children"] == [{
        "agent_id": "worker-1",
        "name": "worker",
        "session_id": None,
        "parent_id": "root-1",
        "root_id": "root-1",
        "depth": 1,
        "state": "idle",
        "children": [],
    }]

    # 父 agent 未注册
    orphan_desc = AgentDescriptor.child(root.descriptor, name="orphan", agent_id="orphan-1")
    other = AgentRuntime(max_depth=2)
    with pytest.raises(ValueError, match="父 agent 未注册"):
        other.register(orphan_desc)
    other.close()

    # root_id 与父不一致
    bad_root_desc = AgentDescriptor(
        agent_id="bad-1", parent_id="root-1", root_id="other-root",
        name="bad", depth=1,
    )
    with pytest.raises(ValueError, match="root_id"):
        runtime.register(bad_root_desc)

    # 深度上限
    leaf_desc = AgentDescriptor.child(child.descriptor, name="leaf", agent_id="leaf-1")
    with pytest.raises(RuntimeError, match="depth=2 超过上限 1|depth=2 超过上限"):
        AgentRuntime(max_depth=1).register(
            leaf_desc, session=Session(agent=leaf_desc), allow_existing_identity=True)
    leaf = runtime.register(leaf_desc)
    assert runtime.tree("root-1")["children"][0]["children"][0]["agent_id"] == "leaf-1"
    assert runtime.children("worker-1") == [leaf]
    runtime.close()


def test_capacity_limits_and_duplicate_ids() -> None:
    runtime = AgentRuntime(max_agents=2, max_depth=1)
    first = runtime.create_root(descriptor=_root("r1"))
    second = runtime.create_root(descriptor=_root("r2"))
    assert len(runtime) == 2
    with pytest.raises(RuntimeError, match="数量达到上限 2"):
        runtime.create_root(descriptor=_root("r3"))
    with pytest.raises(ValueError, match="agent 已注册"):
        runtime.register(first.descriptor, session=first.session, allow_existing_identity=True)
    assert len(runtime) == 2
    assert second in runtime.list()
    runtime.close()

    with pytest.raises(ValueError, match="max_agents"):
        AgentRuntime(max_agents=0)
    with pytest.raises(ValueError, match="max_agents"):
        AgentRuntime(max_agents=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="max_depth"):
        AgentRuntime(max_depth=-1)
    with pytest.raises(ValueError, match="max_depth"):
        AgentRuntime(max_depth=True)  # type: ignore[arg-type]


def test_create_root_reuses_session_and_rejects_identity_mismatch() -> None:
    runtime = AgentRuntime()
    desc = _root("root-1", "main")
    session = Session(agent=desc)
    handle = runtime.create_root(session=session)
    assert handle.session is session
    assert handle.session.agent.name == "main"
    with pytest.raises(ValueError, match="session 身份与 descriptor 不一致"):
        runtime.create_root(session=session, descriptor=_root("root-1", "other"))
    runtime.close()


def test_create_root_from_log_restores_header_identity(tmp_path) -> None:
    log = RunLog.create(tmp_path / "logs", session_id="s-1")
    runtime = AgentRuntime()
    handle = runtime.create_root(log=log)
    assert handle.session.session_id == "s-1"
    assert handle.session.agent.agent_id == "s-1"
    assert handle.descriptor.root_id == "s-1"
    assert runtime.get("s-1") is handle
    runtime.close()
    # close 后文件句柄应已释放，可重新读取并校验
    reopened = RunLog.open(log.path)
    try:
        assert reopened.header["agent_id"] == "s-1"
    finally:
        reopened.close()


def test_worker_lifecycle_wait_and_serial_start() -> None:
    runtime = AgentRuntime()
    handle = runtime.create_root(descriptor=_root("root-1"))
    started = threading.Event()
    release = threading.Event()

    def work(h: AgentHandle) -> str:
        assert h is handle
        started.set()
        assert release.wait(timeout=2)
        return "done"

    assert handle.start(work) is handle
    assert started.wait(timeout=2)
    assert handle.state == STATE_RUNNING
    assert handle.is_running
    with pytest.raises(RuntimeError, match="正在运行"):
        handle.start(lambda h: None)
    assert runtime.interrupt("root-1") is True
    assert handle.cancel_event.is_set()
    release.set()
    assert runtime.wait("root-1", timeout=2) == "done"
    assert handle.state == STATE_IDLE
    assert not handle.is_running
    assert handle.last_result == "done"
    assert handle.last_error is None
    # idle 后可以再次启动同一 agent（仍串行）
    assert handle.start(lambda h: 42).wait(timeout=2) == 42  # type: ignore[union-attr]
    assert handle.state == STATE_IDLE
    runtime.close()


def test_worker_timeout_and_exception_propagation() -> None:
    runtime = AgentRuntime()
    handle = runtime.create_root(descriptor=_root("root-1"))
    started = threading.Event()
    release = threading.Event()

    def slow(h: AgentHandle) -> str:
        started.set()
        assert release.wait(timeout=2)
        return "slow-done"

    handle.start(slow)
    assert started.wait(timeout=2)
    with pytest.raises(TimeoutError, match="超时"):
        handle.wait(timeout=0.05)
    assert handle.state == STATE_RUNNING
    release.set()
    assert handle.wait(timeout=2) == "slow-done"

    def boom(h: AgentHandle) -> None:
        raise ValueError("boom")

    handle.start(boom)
    with pytest.raises(ValueError, match="boom"):
        handle.wait(timeout=2)
    assert handle.state == STATE_IDLE
    assert isinstance(handle.last_error, ValueError)
    # 错误后仍可重新启动
    assert handle.start(lambda h: "recovered").wait(timeout=2) == "recovered"  # type: ignore[union-attr]
    runtime.close()


def test_worker_observes_cancel_event() -> None:
    runtime = AgentRuntime()
    handle = runtime.create_root(descriptor=_root("root-1"))
    started = threading.Event()

    def cooperative(h: AgentHandle) -> str:
        started.set()
        event = h.cancel_event
        while not event.wait(timeout=0.01):
            pass
        return "cancelled"

    runtime.start("root-1", cooperative)
    assert started.wait(timeout=2)
    assert handle.interrupt() is True
    assert handle.wait(timeout=2) == "cancelled"
    assert handle.interrupt() is False
    assert handle.state == STATE_IDLE
    runtime.close()


def test_stop_and_dispose_lifecycle() -> None:
    runtime = AgentRuntime(max_depth=2)
    root = runtime.create_root(descriptor=_root("root-1"))
    child_desc = AgentDescriptor.child(root.descriptor, name="worker", agent_id="worker-1")
    child = runtime.register(child_desc)

    with pytest.raises(ValueError, match="还有 1 个子 agent"):
        runtime.dispose("root-1")
    runtime.dispose("root-1", recursive=True)
    assert len(runtime) == 0
    assert runtime.get("root-1") is None and runtime.get("worker-1") is None

    stopped = runtime.create_root(descriptor=_root("stopped-1"))
    stopped.stop()
    assert stopped.state == STATE_STOPPED
    with pytest.raises(RuntimeError, match="已停止"):
        stopped.start(lambda h: None)
    runtime.dispose("stopped-1")
    assert len(runtime) == 0
    runtime.close()


def test_running_worker_stop_and_dispose_requires_wait_or_cooperation() -> None:
    runtime = AgentRuntime()
    handle = runtime.create_root(descriptor=_root("root-1"))
    started = threading.Event()

    def cooperative(h: AgentHandle) -> str:
        started.set()
        event = h.cancel_event
        event.wait(timeout=2)
        return "stopped"

    handle.start(cooperative)
    assert started.wait(timeout=2)
    with pytest.raises(RuntimeError, match="仍在运行"):
        handle.stop(wait=False)
    with pytest.raises(RuntimeError, match="仍有 agent 在运行"):
        runtime.dispose("root-1", wait=False)
    handle.stop(wait=True, timeout=2)
    assert handle.state == STATE_STOPPED
    assert handle.last_result == "stopped"
    runtime.close()


def test_worker_exception_does_not_revive_stopped_handle() -> None:
    runtime = AgentRuntime()
    handle = runtime.create_root(descriptor=_root("root-1"))
    handle.stop()
    assert handle.state == STATE_STOPPED

    def late_boom(h: AgentHandle) -> None:
        raise ValueError("late boom")

    # 模拟 stop() 已落状态后，迟到的 worker 异常分支才执行。
    handle._worker(late_boom, threading.Event())
    assert handle.state == STATE_STOPPED
    assert isinstance(handle.last_error, ValueError)
    runtime.close()


def test_close_is_idempotent_and_context_manager() -> None:
    with AgentRuntime(max_agents=2) as runtime:
        root = runtime.create_root(descriptor=_root("root-1"))
        child = runtime.register(AgentDescriptor.child(root.descriptor, name="worker", agent_id="worker-1"))
        assert len(runtime) == 2
    assert len(runtime) == 0
    runtime.close()  # 幂等
    # 幂等 dispose 未知 id 不抛错
    runtime.dispose("missing")


def test_worker_state_thread_safety_and_wait_before_start() -> None:
    runtime = AgentRuntime()
    handle = runtime.create_root(descriptor=_root("root-1"))
    assert handle.wait(timeout=0.1) is None  # 未启动时立即返回
    results: list[str] = []
    lock = threading.Lock()

    def work(h: AgentHandle) -> str:
        with lock:
            results.append("ran")
        return "ok"

    for _ in range(3):
        handle.start(work)
        assert handle.wait(timeout=2) == "ok"
    assert results == ["ran", "ran", "ran"]
    runtime.close()
