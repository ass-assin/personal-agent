"""子 agent preset 注册表与解析。

Preset 是声明式 JSON 配置：内置 ``standard`` 等价于“不额外覆盖”，
项目根目录的 ``.dsh/presets/*.json`` 可新增 preset 或覆盖同 id 的内置项。
preset 只在新建子 agent 时按 id 解析为 prompt / model / tool_scope /
output_schema，解析结果写入 session header；resume 不再按 id 重解析。
"""

from __future__ import annotations

import copy
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .agent import AgentDescriptor

PRESET_DIR = Path(".dsh") / "presets"
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_TOP_KEYS = frozenset({
    "id", "description", "prompt", "model", "tool_scope", "output_schema",
    "validators", "budget",
})
_PROMPT_KEYS = frozenset({"base", "suffix", "task_mode"})
_MODEL_KEYS = frozenset({
    "base_url", "model", "temperature", "max_output_tokens",
    "request_timeout", "retries", "backoff", "stream_include_usage",
})
_SCOPE_KEYS = frozenset({"permission_mode", "allowed_tools"})
_BUDGET_KEYS = frozenset({"max_steps", "max_seconds"})


class PresetError(ValueError):
    """preset 定义非法、未知或超出父级权限。"""


@dataclass(frozen=True)
class PresetPrompt:
    base: str | None = None
    suffix: str | None = None
    task_mode: str | None = None


@dataclass(frozen=True)
class PresetModel:
    base_url: str | None = None
    model: str | None = None
    temperature: float | None = None
    max_output_tokens: int | None = None
    request_timeout: float | None = None
    retries: int | None = None
    backoff: float | None = None
    stream_include_usage: bool | None = None

    def updates(self) -> dict[str, Any]:
        return {
            key: value
            for key, value in {
                "base_url": self.base_url,
                "model": self.model,
                "temperature": self.temperature,
                "max_output_tokens": self.max_output_tokens,
                "request_timeout": self.request_timeout,
                "retries": self.retries,
                "backoff": self.backoff,
                "stream_include_usage": self.stream_include_usage,
            }.items()
            if value is not None
        }


@dataclass(frozen=True)
class PresetToolScope:
    permission_mode: str | None = None
    allowed_names: frozenset[str] | None = None


@dataclass(frozen=True)
class PresetBudget:
    max_steps: int | None = None
    max_seconds: float | None = None


@dataclass(frozen=True)
class Preset:
    id: str
    description: str = ""
    prompt: PresetPrompt | None = None
    model: PresetModel | None = None
    tool_scope: PresetToolScope | None = None
    output_schema: dict | None = None
    validators: list[dict] | None = None
    budget: PresetBudget | None = None
    source: str = "builtin"


@dataclass(frozen=True)
class ResolvedPreset:
    preset: Preset
    model: Any
    prompt: Any
    tool_scope: Any
    output_schema: dict | None
    validators: list[dict] | None = None
    budget: PresetBudget | None = None


def _reject_unknown(data: dict, allowed: frozenset[str], label: str) -> None:
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise PresetError(
            f"{label} 使用了不支持的字段：{', '.join(unknown)}；"
            f"支持：{', '.join(sorted(allowed))}")


def _parse_prompt(value: object, label: str) -> PresetPrompt | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise PresetError(f"{label}.prompt 必须是对象")
    _reject_unknown(value, _PROMPT_KEYS, f"{label}.prompt")
    base = value.get("base")
    suffix = value.get("suffix")
    task_mode = value.get("task_mode")
    if base is not None and (not isinstance(base, str) or not base.strip()):
        raise PresetError(f"{label}.prompt.base 必须是非空字符串")
    if suffix is not None and not isinstance(suffix, str):
        raise PresetError(f"{label}.prompt.suffix 必须是字符串")
    if task_mode is not None:
        if not isinstance(task_mode, str):
            raise PresetError(f"{label}.prompt.task_mode 必须是字符串")
        from ...llm.prompts import normalize_task_mode
        try:
            task_mode = normalize_task_mode(task_mode)
        except ValueError as exc:
            raise PresetError(f"{label}.prompt.task_mode 不合法：{exc}") from exc
    if base is None and suffix is None and task_mode is None:
        raise PresetError(f"{label}.prompt 至少提供 base、suffix 或 task_mode")
    return PresetPrompt(base=base, suffix=suffix, task_mode=task_mode)


def _number(value: object) -> bool:
    return (isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value)))


def _parse_model(value: object, label: str) -> PresetModel | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise PresetError(f"{label}.model 必须是对象")
    _reject_unknown(value, _MODEL_KEYS, f"{label}.model")
    if not value:
        raise PresetError(f"{label}.model 至少包含一个字段")
    updates: dict[str, Any] = {}
    for key in ("base_url", "model"):
        if key in value:
            raw = value[key]
            if not isinstance(raw, str) or not raw.strip():
                raise PresetError(f"{label}.model.{key} 必须是非空字符串")
            updates[key] = raw.strip().rstrip("/") if key == "base_url" else raw.strip()
    if "temperature" in value:
        raw = value["temperature"]
        if not _number(raw):
            raise PresetError(f"{label}.model.temperature 必须是有限数字")
        updates["temperature"] = float(raw)
    if "max_output_tokens" in value:
        raw = value["max_output_tokens"]
        if not isinstance(raw, int) or isinstance(raw, bool) or raw <= 0:
            raise PresetError(f"{label}.model.max_output_tokens 必须是正整数")
        updates["max_output_tokens"] = raw
    if "request_timeout" in value:
        raw = value["request_timeout"]
        if not _number(raw) or float(raw) <= 0:
            raise PresetError(f"{label}.model.request_timeout 必须是正数")
        updates["request_timeout"] = float(raw)
    if "retries" in value:
        raw = value["retries"]
        if not isinstance(raw, int) or isinstance(raw, bool) or raw < 0:
            raise PresetError(f"{label}.model.retries 必须是非负整数")
        updates["retries"] = raw
    if "backoff" in value:
        raw = value["backoff"]
        if not _number(raw) or float(raw) < 0:
            raise PresetError(f"{label}.model.backoff 必须是非负数")
        updates["backoff"] = float(raw)
    if "stream_include_usage" in value:
        raw = value["stream_include_usage"]
        if not isinstance(raw, bool):
            raise PresetError(f"{label}.model.stream_include_usage 必须是布尔值")
        updates["stream_include_usage"] = raw
    return PresetModel(**updates)


def _parse_tool_scope(value: object, label: str) -> PresetToolScope | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise PresetError(f"{label}.tool_scope 必须是对象")
    _reject_unknown(value, _SCOPE_KEYS, f"{label}.tool_scope")
    if not value:
        raise PresetError(f"{label}.tool_scope 至少包含一个字段")
    mode = value.get("permission_mode")
    if mode is not None:
        from ..isolation import policy as policy_mod

        if not isinstance(mode, str) or mode not in policy_mod.MODES:
            raise PresetError(
                f"{label}.tool_scope.permission_mode 可选值："
                f"{', '.join(policy_mod.MODES)}")
    allowed: frozenset[str] | None = None
    if "allowed_tools" in value:
        raw = value["allowed_tools"]
        if raw is not None:
            if (not isinstance(raw, list)
                    or any(not isinstance(item, str) or not item.strip()
                           for item in raw)):
                raise PresetError(
                    f"{label}.tool_scope.allowed_tools 必须是工具名（非空字符串）数组")
            allowed = frozenset(item.strip() for item in raw)
    return PresetToolScope(permission_mode=mode, allowed_names=allowed)


def _parse_budget(value: object, label: str) -> PresetBudget | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise PresetError(f"{label}.budget 必须是对象")
    _reject_unknown(value, _BUDGET_KEYS, f"{label}.budget")
    if not value:
        raise PresetError(f"{label}.budget 至少包含一个字段")
    max_steps = value.get("max_steps")
    max_seconds = value.get("max_seconds")
    if max_steps is not None:
        if (not isinstance(max_steps, int) or isinstance(max_steps, bool)
                or max_steps < 0):
            raise PresetError(
                f"{label}.budget.max_steps 必须是非负整数（0 表示不限制）")
    if max_seconds is not None:
        if not _number(max_seconds) or float(max_seconds) < 0:
            raise PresetError(
                f"{label}.budget.max_seconds 必须是非负数（0 表示不限制）")
        max_seconds = float(max_seconds)
    return PresetBudget(max_steps=max_steps, max_seconds=max_seconds)


def _parse_output_schema(value: object, label: str) -> dict | None:
    if value is None:
        return None
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise PresetError(f"{label}.output_schema 必须可以 JSON 序列化") from exc
    from .schema import validate_output_schema

    try:
        validate_output_schema(value)
    except ValueError as exc:
        raise PresetError(f"{label}.output_schema 不合法：{exc}") from exc
    return copy.deepcopy(value)


def _parse_validators(validators: object, label: str) -> list[dict] | None:
    """校验 preset 的 validators 列表。"""
    from .validators import normalize_validators

    if validators is None:
        return None
    try:
        return normalize_validators(validators, label=label)
    except ValueError as exc:
        raise PresetError(str(exc)) from exc


def _parse_preset(path: Path) -> Preset:
    label = str(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise PresetError(f"{label}: 无法读取：{exc}") from exc
    except json.JSONDecodeError as exc:
        raise PresetError(f"{label}: JSON 解析失败：{exc}") from exc
    if not isinstance(data, dict):
        raise PresetError(f"{label}: 顶层必须是对象")
    _reject_unknown(data, _TOP_KEYS, label)
    stem = path.stem
    if _ID_RE.fullmatch(stem) is None:
        raise PresetError(f"{label}: 文件名必须匹配 {_ID_RE.pattern}")
    preset_id = data.get("id", stem)
    if preset_id != stem:
        raise PresetError(f"{label}: id 必须省略或等于文件名 {stem!r}")
    description = data.get("description", "")
    if not isinstance(description, str):
        raise PresetError(f"{label}.description 必须是字符串")
    validators = _parse_validators(data.get("validators"), label)
    return Preset(
        id=preset_id,
        description=description,
        prompt=_parse_prompt(data.get("prompt"), label),
        model=_parse_model(data.get("model"), label),
        tool_scope=_parse_tool_scope(data.get("tool_scope"), label),
        output_schema=_parse_output_schema(data.get("output_schema"), label),
        validators=validators,
        budget=_parse_budget(data.get("budget"), label),
        source=label,
    )


def project_root_for(cwd: Path | str) -> Path:
    """向上找最近的 ``.git``；找不到就用 cwd 本身。"""
    current = Path(cwd).expanduser()
    try:
        current = current.resolve()
    except OSError:
        current = current.absolute()
    for directory in (current, *current.parents):
        if (directory / ".git").exists():
            return directory
    return current


def _builtin_presets() -> dict[str, Preset]:
    return {
        "standard": Preset(
            id="standard",
            description="默认行为：不额外覆盖，继承父 agent 或环境配置",
            source="builtin",
        ),
    }


def load_presets(project_root: Path | str | None = None) -> dict[str, Preset]:
    """加载内置 preset 与项目 ``.dsh/presets/*.json``；同 id 项目覆盖内置。"""
    presets = _builtin_presets()
    if project_root is None:
        return presets
    directory = Path(project_root) / PRESET_DIR
    if not directory.exists():
        return presets
    if not directory.is_dir():
        raise PresetError(f"{directory} 不是目录")
    for path in sorted(directory.glob("*.json")):
        preset = _parse_preset(path)
        presets[preset.id] = preset
    return presets


def get_preset(preset_id: str, project_root: Path | str | None = None) -> Preset:
    if not isinstance(preset_id, str) or not preset_id.strip():
        raise PresetError("preset 必须是非空字符串")
    key = preset_id.strip()
    presets = load_presets(project_root)
    preset = presets.get(key)
    if preset is None:
        raise PresetError(
            f"未知 preset：{key}（可用：{', '.join(sorted(presets))}）")
    return preset


def _root_for(parent: AgentDescriptor, policy: Any) -> Path:
    if parent.policy is not None:
        return project_root_for(parent.policy.cwd)
    if policy is not None:
        return project_root_for(policy.cwd)
    return project_root_for(Path.cwd())


def resolve_preset(
        parent: AgentDescriptor, preset_id: str, *,
        policy: Any = None,
        project_root: Path | str | None = None) -> ResolvedPreset:
    """把 preset 应用到父 descriptor，返回解析后的子 agent 配置。

    工具权限与白名单只能继承或收窄：不能宽于父 descriptor 的 tool_scope，
    也不能宽于当前 policy 的 mode。
    """
    preset = get_preset(
        preset_id,
        project_root if project_root is not None else _root_for(parent, policy))

    from ...config.settings import ModelSettings
    from ...llm.prompts import PromptSpec
    from ..isolation import policy as policy_mod
    from ..tools.registry import ToolScope

    prompt = parent.prompt
    if preset.prompt is not None:
        defaults = PromptSpec.from_env()
        base = (preset.prompt.base if preset.prompt.base is not None
                else (parent.prompt.base if parent.prompt is not None
                      else defaults.base))
        suffix = (preset.prompt.suffix if preset.prompt.suffix is not None
                  else (parent.prompt.suffix if parent.prompt is not None
                        else defaults.suffix))
        task_mode = (preset.prompt.task_mode if preset.prompt.task_mode is not None
                     else (parent.prompt.task_mode if parent.prompt is not None
                           else defaults.task_mode))
        prompt = PromptSpec(base=base, suffix=suffix, task_mode=task_mode)

    model = parent.model
    if preset.model is not None:
        model = (parent.model if parent.model is not None
                 else ModelSettings.from_env())
        updates = preset.model.updates()
        if updates:
            import dataclasses

            model = dataclasses.replace(model, **updates)

    scope = parent.tool_scope
    if preset.tool_scope is not None:
        base_scope = parent.tool_scope
        cap = policy if policy is not None else parent.policy
        mode = preset.tool_scope.permission_mode
        if mode is None:
            mode = (base_scope.permission_mode if base_scope is not None
                    else (cap.mode if cap is not None else "workspace-write"))
        mode_rank = policy_mod.MODES.index(mode)
        if cap is not None and mode_rank > policy_mod.MODES.index(cap.mode):
            raise PresetError(
                f"preset {preset.id} 的工具权限 {mode} 不能宽于当前策略 {cap.mode}")
        if base_scope is not None and mode_rank > policy_mod.MODES.index(
                base_scope.permission_mode):
            raise PresetError(
                f"preset {preset.id} 的工具权限 {mode} 不能宽于父 agent "
                f"{base_scope.permission_mode}")
        allowed = preset.tool_scope.allowed_names
        if allowed is None:
            allowed = base_scope.allowed_names if base_scope is not None else None
        elif base_scope is not None and base_scope.allowed_names is not None:
            extra = allowed - base_scope.allowed_names
            if extra:
                raise PresetError(
                    f"preset {preset.id} 的 allowed_tools 超出父 agent 允许范围："
                    + ", ".join(sorted(extra)))
        scope = ToolScope(permission_mode=mode, allowed_names=allowed)

    output_schema = (copy.deepcopy(preset.output_schema)
                     if preset.output_schema is not None else None)
    validators = (copy.deepcopy(preset.validators)
                  if preset.validators is not None else None)
    return ResolvedPreset(
        preset=preset,
        model=model,
        prompt=prompt,
        tool_scope=scope,
        output_schema=output_schema,
        validators=validators,
        budget=preset.budget,
    )
