"""跨进程投递箱：scheduler 写文件，会话进程（Chat/CLI）认领后删除。"""

from __future__ import annotations

import copy
import json
import os
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .. import config


def _component(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 不能为空")
    return quote(value.strip(" "), safe="")


class Spool:
    """每条待投递消息一个 JSON 文件；用硬链接保证创建原子且幂等。"""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = (
            Path(root)
            if root is not None
            else Path(config.LOG_DIR) / "scheduler" / "inbox"
        )

    def _session_dir(self, session_id: str) -> Path:
        return self.root / _component(session_id, "session_id")

    def _message_path(self, session_id: str, message_id: str) -> Path:
        name = _component(message_id, "message_id")
        return self._session_dir(session_id) / f"{name}.json"

    def put(self, session_id: str, message: Any) -> Path:
        if hasattr(message, "to_dict"):
            record = message.to_dict()
        elif isinstance(message, dict):
            record = copy.deepcopy(message)
        else:
            raise TypeError("Spool.put() 需要 InboxMessage 或字典")
        message_id = record.get("message_id")
        if not isinstance(message_id, str) or not message_id.strip():
            raise ValueError("spool 消息缺少 message_id")
        record["session_id"] = session_id
        directory = self._session_dir(session_id)
        directory.mkdir(parents=True, exist_ok=True)
        path = self._message_path(session_id, message_id)
        if path.is_file():
            return path
        tmp = directory / f".{quote(message_id, safe='')}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        try:
            with tmp.open("w", encoding="utf-8") as fh:
                json.dump(record, fh, ensure_ascii=False, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            try:
                os.link(tmp, path)
            except FileExistsError:
                pass
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return path

    def list_pending(self, session_id: str) -> list[dict]:
        directory = self._session_dir(session_id)
        if not directory.is_dir():
            return []
        records: list[dict] = []
        for path in sorted(directory.glob("*.json")):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(record, dict):
                continue
            if not isinstance(record.get("message_id"), str) or not record["message_id"]:
                continue
            records.append(record)
        records.sort(
            key=lambda r: (
                float(r.get("created_at") or 0),
                str(r.get("message_id") or ""),
            )
        )
        return records

    def ack(self, session_id: str, message_id: str) -> bool:
        path = self._message_path(session_id, message_id)
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return False
