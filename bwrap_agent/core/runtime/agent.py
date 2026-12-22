"""Agent 身份描述：一个 agent 的名字、父子关系、根归属与可选配置。

这一层只描述身份，不负责注册表、会话生命周期或消息投递；注册表与 worker
线程见同目录的 ``runtime.py``。身份信息只写入事件日志/日志 header，
**不进入模型历史或系统提示词**。

约定：
  * 根 agent：``parent_id is None``、``depth == 0``、``root_id == agent_id``；
  * 子 agent：必须有 ``parent_id``、``root_id``，且 ``depth >= 1``；
  * 所有 ID/name/session_id 都是非空字符串；
  * 配置字段（model/prompt/tool_scope/policy）为可选对象引用，不参与日志序列化，
    后续由 AgentRuntime 负责继承和运行时使用。
"""

from __future__ import annotations

import copy
import json
import uuid
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ...config.settings import ModelSettings
    from ...llm.prompts import PromptSpec
    from ..isolation.policy import Policy
    from ..tools.registry import ToolScope


def new_agent_id(prefix: str = "agent") -> str:
    """生成一个短小、可读、进程内唯一的 agent id。"""
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _require_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 必须是非空字符串")
    return value


@dataclass(frozen=True)
class AgentDescriptor:
    """不可变的 agent 身份描述。"""

    agent_id: str
    parent_id: str | None = None
    root_id: str | None = None
    name: str = "root"
    depth: int = 0
    session_id: str | None = None
    model: ModelSettings | None = None
    prompt: PromptSpec | None = None
    tool_scope: ToolScope | None = None
    policy: Policy | None = None
    output_schema: dict | None = None

    def __post_init__(self) -> None:
        _require_text(self.agent_id, "agent_id")
        _require_text(self.name, "name")
        if not isinstance(self.depth, int) or isinstance(self.depth, bool) or self.depth < 0:
            raise ValueError("depth 必须是非负整数")
        if self.parent_id is not None:
            _require_text(self.parent_id, "parent_id")
            if self.parent_id == self.agent_id:
                raise ValueError("agent 不能以自己为 parent_id")
        if self.session_id is not None:
            _require_text(self.session_id, "session_id")
        if self.output_schema is not None:
            if not isinstance(self.output_schema, dict):
                raise ValueError("output_schema 必须是 JSON Schema 对象")
            if self.output_schema.get("type") != "object":
                raise ValueError("output_schema 的根类型必须是 object")
            try:
                json.dumps(self.output_schema, ensure_ascii=False, allow_nan=False)
            except (TypeError, ValueError) as exc:
                raise ValueError("output_schema 必须可以 JSON 序列化") from exc
            # dict 字段在 frozen dataclass 里仍可被外部修改，复制一份避免共享状态。
            object.__setattr__(self, "output_schema", copy.deepcopy(self.output_schema))

        if self.parent_id is None:
            if self.depth != 0:
                raise ValueError("根 agent 的 depth 必须为 0")
            if self.root_id is None:
                object.__setattr__(self, "root_id", self.agent_id)
            else:
                _require_text(self.root_id, "root_id")
                if self.root_id != self.agent_id:
                    raise ValueError("根 agent 的 root_id 必须等于 agent_id")
        else:
            if self.depth < 1:
                raise ValueError("子 agent 的 depth 必须 >= 1")
            if self.root_id is None:
                raise ValueError("子 agent 必须提供 root_id（或使用 AgentDescriptor.child()）")
            _require_text(self.root_id, "root_id")
            if self.root_id == self.agent_id:
                raise ValueError("子 agent 的 root_id 不能等于自己的 agent_id")

    @property
    def is_root(self) -> bool:
        return self.parent_id is None

    @classmethod
    def root(cls, *, session_id: str | None = None,
             agent_id: str | None = None, name: str = "root",
             model: ModelSettings | None = None,
             prompt: PromptSpec | None = None,
             tool_scope: ToolScope | None = None,
             policy: Policy | None = None,
             output_schema: dict | None = None) -> "AgentDescriptor":
        """创建根 agent；默认 ``agent_id = session_id``（无 session 时生成 id）。"""
        aid = agent_id or session_id or new_agent_id("root")
        return cls(agent_id=aid, parent_id=None, root_id=aid, name=name,
                   depth=0, session_id=session_id, model=model, prompt=prompt,
                   tool_scope=tool_scope, policy=policy,
                   output_schema=output_schema)

    @classmethod
    def child(cls, parent: "AgentDescriptor", *, name: str,
              agent_id: str | None = None, session_id: str | None = None,
              model: ModelSettings | None = None,
              prompt: PromptSpec | None = None,
              tool_scope: ToolScope | None = None,
              policy: Policy | None = None,
              output_schema: dict | None = None) -> "AgentDescriptor":
        """从父 descriptor 创建子 agent，默认继承父的配置对象。"""
        if not isinstance(parent, AgentDescriptor):
            raise TypeError("parent 必须是 AgentDescriptor")
        _require_text(name, "name")
        return cls(
            agent_id=agent_id or new_agent_id("agent"),
            parent_id=parent.agent_id,
            root_id=parent.root_id,
            name=name,
            depth=parent.depth + 1,
            session_id=session_id,
            model=parent.model if model is None else model,
            prompt=parent.prompt if prompt is None else prompt,
            tool_scope=parent.tool_scope if tool_scope is None else tool_scope,
            policy=parent.policy if policy is None else policy,
            output_schema=output_schema,
        )

    def identity(self) -> dict:
        """日志/header 的纯身份字段（不含运行时对象）。"""
        return {
            "agent_id": self.agent_id,
            "parent_id": self.parent_id,
            "root_id": self.root_id,
            "name": self.name,
            "depth": self.depth,
            "session_id": self.session_id,
        }

    def header_fields(self) -> dict:
        """写入 session/start header 的字段；session_id 已由 header 自己携带。"""
        fields = {
            "agent_id": self.agent_id,
            "name": self.name,
            "parent_id": self.parent_id,
            "root_id": self.root_id,
            "depth": self.depth,
        }
        if self.output_schema is not None:
            fields["output_schema"] = copy.deepcopy(self.output_schema)
        return fields

    def to_event(self) -> dict:
        """构造一条完整的 ``agent/created`` 事件载荷。"""
        return {"kind": "agent/created", **self.identity()}

    @classmethod
    def from_mapping(cls, data: dict, *, session_id: str | None = None) -> "AgentDescriptor":
        """从 header/event 的映射恢复 descriptor（忽略其中的 kind 等额外字段）。"""
        if not isinstance(data, dict):
            raise TypeError("agent 身份数据必须是 dict")
        if "agent_id" not in data:
            raise ValueError("缺少 agent_id")
        return cls(
            agent_id=data.get("agent_id"),
            parent_id=data.get("parent_id"),
            root_id=data.get("root_id"),
            name=data.get("name", "root"),
            depth=data.get("depth", 0),
            session_id=data.get("session_id", session_id),
            output_schema=data.get("output_schema"),
        )

    @classmethod
    def from_event(cls, event: dict) -> "AgentDescriptor":
        if not isinstance(event, dict) or event.get("kind") != "agent/created":
            raise ValueError("不是 agent/created 事件")
        return cls.from_mapping(event)

    def with_session(self, session_id: str | None) -> "AgentDescriptor":
        """返回绑定到指定 session 的副本。"""
        if session_id is None or self.session_id == session_id:
            return self
        if self.session_id is not None:
            raise ValueError(
                f"agent {self.agent_id} 已归属 session {self.session_id}，"
                f"不能再绑定到 {session_id}")
        return replace(self, session_id=session_id)
