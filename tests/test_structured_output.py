"""结构化输出：descriptor、工具暴露、schema 校验、收口与冷恢复。"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from unittest import mock

import pytest

from bwrap_agent import llm, loop
from bwrap_agent.app import cli as cli_mod
from bwrap_agent.core import tools
from bwrap_agent.core.isolation.policy import build_policy
from bwrap_agent.core.runtime import AgentDescriptor, AgentRuntime
from bwrap_agent.core.tools.registry import ToolScope
from bwrap_agent.core.tools.runtime import ToolRuntime
from bwrap_agent.loop import entry as loop_entry
from bwrap_agent.session.runlog import RunLog
from bwrap_agent.session.session import Session, load as load_session


SCHEMA = {
    "type": "object",
    "properties": {
        "answer": {"type": "string"},
        "score": {"type": "integer", "minimum": 0},
    },
    "required": ["answer", "score"],
    "additionalProperties": False,
}


def test_cli_resume_restores_persisted_output_schema(tmp_path: Path) -> None:
    schema = {
        "type": "object",
        "properties": {"answer": {"type": "string"}},
        "required": ["answer"],
        "additionalProperties": False,
    }
    log = RunLog.create(
        tmp_path / "logs", session_id="root-cli-schema",
        agent=AgentDescriptor.root(
            session_id="root-cli-schema", agent_id="root-cli-schema",
            name="main", output_schema=schema))
    sess = Session(log=log)
    sess.turn_start("恢复并运行", mode="workspace-write")
    sess.assistant({
        "role": "assistant", "content": "",
        "tool_calls": [{
            "id": "call-open", "type": "function",
            "function": {"name": "read_file", "arguments": '{"path": "/a"}'},
        }],
    }, step=1)
    path = log.path
    sess.close()

    options = cli_mod._parse_args([
        "--resume", str(path), "--quiet", "--max-steps", "1", "--no-mcp",
    ])
    seen: dict = {}

    def fake_run_turn(task, **kwargs):
        seen["output_schema"] = kwargs.get("output_schema")
        seen["agent_schema"] = kwargs["turn_session"].agent.output_schema
        return "完成"

    mcp = mock.Mock()
    mcp.restore.return_value = 0
    with mock.patch.object(cli_mod, "_build_policy_for_mode",
                           return_value=_policy(tmp_path)), \
            mock.patch.object(cli_mod, "_open_mcp", return_value=mcp), \
            mock.patch.object(cli_mod.loop, "run_turn", side_effect=fake_run_turn):
        assert cli_mod._resume(options) == 0

    assert seen["output_schema"] == schema
    assert seen["agent_schema"] == schema


def test_cli_resume_cold_child_receives_message_and_returns_structured_result(
        tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    root_desc = AgentDescriptor.root(
        session_id="root-cli-child", agent_id="root-cli-child", name="main",
        policy=policy)
    root_log = RunLog.create(
        tmp_path / "logs", session_id="root-cli-child", agent=root_desc)
    runtime1 = AgentRuntime(max_agents=4, max_depth=1)
    try:
        root1 = runtime1.create_root(log=root_log, descriptor=root_desc)
        child1 = runtime1.spawn(
            root1, name="worker", output_schema=SCHEMA)
        child_path = child1.session.path
        assert child_path is not None
        root1.session.turn_start("父任务", mode="workspace-write")
    finally:
        runtime1.close()

    options = cli_mod._parse_args([
        "--resume", str(root_log.path), "--quiet",
        "--max-steps", "4", "--no-mcp",
    ])
    lock = threading.Lock()

    def fake_complete(messages, specs=None, **kwargs):
        names = {spec["function"]["name"] for spec in (specs or [])}
        if "structured_output" in names:
            with lock:
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": "call-child",
                        "type": "function",
                        "function": {
                            "name": "structured_output",
                            "arguments": json.dumps(
                                {"answer": "子结果", "score": 3},
                                ensure_ascii=False),
                        },
                    }],
                }
        if any(message.get("role") == "tool"
               and "子结果" in str(message.get("content", ""))
               for message in messages):
            return {"role": "assistant", "content": "父完成"}
        with lock:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call-send",
                        "type": "function",
                        "function": {
                            "name": "send_message",
                            "arguments": json.dumps(
                                {"target": "worker", "message": "继续"},
                                ensure_ascii=False),
                        },
                    },
                    {
                        "id": "call-wait",
                        "type": "function",
                        "function": {
                            "name": "wait_agent",
                            "arguments": json.dumps(
                                {"target": "worker"}, ensure_ascii=False),
                        },
                    },
                ],
            }

    with mock.patch.object(llm, "complete", side_effect=fake_complete):
        assert cli_mod._resume(options) == 0

    root_events = load_session(root_log.path)
    wait_results = [
        event for event in root_events
        if event.get("kind") == "tool/result" and event.get("name") == "wait_agent"
    ]
    assert wait_results
    assert "子结果" in wait_results[-1].get("content", "")
    assert any(
        '"structured_output": {"answer": "子结果", "score": 3}'
        in str(event.get("content", ""))
        for event in root_events
        if event.get("kind") == "user/inject")
    child_events = load_session(child_path)
    structured = [
        event for event in child_events
        if event.get("kind") == "structured_output"
    ]
    assert structured and structured[-1]["value"] == {"answer": "子结果", "score": 3}
    assert any(
        event.get("kind") == "turn/end" and event.get("reason") == "completed"
        for event in child_events)


def _policy(tmp_path: Path):
    return build_policy("workspace-write", workdir=tmp_path)


def test_descriptor_output_schema_validation_and_header_roundtrip() -> None:
    desc = AgentDescriptor.root(agent_id="root", output_schema=SCHEMA)
    assert desc.header_fields()["output_schema"] == SCHEMA
    restored = AgentDescriptor.from_mapping(
        {**desc.header_fields(), "session_id": "root"}, session_id="root")
    assert restored.output_schema == SCHEMA
    # 外部修改原 schema 不影响 descriptor 内的副本
    SCHEMA["properties"]["answer"]["type"] = "number"
    try:
        assert desc.output_schema["properties"]["answer"]["type"] == "string"
    finally:
        SCHEMA["properties"]["answer"]["type"] = "string"

    with pytest.raises(ValueError, match="根类型必须是 object"):
        AgentDescriptor.root(agent_id="bad", output_schema={"type": "string"})
    with pytest.raises(ValueError, match="JSON Schema 对象"):
        AgentDescriptor.root(agent_id="bad", output_schema="not-a-schema")
    child = AgentDescriptor.child(desc, name="worker")
    assert child.output_schema is None
    child_with_schema = AgentDescriptor.child(
        desc, name="worker2", output_schema=SCHEMA)
    assert child_with_schema.output_schema == SCHEMA


def test_structured_output_hidden_without_schema_and_visible_with_schema(
        tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    sess = Session()
    sess.turn_start("任务")
    plain = loop.TurnRunner(sess, policy, verbose=False)
    assert all(spec["function"]["name"] != "structured_output"
               for spec in plain.specs)
    struct = loop.TurnRunner(sess, policy, verbose=False, output_schema=SCHEMA)
    spec = next(spec for spec in struct.specs
                if spec["function"]["name"] == "structured_output")
    assert spec["function"]["parameters"] == SCHEMA
    assert tools.TOOL_PERMISSIONS["structured_output"] == "read"
    assert not tools.TOOL_REGISTRY["structured_output"].concurrency_safe({})
    # 未经 output_schema 配置时直接调用应明确拒绝
    out = tools.run_tool(
        "structured_output", {}, policy,
        runtime=ToolRuntime(output_capture=None))
    assert "没有配置结构化输出模式" in out


def test_structured_output_validates_schema_then_closes_turn(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    sess = Session()
    sess.turn_start("任务")
    calls = {"n": 0}

    def fake_complete(messages, specs=None, **kwargs):
        calls["n"] += 1
        tool_spec = next(spec for spec in specs
                         if spec["function"]["name"] == "structured_output")
        assert tool_spec["function"]["parameters"] == SCHEMA
        if calls["n"] == 1:
            payload = {"answer": 123, "score": 1}
        else:
            payload = {"answer": "完成", "score": 7}
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": f"call-{calls['n']}",
                "type": "function",
                "function": {
                    "name": "structured_output",
                    "arguments": json.dumps(payload, ensure_ascii=False),
                },
            }],
        }

    with mock.patch.object(llm, "complete", side_effect=fake_complete):
        runner = loop.TurnRunner(
            sess, policy, verbose=False, output_schema=SCHEMA)
        answer = runner.run([], task="任务")
    assert calls["n"] == 2
    assert json.loads(answer) == {"answer": "完成", "score": 7}
    assert any(
        event.get("kind") == "tool/result"
        and event.get("name") == "structured_output"
        and "参数不合法" in event.get("content", "")
        for event in sess.events)
    structured = [event for event in sess.events
                  if event.get("kind") == "structured_output"]
    assert len(structured) == 1
    assert structured[0]["value"] == {"answer": "完成", "score": 7}
    ends = [event for event in sess.events
            if event.get("kind") == "turn/end"]
    assert ends and ends[-1]["reason"] == "completed"
    # 最终结果进入历史，后续 turn / resume 能看到
    rendered = sess.render()
    assert any(message.get("role") == "assistant"
               and message.get("content") == answer for message in rendered)


def test_calls_after_structured_output_are_skipped_but_paired(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    sess = Session()
    sess.turn_start("任务")

    def fake_complete(messages, specs=None, **kwargs):
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call-structured",
                    "type": "function",
                    "function": {
                        "name": "structured_output",
                        "arguments": json.dumps(
                            {"answer": "完成", "score": 1}, ensure_ascii=False),
                    },
                },
                {
                    "id": "call-read",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": json.dumps({"path": "/not-executed"}),
                    },
                },
            ],
        }

    with mock.patch.object(llm, "complete", side_effect=fake_complete):
        runner = loop.TurnRunner(
            sess, policy, verbose=False, output_schema=SCHEMA)
        answer = runner.run([], task="任务")
    assert json.loads(answer) == {"answer": "完成", "score": 1}
    results = [event for event in sess.events
               if event.get("kind") == "tool/result"]
    assert [event.get("tool_call_id") for event in results] == [
        "call-structured", "call-read"]
    assert "后续工具调用不再执行" in results[1]["content"]


def test_runtime_cold_resume_preserves_output_schema_and_passes_to_turn(
        tmp_path: Path) -> None:
    root_log = RunLog.create(tmp_path / "logs", session_id="root-schema")
    runtime = AgentRuntime(max_agents=4, max_depth=1)
    root = runtime.create_root(log=root_log)
    child = runtime.spawn(root, name="worker", output_schema=SCHEMA)
    child_path = child.session.path
    assert child_path is not None
    assert child.descriptor.output_schema == SCHEMA
    runtime.close()

    runtime2 = AgentRuntime(max_agents=4, max_depth=1)
    try:
        root2 = runtime2.resume(root_log.path)
        child2 = runtime2.resume(agent_id=child.agent_id, parent=root2)
        assert child2.descriptor.output_schema == SCHEMA
        seen: dict = {}

        def fake_run_turn(task, **kwargs):
            seen["output_schema"] = kwargs.get("output_schema")
            return json.dumps({"answer": "resumed", "score": 3})

        with mock.patch.object(loop_entry, "run_turn", side_effect=fake_run_turn):
            assert runtime2.run_turn(child2, "继续") == json.dumps(
                {"answer": "resumed", "score": 3})
        assert seen["output_schema"] == SCHEMA
    finally:
        runtime2.close()


def test_spawn_tool_validates_and_passes_output_schema(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    runtime = AgentRuntime(max_agents=4, max_depth=1)
    root = runtime.create_root()
    try:
        rt = ToolRuntime(agents=runtime, agent_id=root.agent_id)
        bad = tools.run_tool(
            "spawn_agent",
            {"prompt": "x", "output_schema": {"type": "string"}},
            policy, runtime=rt)
        assert "根类型必须是 object" in bad
        seen: dict = {}

        def fake_run_turn(task, **kwargs):
            seen["output_schema"] = kwargs.get("output_schema")
            return '{"answer":"ok","score":2}'

        with mock.patch.object(loop_entry, "run_turn", side_effect=fake_run_turn):
            out = tools.run_tool(
                "spawn_agent",
                {"prompt": "x", "name": "worker", "output_schema": SCHEMA},
                policy, runtime=rt)
            assert "已启动子 agent" in out
            child = runtime.children(root.agent_id)[0]
            assert child.wait(timeout=3) == '{"answer":"ok","score":2}'
        assert seen["output_schema"] == SCHEMA
        assert child.descriptor.output_schema == SCHEMA
    finally:
        runtime.close()


def test_plain_text_without_structured_output_is_rejected(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    sess = Session()
    sess.turn_start("任务")
    calls = {"n": 0}

    def fake_complete(messages, specs=None, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            assert any("必须调用 structured_output" in str(m.get("content", ""))
                       for m in messages if m.get("role") == "user"
                       ) is False
            return {"role": "assistant", "content": "普通文本回答"}
        assert any("必须调用 structured_output" in str(m.get("content", ""))
                   for m in messages if m.get("role") == "user")
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "call-after-reject",
                "type": "function",
                "function": {
                    "name": "structured_output",
                    "arguments": json.dumps(
                        {"answer": "补救", "score": 2}, ensure_ascii=False),
                },
            }],
        }

    with mock.patch.object(llm, "complete", side_effect=fake_complete):
        runner = loop.TurnRunner(
            sess, policy, verbose=False, output_schema=SCHEMA)
        answer = runner.run([], task="任务")
    assert calls["n"] == 2
    assert json.loads(answer) == {"answer": "补救", "score": 2}
    assert any(event.get("kind") == "notice"
               and "必须调用 structured_output" in event.get("content", "")
               for event in sess.events)
    ends = [event for event in sess.events
            if event.get("kind") == "turn/end"]
    assert ends and ends[-1]["reason"] == "completed"


def test_duplicate_structured_output_calls_are_rejected(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    sess = Session()
    sess.turn_start("任务")

    def fake_complete(messages, specs=None, **kwargs):
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call-s1",
                    "type": "function",
                    "function": {
                        "name": "structured_output",
                        "arguments": json.dumps(
                            {"answer": "第一", "score": 1}, ensure_ascii=False),
                    },
                },
                {
                    "id": "call-s2",
                    "type": "function",
                    "function": {
                        "name": "structured_output",
                        "arguments": json.dumps(
                            {"answer": "第二", "score": 2}, ensure_ascii=False),
                    },
                },
            ],
            "finish_reason": "tool_calls",
        }

    with mock.patch.object(llm, "complete", side_effect=fake_complete):
        runner = loop.TurnRunner(
            sess, policy, verbose=False, output_schema=SCHEMA)
        answer = runner.run([], task="任务")
    assert json.loads(answer) == {"answer": "第一", "score": 1}
    results = [event for event in sess.events
               if event.get("kind") == "tool/result"]
    assert [event.get("tool_call_id") for event in results] == [
        "call-s1", "call-s2"]
    assert "不再执行" in results[1]["content"]


def test_output_schema_can_change_between_turns_on_same_session(
        tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    sess = Session()
    schema2 = {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}},
        "required": ["ok"],
        "additionalProperties": False,
    }
    seen_specs: list = []

    def fake_complete(messages, specs=None, **kwargs):
        structured = next(
            spec for spec in specs or []
            if spec["function"]["name"] == "structured_output")
        parameters = structured["function"]["parameters"]
        seen_specs.append(parameters)
        if parameters.get("properties", {}).get("ok"):
            payload = {"ok": True}
        else:
            payload = {"answer": "a", "score": 1}
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "call-schema",
                "type": "function",
                "function": {
                    "name": "structured_output",
                    "arguments": json.dumps(payload, ensure_ascii=False),
                },
            }],
        }

    with mock.patch.object(llm, "complete", side_effect=fake_complete):
        sess.turn_start("第一轮")
        runner1 = loop.TurnRunner(
            sess, policy, verbose=False, output_schema=SCHEMA)
        assert json.loads(runner1.run([], task="第一轮")) == {
            "answer": "a", "score": 1}
        sess.turn_end("completed")
        sess.turn_start("第二轮")
        runner2 = loop.TurnRunner(
            sess, policy, verbose=False, output_schema=schema2)
        assert json.loads(runner2.run([], task="第二轮")) == {"ok": True}
    assert seen_specs[0] == SCHEMA
    assert seen_specs[1] == schema2


def test_output_schema_rejects_invalid_nested_definitions() -> None:
    bad_schemas = [
        {
            "type": "object",
            "properties": {"x": {"type": "bogus"}},
        },
        {
            "type": "object",
            "properties": {"x": {"type": "string", "pattern": "^a$"}},
        },
        {
            "type": "object",
            "properties": {"x": {"properties": {}}},
        },
        {
            "type": "object",
            "properties": {"x": {"type": "array", "items": {"type": "integer"},
                                 "minItems": 2, "maxItems": 1}},
        },
    ]
    for bad in bad_schemas:
        with pytest.raises(ValueError):
            AgentDescriptor.root(agent_id="bad-nested", output_schema=bad)
