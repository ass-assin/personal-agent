#!/usr/bin/env python3
"""L2 驱动：用真实 AgentRuntime + run_turn 跑子 agent 回合。

假模型由 harness 提供，子 agent 的 prompt/响应全部经由真实 loop。
模式由 argv 指定：
  basic          空闲父级收到子 agent 完成通知
  failure        子 agent 模型调用失败，父级收到失败通知
  notify-false   关闭父级通知，inbox 不产生消息
  two-children   两个子 agent 依次完成，通知按顺序进入父 inbox
  parent-running 父级运行中收到子 agent 完成，通知以 steer 注入父级下一 step
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bwrap_agent.core.interaction.inbox import InboxMessage
from bwrap_agent.core.runtime import AgentDescriptor, AgentRuntime
from bwrap_agent.session.runlog import RunLog


def _log_path() -> Path:
    return Path(os.environ.get("AGENT_LOG_DIR", "logs")) / "replay.jsonl"


def _message_dict(message: InboxMessage) -> dict:
    return {
        "text": message.text,
        "kind": message.kind,
        "sender": message.sender,
        "source_type": message.source_type,
    }


def _write_result(payload: dict) -> None:
    path = Path("work") / "agent-turn-result.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False))


def _new_runtime() -> AgentRuntime:
    return AgentRuntime(max_agents=8, max_depth=1, max_concurrent=4)


def _root(runtime: AgentRuntime, *, log=None):
    desc = AgentDescriptor.root(agent_id="root-1", name="root")
    return runtime.create_root(descriptor=desc, log=log)


def run_basic(mode: str) -> int:
    runtime = _new_runtime()
    try:
        root = _root(runtime)
        child_desc = AgentDescriptor.child(root.descriptor, name="worker", agent_id="worker-1")
        log = RunLog.create_at(_log_path(), agent=child_desc)
        child = runtime.spawn(root, descriptor=child_desc, log=log)
        answer = runtime.run_turn(child, f"执行 {mode}", max_steps=4)
        message = root.inbox.pop_queued()
        _write_result({
            "mode": mode,
            "answer": answer,
            "notice": _message_dict(message) if message else None,
            "queued": root.inbox.queued_count,
        })
        return 0
    finally:
        runtime.close()


def run_failure() -> int:
    runtime = _new_runtime()
    try:
        root = _root(runtime)
        child_desc = AgentDescriptor.child(root.descriptor, name="worker", agent_id="worker-1")
        log = RunLog.create_at(_log_path(), agent=child_desc)
        child = runtime.spawn(root, descriptor=child_desc, log=log)
        error_type = ""
        error_text = ""
        try:
            runtime.run_turn(child, "执行失败任务", max_steps=2)
        except Exception as exc:  # noqa: BLE001 - 驱动需要记录失败
            error_type = type(exc).__name__
            error_text = str(exc)
        if not any(event.get("kind") == "turn/end"
                   for event in child.session.events):
            child.session.turn_end("error", error=error_type)
        message = root.inbox.pop_queued()
        _write_result({
            "mode": "failure",
            "error_type": error_type,
            "error_text": error_text,
            "notice": _message_dict(message) if message else None,
            "queued": root.inbox.queued_count,
        })
        return 0 if error_type and message else 1
    finally:
        runtime.close()


def run_notify_false() -> int:
    runtime = _new_runtime()
    try:
        root = _root(runtime)
        child_desc = AgentDescriptor.child(root.descriptor, name="worker", agent_id="worker-1")
        log = RunLog.create_at(_log_path(), agent=child_desc)
        child = runtime.spawn(root, descriptor=child_desc, log=log)
        answer = runtime.run_turn(child, "执行无通知任务", max_steps=4,
                                  notify_parent=False)
        _write_result({
            "mode": "notify-false",
            "answer": answer,
            "notice": None,
            "queued": root.inbox.queued_count,
        })
        return 0
    finally:
        runtime.close()


def run_two_children() -> int:
    runtime = _new_runtime()
    try:
        root = _root(runtime)
        first_desc = AgentDescriptor.child(root.descriptor, name="alpha", agent_id="alpha-1")
        first_log = RunLog.create_at(_log_path(), agent=first_desc)
        first = runtime.spawn(root, descriptor=first_desc, log=first_log)
        second_desc = AgentDescriptor.child(root.descriptor, name="beta", agent_id="beta-1")
        second = runtime.spawn(root, descriptor=second_desc)
        first_answer = runtime.run_turn(first, "第一个任务", max_steps=4)
        second_answer = runtime.run_turn(second, "第二个任务", max_steps=4)
        notices = []
        while root.inbox.queued_count:
            message = root.inbox.pop_queued()
            if message is not None:
                notices.append(_message_dict(message))
        _write_result({
            "mode": "two-children",
            "answers": [first_answer, second_answer],
            "notices": notices,
            "queued": root.inbox.queued_count,
        })
        return 0
    finally:
        runtime.close()


def _wait_for_step_start(handle, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        events = getattr(handle.session, "events", None) or []
        if any(event.get("kind") == "step/start" for event in events):
            return True
        time.sleep(0.02)
    return False


def run_parent_running() -> int:
    runtime = _new_runtime()
    try:
        root_desc = AgentDescriptor.root(agent_id="root-1", name="root")
        parent_log = RunLog.create_at(_log_path(), agent=root_desc)
        root = runtime.create_root(descriptor=root_desc, log=parent_log)
        child_desc = AgentDescriptor.child(root.descriptor, name="worker", agent_id="worker-1")
        child = runtime.spawn(root, descriptor=child_desc)
        parent_handle = runtime.start_turn(
            root, "父任务：等待子 agent 结果", verbose=False, max_steps=4)
        started = _wait_for_step_start(root)
        # 父级 step/start 后请求已发出，留一点时间让假模型先接住父请求；
        # 该响应带 __delay__，父级会保持 running 直到子 agent 完成。
        time.sleep(0.25)
        child_answer = runtime.run_turn(child, "子任务", max_steps=4)
        parent_answer = parent_handle.wait(timeout=15)
        _write_result({
            "mode": "parent-running",
            "parent_started": started,
            "parent_answer": parent_answer,
            "child_answer": child_answer,
            "queued": root.inbox.queued_count,
        })
        return 0 if started else 1
    finally:
        runtime.close()


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else "basic"
    runners = {
        "basic": run_basic,
        "failure": run_failure,
        "notify-false": run_notify_false,
        "two-children": run_two_children,
        "parent-running": run_parent_running,
    }
    if mode not in runners:
        print(f"未知模式：{mode}", file=sys.stderr)
        return 2
    if mode == "basic":
        return runners[mode](mode)
    return runners[mode]()


if __name__ == "__main__":
    raise SystemExit(main())
