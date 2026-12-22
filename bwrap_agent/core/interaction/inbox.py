"""Agent 收件箱：统一承载用户输入、运行中插话和 agent 消息。

`InboxMessage` 是消息信封，`kind` 决定消息的语义/投递方式：

    user   普通下一轮输入（空闲队列）
    steer  当前 turn 的下一步开头注入
    agent  来自其他 agent 的消息
    system 系统消息
    notice 通知类消息

`AgentInbox` 是线程安全的消息集合。消息先 claim、成功进入模型历史后再
commit；未完成 claim 的消息在恢复时回到原队列：

  * `claim_steering()` / `claim_queued()` 把消息标记为已领取，不立即丢弃；
  * `commit()` 在消息真正进入上下文后从收件箱删除；
  * `release()` 把未完成 claim 放回原队列；
  * `requeue_steering()` 把本轮没来得及注入的 steer 消息转到下一轮队列，
    保证每条输入最终都会被处理。

绑定 session 后，入队、claim、commit、release 和丢弃都会写成结构事件，
供进程崩溃或 resume 时重建待处理消息。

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

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "kind": self.kind,
            "sender": self.sender,
            "source_type": self.source_type,
            "message_id": self.message_id,
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "InboxMessage":
        return cls(
            text=data.get("text", ""),
            kind=data.get("kind", "user"),
            sender=data.get("sender", "user"),
            source_type=data.get("source_type", ""),
            message_id=data.get("message_id") or uuid.uuid4().hex,
            created_at=data.get("created_at") or time.time(),
            metadata=data.get("metadata") or {},
        )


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

    def __init__(self, session: Any | None = None) -> None:
        self._cond = threading.Condition()
        self._steering: deque[InboxMessage] = deque()
        self._queued: deque[InboxMessage] = deque()
        self._claimed: dict[str, InboxMessage] = {}
        self._claim_queue: dict[str, str] = {}
        self._session: Any | None = None
        if session is not None:
            self.bind_session(session)

    # -- session 投影 --------------------------------------------------
    def bind_session(self, session: Any, *, restore: bool = True) -> None:
        """绑定 session；同一次运行时后续队列变化写入事件日志。"""
        self._session = session
        if restore:
            self.restore_from_session()

    def _event(self, kind: str, **fields: Any) -> None:
        if self._session is not None:
            self._session.event(kind, **fields)

    def restore_from_session(self) -> None:
        """从 session 事件重建待处理/已领取消息（不重复写事件）。"""
        if self._session is None:
            return
        events = list(self._session.events)
        records: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for event in events:
            kind = event.get("kind")
            if kind == "inbox/enqueued":
                message_id = event.get("message_id")
                payload = event.get("message")
                if not isinstance(message_id, str) or not isinstance(payload, dict):
                    continue
                if message_id not in records:
                    order.append(message_id)
                records[message_id] = {
                    "message": InboxMessage.from_dict(payload),
                    "queue": event.get("queue") or "queued",
                    "claimed": False,
                }
            elif kind == "inbox/claimed":
                message_id = event.get("message_id")
                if message_id in records:
                    records[message_id]["claimed"] = True
            elif kind in ("inbox/committed", "inbox/discarded"):
                records.pop(event.get("message_id"), None)
            elif kind == "inbox/released":
                message_id = event.get("message_id")
                payload = event.get("message")
                if message_id in records and isinstance(payload, dict):
                    records[message_id]["message"] = InboxMessage.from_dict(payload)
                    records[message_id]["queue"] = event.get("queue") or "queued"
                    records[message_id]["claimed"] = False
        active = [records[mid] for mid in order if mid in records]
        # 未完成 claim 在恢复时放回原队列头部；其余消息保持入队顺序。
        claimed = [item for item in active if item["claimed"]]
        pending = [item for item in active if not item["claimed"]]
        with self._cond:
            self._steering.clear()
            self._queued.clear()
            self._claimed.clear()
            self._claim_queue.clear()
            for item in claimed:
                message = item["message"]
                queue = item["queue"]
                if queue == "steering":
                    self._steering.append(message)
                else:
                    self._queued.append(message)
            for item in pending:
                message = item["message"]
                if item["queue"] == "steering":
                    self._steering.append(message)
                else:
                    self._queued.append(message)
            self._cond.notify_all()

    def _envelope(self, message: InboxMessage) -> dict[str, Any]:
        return message.to_dict()

    def _queue_name(self, message: InboxMessage) -> str:
        return "steering" if message.kind == "steer" else "queued"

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
        self._event(
            "inbox/enqueued",
            message_id=message.message_id,
            queue=self._queue_name(message),
            message=self._envelope(message),
        )
        return message

    def put_steering(self, message: InboxMessage) -> InboxMessage:
        """把任意类型的消息放入当前 turn 的下一步注入队列（如 job 通知）。"""
        if not isinstance(message, InboxMessage):
            raise TypeError("AgentInbox.put_steering() 需要 InboxMessage")
        with self._cond:
            self._steering.append(message)
            self._cond.notify_all()
        self._event(
            "inbox/enqueued",
            message_id=message.message_id,
            queue="steering",
            message=self._envelope(message),
        )
        return message

    def claim_steering(self) -> list[InboxMessage]:
        """领取全部待注入的 steer 消息（保持先进先出，尚未提交）。"""
        with self._cond:
            messages = list(self._steering)
            self._steering.clear()
            for message in messages:
                self._claimed[message.message_id] = message
                self._claim_queue[message.message_id] = "steering"
        for message in messages:
            self._event(
                "inbox/claimed",
                message_id=message.message_id,
                queue="steering",
            )
        return messages

    def take_steering(self) -> list[InboxMessage]:
        """兼容旧接口：领取 steer 消息；调用方应随后 claim/commit 管理生命周期。"""
        return self.claim_steering()

    def peek_steering(self) -> list[InboxMessage]:
        """查看待注入的 steer 消息，不移除。"""
        with self._cond:
            return list(self._steering)

    def take_queued(self) -> list[InboxMessage]:
        """领取全部下一轮消息（兼容旧接口，尚未提交）。"""
        with self._cond:
            messages = list(self._queued)
            self._queued.clear()
            for message in messages:
                self._claimed[message.message_id] = message
                self._claim_queue[message.message_id] = "queued"
        for message in messages:
            self._event(
                "inbox/claimed",
                message_id=message.message_id,
                queue="queued",
            )
        return messages

    def claim_queued(self) -> InboxMessage | None:
        """领取一条下一轮消息；没有则返回 None（尚未提交）。"""
        with self._cond:
            message = self._queued.popleft() if self._queued else None
            if message is not None:
                self._claimed[message.message_id] = message
                self._claim_queue[message.message_id] = "queued"
        if message is not None:
            self._event(
                "inbox/claimed",
                message_id=message.message_id,
                queue="queued",
            )
        return message

    def claim_queued_by_id(self, message_id: str) -> InboxMessage | None:
        """按 message_id 领取一条下一轮消息（保留其余排队顺序）。"""
        target = str(message_id)
        with self._cond:
            message = None
            for index, candidate in enumerate(self._queued):
                if candidate.message_id == target:
                    message = candidate
                    del self._queued[index]
                    break
            if message is not None:
                self._claimed[message.message_id] = message
                self._claim_queue[message.message_id] = "queued"
        if message is not None:
            self._event(
                "inbox/claimed",
                message_id=message.message_id,
                queue="queued",
            )
        return message

    def pop_queued(self) -> InboxMessage | None:
        """兼容旧接口：领取一条下一轮消息。"""
        return self.claim_queued()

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
            message = self._queued.popleft() if self._queued else None
            if message is not None:
                self._claimed[message.message_id] = message
                self._claim_queue[message.message_id] = "queued"
        if message is not None:
            self._event(
                "inbox/claimed",
                message_id=message.message_id,
                queue="queued",
            )
        return message

    def commit(self, messages: list[InboxMessage]) -> None:
        """消息已经成功进入模型上下文，永久从收件箱删除。"""
        with self._cond:
            removed = []
            for message in messages:
                if self._claimed.pop(message.message_id, None) is not None:
                    self._claim_queue.pop(message.message_id, None)
                    removed.append(message)
        for message in removed:
            self._event("inbox/committed", message_id=message.message_id)

    def release(self, messages: list[InboxMessage] | None = None) -> list[InboxMessage]:
        """把尚未提交的 claim 放回原队列头部，等待下一次注入/恢复。"""
        with self._cond:
            if messages is None:
                messages = list(self._claimed.values())
            released: list[tuple[str, InboxMessage]] = []
            for message in messages:
                queue = self._claim_queue.pop(message.message_id, None)
                if self._claimed.pop(message.message_id, None) is None:
                    continue
                released.append((queue or self._queue_name(message), message))
            for queue, message in reversed(released):
                if queue == "steering":
                    self._steering.appendleft(message)
                else:
                    self._queued.appendleft(message)
            self._cond.notify_all()
        for queue, message in reversed(released):
            self._event(
                "inbox/released",
                message_id=message.message_id,
                queue=queue,
                message=self._envelope(message),
            )
        return [message for _, message in reversed(released)]

    def requeue_steering(self) -> list[InboxMessage]:
        """把尚未注入的 steer 消息移到下一轮队列头部（保持顺序）。"""
        # 已 claim 但还没进入历史的 steer 也视为未注入，先放回 steer 队列。
        with self._cond:
            claimed_steering = [
                message for message in self._claimed.values()
                if self._claim_queue.get(message.message_id) == "steering"
            ]
        if claimed_steering:
            self.release(claimed_steering)
        with self._cond:
            moved: list[InboxMessage] = []
            for message in self._steering:
                if message.kind == "steer":
                    message = replace(message, kind=_queued_kind(message))
                moved.append(message)
            self._steering.clear()
            self._queued.extendleft(reversed(moved))
            self._cond.notify_all()
        for message in moved:
            self._event(
                "inbox/released",
                message_id=message.message_id,
                queue="queued",
                message=self._envelope(message),
            )
        return moved

    def discard(self, messages: list[InboxMessage] | None = None,
                *, reason: str = "cancelled") -> list[InboxMessage]:
        """显式取消消息（用于 clear/会话结束），同时写入持久化事件。"""
        with self._cond:
            if messages is None:
                messages = [
                    *list(self._queued), *list(self._steering),
                    *list(self._claimed.values()),
                ]
            dropped: list[InboxMessage] = []
            for message in messages:
                in_queued = any(m.message_id == message.message_id
                                for m in self._queued)
                in_steering = any(m.message_id == message.message_id
                                  for m in self._steering)
                in_claimed = message.message_id in self._claimed
                if not (in_queued or in_steering or in_claimed):
                    continue
                self._steering = deque(
                    m for m in self._steering
                    if m.message_id != message.message_id)
                self._queued = deque(
                    m for m in self._queued
                    if m.message_id != message.message_id)
                self._claimed.pop(message.message_id, None)
                self._claim_queue.pop(message.message_id, None)
                dropped.append(message)
        for message in dropped:
            self._event("inbox/discarded", message_id=message.message_id,
                        reason=reason)
        return dropped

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

    @property
    def claimed_count(self) -> int:
        with self._cond:
            return len(self._claimed)

    @property
    def has_pending(self) -> bool:
        with self._cond:
            return bool(self._steering or self._queued or self._claimed)

    def __len__(self) -> int:
        with self._cond:
            return len(self._steering) + len(self._queued)
