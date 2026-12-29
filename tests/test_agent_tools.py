"""模型侧子 agent 工具测试：声明、依赖、spawn/send/wait/list/interrupt、取消与接线。"""

from __future__ import annotations

import dataclasses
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
from bwrap_agent.core.runtime.agent import AgentDescriptor
from bwrap_agent.core.tools import agent_tools
from bwrap_agent.core.tools.registry import ToolScope
from bwrap_agent.core.tools.runtime import ToolRuntime
from bwrap_agent.loop import entry as loop_entry
from bwrap_agent.loop.helpers import TurnCancelled
from bwrap_agent.session.runlog import RunLog
from bwrap_agent.session import session as session_mod
from bwrap_agent.session.session import Session, effective_mode


AGENT_TOOL_NAMES = {
    "spawn_agent", "send_message", "wait_agent", "list_agents", "interrupt_agent",
    "dispose_agent",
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
        expected = (("agents", "agent_id", "scope") if name == "spawn_agent"
                    else ("agents", "agent_id"))
        assert tool.dependencies == expected
        assert tool.spec["function"]["name"] == name
        assert tool.spec["function"]["parameters"]["additionalProperties"] is False
        assert not tool.concurrency_safe({})
    spawn_schema = tools.TOOL_REGISTRY["spawn_agent"].spec["function"]["parameters"]
    assert spawn_schema["required"] == []
    assert set(spawn_schema["properties"]) == {
        "prompt", "prompt_path", "name", "max_steps", "max_seconds", "output_schema",
        "preset", "model", "base_url", "temperature",
        "max_output_tokens", "allowed_tools", "permission_mode",
        "checkpoint_fraction", "checkpoint_artifact",
    }
    assert spawn_schema["properties"]["max_steps"]["minimum"] == 0
    assert spawn_schema["properties"]["max_seconds"]["minimum"] == 0
    wait_schema = tools.TOOL_REGISTRY["wait_agent"].spec["function"]["parameters"]
    assert "maximum" not in wait_schema["properties"]["timeout_seconds"]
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
    assert seen["jobs"] is child.session.jobs
    assert seen["jobs"] is not root.session.jobs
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


def test_spawn_agent_caps_child_wall_clock_to_parent_remaining(tmp_path: Path) -> None:
    policy = dataclasses.replace(
        _policy(tmp_path), deadline=time.monotonic() + 5.0)
    runtime = _runtime()
    root = _root(runtime)
    seen: list[float | None] = []

    def fake_run_turn(task, **kwargs):
        seen.append(kwargs.get("max_seconds"))
        return "done"

    try:
        with mock.patch.object(loop_entry, "run_turn", side_effect=fake_run_turn):
            rt = ToolRuntime(agents=runtime, agent_id=root.agent_id)
            out = tools.run_tool(
                "spawn_agent", {"prompt": "子任务", "max_seconds": 100},
                policy, runtime=rt)
            assert "已启动子 agent" in out
            child = runtime.children(root.agent_id)[0]
            assert child.wait(timeout=2) == "done"
            assert seen and 0 < seen[0] <= 5.0

            # 未指定或 0（不限制）同样受父剩余墙钟约束。
            policy2 = dataclasses.replace(
                policy, deadline=time.monotonic() + 4.0)
            out = tools.run_tool(
                "spawn_agent", {"prompt": "子任务2", "max_seconds": 0},
                policy2, runtime=rt)
            assert "已启动子 agent" in out
            child2 = runtime.children(root.agent_id)[1]
            assert child2.wait(timeout=2) == "done"
            assert seen[1] is not None and 0 < seen[1] <= 4.0
    finally:
        runtime.close()


def test_spawn_and_wake_reject_when_parent_wall_clock_exhausted(
        tmp_path: Path) -> None:
    policy = dataclasses.replace(
        _policy(tmp_path), deadline=time.monotonic() - 1.0)
    runtime = _runtime()
    root = _root(runtime)
    try:
        rt = ToolRuntime(agents=runtime, agent_id=root.agent_id)
        out = tools.run_tool(
            "spawn_agent", {"prompt": "子任务"}, policy, runtime=rt)
        assert "本轮墙钟预算已用尽" in out
        assert runtime.children(root.agent_id) == []

        child = runtime.spawn(root, name="worker")
        out = tools.run_tool(
            "send_message", {"target": "worker", "message": "继续"},
            policy, runtime=rt)
        assert "本轮墙钟预算已用尽" in out
        assert child.state != "running"
    finally:
        runtime.close()


def test_wait_agent_caps_wait_to_parent_remaining_wall_clock(
        tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    runtime = _runtime()
    root = _root(runtime)
    started = threading.Event()
    release = threading.Event()

    def fake_run_turn(task, **kwargs):
        started.set()
        assert release.wait(timeout=2)
        return "done"

    try:
        with mock.patch.object(loop_entry, "run_turn", side_effect=fake_run_turn):
            rt = ToolRuntime(agents=runtime, agent_id=root.agent_id)
            out = tools.run_tool(
                "spawn_agent", {"prompt": "慢任务", "name": "slow"},
                policy, runtime=rt)
            assert "已启动子 agent" in out
            child = runtime.children(root.agent_id)[0]
            assert started.wait(timeout=2)

            wait_policy = dataclasses.replace(
                policy, deadline=time.monotonic() + 0.15)
            began = time.monotonic()
            out = tools.run_tool(
                "wait_agent",
                {"target": child.agent_id, "timeout_seconds": 5},
                wait_policy, runtime=rt)
            elapsed = time.monotonic() - began
            assert elapsed < 2.0
            assert "本轮墙钟预算已用尽" in out
            assert "仍在运行" in out

            exhausted = dataclasses.replace(
                policy, deadline=time.monotonic() - 1.0)
            out = tools.run_tool(
                "wait_agent",
                {"target": child.agent_id, "timeout_seconds": 5},
                exhausted, runtime=rt)
            assert "本轮墙钟预算已用尽" in out
    finally:
        release.set()
        runtime.close()


def test_wait_agent_propagates_parent_cancel(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    runtime = _runtime()
    root = _root(runtime)
    started = threading.Event()
    release = threading.Event()

    def fake_run_turn(task, **kwargs):
        started.set()
        assert release.wait(timeout=2)
        return "done"

    try:
        with mock.patch.object(loop_entry, "run_turn", side_effect=fake_run_turn):
            rt = ToolRuntime(agents=runtime, agent_id=root.agent_id)
            out = tools.run_tool(
                "spawn_agent", {"prompt": "慢任务", "name": "slow"},
                policy, runtime=rt)
            assert "已启动子 agent" in out
            child = runtime.children(root.agent_id)[0]
            assert started.wait(timeout=2)
            root.cancel_event.set()
            with pytest.raises(TurnCancelled):
                agent_tools.wait_agent(
                    policy, runtime, root.agent_id, child.agent_id,
                    timeout_seconds=5)
    finally:
        release.set()
        runtime.close()


def test_cli_max_seconds_zero_applies_to_dispatch_and_resume(
        monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(cli_mod.config, "MAX_SECONDS", 600)
    with mock.patch.object(cli_mod, "_dispatch", return_value=0) as dispatch:
        assert cli_mod.main(["--max-seconds", "0", "任务"]) == 0
        assert cli_mod.config.MAX_SECONDS == 0
        dispatch.assert_called_once()
    monkeypatch.setattr(cli_mod.config, "MAX_SECONDS", 600)
    with mock.patch.object(cli_mod, "_resume", return_value=0) as resume:
        assert cli_mod.main(["--resume", "1", "--max-seconds", "0"]) == 0
        assert cli_mod.config.MAX_SECONDS == 0
        resume.assert_called_once()
    with mock.patch.object(cli_mod, "_resume", return_value=0) as resume:
        assert cli_mod.main(["--resume", "1", "--max-seconds", "-1"]) == 2
        resume.assert_not_called()


def test_dispose_agent_frees_capacity_and_only_allows_descendants(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    runtime = AgentRuntime(max_agents=2, max_depth=1)
    root = runtime.create_root()
    with mock.patch.object(loop_entry, "run_turn", return_value="done"):
        rt = ToolRuntime(agents=runtime, agent_id=root.agent_id)
        out = tools.run_tool(
            "spawn_agent", {"prompt": "任务", "name": "worker"},
            policy, runtime=rt)
        assert "已启动子 agent worker" in out
        child = runtime.children(root.agent_id)[0]
        child.wait(timeout=2)

        # 容量满时由父 agent 显式释放，而不是运行时静默回收。
        blocked = tools.run_tool(
            "spawn_agent", {"prompt": "第二个"}, policy, runtime=rt)
        assert "请先显式释放 dispose" in blocked
        out = tools.run_tool(
            "dispose_agent", {"target": child.agent_id}, policy, runtime=rt)
        assert f"已释放 agent worker（{child.agent_id}）" in out
        assert runtime.get(child.agent_id) is None

        # 子 agent 不能反向释放父节点。
        child2 = runtime.spawn(root, name="worker2")
        child2.stop()
        child_rt = ToolRuntime(agents=runtime, agent_id=child2.agent_id)
        denied = tools.run_tool(
            "dispose_agent", {"target": root.agent_id}, policy, runtime=child_rt)
        assert "只能释放当前 agent" in denied
        assert runtime.get(root.agent_id) is root
        assert "已释放" in tools.run_tool(
            "dispose_agent", {"target": child2.agent_id}, policy, runtime=rt)
        out = tools.run_tool(
            "spawn_agent", {"prompt": "第三个"}, policy, runtime=rt)
        assert "已启动子 agent" in out
    runtime.close()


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


def test_agent_end_to_end_parent_sees_metadata_and_reclaims_completed_child(
        tmp_path: Path) -> None:
    """真实 run_turn/工具链路：父下一 step 看到通知 metadata，且自动回收持久化子日志。"""
    policy = _policy(tmp_path)
    logs = tmp_path / "logs"
    log = RunLog.create(logs, session_id="root-e2e")
    sess = Session(log=log)
    runtime = AgentRuntime(max_agents=2, max_depth=1)
    chat = chat_mod.Chat(sess, policy, verbose=False, agents=runtime)
    lock = threading.Lock()
    state = {
        "spawned_a": False,
        "waited_a": False,
        "seen_a": False,
        "spawned_b": False,
        "waited_b": False,
        "seen_b": False,
    }
    metadata_docs: dict[str, dict] = {}
    call_count = {"parent": 0}
    import re

    def latest_agent_id(messages: list[dict], name: str) -> str:
        for message in reversed(messages):
            if message.get("role") != "tool":
                continue
            content = str(message.get("content", ""))
            marker = f"已启动子 agent {name}"
            if marker not in content:
                continue
            match = re.search(r"agent_id=([^，]+)", content)
            if match:
                return match.group(1).strip()
        raise AssertionError(f"没有找到 {name} 的启动结果")

    def metadata_in(messages: list[dict], name: str) -> dict | None:
        for message in messages:
            if message.get("role") != "user":
                continue
            content = str(message.get("content", ""))
            if f'"agent_name": "{name}"' not in content:
                continue
            start = content.find("{")
            end = content.rfind("}")
            if start < 0 or end < start:
                continue
            import json as _json
            try:
                data = _json.loads(content[start:end + 1])
            except ValueError:
                continue
            if isinstance(data, dict) and data.get("type") == "agent_result":
                return data
        return None

    def fake_chat(messages, tool_specs=None, **kwargs):
        user_texts = [str(m.get("content", "")) for m in messages
                      if m.get("role") == "user"]
        if any("子任务A" in text for text in user_texts):
            return {"role": "assistant", "content": "子结果A"}
        if any("子任务B" in text for text in user_texts):
            return {"role": "assistant", "content": "子结果B"}
        if not any("主任务" in text for text in user_texts):
            return {"role": "assistant", "content": "意外任务"}
        with lock:
            call_count["parent"] += 1
            doc_a = metadata_in(messages, "worker-a")
            if doc_a is not None:
                state["seen_a"] = True
                metadata_docs["worker-a"] = doc_a
            doc_b = metadata_in(messages, "worker-b")
            if doc_b is not None:
                state["seen_b"] = True
                metadata_docs["worker-b"] = doc_b
            if not state["spawned_a"]:
                state["spawned_a"] = True
                return {"role": "assistant", "content": "", "tool_calls": [{
                    "id": "spawn-a", "type": "function",
                    "function": {
                        "name": "spawn_agent",
                        "arguments": json.dumps(
                            {"prompt": "子任务A", "name": "worker-a"}),
                    },
                }]}
            if not state["waited_a"]:
                state["waited_a"] = True
                target = latest_agent_id(messages, "worker-a")
                return {"role": "assistant", "content": "", "tool_calls": [{
                    "id": "wait-a", "type": "function",
                    "function": {
                        "name": "wait_agent",
                        "arguments": json.dumps(
                            {"target": target, "timeout_seconds": 5}),
                    },
                }]}
            assert state["seen_a"], "父 agent 下一个 step 没有看到 worker-a 的 metadata 通知"
            if not state["spawned_b"]:
                state["spawned_b"] = True
                # 容量满时不再静默回收；父 agent 必须先显式释放已完成的 worker-a。
                runtime.dispose(latest_agent_id(messages, "worker-a"))
                return {"role": "assistant", "content": "", "tool_calls": [{
                    "id": "spawn-b", "type": "function",
                    "function": {
                        "name": "spawn_agent",
                        "arguments": json.dumps(
                            {"prompt": "子任务B", "name": "worker-b"}),
                    },
                }]}
            if not state["waited_b"]:
                state["waited_b"] = True
                target = latest_agent_id(messages, "worker-b")
                return {"role": "assistant", "content": "", "tool_calls": [{
                    "id": "wait-b", "type": "function",
                    "function": {
                        "name": "wait_agent",
                        "arguments": json.dumps(
                            {"target": target, "timeout_seconds": 5}),
                    },
                }]}
            assert state["seen_b"], "父 agent 下一个 step 没有看到 worker-b 的 metadata 通知"
            return {"role": "assistant", "content": "主完成"}

    try:
        with mock.patch.object(llm, "complete", side_effect=fake_chat):
            chat._run_turn("主任务")
        assert state["seen_a"] and state["seen_b"]
        assert metadata_docs["worker-a"]["status"] == "completed"
        assert metadata_docs["worker-a"]["agent_name"] == "worker-a"
        assert metadata_docs["worker-b"]["agent_name"] == "worker-b"
        assert metadata_docs["worker-a"]["log_path"] is not None
        child_log = Path(metadata_docs["worker-a"]["log_path"])
        assert child_log.exists()
        # max_agents=2（root + 一个子）：父 agent 显式释放 worker-a 后才能启动
        # worker-b；worker-a 的独立日志应继续保留并可读取。
        assert runtime.get(metadata_docs["worker-a"]["agent_id"]) is None
        assert runtime.get(metadata_docs["worker-b"]["agent_id"]) is not None
        assert len(runtime) == 2
        reopened = RunLog.open(child_log)
        try:
            assert reopened.header["agent_id"] == metadata_docs["worker-a"]["agent_id"]
            assert reopened.header["name"] == "worker-a"
            kinds = [event.get("kind") for event in session_mod.load(child_log)]
            assert "turn/start" in kinds and "turn/end" in kinds
        finally:
            reopened.close()
    finally:
        chat._close_session()


def test_child_agent_cold_resume_inherits_config_and_continues(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    scope = ToolScope(
        permission_mode="read-only", allowed_names=frozenset({"read_file"}))
    root_desc = AgentDescriptor.root(
        session_id="root-cold", agent_id="root-cold", name="main",
        policy=policy, tool_scope=scope)
    root_log = RunLog.create(
        tmp_path / "logs", session_id="root-cold", agent=root_desc)
    runtime1 = AgentRuntime(max_agents=4, max_depth=1)
    try:
        root1 = runtime1.create_root(log=root_log, descriptor=root_desc)
        child1 = runtime1.spawn(root1, name="worker", session_id="child-cold")
        assert child1.descriptor.policy is policy
        assert child1.descriptor.tool_scope is scope
        child_path = child1.session.path
        assert child_path is not None and child_path.exists()
        child_id = child1.agent_id
        original_identity = child1.descriptor.identity()
        answers = iter([
            {"role": "assistant", "content": "第一轮回答"},
            {"role": "assistant", "content": "第二轮回答"},
        ])

        def fake_chat(messages, tool_specs=None, **kwargs):
            return next(answers)

        with mock.patch.object(llm, "complete", side_effect=fake_chat):
            assert runtime1.run_turn(child1, "第一轮") == "第一轮回答"
            runtime1.close()

            runtime2 = AgentRuntime(max_agents=4, max_depth=1)
            try:
                root2 = runtime2.resume(
                    root_log.path, policy=policy, tool_scope=scope)
                child2 = runtime2.resume(child_path, parent=root2)
                assert child2.descriptor.identity() == original_identity
                assert child2.descriptor.policy is policy
                assert child2.descriptor.tool_scope == scope
                assert child2.session.path == child_path
                assert child2.session.turn_no == 1
                assert any(
                    event.get("kind") == "turn/start"
                    and event.get("task") == "第一轮"
                    for event in child2.session.events)
                sent = agent_tools.send_message(
                    policy, agents=runtime2, agent_id=root2.agent_id,
                    target=child2.agent_id, message="第二轮")
                assert "已发送" in sent
                assert child2.wait() == "第二轮回答"
                child_events = session_mod.load(child_path)
                starts = [event for event in child_events
                          if event.get("kind") == "turn/start"]
                assert [event.get("turn") for event in starts] == [1, 2]
                assert any(
                    event.get("kind") == "assistant"
                    and isinstance(event.get("message"), dict)
                    and event["message"].get("content") == "第二轮回答"
                    for event in child_events)
            finally:
                runtime2.close()

            runtime3 = AgentRuntime(max_agents=4, max_depth=1)
            try:
                root3 = runtime3.resume(
                    root_log.path, policy=policy, tool_scope=scope)
                child3 = runtime3.resume(agent_id=child_id, parent=root3)
                assert child3.descriptor.identity() == original_identity
                assert child3.session.path == child_path
            finally:
                runtime3.close()

            runtime4 = AgentRuntime(max_agents=4, max_depth=1)
            try:
                root4 = runtime4.resume(
                    root_log.path, policy=policy, tool_scope=scope)
                with pytest.raises(ValueError, match="不能宽于"):
                    runtime4.resume(
                        child_path, parent=root4,
                        policy=build_policy("danger-full-access", workdir=tmp_path))
            finally:
                runtime4.close()
    finally:
        runtime1.close()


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


def test_agent_tool_targets_are_scoped_to_current_tree(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    runtime = AgentRuntime(max_agents=8, max_depth=1)
    try:
        root_a = runtime.create_root(
            descriptor=AgentDescriptor.root(name="root-a", policy=policy))
        root_b = runtime.create_root(
            descriptor=AgentDescriptor.root(name="root-b", policy=policy))
        child_a = runtime.spawn(root_a, name="worker")
        child_b = runtime.spawn(root_b, name="worker")
        rt_a = ToolRuntime(agents=runtime, agent_id=root_a.agent_id)

        handle, error = agent_tools._resolve_target(runtime, root_a, "worker")
        assert handle is child_a and error == ""
        handle, error = agent_tools._resolve_target(
            runtime, root_a, root_b.agent_id)
        assert handle is None and "不属于当前协作树" in error

        for tool_name, args in (
            ("send_message", {"target": root_b.agent_id, "message": "hi"}),
            ("wait_agent", {"target": root_b.agent_id, "timeout_seconds": 0.1}),
            ("interrupt_agent", {"target": child_b.agent_id}),
        ):
            out = tools.run_tool(tool_name, args, policy, runtime=rt_a)
            assert "不属于当前协作树" in out

        listing = tools.run_tool("list_agents", {}, policy, runtime=rt_a)
        assert root_a.agent_id in listing and child_a.agent_id in listing
        assert root_b.agent_id not in listing and child_b.agent_id not in listing
    finally:
        runtime.close()


def test_agent_identity_is_injected_into_system_prompt(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    runtime = AgentRuntime(max_agents=4, max_depth=1)
    seen: list[list[dict]] = []

    def fake_chat(messages, tool_specs=None, **kwargs):
        seen.append(messages)
        return {"role": "assistant", "content": "done"}

    try:
        root = runtime.create_root(
            descriptor=AgentDescriptor.root(name="root-x", policy=policy))
        with mock.patch.object(llm, "complete", side_effect=fake_chat):
            assert runtime.run_turn(root, "主任务") == "done"
            child = runtime.spawn(root, name="worker")
            assert runtime.run_turn(child, "子任务") == "done"
    finally:
        runtime.close()

    def system_content(messages: list[dict]) -> str:
        return next(str(m.get("content", "")) for m in messages
                    if m.get("role") == "system")

    root_system = system_content(seen[0])
    assert "## 当前 agent 身份" in root_system
    assert "根 agent「root-x」" in root_system
    assert root.agent_id in root_system

    child_system = system_content(seen[1])
    assert "## 当前 agent 身份" in child_system
    assert "子 agent「worker」" in child_system
    assert "由 agent「root-x」派生" in child_system
    assert child.agent_id in child_system
    assert root.agent_id in child_system
