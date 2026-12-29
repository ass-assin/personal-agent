"""通用 validator 链：注册表、preset 配置、structured_output 门禁与继承。"""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest

from bwrap_agent import llm, loop
from bwrap_agent.core import tools
from bwrap_agent.core.isolation.policy import Policy
from bwrap_agent.core.runtime import AgentDescriptor
from bwrap_agent.core.runtime import validators as validators_mod
from bwrap_agent.core.runtime.presets import (
    PresetError, load_presets, resolve_preset,
)
from bwrap_agent.core.runtime.runtime import AgentRuntime
from bwrap_agent.core.tools.registry import ToolScope
from bwrap_agent.core.tools.runtime import ToolRuntime
from bwrap_agent.loop import entry as loop_entry
from bwrap_agent.session.session import Session


SCHEMA = {
    "type": "object",
    "properties": {"score": {"type": "integer"}},
    "required": ["score"],
    "additionalProperties": False,
}


@pytest.fixture
def positive_validator():
    def normalize(config):
        if not isinstance(config, dict) or not isinstance(config.get("field"), str):
            raise ValueError("config.field 必须是非空字符串")
        return {"field": config["field"], "min": int(config.get("min", 0))}

    def check(payload, config, context):
        value = payload.get(config["field"])
        problems = []
        if not isinstance(value, (int, float)) or value < config["min"]:
            problems.append(f"{config['field']} 必须 >= {config['min']}")
        return problems, [{"field": config["field"], "value": value}]

    def prompt(config):
        return f"## 数值校验\n- `{config['field']}` 必须 >= {config['min']}。"

    validators_mod.register_validator(
        "test_positive", normalize=normalize, check=check, prompt=prompt,
        title="数值校验失败", replace=True)
    try:
        yield "test_positive"
    finally:
        validators_mod.unregister_validator("test_positive")


def _policy(tmp_path: Path) -> Policy:
    return Policy(
        mode="workspace-write", writable=(tmp_path,), ro_roots=(tmp_path,),
        cwd=tmp_path, memory_dir=tmp_path)


def _write_preset(project: Path, preset_id: str, data: dict) -> Path:
    (project / ".git").mkdir(exist_ok=True)
    directory = project / ".dsh" / "presets"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{preset_id}.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def test_registry_normalization_and_errors(positive_validator) -> None:
    specs = validators_mod.normalize_validators([
        {"name": positive_validator,
         "config": {"field": "score", "min": 2}},
    ])
    assert specs == [{
        "name": positive_validator,
        "config": {"field": "score", "min": 2},
    }]
    assert validators_mod.normalize_validators(None) is None
    assert validators_mod.normalize_validators([]) == []
    with pytest.raises(ValueError, match="未注册"):
        validators_mod.normalize_validators([{"name": "missing"}])
    with pytest.raises(ValueError, match="不支持的字段"):
        validators_mod.normalize_validators([
            {"name": positive_validator, "extra": 1}])
    with pytest.raises(ValueError, match="配置不合法"):
        validators_mod.normalize_validators([
            {"name": positive_validator, "config": {"field": 1}}])

    def noop(payload, config, context):
        return [], []

    with pytest.raises(ValueError, match="已注册"):
        validators_mod.register_validator(
            positive_validator, check=noop)


def test_removed_evidence_contract_field_is_rejected() -> None:
    with pytest.raises(TypeError):
        AgentDescriptor.root(agent_id="root", evidence_contract={})

    project = Path(__import__("tempfile").mkdtemp())
    (project / ".git").mkdir()
    _write_preset(project, "legacy", {
        "evidence_contract": {"min_evidence": 1},
    })
    with pytest.raises(PresetError, match="不支持的字段"):
        load_presets(project)


def test_runner_custom_validator_gates_commit(positive_validator, tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    sess = Session()
    validator = validators_mod.normalize_validators([
        {"name": positive_validator,
         "config": {"field": "score", "min": 2}},
    ])
    responses = [
        {
            "role": "assistant", "content": "",
            "tool_calls": [{
                "id": "call-bad", "type": "function",
                "function": {"name": "structured_output",
                             "arguments": json.dumps({"score": 1})},
            }],
        },
        {
            "role": "assistant", "content": "",
            "tool_calls": [{
                "id": "call-good", "type": "function",
                "function": {"name": "structured_output",
                             "arguments": json.dumps({"score": 5})},
            }],
        },
    ]

    def fake_complete(messages, specs=None, **kwargs):
        assert "数值校验" in str(messages[0].get("content", ""))
        return responses.pop(0)

    with mock.patch.object(llm, "complete", side_effect=fake_complete):
        runner = loop.TurnRunner(
            sess, policy, verbose=False, output_schema=SCHEMA,
            validators=validator)
        answer = runner.run([], task="任务")

    assert json.loads(answer) == {"score": 5}
    # 第一次非法提交没有生效：工具结果里返回了错误，且只记录一次 structured_output
    tool_results = [
        event for event in sess.events
        if event.get("kind") == "tool/result"
    ]
    assert any("数值校验失败" in json.dumps(event, ensure_ascii=False)
               for event in tool_results)
    events = [event for event in sess.events
              if event.get("kind") == "structured_output"]
    assert len(events) == 1
    assert events[0]["value"] == {"score": 5}
    assert events[0]["validators"][0]["name"] == positive_validator
    assert events[0]["validators"][0]["records"] == [
        {"field": "score", "value": 5}]


def test_runner_custom_validator_rejects_without_commit(
        positive_validator, tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    sess = Session()
    capture = {
        "schema": SCHEMA, "called": False, "value": None, "session": sess,
        "validators": validators_mod.normalize_validators([
            {"name": positive_validator,
             "config": {"field": "score", "min": 2}},
        ]),
    }
    result = tools.run_tool(
        "structured_output", {"score": 1}, policy,
        runtime=ToolRuntime(output_capture=capture))
    assert "数值校验失败" in result
    assert capture["called"] is False
    assert "value" not in capture or capture["value"] is None


def test_preset_validators_parse_resolve_and_disable(positive_validator) -> None:
    project = Path(__import__("tempfile").mkdtemp())
    (project / ".git").mkdir()
    _write_preset(project, "checker", {
        "validators": [{"name": positive_validator,
                        "config": {"field": "score", "min": 1}}],
    })
    presets = load_presets(project)
    preset = presets["checker"]
    assert preset.validators == [{
        "name": positive_validator,
        "config": {"field": "score", "min": 1},
    }]

    root = AgentDescriptor.root(
        agent_id="root",
        validators=[{"name": "evidence", "config": {"min_evidence": 1}}],
    )
    policy = _policy(project)
    resolved = resolve_preset(root, "checker", policy=policy)
    assert resolved.validators == preset.validators
    # preset 未配置 validators 时返回 None（由子 agent 继承父链）
    _write_preset(project, "plain", {"description": "plain"})
    assert resolve_preset(root, "plain", policy=policy).validators is None
    # 显式空列表用于清空继承链
    _write_preset(project, "empty", {"validators": []})
    assert resolve_preset(root, "empty", policy=policy).validators == []



def test_descriptor_inheritance_header_roundtrip(positive_validator) -> None:
    chain = validators_mod.normalize_validators([
        {"name": positive_validator,
         "config": {"field": "score", "min": 1}},
    ])
    root = AgentDescriptor.root(agent_id="root", validators=chain)
    child = AgentDescriptor.child(root, name="child")
    assert child.validators == chain
    overridden = AgentDescriptor.child(root, name="override", validators=[])
    assert overridden.validators == []
    fields = root.header_fields()
    assert fields["validators"] == chain
    restored = AgentDescriptor.from_mapping(fields, session_id="root")
    assert restored.validators == chain


def test_spawn_inherits_validators_and_preset_overrides(positive_validator) -> None:
    project = Path(__import__("tempfile").mkdtemp())
    _write_preset(project, "checker", {
        "validators": [{"name": positive_validator,
                        "config": {"field": "score", "min": 3}}],
    })
    policy = _policy(project)
    chain = validators_mod.normalize_validators([
        {"name": positive_validator,
         "config": {"field": "score", "min": 1}},
    ])
    descriptor = AgentDescriptor.root(
        agent_id="root-preset", name="main", policy=policy,
        tool_scope=ToolScope(permission_mode="workspace-write", allowed_names=None),
        validators=chain)
    runtime = AgentRuntime(max_agents=4, max_depth=1)
    root = runtime.create_root(descriptor=descriptor)

    def fake_run_turn(task, **kwargs):
        return "done"

    try:
        with mock.patch.object(loop_entry, "run_turn", side_effect=fake_run_turn):
            out = tools.run_tool(
                "spawn_agent",
                {"prompt": "干活", "name": "child-a"},
                policy,
                runtime=ToolRuntime(agents=runtime, agent_id=root.agent_id),
            )
            assert "已启动子 agent" in out
            child_a = runtime.children(root.agent_id)[0]
            assert child_a.wait(timeout=2) == "done"

            out = tools.run_tool(
                "spawn_agent",
                {"prompt": "校验", "name": "child-b", "preset": "checker"},
                policy,
                runtime=ToolRuntime(agents=runtime, agent_id=root.agent_id),
            )
            assert "已启动子 agent" in out
            child_b = runtime.children(root.agent_id)[1]
            assert child_b.wait(timeout=2) == "done"
    finally:
        runtime.close()

    assert child_a.descriptor.validators == chain
    assert child_b.descriptor.validators == [{
        "name": positive_validator,
        "config": {"field": "score", "min": 3},
    }]
