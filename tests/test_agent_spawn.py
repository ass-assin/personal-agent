"""AgentRuntime.spawn：子 agent 身份、独立 session 与并发上限测试。"""

from __future__ import annotations

import threading
import json
from pathlib import Path

import pytest

from bwrap_agent import llm  # noqa: F401  (load llm before settings)
from bwrap_agent.config.settings import ModelSettings
from bwrap_agent.core.isolation.policy import build_policy
from bwrap_agent.core.interaction.inbox import InboxMessage
from bwrap_agent.core.runtime import (
    STATE_IDLE,
    STATE_STOPPED,
    AgentDescriptor,
    AgentRuntime,
)
from bwrap_agent.core.tools.registry import ToolScope
from bwrap_agent.llm.prompts import PromptSpec
from bwrap_agent.session.runlog import RunLog
from bwrap_agent.session.session import Session


def _root(agent_id: str = "root-1", **kwargs) -> AgentDescriptor:
    return AgentDescriptor.root(agent_id=agent_id, **kwargs)


def test_descriptor_config_persists_without_credentials():
    model = ModelSettings(
        base_url="https://example.invalid/v1",
        api_key="super-secret-key",
        model="demo-model",
        temperature=0.25,
        max_output_tokens=1234,
        request_timeout=45.0,
        retries=2,
        backoff=0.5,
        stream_include_usage=False,
    )
    prompt = PromptSpec(base="base prompt", suffix=" --child")
    scope = ToolScope(permission_mode="read-only", allowed_names={"read_file"})
    policy = build_policy("read-only", workdir=Path("/tmp"))
    descriptor = AgentDescriptor.root(
        agent_id="root-config", model=model, prompt=prompt, tool_scope=scope,
        policy=policy, preset="reviewer",
    )
    fields = descriptor.header_fields()
    encoded = json.dumps(fields, ensure_ascii=False)
    assert "super-secret-key" not in encoded
    assert "api_key" not in encoded
    restored = AgentDescriptor.from_mapping(fields, session_id="s1")
    assert restored.model is not None
    assert restored.model.base_url == model.base_url
    assert restored.model.model == model.model
    assert restored.model.temperature == model.temperature
    assert restored.model.max_output_tokens == model.max_output_tokens
    assert restored.model.request_timeout == model.request_timeout
    assert restored.model.retries == model.retries
    assert restored.model.backoff == model.backoff
    assert restored.model.stream_include_usage == model.stream_include_usage
    assert restored.model.api_key != "super-secret-key"
    assert restored.prompt == prompt
    assert restored.tool_scope == scope
    assert restored.policy == policy
    assert restored.preset == "reviewer"


def test_spawn_creates_child_with_independent_session_and_identity():
    runtime = AgentRuntime(max_agents=4, max_depth=1)
    root = runtime.create_root(descriptor=_root("root-1"))
    child = runtime.spawn(root, name="worker", agent_id="child-1")

    assert child.agent_id == "child-1"
    assert child.name == "worker"
    assert child.descriptor.parent_id == "root-1"
    assert child.descriptor.root_id == "root-1"
    assert child.descriptor.depth == 1
    assert child.descriptor.session_id is not None
    assert child.session is not root.session
    assert child.session.agent == child.descriptor
    assert child.inbox is not root.inbox
    assert child.state == STATE_IDLE
    assert runtime.children("root-1") == [child]
    assert runtime.tree("root-1")["children"][0]["agent_id"] == "child-1"
    assert runtime.tree("root-1")["children"][0]["session_id"] == child.session.session_id

    second = runtime.spawn("root-1", name="worker-2", agent_id="child-2")
    assert second.session is not child.session
    assert second.session.session_id != child.session.session_id
    runtime.close()


def test_spawn_inherits_config_and_allows_override():
    model = object()
    prompt = object()
    scope = object()
    policy = object()
    runtime = AgentRuntime()
    root = runtime.create_root(descriptor=_root(
        "root-1", model=model, prompt=prompt, tool_scope=scope, policy=policy))
    inherited = runtime.spawn(root, name="inherited")
    assert inherited.descriptor.model is model
    assert inherited.descriptor.prompt is prompt
    assert inherited.descriptor.tool_scope is scope
    assert inherited.descriptor.policy is policy

    override = object()
    replaced = runtime.spawn(root, name="replaced", model=override)
    assert replaced.descriptor.model is override
    assert replaced.descriptor.prompt is prompt
    runtime.close()


def test_spawn_accepts_matching_child_descriptor_and_rejects_bad_chain():
    runtime = AgentRuntime(max_agents=8, max_depth=2)
    root = runtime.create_root(descriptor=_root("root-1"))
    desc = AgentDescriptor.child(root.descriptor, name="child", agent_id="child-1")
    child = runtime.spawn(root, desc)
    assert child.descriptor.agent_id == "child-1"
    assert child.descriptor.parent_id == "root-1"
    assert child.descriptor.depth == 1

    # 根 descriptor 不是子 agent
    with pytest.raises(ValueError, match="parent_id 不能为空"):
        runtime.spawn(root, _root("root-2"))

    # parent_id / root_id / depth 必须与父一致
    wrong_parent = AgentDescriptor(
        agent_id="bad-parent", parent_id="other", root_id="other",
        name="bad", depth=1,
    )
    with pytest.raises(ValueError, match="parent_id"):
        runtime.spawn(root, wrong_parent)

    wrong_root = AgentDescriptor(
        agent_id="bad-root", parent_id="root-1", root_id="other",
        name="bad", depth=1,
    )
    with pytest.raises(ValueError, match="root_id"):
        runtime.spawn(root, wrong_root)

    wrong_depth = AgentDescriptor(
        agent_id="bad-depth", parent_id="root-1", root_id="root-1",
        name="bad", depth=2,
    )
    with pytest.raises(ValueError, match="depth"):
        runtime.spawn(root, wrong_depth)

    # 父 agent 未注册
    with pytest.raises(KeyError, match="未知父 agent"):
        runtime.spawn("missing", name="orphan")

    # 已停止的父 agent 不能再派生子 agent
    root.stop()
    with pytest.raises(RuntimeError, match="已停止"):
        runtime.spawn(root, name="late")
    runtime.close()


def test_spawn_enforces_agent_children_and_depth_limits():
    with pytest.raises(ValueError, match="max_children"):
        AgentRuntime(max_children=0)
    with pytest.raises(ValueError, match="max_concurrent"):
        AgentRuntime(max_concurrent=0)

    runtime = AgentRuntime(max_agents=3, max_depth=1, max_children=1)
    root = runtime.create_root(descriptor=_root("root-1"))
    first = runtime.spawn(root, name="first", agent_id="child-1")
    with pytest.raises(RuntimeError, match="子 agent 数量达到上限 1"):
        runtime.spawn(root, name="second", agent_id="child-2")

    # 到达 depth 上限
    deep_runtime = AgentRuntime(max_agents=4, max_depth=1)
    deep_root = deep_runtime.create_root(descriptor=_root("root-deep"))
    child = deep_runtime.spawn(deep_root, name="child", agent_id="deep-child")
    with pytest.raises(RuntimeError, match="depth=2 超过上限 1"):
        deep_runtime.spawn(child, name="grandchild", agent_id="deep-grandchild")
    deep_runtime.close()

    # 总注册容量
    cap_runtime = AgentRuntime(max_agents=2, max_depth=1)
    cap_root = cap_runtime.create_root(descriptor=_root("root-cap"))
    cap_runtime.spawn(cap_root, name="only-child", agent_id="cap-child")
    with pytest.raises(RuntimeError, match="agent 数量达到上限 2"):
        cap_runtime.spawn(cap_root, name="too-many", agent_id="cap-child-2")

    # 重复 id 在创建 session 前拒绝
    with pytest.raises(ValueError, match="agent 已注册"):
        runtime.spawn(root, name="dup", agent_id=first.agent_id)
    runtime.close()
    cap_runtime.close()


def test_spawn_with_log_dir_creates_persisted_independent_sessions(tmp_path):
    runtime = AgentRuntime(max_agents=4, max_depth=1)
    root_log = RunLog.create(tmp_path / "logs", session_id="root-s")
    root = runtime.create_root(log=root_log)
    child_a = runtime.spawn(root, name="a", agent_id="child-a", log_dir=tmp_path / "logs")
    child_b = runtime.spawn(root, name="b", agent_id="child-b", log_dir=tmp_path / "logs")

    assert child_a.session.path is not None
    assert child_b.session.path is not None
    assert child_a.session.path != root.session.path
    assert child_a.session.path != child_b.session.path
    assert child_a.session.session_id
    assert child_b.session.session_id
    assert child_a.session.session_id != child_b.session.session_id
    assert child_a.session.agent.parent_id == "root-s"
    assert child_a.session.agent.depth == 1
    path_a = child_a.session.path
    path_b = child_b.session.path
    runtime.close()

    reopened = RunLog.open(path_a)
    try:
        assert reopened.header["agent_id"] == "child-a"
        assert reopened.header["parent_id"] == "root-s"
        assert reopened.header["root_id"] == "root-s"
        assert reopened.header["depth"] == 1
    finally:
        reopened.close()
    reopened_b = RunLog.open(path_b)
    try:
        assert reopened_b.header["agent_id"] == "child-b"
    finally:
        reopened_b.close()


def test_spawn_accepts_explicit_session_and_log_but_requires_identity_match(tmp_path):
    runtime = AgentRuntime(max_agents=6, max_depth=1)
    root = runtime.create_root(descriptor=_root("root-1"))

    # 显式 session 且未指定 builder 参数时从 session.agent 恢复身份
    inferred_desc = AgentDescriptor.child(root.descriptor, name="inferred", agent_id="inferred-1")
    inferred_session = Session(agent=inferred_desc)
    inferred = runtime.spawn(root, session=inferred_session)
    assert inferred.session is inferred_session
    assert inferred.agent_id == "inferred-1"

    # 显式 session 与 builder 参数不一致时报错
    mismatch_desc = AgentDescriptor.child(root.descriptor, name="other", agent_id="other-1")
    mismatch_session = Session(agent=mismatch_desc)
    with pytest.raises(ValueError, match="身份与 descriptor 不一致|身份"):
        runtime.spawn(root, name="wanted", agent_id="wanted-1", session=mismatch_session)

    # 不能复用父 session
    with pytest.raises(ValueError, match="独立 session"):
        runtime.spawn(root, session=root.session)
    # 已归属其他 agent 的 session 也不能复用
    with pytest.raises(ValueError, match="已归属 agent|身份"):
        runtime.spawn(root, session=inferred_session, descriptor=AgentDescriptor.child(
            root.descriptor, name="dup-session", agent_id="dup-session-1"))

    # 显式 RunLog：header 必须是该子身份
    log_desc = AgentDescriptor.child(root.descriptor, name="logged", agent_id="logged-1")
    log = RunLog.create(tmp_path / "logs", agent=log_desc)
    logged = runtime.spawn(root, descriptor=log_desc, log=log)
    assert logged.session.session_id == log.session_id
    assert logged.descriptor.session_id == log.session_id
    runtime.close()


def test_spawn_start_concurrency_limit_releases_slots():
    runtime = AgentRuntime(max_agents=4, max_depth=1, max_concurrent=1)
    root = runtime.create_root(descriptor=_root("root-1"))
    child_a = runtime.spawn(root, name="a", agent_id="child-a")
    child_b = runtime.spawn(root, name="b", agent_id="child-b")
    started = threading.Event()
    release = threading.Event()

    def slow(handle):
        assert handle is child_a
        started.set()
        assert release.wait(timeout=2)
        return "a-done"

    runtime.start(child_a.agent_id, slow)
    assert started.wait(timeout=2)
    assert runtime.running_count == 1
    with pytest.raises(RuntimeError, match="并发 agent 数达到上限 1"):
        runtime.start(child_b.agent_id, lambda handle: "b-done")
    with pytest.raises(RuntimeError, match="并发 agent 数达到上限 1"):
        child_b.start(lambda handle: "direct-start")
    assert runtime.running_count == 1
    release.set()
    assert runtime.wait(child_a.agent_id, timeout=2) == "a-done"
    assert runtime.running_count == 0
    assert child_a.state == STATE_IDLE

    assert runtime.start(child_b.agent_id, lambda handle: "b-done").wait(timeout=2) == "b-done"
    assert runtime.running_count == 0

    def boom(handle):
        raise ValueError("worker boom")

    runtime.start(child_a.agent_id, boom)
    with pytest.raises(ValueError, match="worker boom"):
        runtime.wait(child_a.agent_id, timeout=2)
    assert runtime.running_count == 0
    runtime.close()
    assert child_a.state == STATE_STOPPED


def test_spawn_does_not_auto_reclaim_finished_leaf_when_capacity_is_full():
    runtime = AgentRuntime(max_agents=2, max_depth=1)
    root = runtime.create_root(descriptor=_root("root-1"))
    old = runtime.spawn(root, name="old", agent_id="child-old")
    runtime.start(old.agent_id, lambda handle: "done").wait(timeout=2)
    assert old.is_finished

    with pytest.raises(RuntimeError, match="请先显式释放 dispose"):
        runtime.spawn(root, name="new", agent_id="child-new")
    assert runtime.get("child-old") is old
    assert old.state == STATE_IDLE
    runtime.dispose(old.agent_id)
    new = runtime.spawn(root, name="new", agent_id="child-new")
    assert runtime.get("child-old") is None
    assert old.state == STATE_STOPPED
    assert runtime.get("child-new") is new
    assert runtime.children("root-1") == [new]
    runtime.close()


def test_spawn_does_not_auto_reclaim_finished_direct_child_for_max_children():
    runtime = AgentRuntime(max_agents=4, max_depth=1, max_children=1)
    root = runtime.create_root(descriptor=_root("root-1"))
    old = runtime.spawn(root, name="old", agent_id="child-old")
    runtime.start(old.agent_id, lambda handle: "done").wait(timeout=2)

    with pytest.raises(RuntimeError, match="请先显式释放 dispose"):
        runtime.spawn(root, name="new", agent_id="child-new")
    assert runtime.get("child-old") is old
    runtime.dispose(old.agent_id)
    new = runtime.spawn(root, name="new", agent_id="child-new")
    assert runtime.get("child-old") is None
    assert old.state == STATE_STOPPED
    assert runtime.children("root-1") == [new]
    runtime.close()


def test_spawn_does_not_reclaim_unfinished_or_pending_children():
    runtime = AgentRuntime(max_agents=2, max_depth=1)
    root = runtime.create_root(descriptor=_root("root-1"))
    old = runtime.spawn(root, name="old", agent_id="child-old")
    runtime.start(old.agent_id, lambda handle: "done").wait(timeout=2)
    old.inbox.put(InboxMessage("pending"))

    with pytest.raises(RuntimeError, match="agent 数量达到上限 2"):
        runtime.spawn(root, name="new", agent_id="child-new")

    assert runtime.get("child-old") is old
    assert old.state == STATE_IDLE
    runtime.close()


def test_spawn_protects_ancestor_and_non_leaf_children_from_reclaim():
    runtime = AgentRuntime(max_agents=2, max_depth=2)
    root = runtime.create_root(descriptor=_root("root-1"))
    child = runtime.spawn(root, name="chain", agent_id="child-chain")
    runtime.start(child.agent_id, lambda handle: "done").wait(timeout=2)

    with pytest.raises(RuntimeError, match="agent 数量达到上限 2"):
        runtime.spawn(child, name="grand", agent_id="grand-1")
    assert runtime.get("child-chain") is child
    runtime.close()

    leaf_runtime = AgentRuntime(max_agents=3, max_depth=2)
    leaf_root = leaf_runtime.create_root(descriptor=_root("root-leaf"))
    parent = leaf_runtime.spawn(leaf_root, name="parent", agent_id="parent-1")
    leaf_runtime.start(parent.agent_id, lambda handle: "done").wait(timeout=2)
    grandchild = leaf_runtime.spawn(parent, name="grand", agent_id="grand-2")

    with pytest.raises(RuntimeError, match="agent 数量达到上限 3"):
        leaf_runtime.spawn(leaf_root, name="other", agent_id="other-1")
    assert leaf_runtime.get("parent-1") is parent
    assert leaf_runtime.get("grand-2") is grandchild
    leaf_runtime.close()


def test_spawn_derives_persisted_child_log_from_parent_session(tmp_path):
    runtime = AgentRuntime(max_agents=3, max_depth=1)
    root_log = RunLog.create(tmp_path / "logs", session_id="root-s")
    root = runtime.create_root(log=root_log)

    child = runtime.spawn(root, name="derived", agent_id="child-derived")

    assert child.session.path is not None
    assert child.session.path != root.session.path
    path = child.session.path
    runtime.close()

    reopened = RunLog.open(path)
    try:
        assert reopened.header["agent_id"] == "child-derived"
        assert reopened.header["parent_id"] == "root-s"
        assert reopened.header["root_id"] == "root-s"
        assert reopened.header["depth"] == 1
    finally:
        reopened.close()
