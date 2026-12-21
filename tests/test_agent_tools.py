"""模型侧子 agent 工具测试：声明、依赖、spawn/send/wait/list/interrupt、取消与接线。"""

from __future__ import annotations

import json
import threading
import time
from argparse import Namespace
from pathlib import Path
from unittest import mock

import pytest

from bwrap_agent import llm, loop
from bwrap_agent.app import chat as chat_mod
from bwrap_agent.app import cli as cli_mod
from bwrap_agent.core import tools
from bwrap_agent.core.isolation.policy import build_policy
from bwrap_agent.core.runtime import AgentRuntime
from bwrap_agent.core.tools import agent_tools
from bwrap_agent.core.tools.runtime import ToolRuntime
from bwrap_agent.loop import entry as loop_entry
from bwrap_agent.loop.helpers import TurnCancelled
from bwrap_agent.session.runlog import RunLog
from bwrap_agent.session.session import Session, effective_mode


AGENT_TOOL_NAMES = {
    "spawn_agent", "send_message", "wait_agent", "list_agents", "interrupt_agent",
}


def _policy(tmp_path: Path):
    return build_policy("workspace-write", workdir=tmp_path)


def _runtime() -> AgentRuntime:
    runtime = AgentRuntime(max_agents=4, max_depth=1)
    runtime.create_root()
    return runtime


def _root(runtime: AgentRuntime):
    return next(handle for handle in runtime.list() if handle.descriptor.parent_id is None)


def test_agent_tools_are_registered_with_schemas_and_dependencies() -> None:
    assert AGENT_TOOL_NAMES <= set(tools.TOOL_REGISTRY)
    for name in AGENT_TOOL_NAMES:
        tool = tools.TOOL_REGISTRY[name]
        assert tools.TOOL_PERMISSIONS[name] == "read"
        assert tool.dependencies == ("agents", "agent_id")
        assert tool.spec["function"]["name"] == name
        assert tool.spec["function"]["parameters"]["additionalProperties"] is False
        assert not tool.concurrency_safe({})
    spawn_schema = tools.TOOL_REGISTRY["spawn_agent"].spec["function"]["parameters"]
    assert spawn_schema["required"] == ["prompt"]
    assert set(spawn_schema["properties"]) == {
        "prompt", "name", "max_steps", "max_seconds",
    }
    assert spawn_schema["properties"]["max_steps"]["minimum"] == 0
    assert spawn_schema["properties"]["max_seconds"]["minimum"] == 0
    wait_schema = tools.TOOL_REGISTRY["wait_agent"].spec["function"]["parameters"]
    assert wait_schema["properties"]["timeout_seconds"]["maximum"] == 600
    assert wait_schema["properties"]["timeout_seconds"]["minimum"] == 0.1


def test_agent_tools_need_runtime_and_identity() -> None:
    policy = build_policy("workspace-write", workdir=Path("/tmp"))
    out = tools.run_tool("list_agents", {}, policy, runtime=ToolRuntime())
    assert "只在 AgentRuntime 运行时中可用" in out
    runtime = _runtime()
    try:
        root = _root(runtime)
        out = tools.run_tool("list_agents", {}, policy,
                             runtime=ToolRuntime(agents=runtime))
        assert "当前调用没有 agent 身份" in out
        out = tools.run_tool("list_agents", {}, policy,
                             runtime=ToolRuntime(agents=runtime, agent_id="missing"))
        assert "不在运行时中" in out
        out = tools.run_tool("spawn_agent", {"prompt": "  "}, policy,
                             runtime=ToolRuntime(agents=runtime, agent_id=root.agent_id))
        assert "prompt 必须是非空字符串" in out
    finally:
        runtime.close()


def test_spawn_list_wait_and_send_message_through_model_tools(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    runtime = AgentRuntime(max_agents=4, max_depth=1)
    root = runtime.create_root()
    tasks: list[str] = []

    def fake_run_turn(task, **kwargs):
        tasks.append(task)
        time.sleep(0.05)
        return f"回答：{task}"

    with mock.patch.object(loop_entry, "run_turn", side_effect=fake_run_turn):
        rt = ToolRuntime(agents=runtime, agent_id=root.agent_id)
        spawn_out = tools.run_tool(
            "spawn_agent", {"prompt": "子任务", "name": "worker"}, policy, runtime=rt)
        assert "已启动子 agent worker" in spawn_out
        child = runtime.children(root.agent_id)[0]
        assert child.name == "worker"
        assert f"agent_id={child.agent_id}" in spawn_out

        list_out = tools.run_tool("list_agents", {}, policy, runtime=rt)
        assert root.agent_id in list_out
        assert child.agent_id in list_out
        assert "worker" in list_out
        assert "max_depth" not in list_out or "最大深度 1" in list_out

        wait_out = tools.run_tool(
            "wait_agent", {"target": child.agent_id, "timeout_seconds": 2},
            policy, runtime=rt)
        assert wait_out == "回答：子任务"

        # 子 agent 空闲时 send_message 会唤醒新一轮
        time.sleep(0.1)
        send_out = tools.run_tool(
            "send_message", {"target": "worker", "message": "第二轮"},
            policy, runtime=rt)
        assert "并唤醒它开始运行" in send_out
        child.wait(timeout=2)
        assert tasks == ["子任务", "第二轮"]

        # 子 agent 完成后通知父 agent（父此时空闲，落到 queued）
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and root.inbox.queued_count < 2:
            time.sleep(0.02)
        queued = []
        while root.inbox.queued_count:
            queued.append(root.inbox.pop_queued())
        assert [m.text for m in queued] == ["回答：子任务", "回答：第二轮"]
        assert all(m.sender == "worker" and m.source_type == "agent" for m in queued)

        # 空消息、自己、未知目标与重名目标
        assert "message 必须是非空字符串" in tools.run_tool(
            "send_message", {"target": "worker", "message": " "}, policy, runtime=rt)
        assert "不能是当前 agent 自己" in tools.run_tool(
            "wait_agent", {"target": root.agent_id}, policy, runtime=rt)
        assert "不在运行时中" in tools.run_tool(
            "list_agents", {}, policy, runtime=ToolRuntime(agents=runtime, agent_id="missing"))
        second = runtime.spawn(root, name="worker")
        assert "存在多个名为" in tools.run_tool(
            "send_message", {"target": "worker", "message": "hi"}, policy, runtime=rt)
        assert tools.run_tool(
            "list_agents", {}, policy, runtime=rt).count("worker") >= 2
        second.stop()
    runtime.close()


def test_spawn_agent_inherits_dependencies_and_passes_budget(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    runtime = AgentRuntime(max_agents=4, max_depth=1)
    root = runtime.create_root()
    mcp = object()
    jobs = object()
    pipeline = object()
    run_config = object()
    model_settings = object()
    prompt_spec = object()
    shared_approve = mock.Mock(return_value=True)

    def ask_handler(req):
        return "ok"

    runtime.configure_dependencies(
        mcp=mcp,
        jobs=jobs,
        tool_pipeline=pipeline,
        run_config=run_config,
        model_settings=model_settings,
        prompt_spec=prompt_spec,
        approve=shared_approve,
        ask_handler=ask_handler,
    )
    seen: dict = {}

    def fake_run_turn(task, **kwargs):
        seen["task"] = task
        seen.update(kwargs)
        return "done"

    try:
        with mock.patch.object(loop_entry, "run_turn", side_effect=fake_run_turn):
            out = tools.run_tool(
                "spawn_agent",
                {"prompt": "子任务", "max_steps": 7, "max_seconds": 3.5},
                policy,
                runtime=ToolRuntime(agents=runtime, agent_id=root.agent_id),
            )
            assert "已启动子 agent" in out
            child = runtime.children(root.agent_id)[0]
            assert child.wait(timeout=2) == "done"
    finally:
        runtime.close()

    assert seen["task"] == "子任务"
    assert seen["mcp"] is mcp
    assert seen["jobs"] is jobs
    assert seen["tool_pipeline"] is pipeline
    assert seen["run_config"] is run_config
    assert seen["model_settings"] is model_settings
    assert seen["prompt_spec"] is prompt_spec
    assert seen["ask_handler"] is ask_handler
    assert seen["max_steps"] == 7
    assert seen["max_seconds"] == 3.5
    assert seen["policy"].mode == policy.mode
    assert seen["policy"].deadline is None
    assert seen["approve"] is not shared_approve
    assert seen["approve"](object()) is False
    shared_approve.assert_not_called()


def test_interrupt_agent_requests_cancel_and_child_aborts(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    runtime = AgentRuntime(max_agents=4, max_depth=1)
    root = runtime.create_root()
    started = threading.Event()

    def fake_run_turn(task, **kwargs):
        started.set()
        cancel = kwargs.get("cancel_event")
        assert cancel is not None
        assert cancel.wait(timeout=2), "未收到取消信号"
        raise TurnCancelled("agent 已请求中断")

    with mock.patch.object(loop_entry, "run_turn", side_effect=fake_run_turn):
        rt = ToolRuntime(agents=runtime, agent_id=root.agent_id)
        spawn_out = tools.run_tool(
            "spawn_agent", {"prompt": "长任务", "name": "slow"}, policy, runtime=rt)
        child = runtime.children(root.agent_id)[0]
        assert started.wait(timeout=2)
        assert "已请求中断" in tools.run_tool(
            "interrupt_agent", {"target": child.agent_id}, policy, runtime=rt)
        with pytest.raises(TurnCancelled):
            child.wait(timeout=2)
        notice = root.inbox.pop_queued()
        assert notice is not None
        assert notice.kind == "notice"
        assert notice.sender == "slow"
        assert "已被中断" in notice.text
        assert "当前空闲" in tools.run_tool(
            "interrupt_agent", {"target": child.agent_id}, policy, runtime=rt)
        assert "已启动" in spawn_out
    runtime.close()


def test_turn_runner_cancel_event_aborts_turn_and_log(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    sess = Session()
    cancel = threading.Event()
    cancel.set()
    runner = loop.TurnRunner(sess, policy, verbose=False, cancel_event=cancel)
    with pytest.raises(TurnCancelled):
        runner.run([], task="任务")
    assert sess.events[-1]["kind"] == "turn/end"
    assert sess.events[-1]["reason"] == "aborted"


def test_turn_runner_cancelled_after_model_call_does_not_dispatch_tools(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    sess = Session()
    cancel = threading.Event()

    def fake_chat(messages, tool_specs=None, **kwargs):
        cancel.set()
        return {"role": "assistant", "content": "", "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "read_file", "arguments": '{"path": "/a"}'},
        }]}

    with mock.patch.object(llm, "complete", side_effect=fake_chat), \
            mock.patch.object(tools, "run_tool") as run_tool:
        runner = loop.TurnRunner(sess, policy, verbose=False, cancel_event=cancel)
        with pytest.raises(TurnCancelled):
            runner.run([], task="任务")
    run_tool.assert_not_called()
    assert sess.events[-1]["kind"] == "turn/end"
    assert sess.events[-1]["reason"] == "aborted"


def test_chat_root_is_active_during_turn_and_child_completion_reaches_inbox(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    sess = Session()
    chat = chat_mod.Chat(sess, policy, verbose=False)
    assert chat.root.session is sess
    assert chat.root.agent_id in chat.agents
    seen_running: list[bool] = []
    call_count = 0

    def fake_chat(messages, tool_specs=None, **kwargs):
        nonlocal call_count
        if any(m.get("role") == "user" and "子任务" in str(m.get("content", "")) for m in messages):
            return {"role": "assistant", "content": "子结果"}
        call_count += 1
        seen_running.append(chat.root.is_running)
        if call_count == 1:
            return {"role": "assistant", "content": "", "tool_calls": [{
                "id": "spawn1", "type": "function",
                "function": {
                    "name": "spawn_agent",
                    "arguments": json.dumps({"prompt": "子任务", "name": "worker"}),
                },
            }]}
        return {"role": "assistant", "content": "主完成"}

    with mock.patch.object(llm, "complete", side_effect=fake_chat):
        chat._run_turn("主任务")
        assert seen_running and seen_running[0] is True
        assert chat.root.is_running is False
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if chat.inbox.queued_count or chat.inbox.steering_count:
                break
            time.sleep(0.02)
        messages = []
        while chat.inbox.queued_count:
            messages.append(chat.inbox.pop_queued())
        messages.extend(chat.inbox.take_steering())
    assert [m.text for m in messages] == ["子结果"]
    assert messages[0].sender == "worker"
    assert len(chat.agents) == 2
    chat._close_session()


def test_cli_run_once_and_resume_wire_agent_runtime(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    options = Namespace(no_log=True, quiet=True, mode="workspace-write",
                        max_steps=1, no_mcp=True)
    seen: dict = {}

    def fake_run_turn(task, **kwargs):
        seen["agents"] = kwargs.get("agents")
        seen["agent_id"] = kwargs.get("agent_id")
        seen["turn_session"] = kwargs.get("turn_session")
        handle = seen["agents"].require(seen["agent_id"])
        assert handle.is_running
        assert handle.session is seen["turn_session"]
        return "完成"

    with mock.patch.object(cli_mod, "_build_policy_from_args", return_value=policy), \
            mock.patch.object(cli_mod, "_open_mcp", return_value=mock.Mock()), \
            mock.patch.object(cli_mod.loop, "run_turn", side_effect=fake_run_turn):
        assert cli_mod._run_once(options, "任务") == 0
    assert isinstance(seen["agents"], AgentRuntime)


def test_cli_resume_explicit_mode_is_recorded_as_cli_change(tmp_path: Path) -> None:
    log = RunLog.create(tmp_path / "logs")
    sess = Session(log=log)
    sess.turn_start("恢复任务", mode="workspace-write")
    sess.assistant({
        "role": "assistant",
        "content": "",
        "tool_calls": [{
            "id": "call-open", "type": "function",
            "function": {"name": "read_file", "arguments": '{"path": "/a"}'},
        }],
    }, step=1)
    path = log.path
    sess.close()

    options = cli_mod._parse_args([
        "--resume", str(path), "--mode", "read-only", "--quiet",
        "--max-steps", "1", "--no-mcp",
    ])
    seen: dict = {}

    def fake_run_turn(task, **kwargs):
        seen["agents"] = kwargs.get("agents")
        seen["agent_id"] = kwargs.get("agent_id")
        seen["turn_session"] = kwargs.get("turn_session")
        handle = seen["agents"].require(seen["agent_id"])
        assert handle.is_running
        assert handle.session is seen["turn_session"]
        return "完成"

    mcp = mock.Mock()
    mcp.restore.return_value = 0
    with mock.patch.object(cli_mod, "_build_policy_for_mode",
                           return_value=_policy(tmp_path)), \
            mock.patch.object(cli_mod, "_open_mcp", return_value=mcp), \
            mock.patch.object(cli_mod.loop, "run_turn", side_effect=fake_run_turn):
        with mock.patch.object(cli_mod, "_resolve_resume_path", return_value=path):
            assert cli_mod._resume(options) == 0

    events = seen["turn_session"].events
    assert effective_mode(events) == "read-only"
    last = [e for e in events if e["kind"] == "sandbox/mode"][-1]
    assert last["mode"] == "read-only"
    assert last["from_mode"] == "workspace-write"
    assert last["source"] == "cli"
