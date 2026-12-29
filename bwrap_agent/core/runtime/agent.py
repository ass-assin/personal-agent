"""Agent 身份描述：一个 agent 的名字、父子关系、根归属与可选配置。

这一层只描述身份，不负责注册表、会话生命周期或消息投递；注册表与 worker
线程见同目录的 ``runtime.py``。身份信息写入事件日志/日志 header；模型侧只在
稳定的 system 消息中以身份上下文呈现（由 TurnRunner 注入），**不进入逐事件
模型历史**。

约定：
  * 根 agent：``parent_id is None``、``depth == 0``、``root_id == agent_id``；
  * 子 agent：必须有 ``parent_id``、``root_id``，且 ``depth >= 1``；
  * 所有 ID/name/session_id 都是非空字符串；
  * 配置字段（preset/model/prompt/tool_scope/policy）可随 header 持久化，
    冷恢复时由它们还原子 Agent 自己的配置；api_key 等凭据永远不写入日志。
"""

from __future__ import annotations

import copy
import json
import os
import uuid
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from .schema import validate_output_schema
from .validators import normalize_validators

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


def _model_fields(model: "ModelSettings") -> dict:
    """序列化模型配置，但绝不写入 api_key。"""
    return {
        "base_url": model.base_url,
        "model": model.model,
        "temperature": model.temperature,
        "max_output_tokens": model.max_output_tokens,
        "request_timeout": model.request_timeout,
        "retries": model.retries,
        "backoff": model.backoff,
        "stream_include_usage": model.stream_include_usage,
    }


def _model_from_fields(data: object) -> "ModelSettings | None":
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ValueError("model 配置必须是 dict")
    from ...config.settings import ModelSettings

    defaults = ModelSettings.from_env()
    return ModelSettings(
        base_url=str(data.get("base_url", defaults.base_url)),
        # 凭据不落盘：恢复时使用当前进程环境中的密钥，运行时还会尝试从父 agent 补齐。
        api_key=(os.environ.get("COMPLETION_API_KEY") or "").strip(),
        model=str(data.get("model", defaults.model)),
        temperature=float(data.get("temperature", defaults.temperature)),
        max_output_tokens=int(data.get("max_output_tokens", defaults.max_output_tokens)),
        request_timeout=float(data.get("request_timeout", defaults.request_timeout)),
        retries=int(data.get("retries", defaults.retries)),
        backoff=float(data.get("backoff", defaults.backoff)),
        stream_include_usage=bool(data.get("stream_include_usage",
                                         defaults.stream_include_usage)),
    )


def _prompt_from_fields(data: object) -> "PromptSpec | None":
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ValueError("prompt 配置必须是 dict")
    from ...llm.prompts import PromptSpec, normalize_task_mode

    base = data.get("base")
    suffix = data.get("suffix", "")
    task_mode = normalize_task_mode(data.get("task_mode", ""))
    if not isinstance(base, str) or not isinstance(suffix, str):
        raise ValueError("prompt.base/suffix 必须是字符串")
    return PromptSpec(base=base, suffix=suffix, task_mode=task_mode)


def _scope_from_fields(data: object) -> "ToolScope | None":
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ValueError("tool_scope 配置必须是 dict")
    from ..tools.registry import ToolScope

    allowed = data.get("allowed_names")
    if allowed is not None:
        if not isinstance(allowed, (list, tuple)) or any(
                not isinstance(name, str) for name in allowed):
            raise ValueError("tool_scope.allowed_names 必须是字符串数组或 null")
        allowed = frozenset(allowed)
    return ToolScope(permission_mode=data.get("permission_mode", "workspace-write"),
                     allowed_names=allowed)


def _policy_fields(policy: "Policy") -> dict:
    return {
        "mode": policy.mode,
        "writable": [str(p) for p in policy.writable],
        "ro_roots": [str(p) for p in policy.ro_roots],
        "hidden": [str(p) for p in policy.hidden],
        "deny_globs": list(policy.deny_globs),
        "cwd": str(policy.cwd),
        "memory_dir": str(policy.memory_dir) if policy.memory_dir is not None else None,
    }


def _policy_from_fields(data: object) -> "Policy | None":
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ValueError("policy 配置必须是 dict")
    from ...core.isolation.policy import Policy

    def paths(key: str) -> tuple:
        value = data.get(key, ())
        if not isinstance(value, (list, tuple)) or any(
                not isinstance(item, str) for item in value):
            raise ValueError(f"policy.{key} 必须是路径字符串数组")
        return tuple(item for item in value)

    def optional_path(key: str):
        value = data.get(key)
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError(f"policy.{key} 必须是路径字符串或 null")
        return value

    deny = data.get("deny_globs", ())
    if not isinstance(deny, (list, tuple)) or any(
            not isinstance(item, str) for item in deny):
        raise ValueError("policy.deny_globs 必须是字符串数组")
    return Policy(
        mode=data.get("mode", "workspace-write"),
        writable=paths("writable"),
        ro_roots=paths("ro_roots"),
        hidden=paths("hidden"),
        deny_globs=tuple(deny),
        cwd=data.get("cwd", "."),
        memory_dir=optional_path("memory_dir"),
    )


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
    validators: list[dict] | None = None
    preset: str | None = None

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
        if self.preset is not None:
            _require_text(self.preset, "preset")
        if self.output_schema is not None:
            try:
                json.dumps(self.output_schema, ensure_ascii=False, allow_nan=False)
            except (TypeError, ValueError) as exc:
                raise ValueError("output_schema 必须可以 JSON 序列化") from exc
            validate_output_schema(self.output_schema)
            # dict 字段在 frozen dataclass 里仍可被外部修改，复制一份避免共享状态。
            object.__setattr__(self, "output_schema", copy.deepcopy(self.output_schema))
        if self.validators is not None:
            object.__setattr__(
                self, "validators",
                copy.deepcopy(normalize_validators(self.validators,
                                                   label="validators")))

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
             output_schema: dict | None = None,
             validators: list[dict] | None = None,
             preset: str | None = None) -> "AgentDescriptor":
        """创建根 agent；默认 ``agent_id = session_id``（无 session 时生成 id）。"""
        aid = agent_id or session_id or new_agent_id("root")
        return cls(agent_id=aid, parent_id=None, root_id=aid, name=name,
                   depth=0, session_id=session_id, model=model, prompt=prompt,
                   tool_scope=tool_scope, policy=policy,
                   output_schema=output_schema,
                   validators=validators, preset=preset)

    @classmethod
    def child(cls, parent: "AgentDescriptor", *, name: str,
              agent_id: str | None = None, session_id: str | None = None,
              model: ModelSettings | None = None,
              prompt: PromptSpec | None = None,
              tool_scope: ToolScope | None = None,
              policy: Policy | None = None,
              output_schema: dict | None = None,
              validators: list[dict] | None = None,
              preset: str | None = None) -> "AgentDescriptor":
        """从父 descriptor 创建子 agent，默认继承父的配置对象。"""
        if not isinstance(parent, AgentDescriptor):
            raise TypeError("parent 必须是 AgentDescriptor")
        _require_text(name, "name")
        child_validators = (parent.validators
                            if validators is None else validators)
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
            validators=child_validators,
            preset=parent.preset if preset is None else preset,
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
        if self.validators is not None:
            fields["validators"] = copy.deepcopy(self.validators)
        if self.preset is not None:
            fields["preset"] = self.preset
        if self.model is not None:
            fields["model"] = _model_fields(self.model)
        if self.prompt is not None:
            fields["prompt"] = {"base": self.prompt.base,
                                "suffix": self.prompt.suffix,
                                "task_mode": self.prompt.task_mode}
        if self.tool_scope is not None:
            fields["tool_scope"] = {
                "permission_mode": self.tool_scope.permission_mode,
                "allowed_names": (None if self.tool_scope.allowed_names is None
                                  else sorted(self.tool_scope.allowed_names)),
            }
        if self.policy is not None:
            fields["policy"] = _policy_fields(self.policy)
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
            validators=data.get("validators"),
            preset=data.get("preset"),
            model=_model_from_fields(data.get("model")),
            prompt=_prompt_from_fields(data.get("prompt")),
            tool_scope=_scope_from_fields(data.get("tool_scope")),
            policy=_policy_from_fields(data.get("policy")),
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
