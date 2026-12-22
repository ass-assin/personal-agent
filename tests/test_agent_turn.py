"""AgentRuntime.start_turn / run_turn：真实 turn 入口与父子通知测试。"""

from __future__ import annotations

import threading
from unittest import mock

import pytest

from bwrap_agent.core.interaction.inbox import InboxMessage, render_inbox_content
from bwrap_agent.core.isolation.policy import build_policy
from bwrap_agent.core.runtime import AgentDescriptor, AgentRuntime
from bwrap_agent.loop import entry as loop_entry
from bwrap_agent.loop.helpers import TurnCancelled


def _runtime() -> tuple[AgentRuntime, object, object]:
    runtime = AgentRuntime(max_agents=4, max_depth=1)
    root = runtime.create_root(descriptor=AgentDescriptor.root(agent_id="root-1"))
    child = runtime.spawn(root, name="worker", agent_id="worker-1")
    return runtime, root, child


def test_child_turn_uses_own_session_and_notifies_idle_parent() -> None:
    runtime, root, child = _runtime()
    calls: list[tuple[str, dict]] = []

    def fake_run_turn(task, **kwargs):
        calls.append((task, kwargs))
        return "子任务完成"

    with mock.patch.object(loop_entry, "run_turn", side_effect=fake_run_turn):
        handle = runtime.start_turn(child, "处理子任务")
        assert handle.wait(timeout=2) == "子任务完成"

    task, kwargs = calls[0]
    assert task == "处理子任务"
    assert kwargs["turn_session"] is child.session
    assert kwargs["inbox"] is child.inbox
    assert kwargs["verbose"] is False
    message = root.inbox.pop_queued()
    assert message is not None
    assert message.kind == "notice"
    assert message.sender == "worker"
    assert message.source_type == "agent"
    assert message.text == "子任务完成"
    runtime.close()


def test_blocking_run_turn_returns_answer_and_handles_empty_answer() -> None:
    runtime, root, child = _runtime()

    with mock.patch.object(loop_entry, "run_turn", return_value="done"):
        assert runtime.run_turn(child, "任务") == "done"
    assert root.inbox.pop_queued().text == "done"

    with mock.patch.object(loop_entry, "run_turn", return_value="   "):
        assert runtime.run_turn(child, "空回答") == "   "
    assert root.inbox.pop_queued().text == "子 agent 已完成，但没有返回文本"
    runtime.close()


def test_failed_child_turn_notifies_parent_and_propagates_error() -> None:
    runtime, root, child = _runtime()

    def boom(task, **kwargs):
        raise ValueError("模型不可用")

    with mock.patch.object(loop_entry, "run_turn", side_effect=boom):
        runtime.start_turn(child, "会失败的任务")
        with pytest.raises(ValueError, match="模型不可用"):
            child.wait(timeout=2)

    message = root.inbox.pop_queued()
    assert message is not None
    assert message.kind == "notice"
    assert "执行失败" in message.text
    assert "ValueError: 模型不可用" in message.text
    assert child.state == "idle"
    assert isinstance(child.last_error, ValueError)
    runtime.close()


def test_running_parent_receives_steering_notice() -> None:
    runtime, root, child = _runtime()
    started = threading.Event()
    release = threading.Event()

    def parent_work(h):
        started.set()
        release.wait(timeout=2)
        return "parent done"

    root.start(parent_work)
    assert started.wait(timeout=2)
    with mock.patch.object(loop_entry, "run_turn", return_value="子回答"):
        runtime.start_turn(child, "子任务")
        assert child.wait(timeout=2) == "子回答"

    steering = root.inbox.peek_steering()
    assert len(steering) == 1
    assert steering[0].kind == "steer"
    assert steering[0].sender == "worker"
    assert steering[0].text == "子回答"
    assert root.inbox.queued_count == 0
    release.set()
    assert root.wait(timeout=2) == "parent done"
    runtime.close()


def test_descriptor_config_inherited_and_overridable() -> None:
    runtime = AgentRuntime(max_depth=1)
    policy = object()
    model = object()
    prompt = object()
    tool_scope = object()
    root_desc = AgentDescriptor.root(
        agent_id="root-1", policy=policy, model=model, prompt=prompt,
        tool_scope=tool_scope,
    )
    root = runtime.create_root(descriptor=root_desc)
    child = runtime.spawn(root, name="worker", agent_id="worker-1")
    captured: dict = {}

    def fake_run_turn(task, **kwargs):
        captured.update(kwargs)
        return "ok"

    with mock.patch.object(loop_entry, "run_turn", side_effect=fake_run_turn):
        assert runtime.run_turn(child, "任务") == "ok"
    assert captured["policy"] is policy
    assert captured["model_settings"] is model
    assert captured["prompt_spec"] is prompt
    assert captured["tool_scope"] is tool_scope

    override_policy = object()
    override_model = object()
    override_prompt = object()
    captured.clear()
    with mock.patch.object(loop_entry, "run_turn", side_effect=fake_run_turn):
        assert runtime.run_turn(
            child, "任务", policy=override_policy,
            model_settings=override_model, prompt_spec=override_prompt,
        ) == "ok"
    assert captured["policy"] is override_policy
    assert captured["model_settings"] is override_model
    assert captured["prompt_spec"] is override_prompt
    runtime.close()


def test_child_turn_inherits_shared_dependencies_and_denies_approval() -> None:
    runtime, root, child = _runtime()
    mcp = object()
    pipeline = object()
    run_config = object()
    model_settings = object()
    prompt_spec = object()
    shared_approve = mock.Mock(return_value=True)

    def ask_handler(req):
        return "ok"

    runtime.configure_dependencies(
        mcp=mcp,
        tool_pipeline=pipeline,
        run_config=run_config,
        model_settings=model_settings,
        prompt_spec=prompt_spec,
        approve=shared_approve,
        ask_handler=ask_handler,
    )
    captured: dict = {}

    def fake_run_turn(task, **kwargs):
        captured.update(kwargs)
        return "ok"

    with mock.patch.object(loop_entry, "run_turn", side_effect=fake_run_turn):
        assert runtime.run_turn(
            child, "任务", max_steps=5, max_seconds=1.5,
            approve=mock.Mock(return_value=True),
        ) == "ok"

    assert captured["mcp"] is mcp
    assert captured["jobs"] is child.session.jobs
    assert captured["jobs"] is not root.session.jobs
    assert captured["tool_pipeline"] is pipeline
    assert captured["run_config"] is run_config
    assert captured["model_settings"] is model_settings
    assert captured["prompt_spec"] is prompt_spec
    assert captured["ask_handler"] is ask_handler
    assert captured["max_steps"] == 5
    assert captured["max_seconds"] == 1.5
    assert captured["approve"](object()) is False
    shared_approve.assert_not_called()
    runtime.close()


def test_child_policy_cannot_widen(tmp_path) -> None:
    runtime = AgentRuntime(max_agents=4, max_depth=1)
    root = runtime.create_root(descriptor=AgentDescriptor.root(
        agent_id="root-policy",
        policy=build_policy("read-only", workdir=tmp_path),
    ))
    with pytest.raises(ValueError, match="不能宽于"):
        runtime.spawn(
            root, name="bad",
            policy=build_policy("workspace-write", workdir=tmp_path),
        )
    child = runtime.spawn(root, name="ok")
    with pytest.raises(ValueError, match="不能宽于"):
        runtime.start_turn(
            child, "任务",
            policy=build_policy("danger-full-access", workdir=tmp_path),
        )
    runtime.close()


def test_root_turn_has_no_parent_notice() -> None:
    runtime = AgentRuntime()
    root = runtime.create_root(descriptor=AgentDescriptor.root(agent_id="root-1"))
    with mock.patch.object(loop_entry, "run_turn", return_value="root answer"):
        assert runtime.run_turn(root, "根任务") == "root answer"
    assert root.inbox.queued_count == 0
    assert root.inbox.steering_count == 0
    runtime.close()


def test_notify_parent_can_be_disabled_and_inputs_validated() -> None:
    runtime, root, child = _runtime()
    with mock.patch.object(loop_entry, "run_turn", return_value="done"):
        assert runtime.run_turn(child, "任务", notify_parent=False) == "done"
    assert root.inbox.queued_count == 0
    with pytest.raises(ValueError, match="task"):
        runtime.start_turn(child, "   ")
    other = AgentRuntime()
    foreign = other.create_root(descriptor=AgentDescriptor.root(agent_id="other-1"))
    with pytest.raises(ValueError, match="不属于当前 runtime"):
        runtime.start_turn(foreign, "任务")
    other.close()
    runtime.close()


def test_leftover_steering_is_requeued_after_turn() -> None:
    runtime, root, child = _runtime()

    def fake_run_turn(task, **kwargs):
        child.inbox.put(InboxMessage("迟到补充", kind="steer", sender="user"))
        return "done"

    with mock.patch.object(loop_entry, "run_turn", side_effect=fake_run_turn):
        assert runtime.run_turn(child, "任务") == "done"
    queued = child.inbox.pop_queued()
    assert queued is not None
    assert queued.text == "迟到补充"
    assert queued.kind == "user"
    runtime.close()


def test_child_notification_includes_structured_result_metadata() -> None:
    runtime, root, child = _runtime()

    def fake_run_turn(task, **kwargs):
        child.session.turn_start(task, record_input=False)
        child.session._emit("llm_response", usage={
            "prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})
        child.session._emit("llm_response", usage={
            "prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6})
        child.session._emit(
            "turn/end", reason="step_budget_exhausted",
            steps=2, steps_run=3, elapsed_s=1.25)
        return "完成"

    with mock.patch.object(loop_entry, "run_turn", side_effect=fake_run_turn):
        runtime.start_turn(child, "任务").wait(timeout=2)

    message = root.inbox.pop_queued()
    assert message is not None
    metadata = message.metadata
    assert metadata["type"] == "agent_result"
    assert metadata["agent_id"] == "worker-1"
    assert metadata["agent_name"] == "worker"
    assert metadata["parent_id"] == "root-1"
    assert metadata["root_id"] == "root-1"
    assert metadata["session_id"] == child.session.session_id
    assert metadata["status"] == "completed"
    assert metadata["stop_reason"] == "step_budget_exhausted"
    assert metadata["error_type"] is None
    assert metadata["steps"] == 2
    assert metadata["steps_run"] == 3
    assert metadata["usage"] == {
        "prompt_tokens": 14, "completion_tokens": 7, "total_tokens": 21}
    assert isinstance(metadata["elapsed_s"], float)
    rendered = render_inbox_content(message)
    assert rendered.startswith("[notice:worker] 完成\n")
    assert '"status": "completed"' in rendered
    assert '"stop_reason": "step_budget_exhausted"' in rendered
    runtime.close()


def test_failed_child_notification_has_error_metadata() -> None:
    runtime, root, child = _runtime()

    def boom(task, **kwargs):
        raise ValueError("模型不可用")

    with mock.patch.object(loop_entry, "run_turn", side_effect=boom):
        runtime.start_turn(child, "会失败的任务")
        with pytest.raises(ValueError, match="模型不可用"):
            child.wait(timeout=2)

    message = root.inbox.pop_queued()
    assert message is not None
    assert message.metadata["status"] == "failed"
    assert message.metadata["stop_reason"] == "error"
    assert message.metadata["error_type"] == "ValueError"
    assert "执行失败" in message.text
    assert '"error_type": "ValueError"' in render_inbox_content(message)
    runtime.close()


def test_cancelled_child_notification_has_cancelled_metadata() -> None:
    runtime, root, child = _runtime()

    def cancelled(task, **kwargs):
        raise TurnCancelled()

    with mock.patch.object(loop_entry, "run_turn", side_effect=cancelled):
        runtime.start_turn(child, "会被中断的任务")
        with pytest.raises(TurnCancelled):
            child.wait(timeout=2)

    message = root.inbox.pop_queued()
    assert message is not None
    assert message.metadata["status"] == "cancelled"
    assert message.metadata["stop_reason"] == "aborted"
    assert message.metadata["error_type"] == "TurnCancelled"
    assert "已被中断" in message.text
    runtime.close()
