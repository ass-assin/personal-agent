"""通用证据引用契约：结构化提交后的确定性引用校验。

这层只做“引用存在性”校验（文件/行号/引文/artifact/会话事件），不判断
语义上是否真的支持结论——那是模型和评测 gold 的职责。契约通过
``AgentDescriptor`` / CLI / preset / RunConfig 显式配置，默认关闭，
不影响未配置契约的通用任务。
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path

from ..isolation.policy import canonical_path, is_under

SUPPORTED_KINDS = ("file_line_quote", "artifact", "session_event")

_CONTRACT_KEYS = {
    "version", "evidence_field", "required_fields", "allowed_roots",
    "line_tolerance", "quote_match", "search_whole_file", "min_evidence",
    "min_quote_chars", "require_supports", "default_kind", "kind_field",
    "file_field", "path_field", "line_field", "quote_field", "supports_field",
    "event_index_field", "call_id_field",
}

_DEFAULTS = {
    "version": 1,
    "evidence_field": "evidence",
    "required_fields": [],
    "allowed_roots": ["."],
    "line_tolerance": 10,
    "quote_match": "normalized",
    "search_whole_file": True,
    "min_evidence": 1,
    "min_quote_chars": 1,
    "require_supports": False,
    "default_kind": "file_line_quote",
    "kind_field": "kind",
    "file_field": "file",
    "path_field": "path",
    "line_field": "line",
    "quote_field": "quote",
    "supports_field": "supports",
    "event_index_field": "event_index",
    "call_id_field": "call_id",
}

_TEXT_KEYS = (
    "evidence_field", "default_kind", "kind_field", "file_field",
    "path_field", "line_field", "quote_field", "supports_field",
    "event_index_field", "call_id_field",
)


def _require_nonempty_str(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} 必须是非空字符串")
    return value


def _require_nonneg_int(value: object, label: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{label} 必须是 >= {minimum} 的整数")
    return value


def validate_evidence_contract(contract: object) -> dict:
    """静态校验并规范化证据契约，返回可安全深拷贝的配置副本。"""
    if not isinstance(contract, dict):
        raise ValueError("evidence_contract 必须是 JSON 对象")
    unknown = sorted(set(contract) - _CONTRACT_KEYS)
    if unknown:
        raise ValueError(
            f"evidence_contract 使用了不支持的字段：{', '.join(unknown)}；"
            f"支持：{', '.join(sorted(_CONTRACT_KEYS))}")
    result = copy.deepcopy(_DEFAULTS)
    result.update(copy.deepcopy(contract))

    version = result["version"]
    if isinstance(version, bool) or version != 1:
        raise ValueError("evidence_contract.version 目前只支持 1")
    for key in _TEXT_KEYS:
        result[key] = _require_nonempty_str(result[key], f"evidence_contract.{key}")
    if result["default_kind"] not in SUPPORTED_KINDS:
        raise ValueError(
            f"evidence_contract.default_kind 不支持：{result['default_kind']}；"
            f"支持：{', '.join(SUPPORTED_KINDS)}")

    required = result["required_fields"]
    if not isinstance(required, list) or any(
            not isinstance(item, str) or not item for item in required):
        raise ValueError("evidence_contract.required_fields 必须是字符串数组")
    if len(set(required)) != len(required):
        raise ValueError("evidence_contract.required_fields 不能包含重复字段")
    result["required_fields"] = list(required)

    roots = result["allowed_roots"]
    if not isinstance(roots, list) or not roots or any(
            not isinstance(item, str) or not item for item in roots):
        raise ValueError("evidence_contract.allowed_roots 必须是非空字符串数组")
    result["allowed_roots"] = list(roots)

    result["line_tolerance"] = _require_nonneg_int(
        result["line_tolerance"], "evidence_contract.line_tolerance")
    result["min_evidence"] = _require_nonneg_int(
        result["min_evidence"], "evidence_contract.min_evidence")
    result["min_quote_chars"] = _require_nonneg_int(
        result["min_quote_chars"], "evidence_contract.min_quote_chars", minimum=1)
    if result["quote_match"] not in ("exact", "normalized"):
        raise ValueError("evidence_contract.quote_match 只支持 exact / normalized")
    for key in ("search_whole_file", "require_supports"):
        if not isinstance(result[key], bool):
            raise ValueError(f"evidence_contract.{key} 必须是布尔值")
    try:
        json.dumps(result, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("evidence_contract 必须可以 JSON 序列化") from exc
    return result


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


def _quote_matches(haystack: str, needle: str, mode: str) -> bool:
    if mode == "exact":
        return needle in haystack
    return _normalize(needle) in _normalize(haystack)


def _allowed_roots(contract: dict, policy) -> list[Path]:
    base = canonical_path(policy.cwd)
    roots: list[Path] = []
    for raw in contract["allowed_roots"]:
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = base / candidate
        resolved = canonical_path(candidate)
        if not resolved.exists():
            raise ValueError(f"allowed_roots 中的目录不存在：{raw}")
        roots.append(resolved)
    return roots


def _resolve_path(raw: str, roots: list[Path], base: Path,
                  label: str) -> tuple[Path | None, str]:
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        # 相对路径一律相对当前 policy.cwd 解析；allowed_roots 只负责边界校验。
        candidate = base / candidate
    resolved = canonical_path(candidate)
    if not any(is_under(resolved, root) for root in roots):
        return None, f"{label} 不在 allowed_roots 内：{raw}"
    if not resolved.exists():
        return None, f"{label} 不存在：{raw}"
    return resolved, ""


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _supports_of(item: dict, contract: dict) -> tuple[list[str] | None, str]:
    raw = item.get(contract["supports_field"])
    if raw is None:
        return [], ""
    if isinstance(raw, str):
        values = [raw]
    elif isinstance(raw, list) and all(
            isinstance(value, str) and value for value in raw):
        values = list(raw)
    else:
        return None, f"{contract['supports_field']} 必须是字符串或字符串数组"
    if not all(value.strip() for value in values):
        return None, f"{contract['supports_field']} 不能有空值"
    return values, ""


def _check_file_line_quote(item: dict, contract: dict, policy,
                           index: int) -> tuple[list[str], dict | None]:
    label = f"evidence[{index}]"
    problems: list[str] = []
    raw_file = item.get(contract["file_field"])
    if not isinstance(raw_file, str) or not raw_file.strip():
        return [f"{label}.{contract['file_field']} 必须是非空字符串"], None
    raw_line = item.get(contract["line_field"])
    if (isinstance(raw_line, bool) or not isinstance(raw_line, int)
            or raw_line < 1):
        return [f"{label}.{contract['line_field']} 必须是从 1 开始的整数"], None
    quote = item.get(contract["quote_field"])
    if not isinstance(quote, str) or len(quote.strip()) < contract["min_quote_chars"]:
        return [f"{label}.{contract['quote_field']} 必须是非空字符串"
                f"（至少 {contract['min_quote_chars']} 个字符）"], None
    roots = _allowed_roots(contract, policy)
    path, error = _resolve_path(
        raw_file, roots, canonical_path(policy.cwd),
        f"{label}.{contract['file_field']}")
    if error:
        return [error], None
    if not path.is_file():
        return [f"{label}.{contract['file_field']} 不是文件：{raw_file}"], None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return [f"{label} 无法读取 {raw_file}：{exc}"], None
    lines = text.splitlines()
    if raw_line > len(lines):
        return [f"{label}.{contract['line_field']}={raw_line} 超出文件行数 "
                f"{len(lines)}：{raw_file}"], None
    tolerance = contract["line_tolerance"]
    start = max(0, raw_line - 1 - tolerance)
    end = min(len(lines), raw_line + tolerance)
    window = "\n".join(lines[start:end])
    matched = "window" if _quote_matches(window, quote, contract["quote_match"]) else ""
    if not matched and contract["search_whole_file"]:
        matched = "file" if _quote_matches(text, quote, contract["quote_match"]) else ""
    if not matched:
        problems.append(
            f"{label} 的 {contract['quote_field']} 未出现在 {raw_file} "
            f"第 {raw_line} 行±{tolerance} 行窗口"
            + ("，也未在全文找到" if contract["search_whole_file"] else ""))
    record = {
        "kind": "file_line_quote",
        "file": raw_file,
        "line": raw_line,
        "quote": quote,
        "file_sha256": _sha256(text),
        "matched": matched,
        "supports": _supports_of(item, contract),
    }
    return problems, record


def _check_artifact(item: dict, contract: dict, policy,
                    index: int) -> tuple[list[str], dict | None]:
    label = f"evidence[{index}]"
    raw_path = item.get(contract["path_field"])
    if raw_path is None:
        raw_path = item.get(contract["file_field"])
    if not isinstance(raw_path, str) or not raw_path.strip():
        return [f"{label}.{contract['path_field']} 必须是非空字符串"], None
    roots = _allowed_roots(contract, policy)
    path, error = _resolve_path(
        raw_path, roots, canonical_path(policy.cwd),
        f"{label}.{contract['path_field']}")
    if error:
        return [error], None
    if not path.is_file():
        return [f"{label}.{contract['path_field']} 不是文件：{raw_path}"], None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return [f"{label} 无法读取 {raw_path}：{exc}"], None
    quote = item.get(contract["quote_field"])
    problems: list[str] = []
    matched = ""
    if quote is not None:
        if not isinstance(quote, str) or not quote.strip():
            return [f"{label}.{contract['quote_field']} 必须是非空字符串"], None
        if not _quote_matches(text, quote, contract["quote_match"]):
            problems.append(f"{label} 的 {contract['quote_field']} 未出现在 artifact 中")
        else:
            matched = "artifact"
    record = {
        "kind": "artifact",
        "path": raw_path,
        "file_sha256": _sha256(text),
        "matched": matched,
        "supports": _supports_of(item, contract),
    }
    return problems, record


def _check_session_event(item: dict, contract: dict, session,
                         index: int) -> tuple[list[str], dict | None]:
    label = f"evidence[{index}]"
    if session is None:
        return [f"{label} 引用 session_event，但当前没有会话可供校验"], None
    events = getattr(session, "events", None)
    if not isinstance(events, list):
        return [f"{label} 无法读取当前会话事件"], None
    event = None
    matched_events: list[dict] = []
    raw_index = item.get(contract["event_index_field"])
    call_id = item.get(contract["call_id_field"])
    if raw_index is not None:
        if isinstance(raw_index, bool) or not isinstance(raw_index, int) or raw_index < 1:
            return [f"{label}.{contract['event_index_field']} 必须是从 1 开始的整数"], None
        if raw_index > len(events):
            return [f"{label}.{contract['event_index_field']}={raw_index} "
                    f"超出会话事件数 {len(events)}"], None
        event = events[raw_index - 1]
        matched_events = [event]
    elif isinstance(call_id, str) and call_id.strip():
        for row in events:
            if not isinstance(row, dict):
                continue
            if (row.get("tool_call_id") == call_id or row.get("call_id") == call_id
                    or row.get("message_id") == call_id):
                matched_events.append(row)
        if not matched_events:
            return [f"{label} 引用的 call_id 在会话事件中不存在：{call_id}"], None
        event = matched_events[-1]
    else:
        return [f"{label} 的 session_event 需要 {contract['event_index_field']} "
                f"或 {contract['call_id_field']}（至少一个）"], None
    quote = item.get(contract["quote_field"])
    if quote is not None and isinstance(quote, str) and quote.strip():
        blob = json.dumps(matched_events, ensure_ascii=False, sort_keys=True)
        if not _quote_matches(blob, quote, contract["quote_match"]):
            return [f"{label} 的 {contract['quote_field']} 未出现在所引用的会话事件中"], None
    record = {
        "kind": "session_event",
        "event_index": (events.index(event) + 1) if raw_index is None else raw_index,
        "event_kind": event.get("kind") if isinstance(event, dict) else None,
        "call_id": call_id if isinstance(call_id, str) else None,
        "supports": _supports_of(item, contract),
    }
    return [], record


def validate_evidence(payload: dict, contract: dict, *, policy, session=None
                      ) -> tuple[list[str], list[dict]]:
    """按契约校验 payload 中的证据数组。

    返回 ``(problems, records)``：problems 为空才算通过；records 只包含校验
    通过且字段引用完整的证据项，可用于审计事件。
    """
    if not isinstance(payload, dict):
        return ["结构化结果必须是 JSON 对象"], []
    field = contract["evidence_field"]
    raw_items = payload.get(field)
    if raw_items is None:
        return [f"缺少证据数组字段 `{field}`"], []
    if not isinstance(raw_items, list):
        return [f"`{field}` 必须是数组"], []
    problems: list[str] = []
    records: list[dict] = []
    for index, item in enumerate(raw_items):
        label = f"{field}[{index}]"
        if not isinstance(item, dict):
            problems.append(f"{label} 必须是对象")
            continue
        kind = item.get(contract["kind_field"]) or contract["default_kind"]
        if not isinstance(kind, str) or kind not in SUPPORTED_KINDS:
            problems.append(
                f"{label}.{contract['kind_field']} 不支持：{kind!r}；"
                f"支持：{', '.join(SUPPORTED_KINDS)}")
            continue
        supports, support_error = _supports_of(item, contract)
        if support_error:
            problems.append(f"{label}.{support_error}")
            continue
        local: list[str]
        record: dict | None = None
        if kind == "file_line_quote":
            local, record = _check_file_line_quote(item, contract, policy, index)
        elif kind == "artifact":
            local, record = _check_artifact(item, contract, policy, index)
        else:
            local, record = _check_session_event(item, contract, session, index)
        if record is not None:
            record["supports"] = supports or []
        if supports:
            missing = sorted(set(supports) - set(payload))
            if missing:
                local.append(
                    f"{label}.{contract['supports_field']} 指向 payload 中不存在的字段："
                    + ", ".join(missing))
        if contract["require_supports"] and not supports:
            local.append(
                f"{label} 缺少 {contract['supports_field']}（需要指出它支持的结论字段）")
        if local:
            problems.extend(local)
        else:
            assert record is not None
            records.append(record)

    if len(records) < contract["min_evidence"]:
        problems.append(
            f"有效证据数量不足：需要至少 {contract['min_evidence']} 条，"
            f"实际 {len(records)} 条")
    for target in contract["required_fields"]:
        if not any(target in record.get("supports", []) for record in records):
            problems.append(
                f"字段 `{target}` 缺少有效证据支持"
                f"（某条有效证据的 {contract['supports_field']} 需要包含 `{target}`）")
    return problems, records


def format_evidence_error(problems: list[str]) -> str:
    lines = ["错误：证据契约校验失败："]
    lines.extend(f"  - {problem}" for problem in problems)
    lines.append(
        "这次提交未生效（structured_output 未记录）。请修正引用后重新调用，"
        "不要编造路径、行号或引文。")
    return "\n".join(lines)


def contract_prompt(contract: dict | None) -> str:
    """从契约自动生成简短的模型可见说明，避免 prompt 与配置漂移。"""
    if not contract:
        return ""
    kind = contract["default_kind"]
    if kind == "file_line_quote":
        kind_text = (
            f"每条证据用 `{contract['kind_field']}={kind}`（可省略），提供 "
            f"`{contract['file_field']}`、`{contract['line_field']}`、"
            f"`{contract['quote_field']}`；也支持 artifact（`{contract['path_field']}`）"
            f"和 session_event（`{contract['event_index_field']}`/"
            f"`{contract['call_id_field']}`）")
    else:
        kind_text = (
            f"默认证据类型 `{kind}`；manifest 字段见 "
            f"`{contract['file_field']}` / `{contract['path_field']}` / "
            f"`{contract['quote_field']}` / `{contract['event_index_field']}` / "
            f"`{contract['call_id_field']}`")
    lines = [
        "## 证据引用契约（由运行配置提供）",
        f"- 结构化输出 payload 必须包含证据数组字段 `{contract['evidence_field']}`。",
        f"- {kind_text}。",
        f"- `{contract['supports_field']}` 指向该证据支持的 payload 字段；"
        f"路径必须在 allowed_roots（{', '.join(contract['allowed_roots'])}）内。",
        f"- 文件引用必须真实存在，行号从 1 开始，引文出现在该行 ±"
        f"{contract['line_tolerance']} 行窗口"
        + ("或全文" if contract['search_whole_file'] else "")
        + f"内（{contract['quote_match']} 匹配）。",
    ]
    if contract["required_fields"]:
        lines.append(
            "- 必须由至少一条有效证据支持的字段："
            + "、".join(f"`{name}`" for name in contract["required_fields"]) + "。")
    if contract["min_evidence"]:
        lines.append(f"- 至少需要 {contract['min_evidence']} 条有效证据。")
    if contract["require_supports"]:
        lines.append(f"- 每条证据都必须提供 `{contract['supports_field']}`。")
    lines.append(
        "- 引用校验只证明文件/行/引文/事件存在，不证明结论的语义正确；"
        "结论仍需你自己的推理与判断。校验失败时本次 structured_output 不生效，"
        "会返回具体错误供你修正。")
    return "\n".join(lines)
