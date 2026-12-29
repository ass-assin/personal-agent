"""把 spool 中的定时消息投递进会话收件箱（幂等、可崩溃恢复）。"""

from __future__ import annotations

from typing import Any

from ..core.interaction.inbox import InboxMessage
from .spool import Spool


def _seen_scheduler_message_ids(session: Any) -> set[str]:
    seen: set[str] = set()
    for event in session.events:
        if event.get("kind") != "inbox/enqueued":
            continue
        message = event.get("message")
        if not isinstance(message, dict):
            continue
        if message.get("source_type") != "scheduler":
            continue
        message_id = event.get("message_id") or message.get("message_id")
        if isinstance(message_id, str) and message_id:
            seen.add(message_id)
    return seen


def drain_for_session(session: Any, inbox: Any, *, spool: Spool | None = None) -> int:
    """把等待该会话的定时消息放进 inbox；返回本次新入队数量。

    先让 inbox.put() 把 inbox/enqueued 写入会话事件，再删 spool 文件；
    若两步之间崩溃，下次 drain 可从会话事件里认出已入队的 message_id，
    只补删 spool，不会重复投递。若会话事件已经提交/丢弃而 spool 还在，
    同样不会重投。
    """
    session_id = getattr(session, "session_id", None)
    if not session_id:
        return 0
    spool = spool or Spool()
    seen = _seen_scheduler_message_ids(session)
    count = 0
    for record in spool.list_pending(session_id):
        message_id = record.get("message_id")
        if not isinstance(message_id, str) or not message_id:
            continue
        if message_id in seen:
            spool.ack(session_id, message_id)
            continue
        try:
            message = InboxMessage.from_dict(record)
        except (TypeError, ValueError):
            continue
        inbox.put(message)
        spool.ack(session_id, message_id)
        seen.add(message_id)
        count += 1
    return count
