"""Preset 注册表、spawn 解析与 resume 不重解析测试。"""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest

from bwrap_agent.core import tools
from bwrap_agent.core.isolation.policy import Policy
from bwrap_agent.core.runtime import AgentRuntime
from bwrap_agent.core.runtime.agent import AgentDescriptor
from bwrap_agent.core.runtime.presets import (
    PresetError, PresetPrompt, get_preset, load_presets,
)
from bwrap_agent.core.tools.registry import ToolScope
from bwrap_agent.core.tools.runtime import ToolRuntime
from bwrap_agent.llm.prompts import PromptSpec
from bwrap_agent.loop import entry as loop_entry
from bwrap_agent.session.runlog import RunLog


SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"],
}


def _write_preset(project: Path, preset_id: str, data: dict) -> Path:
    (project / ".git").mkdir(exist_ok=True)
    directory = project / ".dsh" / "presets"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{preset_id}.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _test_policy(tmp_path: Path, mode: str = "workspace-write") -> Policy:
    return Policy(
        mode=mode, writable=(tmp_path,), ro_roots=(tmp_path,),
        cwd=tmp_path, memory_dir=tmp_path)


def _root_runtime(tmp_path: Path):
    policy = _test_policy(tmp_path)
    scope = ToolScope(permission_mode="workspace-write", allowed_names=None)
    descriptor = AgentDescriptor.root(
        agent_id="root-preset", name="main", policy=policy, tool_scope=scope)
    runtime = AgentRuntime(max_agents=4, max_depth=1)
    root = runtime.create_root(descriptor=descriptor)
    return runtime, root, policy, scope


def test_preset_loader_builtin_project_override_and_validation(tmp_path: Path) -> None:
    assert "standard" in load_presets(tmp_path)
    _write_preset(tmp_path, "reviewer", {
        "description": "review",
        "prompt": {"base": "review base", "suffix": " --review"},
        "model": {"model": "preset-model", "temperature": 0.2},
        "tool_scope": {
            "permission_mode": "read-only",
            "allowed_tools": ["read_file"],
        },
        "output_schema": SCHEMA,
    })
    presets = load_presets(tmp_path)
    assert presets["reviewer"].prompt == PresetPrompt("review base", " --review")
    assert presets["reviewer"].model.updates() == {
        "model": "preset-model", "temperature": 0.2,
    }
    _write_preset(tmp_path, "standard", {"description": "project standard"})
    assert load_presets(tmp_path)["standard"].description == "project standard"
    with pytest.raises(PresetError, match="未知 preset"):
        get_preset("missing", tmp_path)
    _write_preset(tmp_path, "bad", {"unknown": True})
    with pytest.raises(PresetError, match="不支持的字段"):
        load_presets(tmp_path)

def test_spawn_agent_applies_project_preset(tmp_path: Path) -> None:
    _write_preset(tmp_path, "reviewer", {
        "prompt": {"base": "review base", "suffix": " --review"},
        "model": {"model": "preset-model", "temperature": 0.2},
        "tool_scope": {
            "permission_mode": "read-only",
            "allowed_tools": ["read_file"],
        },
        "output_schema": SCHEMA,
    })
    runtime, root, policy, _scope = _root_runtime(tmp_path)
    seen: dict = {}

    def fake_run_turn(task, **kwargs):
        seen["task"] = task
        seen.update(kwargs)
        return "done"

    try:
        with mock.patch.object(loop_entry, "run_turn", side_effect=fake_run_turn):
            out = tools.run_tool(
                "spawn_agent",
                {"prompt": "审查改动", "name": "reviewer-child", "preset": "reviewer"},
                policy,
                runtime=ToolRuntime(agents=runtime, agent_id=root.agent_id),
            )
            assert "已启动子 agent" in out
            child = runtime.children(root.agent_id)[0]
            assert child.wait(timeout=2) == "done"
    finally:
        runtime.close()

    desc = child.descriptor
    assert desc.preset == "reviewer"
    assert desc.prompt == PromptSpec(base="review base", suffix=" --review")
    assert desc.model is not None
    assert desc.model.model == "preset-model"
    assert desc.model.temperature == 0.2
    assert desc.tool_scope == ToolScope(
        permission_mode="read-only",
        allowed_names=frozenset({"read_file"}))
    assert desc.output_schema == SCHEMA
    assert desc.policy is not None
    assert desc.policy.mode == "read-only"
    assert desc.policy.deadline is None
    assert seen["task"] == "审查改动"
    assert seen["prompt_spec"] == desc.prompt
    assert seen["model_settings"].model == "preset-model"
    assert seen["tool_scope"] == desc.tool_scope
    assert seen["output_schema"] == SCHEMA
    assert seen["policy"].mode == "read-only"


def test_spawn_agent_uses_preset_budget_as_upper_bound(tmp_path: Path) -> None:
    _write_preset(tmp_path, "worker", {
        "budget": {"max_steps": 12, "max_seconds": 34},
        "tool_scope": {
            "permission_mode": "read-only",
            "allowed_tools": ["read_file"],
        },
    })
    runtime, root, policy, _scope = _root_runtime(tmp_path)
    seen: list[dict] = []

    def fake_run_turn(task, **kwargs):
        seen.append(kwargs)
        return "done"

    try:
        with mock.patch.object(loop_entry, "run_turn", side_effect=fake_run_turn):
            for index, extra in enumerate([
                {},
                {"max_steps": 5, "max_seconds": 10},
                {"max_steps": 99, "max_seconds": 100},
            ]):
                out = tools.run_tool(
                    "spawn_agent",
                    {
                        "prompt": "任务",
                        "name": f"worker-{index}",
                        "preset": "worker",
                        **extra,
                    },
                    policy,
                    runtime=ToolRuntime(agents=runtime, agent_id=root.agent_id),
                )
                assert "已启动子 agent" in out
                child = runtime.children(root.agent_id)[-1]
                assert child.wait(timeout=2) == "done"
    finally:
        runtime.close()

    assert seen[0]["max_steps"] == 12
    assert seen[0]["max_seconds"] == 34
    assert seen[1]["max_steps"] == 5
    assert seen[1]["max_seconds"] == 10
    assert seen[2]["max_steps"] == 12
    assert seen[2]["max_seconds"] == 34


def test_spawn_agent_rejects_unknown_and_widening_presets(tmp_path: Path) -> None:
    _write_preset(tmp_path, "reviewer", {
        "tool_scope": {
            "permission_mode": "read-only",
            "allowed_tools": ["read_file"],
        },
    })
    _write_preset(tmp_path, "wide", {
        "tool_scope": {"permission_mode": "danger-full-access"},
    })
    runtime, root, policy, _scope = _root_runtime(tmp_path)
    rt = ToolRuntime(agents=runtime, agent_id=root.agent_id)
    try:
        out = tools.run_tool(
            "spawn_agent", {"prompt": "x", "preset": "missing"}, policy, runtime=rt)
        assert "未知 preset" in out
        out = tools.run_tool(
            "spawn_agent",
            {"prompt": "x", "preset": "reviewer", "allowed_tools": ["write_file"]},
            policy, runtime=rt)
        assert "超出父 agent 允许范围" in out
        out = tools.run_tool(
            "spawn_agent",
            {"prompt": "x", "preset": "reviewer", "permission_mode": "workspace-write"},
            policy, runtime=rt)
        assert "不能宽于父 agent" in out
        out = tools.run_tool(
            "spawn_agent", {"prompt": "x", "preset": "wide"}, policy, runtime=rt)
        assert "不能宽于当前策略" in out
        assert runtime.children(root.agent_id) == []
    finally:
        runtime.close()


def test_runtime_spawn_applies_preset_directly(tmp_path: Path) -> None:
    _write_preset(tmp_path, "reviewer", {
        "prompt": {"suffix": " --review"},
        "tool_scope": {
            "permission_mode": "read-only",
            "allowed_tools": ["read_file"],
        },
        "output_schema": SCHEMA,
    })
    runtime, root, _policy, _scope = _root_runtime(tmp_path)
    try:
        child = runtime.spawn(root, name="worker", preset="reviewer")
        assert child.descriptor.prompt is not None
        assert child.descriptor.prompt.suffix == " --review"
        assert child.descriptor.tool_scope == ToolScope(
            permission_mode="read-only",
            allowed_names=frozenset({"read_file"}))
        assert child.descriptor.policy is not None
        assert child.descriptor.policy.mode == "read-only"
        assert child.descriptor.output_schema == SCHEMA
    finally:
        runtime.close()


def test_descriptor_ignores_legacy_role_field() -> None:
    fields = AgentDescriptor.root(agent_id="root-legacy", preset="reviewer").header_fields()
    assert "role" not in fields
    fields["role"] = "旧日志角色标签"
    restored = AgentDescriptor.from_mapping(fields, session_id="s1")
    assert restored.preset == "reviewer"
    assert not hasattr(restored, "role")


def test_preset_is_not_re_resolved_on_resume(tmp_path: Path) -> None:
    preset_path = _write_preset(tmp_path, "reviewer", {
        "prompt": {"base": "review base", "suffix": " --review"},
        "model": {"model": "preset-model", "temperature": 0.2},
        "tool_scope": {
            "permission_mode": "read-only",
            "allowed_tools": ["read_file"],
        },
        "output_schema": SCHEMA,
    })
    policy = _test_policy(tmp_path)
    parent_scope = ToolScope(permission_mode="workspace-write", allowed_names=None)
    root_desc = AgentDescriptor.root(
        session_id="root-preset", agent_id="root-preset", name="main",
        policy=policy, tool_scope=parent_scope)
    root_log = RunLog.create(
        tmp_path / "logs", session_id="root-preset", agent=root_desc)
    root_path = root_log.path
    runtime1 = AgentRuntime(max_agents=4, max_depth=1)
    try:
        root1 = runtime1.create_root(log=root_log, descriptor=root_desc)
        with mock.patch.object(loop_entry, "run_turn", return_value="ok"):
            out = tools.run_tool(
                "spawn_agent",
                {"prompt": "审查", "preset": "reviewer"},
                policy,
                runtime=ToolRuntime(agents=runtime1, agent_id=root1.agent_id),
            )
            assert "已启动子 agent" in out
            child1 = runtime1.children(root1.agent_id)[0]
            assert child1.wait(timeout=2) == "ok"
            child_path = child1.session.path
            expected_prompt = child1.descriptor.prompt
            expected_scope = child1.descriptor.tool_scope
            expected_model = child1.descriptor.model
    finally:
        runtime1.close()

    preset_path.unlink()
    runtime2 = AgentRuntime(max_agents=4, max_depth=1)
    try:
        root2 = runtime2.resume(root_path, policy=policy, tool_scope=parent_scope)
        child2 = runtime2.resume(child_path, parent=root2)
        assert child2.descriptor.prompt == expected_prompt
        assert child2.descriptor.tool_scope == expected_scope
        assert child2.descriptor.model is not None
        assert child2.descriptor.model.model == expected_model.model
        assert child2.descriptor.model.temperature == expected_model.temperature
        assert child2.descriptor.output_schema == SCHEMA
        assert child2.descriptor.preset == "reviewer"
    finally:
        runtime2.close()
