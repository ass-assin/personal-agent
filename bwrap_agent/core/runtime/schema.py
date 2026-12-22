"""工具参数的结构校验。

模型给的 `arguments` 是自由 JSON：`{"content": 42}`、`{"path": ""}`、
`{"limit": "abc"}` 都能过 `json.loads`。没有校验它们要么被 `str()` 悄悄强转
（`write_file` 把 42 写成 "42"），要么让空路径跳过 fence，要么把 Python 异常
原文（`ValueError: invalid literal for int()`）当提示回给模型。

所以进工具之前，先按 `_RAW_SPECS` 里那份 JSON Schema 核一遍——schema 是给模型
看的合同，也是这里的唯一依据，不额外维护第二份声明。

只实现本仓库 schema 用到的子集：type / required / properties /
additionalProperties / enum / minimum / maximum / minLength / maxLength /
minItems / maxItems / items。
"""

from __future__ import annotations

import json

_TYPE_NAMES = {
    "string": "字符串",
    "integer": "整数",
    "number": "数字",
    "boolean": "布尔值",
    "array": "数组",
    "object": "对象",
    "null": "null",
}

_OUTPUT_SCHEMA_KEYS = {
    "type", "required", "properties", "additionalProperties", "enum",
    "minimum", "maximum", "minLength", "maxLength", "minItems", "maxItems",
    "items", "description", "title", "default", "examples",
}


def validate_output_schema(schema: object) -> dict:
    """校验声明的输出 JSON Schema 是否落在本仓库支持的子集内。

    这里只做静态结构校验；实际值校验仍由 find_argument_violations 完成。
    拒绝不支持的字段，避免“看起来受限、实际没校验”的假安全感。
    """
    if not isinstance(schema, dict):
        raise ValueError("output_schema 必须是 JSON Schema 对象")
    if schema.get("type") != "object":
        raise ValueError("output_schema 的根类型必须是 object")
    _validate_schema_node(schema, "output_schema")
    return schema


def _validate_schema_node(schema: object, path: str) -> None:
    if not isinstance(schema, dict):
        raise ValueError(f"{path} 必须是 JSON Schema 对象")
    unknown = sorted(set(schema) - _OUTPUT_SCHEMA_KEYS)
    if unknown:
        raise ValueError(
            f"{path} 使用了不支持的字段：{', '.join(unknown)}；"
            f"支持：{', '.join(sorted(_OUTPUT_SCHEMA_KEYS))}")
    def _fail(message: str) -> None:
        raise ValueError(f"{path}：{message}")

    kind = schema.get("type")
    if kind is not None:
        if not isinstance(kind, str) or kind not in _TYPE_NAMES:
            _fail(f"type 不受支持：{kind!r}")
    structural = [key for key in ("properties", "required", "additionalProperties")
                  if key in schema]
    if structural and kind != "object":
        _fail(f"{', '.join(structural)} 只能用于 type=object 的 schema")
    if "items" in schema and kind != "array":
        _fail("items 只能用于 type=array 的 schema")

    for key in ("description", "title"):
        if key in schema and not isinstance(schema[key], str):
            _fail(f"{key} 必须是字符串")
    if "default" in schema:
        try:
            json.dumps(schema["default"], ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            _fail("default 必须是可 JSON 序列化的值")
    if "examples" in schema and not isinstance(schema["examples"], list):
        _fail("examples 必须是数组")

    properties = schema.get("properties")
    if properties is not None:
        if not isinstance(properties, dict):
            _fail("properties 必须是对象")
        for key, child in properties.items():
            if not isinstance(key, str) or not key:
                _fail("properties 的键必须是非空字符串")
            _validate_schema_node(child, f"{path}.properties.{key}")
    required = schema.get("required")
    if required is not None:
        if not isinstance(required, list) or not all(
                isinstance(item, str) and item for item in required):
            _fail("required 必须是字符串数组")
        if len(set(required)) != len(required):
            _fail("required 不能包含重复字段")
    additional = schema.get("additionalProperties")
    if additional is not None and not isinstance(additional, bool):
        _fail("additionalProperties 目前只支持布尔值")
    if "items" in schema:
        _validate_schema_node(schema["items"], f"{path}.items")

    if "enum" in schema:
        values = schema["enum"]
        if not isinstance(values, list) or not values:
            _fail("enum 必须是非空数组")
        try:
            json.dumps(values, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            _fail("enum 必须可以 JSON 序列化")
    bounds = schema.get("minimum"), schema.get("maximum")
    for key, value in zip(("minimum", "maximum"), bounds):
        if value is not None and (isinstance(value, bool)
                                  or not isinstance(value, (int, float))):
            _fail(f"{key} 必须是数字")
    if None not in bounds and bounds[0] > bounds[1]:
        _fail("minimum 不能大于 maximum")
    lengths = (schema.get("minLength"), schema.get("maxLength"))
    counts = (schema.get("minItems"), schema.get("maxItems"))
    for key, value in zip(("minLength", "maxLength"), lengths):
        if value is not None and (isinstance(value, bool)
                                  or not isinstance(value, int) or value < 0):
            _fail(f"{key} 必须是非负整数")
    if None not in lengths and lengths[0] > lengths[1]:
        _fail("minLength 不能大于 maxLength")
    for key, value in zip(("minItems", "maxItems"), counts):
        if value is not None and (isinstance(value, bool)
                                  or not isinstance(value, int) or value < 0):
            _fail(f"{key} 必须是非负整数")
    if None not in counts and counts[0] > counts[1]:
        _fail("minItems 不能大于 maxItems")


def find_argument_violations(parameters: dict, args: object) -> list[str]:
    """列出全部违规描述；空列表表示合法。"""
    if not isinstance(args, dict):
        return [f"参数应该是一个 JSON 对象，收到 {_type_name(args)}"]
    problems: list[str] = []
    _check_object(parameters, args, "", problems)
    return problems


def format_argument_error(tool_name: str, problems: list[str]) -> str:
    """把违规列表渲染成给模型看的错误文本。"""
    lines = [f"错误：参数不合法（工具 {tool_name}）："]
    lines.extend(f"  - {problem}" for problem in problems)
    lines.append("这次调用未执行。请按工具的参数说明重新给出一个 JSON 对象。")
    return "\n".join(lines)


def _check_object(spec: dict, value: dict, prefix: str, problems: list[str]) -> None:
    properties = spec.get("properties") or {}
    for key in spec.get("required") or ():
        if key not in value:
            problems.append(f"{_field_label(prefix, key)} 是必填参数")
    if spec.get("additionalProperties") is False:
        for key in value:
            if key not in properties:
                problems.append(f"{_field_label(prefix, key)} 不是这个工具接受的参数")
    for key, item in value.items():
        child = properties.get(key)
        if child is not None:
            _check_value(child, item, _field_label(prefix, key), problems)


def _check_value(spec: dict, value: object, label: str, problems: list[str]) -> None:
    kind = spec.get("type")
    if kind == "array":
        if not isinstance(value, list):
            problems.append(f"{label} 应该是数组，收到 {_type_name(value)}")
            return
        _check_array_bounds(spec, value, label, problems)
        items = spec.get("items") or {}
        for index, item in enumerate(value):
            _check_value(items, item, f"{label}[{index}]", problems)
        return
    if kind and not _matches_type(kind, value):
        problems.append(f"{label} 应该是{_TYPE_NAMES.get(kind, kind)}，收到 {_type_name(value)}")
        return
    if kind == "object":
        _check_object(spec, value, label, problems)
        return
    _check_enum(spec, value, label, problems)
    _check_bounds(spec, value, label, problems)
    _check_string_bounds(spec, value, label, problems)


def _check_enum(spec: dict, value: object, label: str, problems: list[str]) -> None:
    allowed = spec.get("enum")
    if allowed and value not in allowed:
        problems.append(f"{label} 只能是 {'/'.join(map(str, allowed))} 之一，收到 {value!r}")


def _check_bounds(spec: dict, value: object, label: str, problems: list[str]) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return
    minimum = spec.get("minimum")
    if minimum is not None and value < minimum:
        problems.append(f"{label} 不能小于 {minimum}，收到 {value}")
    maximum = spec.get("maximum")
    if maximum is not None and value > maximum:
        problems.append(f"{label} 不能大于 {maximum}，收到 {value}")


def _check_array_bounds(spec: dict, value: list, label: str,
                        problems: list[str]) -> None:
    minimum = spec.get("minItems")
    maximum = spec.get("maxItems")
    if minimum is not None and len(value) < minimum:
        if minimum == 1:
            problems.append(f"{label} 不能为空（必须是非空数组，至少 1 项）")
        else:
            hint = f"（允许 {minimum}-{maximum} 项）" if maximum is not None else ""
            problems.append(
                f"{label} 至少需要 {minimum} 项{hint}，收到 {len(value)} 项")
    if maximum is not None and len(value) > maximum:
        problems.append(f"{label} 最多 {maximum} 项，收到 {len(value)} 项")


def _check_string_bounds(spec: dict, value: object, label: str, problems: list[str]) -> None:
    if not isinstance(value, str):
        return
    minimum = spec.get("minLength")
    if minimum is not None and len(value) < minimum:
        if minimum <= 1:
            problems.append(f"{label} 不能是空字符串")
        else:
            problems.append(f"{label} 至少 {minimum} 个字符，收到 {len(value)} 个")
    maximum = spec.get("maxLength")
    if maximum is not None and len(value) > maximum:
        problems.append(f"{label} 太长（最多 {maximum} 个字符，收到 {len(value)}）")


def _matches_type(kind: str, value: object) -> bool:
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if kind == "string":
        return isinstance(value, str)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "object":
        return isinstance(value, dict)
    if kind == "null":
        return value is None
    return True


def _type_name(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "布尔值"
    if isinstance(value, str):
        return "字符串"
    if isinstance(value, int):
        return "整数"
    if isinstance(value, float):
        return "数字"
    if isinstance(value, list):
        return "数组"
    if isinstance(value, dict):
        return "对象"
    return type(value).__name__


def _field_label(prefix: str, key: str) -> str:
    return f"{prefix}.{key}" if prefix else f'"{key}"'
