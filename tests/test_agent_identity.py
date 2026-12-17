"""Agent 身份与会话归属测试。"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from bwrap_agent.core.runtime.agent import AgentDescriptor, new_agent_id
from bwrap_agent.session.runlog import RunLog, SCHEMA_VERSION
from bwrap_agent.session.session import (
    Session, load, render, validate_events,
)


def _valid_turn(session: Session, task: str = "task") -> None:
    session.turn_start(task, mode="read-only", max_steps=1)
    session.step_start(1)
    session.assistant({"role": "assistant", "content": "done"}, step=1)
    session.step_end(1, outcome="completed")
    session.turn_end("completed", steps=1)


def _header_log(tmp_path: Path, **kwargs):
    log = RunLog.create(tmp_path / "logs", **kwargs)
    session = Session(log=log)
    _valid_turn(session)
    session.close()
    return log, load(log.path)


def test_agent_descriptor_root_and_child_inherit_config() -> None:
    model = object()
    prompt = object()
    scope = object()
    policy = object()
    root = AgentDescriptor.root(
        session_id="s1", agent_id="root-1", name="orchestrator",
        model=model, prompt=prompt, tool_scope=scope, policy=policy,
    )
    assert root.is_root
    assert root.root_id == "root-1"
    assert root.parent_id is None and root.depth == 0
    assert root.session_id == "s1"

    child = AgentDescriptor.child(root, name="worker", agent_id="worker-1")
    assert not child.is_root
    assert child.parent_id == "root-1"
    assert child.root_id == "root-1"
    assert child.depth == 1
    assert child.model is model and child.prompt is prompt
    assert child.tool_scope is scope and child.policy is policy
    assert child.session_id is None

    grandchild = AgentDescriptor.child(child, name="leaf", agent_id="leaf-1")
    assert grandchild.parent_id == "worker-1"
    assert grandchild.root_id == "root-1"
    assert grandchild.depth == 2


@pytest.mark.parametrize("kwargs, message", [
    ({"agent_id": "a", "name": "x", "depth": 1}, "根 agent 的 depth 必须为 0"),
    ({"agent_id": "a", "root_id": "b"}, "根 agent 的 root_id 必须等于 agent_id"),
    ({"agent_id": "c", "parent_id": "p", "depth": 0, "root_id": "r"},
     "子 agent 的 depth 必须 >= 1"),
    ({"agent_id": "c", "parent_id": "p", "depth": 1},
     "子 agent 必须提供 root_id"),
    ({"agent_id": "c", "parent_id": "c", "depth": 1, "root_id": "r"},
     "agent 不能以自己为 parent_id"),
    ({"agent_id": "c", "parent_id": "p", "depth": 1, "root_id": "c"},
     "子 agent 的 root_id 不能等于自己的 agent_id"),
    ({"agent_id": "", "name": "x"}, "agent_id 必须是非空字符串"),
    ({"agent_id": "a", "name": " "}, "name 必须是非空字符串"),
    ({"agent_id": "a", "depth": True}, "depth 必须是非负整数"),
])
def test_agent_descriptor_rejects_invalid_identity(kwargs, message) -> None:
    with pytest.raises(ValueError, match=message):
        AgentDescriptor(**kwargs)


def test_agent_descriptor_serialization_and_with_session() -> None:
    root = AgentDescriptor.root(session_id="s1", agent_id="root-1")
    assert root.identity() == {
        "agent_id": "root-1", "parent_id": None, "root_id": "root-1",
        "name": "root", "depth": 0, "session_id": "s1",
    }
    assert root.header_fields() == {
        "agent_id": "root-1", "name": "root",
        "parent_id": None, "root_id": "root-1", "depth": 0,
    }
    event = root.to_event()
    assert event["kind"] == "agent/created"
    assert AgentDescriptor.from_event(event) == root

    unbound = AgentDescriptor.root(agent_id="root-2")
    assert unbound.with_session(None) is unbound
    bound = unbound.with_session("s2")
    assert bound.session_id == "s2"
    assert bound.with_session("s2") is bound
    with pytest.raises(ValueError, match="已归属 session"):
        bound.with_session("s3")
    with pytest.raises(ValueError, match="缺少 agent_id"):
        AgentDescriptor.from_mapping({"kind": "agent/created"})
    with pytest.raises(ValueError, match="不是 agent/created 事件"):
        AgentDescriptor.from_event({"kind": "turn/start"})
    assert new_agent_id("x").startswith("x-")


def test_runlog_create_writes_root_and_child_agent_header(tmp_path: Path) -> None:
    log = RunLog.create(tmp_path / "logs")
    header = json.loads(Path(log.path).read_text(encoding="utf-8").splitlines()[0])
    assert header["v"] == SCHEMA_VERSION == 3
    assert header["agent_id"] == log.session_id
    assert header["root_id"] == log.session_id
    assert header["parent_id"] is None
    assert header["name"] == "root" and header["depth"] == 0
    log.close()

    parent = AgentDescriptor.root(session_id="parent-session", agent_id="root-1")
    child = AgentDescriptor.child(parent, name="worker", agent_id="worker-1")
    child_log = RunLog.create(
        tmp_path / "logs", session_id="child-session", agent=child)
    child_header = json.loads(
        Path(child_log.path).read_text(encoding="utf-8").splitlines()[0])
    assert child_header["session_id"] == "child-session"
    assert child_header["agent_id"] == "worker-1"
    assert child_header["parent_id"] == "root-1"
    assert child_header["root_id"] == "root-1"
    assert child_header["name"] == "worker"
    assert child_header["depth"] == 1
    child_log.close()


def test_default_memory_session_keeps_turn_start_first_and_stamps_agent() -> None:
    session = Session()
    assert session.events == []
    assert session.session_id is None
    assert session.agent.is_root
    _valid_turn(session)
    assert session.events[0]["kind"] == "turn/start"
    assert all(event["agent_id"] == session.agent_id
               for event in session.events)
    assert validate_events(session.events) == []


def test_explicit_agent_on_headerless_log_emits_agent_created_once() -> None:
    agent = AgentDescriptor.root(agent_id="root-x", name="orchestrator")
    session = Session(agent=agent)
    assert session.events[0]["kind"] == "agent/created"
    assert session.events[0]["agent_id"] == "root-x"
    assert session.events[0]["name"] == "orchestrator"
    _valid_turn(session)
    assert sum(event["kind"] == "agent/created"
               for event in session.events) == 1
    assert session.events[1]["kind"] == "turn/start"
    assert validate_events(session.events) == []


def test_session_simplified_identity_fields_and_conflicts(tmp_path: Path) -> None:
    root = Session(agent_id="root-x", name="orchestrator")
    assert root.agent.root_id == "root-x"
    assert root.agent.parent_id is None
    assert root.agent.name == "orchestrator"

    child = Session(agent_id="c1", parent_id="root-x", root_id="root-x",
                    name="helper", depth=2)
    assert child.agent.parent_id == "root-x"
    assert child.agent.root_id == "root-x"
    assert child.agent.depth == 2

    with pytest.raises(ValueError, match="不能同时提供"):
        Session(agent=AgentDescriptor.root(agent_id="a"), name="n")
    with pytest.raises(ValueError, match="根 agent 的 depth 必须为 0"):
        Session(agent_id="a", depth=1)
    with pytest.raises(ValueError, match="根 agent 的 root_id 必须等于 agent_id"):
        Session(agent_id="a", root_id="b")

    log = RunLog.create(tmp_path / "logs", session_id="sess-1")
    header = json.loads(Path(log.path).read_text(encoding="utf-8").splitlines()[0])
    log.close()
    with pytest.raises(ValueError, match="Agent 身份与日志 header 不一致"):
        Session(log=RunLog.open(Path(header_path := log.path)),
                agent=AgentDescriptor.root(
                    session_id="sess-1", agent_id="other"))
    Path(header_path).exists()


def test_identity_roundtrip_resume_restores_header_agent(tmp_path: Path) -> None:
    root = AgentDescriptor.root(session_id="parent-s", agent_id="root-1")
    child = AgentDescriptor.child(root, name="worker", agent_id="worker-1")
    log = RunLog.create(
        tmp_path / "logs", session_id="sess-1", agent=child)
    session = Session(log=log)
    assert session.agent_id == "worker-1"
    assert session.agent.parent_id == "root-1"
    _valid_turn(session, "first")
    first_turn_id = session.turn_id
    session.close()

    events = load(log.path)
    assert events[0]["kind"] == "session/start"
    assert events[0]["agent_id"] == "worker-1"

    resumed_log = RunLog.open(log.path)
    resumed = Session(log=resumed_log, start_turn=1)
    assert resumed.agent_id == "worker-1"
    assert resumed.agent.parent_id == "root-1"
    assert resumed.agent.root_id == "root-1"
    assert resumed.agent.name == "worker"
    resumed.seed_history(events)
    resumed.turn_start("second", mode="read-only", max_steps=1,
                       resumed_from=first_turn_id)
    resumed.step_start(1)
    resumed.assistant({"role": "assistant", "content": "done"}, step=1)
    resumed.step_end(1, outcome="completed")
    resumed.turn_end("completed", steps=1)
    assert all(event["agent_id"] == "worker-1"
               for event in resumed.events[1:])
    assert validate_events(resumed.events) == []
    resumed.close()


def test_session_recovers_agent_created_without_header(tmp_path: Path) -> None:
    path = tmp_path / "bare.jsonl"
    root = AgentDescriptor.root(agent_id="root-1")
    child = AgentDescriptor.child(root, name="worker", agent_id="worker-1")
    log = RunLog(path)
    session = Session(log=log, agent=child)
    assert session.agent_id == "worker-1"
    _valid_turn(session)
    session.close()

    events = load(path)
    assert events[0]["kind"] == "agent/created"
    resumed_log = RunLog.open(path)
    resumed = Session(log=resumed_log, start_turn=1)
    resumed.seed_history(events)
    assert resumed.agent_id == "worker-1"
    assert resumed.agent.parent_id == "root-1"
    assert resumed.agent.root_id == "root-1"
    resumed_log.close()


def test_record_agent_controls_headerless_created_event() -> None:
    default = Session(record_agent=True)
    assert default.events[0]["kind"] == "agent/created"
    assert default.events[0]["agent_id"] == default.agent_id

    explicit = Session(agent=AgentDescriptor.root(agent_id="a"), record_agent=False)
    assert explicit.events == []


def test_validate_agents_reports_missing_mismatch_duplicate_and_bad_header(
        tmp_path: Path) -> None:
    log, events = _header_log(tmp_path)
    header = events[0]
    clean = copy.deepcopy(events)
    assert validate_events(clean) == []

    mismatched = copy.deepcopy(clean)
    for event in mismatched:
        if event.get("kind") == "user":
            event["agent_id"] = "other-agent"
            break
    issues = validate_events(mismatched)
    assert any("不属于会话归属" in issue["msg"] for issue in issues)

    missing = copy.deepcopy(clean)
    for event in missing:
        if event.get("kind") == "assistant":
            event.pop("agent_id", None)
            break
    issues = validate_events(missing)
    assert any("缺少 agent_id" in issue["msg"] for issue in issues)

    duplicate = copy.deepcopy(clean)
    created = copy.deepcopy(duplicate[0])
    created["kind"] = "agent/created"
    duplicate.insert(1, created)
    duplicate.insert(2, copy.deepcopy(created))
    issues = validate_events(duplicate)
    assert any("agent/created 重复" in issue["msg"] for issue in issues)

    other_owner = copy.deepcopy(clean)
    other_owner.insert(1, {
        "kind": "agent/created", "agent_id": "child-1",
        "parent_id": header["agent_id"], "root_id": header["root_id"],
        "name": "child", "depth": 1, "session_id": header["session_id"],
    })
    issues = validate_events(other_owner)
    assert any("会话只能归属一个 Agent" in issue["msg"] for issue in issues)

    bad_header = [dict(copy.deepcopy(header), agent_id="")]
    bad_header.extend(copy.deepcopy(clean[1:]))
    issues = validate_events(bad_header)
    assert any("session/start 的 Agent 身份无效" in issue["msg"]
               for issue in issues)

    bad_session = copy.deepcopy(clean)
    bad_session.insert(1, {
        "kind": "agent/created", "agent_id": header["agent_id"],
        "parent_id": None, "root_id": header["root_id"],
        "name": header["name"], "depth": 0, "session_id": "other-session",
    })
    issues = validate_events(bad_session)
    assert any("agent/created 的 session_id" in issue["msg"]
               for issue in issues)
    log.close()


def test_v2_log_without_agent_identity_remains_valid(tmp_path: Path) -> None:
    log = RunLog.create(tmp_path / "logs")
    session = Session(log=log)
    _valid_turn(session)
    events = copy.deepcopy(session.events)
    session.close()
    v2_header = {
        "kind": "session/start", "v": 2, "session_id": events[0].get("session_id", "old"),
        "schema": "bwrap-agent.event-log", "pid": 1,
    }
    stripped = [{k: v for k, v in event.items() if k != "agent_id"}
                for event in events]
    assert validate_events([v2_header, *stripped]) == []


def test_identity_does_not_enter_model_messages() -> None:
    agent = AgentDescriptor.root(agent_id="secret-agent-id",
                                 name="secret-agent-name")
    session = Session(agent=agent)
    _valid_turn(session, "hello")
    payload = json.dumps(render(session.events), ensure_ascii=False)
    assert "secret-agent-id" not in payload
    assert "secret-agent-name" not in payload
    assert "agent_id" not in payload
