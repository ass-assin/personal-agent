"""声明式结构化输出校验器注册表与执行链。

validator 是 preset / AgentDescriptor 可配置的本地确定性校验单元：
配置形如 ``{"name": "evidence", "config": {...}}``。默认不启用任何校验；
只有显式配置 ``validators`` 时，
structured_output 提交前才会执行校验。

领域校验逻辑通过 ``register_validator`` 注册，核心循环不依赖具体领域字段；
evidence 契约作为内置的 ``evidence`` 校验器提供。
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from typing import Any, Callable

from . import evidence as evidence_mod


@dataclass(frozen=True)
class ValidatorContext:
    """执行校验时可用的运行时上下文。"""

    policy: Any = None
    session: Any = None


@dataclass(frozen=True)
class ValidatorDefinition:
    """一个已注册校验器的元数据与实现。"""

    name: str
    normalize: Callable[[object], dict]
    check: Callable[[dict, dict, ValidatorContext], tuple[list[str], list[dict]]]
    prompt: Callable[[dict], str] | None = None
    title: str = ""


_DEFINITIONS: dict[str, ValidatorDefinition] = {}
_SPEC_KEYS = frozenset({"name", "config"})


def register_validator(
        name: str, *,
        normalize: Callable[[object], dict] | None = None,
        check: Callable[[dict, dict, ValidatorContext], tuple[list[str], list[dict]]],
        prompt: Callable[[dict], str] | None = None,
        title: str | None = None,
        replace: bool = False) -> None:
    """注册一个校验器。

    ``normalize(config)`` 负责静态校验并返回规范化配置（可省略，默认要求
    dict 并深拷贝）；配置非法时必须抛出 ``ValueError``。
    ``check(payload, config, context)`` 返回 ``(problems, records)``；
    problems 非空表示校验失败，records 是写入审计事件的附加信息。
    ``prompt(config)`` 返回注入系统提示词的说明文本（可选）。
    """
    if not isinstance(name, str) or not name.strip():
        raise ValueError("validator name 必须是非空字符串")
    key = name.strip()
    if not callable(check):
        raise ValueError(f"validator {key} 的 check 必须是可调用对象")
    if normalize is None:
        def normalize(value: object) -> dict:
            if not isinstance(value, dict):
                raise ValueError("config 必须是 JSON 对象")
            return _dump_config(value)
    if not callable(normalize):
        raise ValueError(f"validator {key} 的 normalize 必须是可调用对象")
    if prompt is not None and not callable(prompt):
        raise ValueError(f"validator {key} 的 prompt 必须是可调用对象或 None")
    if key in _DEFINITIONS and not replace:
        raise ValueError(f"validator 已注册：{key}")
    _DEFINITIONS[key] = ValidatorDefinition(
        name=key,
        normalize=normalize,
        check=check,
        prompt=prompt,
        title=title or key,
    )


def unregister_validator(name: str) -> None:
    """移除已注册的校验器（主要供测试或宿主应用调整注册表）。"""
    _DEFINITIONS.pop(str(name).strip(), None)


def get_validator(name: str) -> ValidatorDefinition | None:
    return _DEFINITIONS.get(name)


def list_validators() -> tuple[str, ...]:
    return tuple(sorted(_DEFINITIONS))


def _dump_config(config: object) -> dict:
    try:
        json.dumps(config, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("config 必须可以 JSON 序列化") from exc
    return copy.deepcopy(config)


def normalize_validators(value: object, label: str = "validators") -> list[dict] | None:
    """校验并规范化 validator 配置列表；``None`` 表示未配置。"""
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError(f"{label} 必须是数组")
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} 必须可以 JSON 序列化") from exc
    result: list[dict] = []
    for index, item in enumerate(value):
        item_label = f"{label}[{index}]"
        if not isinstance(item, dict):
            raise ValueError(f"{item_label} 必须是对象")
        unknown = sorted(set(item) - _SPEC_KEYS)
        if unknown:
            raise ValueError(
                f"{item_label} 使用了不支持的字段：{', '.join(unknown)}；"
                f"支持：{', '.join(sorted(_SPEC_KEYS))}")
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{item_label}.name 必须是非空字符串")
        key = name.strip()
        definition = get_validator(key)
        if definition is None:
            raise ValueError(
                f"{item_label}.name 未注册：{key}；"
                f"已注册：{', '.join(list_validators()) or '无'}")
        raw_config = item.get("config", {})
        if raw_config is None:
            raw_config = {}
        if not isinstance(raw_config, dict):
            raise ValueError(f"{item_label}.config 必须是对象")
        try:
            config = definition.normalize(copy.deepcopy(raw_config))
        except ValueError as exc:
            raise ValueError(f"{item_label}（{key}）配置不合法：{exc}") from exc
        if not isinstance(config, dict):
            raise ValueError(f"{item_label}（{key}）规范化结果必须是对象")
        result.append({"name": key, "config": _dump_config(config)})
    return result


@dataclass(frozen=True)
class ValidatorResult:
    name: str
    title: str
    problems: tuple[str, ...]
    records: tuple[dict, ...]

    @property
    def ok(self) -> bool:
        return not self.problems

    def audit(self) -> dict:
        return {"name": self.name, "records": [copy.deepcopy(r) for r in self.records]}


def run_validators(
        specs: list[dict] | None, payload: dict, *,
        policy: Any = None, session: Any = None) -> list[ValidatorResult]:
    """按配置顺序执行校验链；单个校验器抛异常时按失败处理（fail closed）。"""
    if not specs:
        return []
    context = ValidatorContext(policy=policy, session=session)
    results: list[ValidatorResult] = []
    for spec in specs:
        name = spec["name"]
        definition = get_validator(name)
        if definition is None:
            results.append(ValidatorResult(
                name=name, title=name,
                problems=(f"validator {name} 未注册",), records=()))
            continue
        try:
            problems, records = definition.check(
                payload, copy.deepcopy(spec["config"]), context)
        except Exception as exc:  # noqa: BLE001 - 校验器错误必须反馈给模型
            results.append(ValidatorResult(
                name=name, title=definition.title,
                problems=(f"执行失败：{type(exc).__name__}: {exc}",), records=()))
            continue
        problem_list = tuple(str(p) for p in (problems or ()))
        record_list = tuple(copy.deepcopy(list(records or ())))
        results.append(ValidatorResult(
            name=name, title=definition.title or name,
            problems=problem_list, records=record_list))
    return results


def format_validator_error(results: list[ValidatorResult]) -> str:
    failed = [result for result in results if result.problems]
    if not failed:
        return ""
    lines = ["错误：结构化输出校验失败："]
    for result in failed:
        label = result.title or result.name
        lines.append(f"- {label}（{result.name}）：")
        for problem in result.problems:
            lines.append(f"    - {problem}")
    lines.append("这次提交未生效（structured_output 未记录）。请根据上面的错误修正后重新调用。")
    return "\n".join(lines)


def render_validator_prompt(specs: list[dict] | None) -> str:
    """渲染所有校验器注入系统提示词的说明文本。"""
    if not specs:
        return ""
    parts: list[str] = []
    for spec in specs:
        name = spec["name"]
        definition = get_validator(name)
        if definition is None:
            raise ValueError(f"validator 未注册：{name}")
        if definition.prompt is not None:
            try:
                text = definition.prompt(copy.deepcopy(spec["config"]))
            except Exception as exc:
                raise ValueError(f"validator {name} 生成提示词失败：{exc}") from exc
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
        else:
            parts.append(
                f"提交 structured_output 前会执行校验器 `{name}`；"
                "校验不通过时本次提交不会生效。")
    return "\n\n".join(parts)


def _check_evidence(payload: dict, config: dict, context: ValidatorContext):
    return evidence_mod.validate_evidence(
        payload, config, policy=context.policy, session=context.session)


def _evidence_prompt(config: dict) -> str:
    return evidence_mod.contract_prompt(config)


register_validator(
    "evidence",
    normalize=evidence_mod.validate_evidence_contract,
    check=_check_evidence,
    prompt=_evidence_prompt,
    title="证据契约校验失败",
    replace=True,
)
