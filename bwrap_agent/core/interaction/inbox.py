"""Agent 收件箱：统一承载用户输入、运行中插话和 agent 消息。

`InboxMessage` 是消息信封，`kind` 决定消息的语义/投递方式：

    user   普通下一轮输入（空闲队列）
    steer  当前 turn 的下一步开头注入
    agent  来自其他 agent 的消息
    system 系统消息
    notice 通知类消息

`AgentInbox` 是线程安全的消息集合：
  * `take_steering()` 只取 `steer` 消息，供 TurnRunner 在 step 边界注入；
  * `take_queued()` / `pop_queued()` 取非 steer 消息，供下一轮唤醒使用；
  * `requeue_steering()` 把本轮没来得及注入的 steer 消息转到下一轮队列，
    保证每条输入最终都会被处理。

审批/结构化提问的等待者不放进这里，它们有独立的交互通道。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, replace
import json
import threading
import time
from typing import Any
import uuid


INBOX_KINDS = frozenset({"user", "steer", "agent", "system", "notice"})


@dataclass(frozen=True)
class InboxMessage:
    """一条输入消息。`sender` 标明来源，`kind` 标明投递/语义类型。"""

    text: str
    kind: str = "user"
    sender: str = "user"
    source_type: str = ""
    message_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    created_at: float = field(default_factory=time.time)
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.text, str):
            raise TypeError("InboxMessage.text 必须是字符串")
        if not self.text.strip():
            raise ValueError("InboxMessage.text 不能为空")
        if self.kind not in INBOX_KINDS:
            raise ValueError(
                f"未知消息类型 {self.kind!r}，可选：{', '.join(sorted(INBOX_KINDS))}"
            )
        if not isinstance(self.sender, str) or not self.sender.strip():
            raise ValueError("InboxMessage.sender 不能为空")
        if not isinstance(self.source_type, str):
            raise TypeError("InboxMessage.source_type 必须是字符串")
        if not isinstance(self.metadata, dict):
            raise TypeError("InboxMessage.metadata 必须是字典")
        if self.metadata:
            object.__setattr__(self, "metadata", dict(self.metadata))


def render_inbox_content(message: InboxMessage) -> str:
    """把消息渲染成模型看到的历史内容。

    普通用户文本保持原样，保证现有会话日志/测试格式不变；带来源的
    agent/system/notice 消息带上 kind 和 sender，模型能区分来源。
    """
    if message.sender == "user" and message.kind in ("user", "steer"):
        content = message.text
    else:
        content = f"[{message.kind}:{message.sender}] {message.text}"
    if message.metadata:
        content += "\n" + json.dumps(
            message.metadata, ensure_ascii=False, sort_keys=True, default=str)
    return content


def _queued_kind(message: InboxMessage) -> str:
    """steer 消息错过本轮后降级为下一轮消息，保留来源语义。"""
    if message.kind != "steer":
        return message.kind
    if message.sender == "user":
        return "user"
    if message.sender in INBOX_KINDS:
        return message.sender
    return "agent"


class AgentInbox:
    """线程安全的 agent 消息收件箱。"""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._steering: deque[InboxMessage] = deque()
        self._queued: deque[InboxMessage] = deque()

    def put(self, message: InboxMessage) -> InboxMessage:
        """放入消息：steer 进入当前 turn 注入队列，其余进入下一轮队列。"""
        if not isinstance(message, InboxMessage):
            raise TypeError("AgentInbox.put() 需要 InboxMessage")
        with self._cond:
            if message.kind == "steer":
                self._steering.append(message)
            else:
                self._queued.append(message)
            self._cond.notify_all()
        return message

    def take_steering(self) -> list[InboxMessage]:
        """取走全部待注入的 steer 消息（保持先进先出）。"""
        with self._cond:
            messages = list(self._steering)
            self._steering.clear()
        return messages

    def peek_steering(self) -> list[InboxMessage]:
        """查看待注入的 steer 消息，不移除。"""
        with self._cond:
            return list(self._steering)

    def take_queued(self) -> list[InboxMessage]:
        """取走全部下一轮消息。"""
        with self._cond:
            messages = list(self._queued)
            self._queued.clear()
        return messages

    def pop_queued(self) -> InboxMessage | None:
        """取一条下一轮消息；没有则返回 None。"""
        with self._cond:
            return self._queued.popleft() if self._queued else None

    def wait_queued(self, timeout: float | None = None) -> InboxMessage | None:
        """等待并取一条下一轮消息；超时返回 None。"""
        with self._cond:
            if not self._queued:
                if timeout is None:
                    while not self._queued:
                        self._cond.wait()
                else:
                    deadline = time.monotonic() + max(0.0, timeout)
                    while not self._queued:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            return None
                        self._cond.wait(remaining)
            return self._queued.popleft() if self._queued else None

    def requeue_steering(self) -> list[InboxMessage]:
        """把尚未注入的 steer 消息移到下一轮队列头部（保持顺序）。"""
        with self._cond:
            moved: list[InboxMessage] = []
            for message in self._steering:
                if message.kind == "steer":
                    message = replace(message, kind=_queued_kind(message))
                moved.append(message)
            self._steering.clear()
            self._queued.extendleft(reversed(moved))
            self._cond.notify_all()
        return moved

    @property
    def steering_count(self) -> int:
        with self._cond:
            return len(self._steering)

    @property
    def queued_count(self) -> int:
        with self._cond:
            return len(self._queued)

    @property
    def has_queued(self) -> bool:
        with self._cond:
            return bool(self._queued)

    @property
    def has_steering(self) -> bool:
        with self._cond:
            return bool(self._steering)

    def __len__(self) -> int:
        with self._cond:
            return len(self._steering) + len(self._queued)
