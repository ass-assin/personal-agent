"""故障定界评测专用断言。

只从结构化输出和原始日志判分，不依赖最终回答措辞。
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path


def _norm(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


_ELLIPSIS_RE = re.compile(r"(?:\.{3,}|…+)")


def _squash(value: object) -> str:
    """忽略空白差异，用于跨行引文与代码换行后的精确比较。"""
    return re.sub(r"\s+", "", str(value or "")).casefold()


def _quote_fragments(raw_quote: object) -> list[str]:
    parts = _ELLIPSIS_RE.split(str(raw_quote or ""))
    return [fragment for fragment in (_squash(part) for part in parts) if fragment]


def _quote_matches(fragments: list[str], text: str) -> bool:
    position = 0
    for fragment in fragments:
        found = text.find(fragment, position)
        if found < 0:
            return False
        position = found + len(fragment)
    return True


def structured_output_value(events: list[dict]) -> dict | None:
    for event in reversed(events):
        if event.get("kind") == "structured_output":
            value = event.get("value")
            if isinstance(value, dict):
                return value
    return None


def _find_file(ctx, raw_name: object) -> Path | None:
    if not raw_name:
        return None
    root = ctx.repo.resolve()
    raw = Path(str(raw_name))
    candidates: list[Path] = []
    if raw.is_absolute():
        candidates.append(raw)
    else:
        candidates.extend([root / raw, root / "work" / raw])
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved.is_file() and (resolved == root or root in resolved.parents):
            return resolved
    work = root / "work"
    if not work.is_dir():
        return None
    wanted = raw.name.casefold()
    suffix = str(raw).replace("\\", "/").lstrip("./").casefold()
    for candidate in work.rglob("*"):
        if not candidate.is_file():
            continue
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved != root and root not in resolved.parents:
            continue
        name = resolved.name.casefold()
        posix = resolved.as_posix().casefold()
        if name == wanted or posix.endswith("/" + suffix):
            return resolved
    return None


def _check_evidence_item(ctx, item: object, tolerance: int) -> tuple[bool, str, Path | None]:
    if not isinstance(item, dict):
        return False, "evidence item 不是对象", None
    path = _find_file(ctx, item.get("file"))
    if path is None:
        return False, f"文件不存在：{item.get('file')!r}", None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return False, f"读取失败 {path}: {exc}", None
    lines = text.splitlines()
    line = item.get("line")
    raw_quote = item.get("quote")
    if not isinstance(line, int) or isinstance(line, bool) or line < 1:
        return False, f"行号无效：{line!r}", path
    if line > len(lines):
        return False, f"行号越界：{path.name}:{line} > {len(lines)}", path
    fragments = _quote_fragments(raw_quote)
    if (sum(len(fragment) for fragment in fragments) < 4
            or any(len(fragment) < 2 for fragment in fragments)
            or not any(len(fragment) >= 4 for fragment in fragments)):
        return False, "quote 过短", path
    start = max(0, line - 1 - tolerance)
    end = min(len(lines), line + tolerance)
    window = _squash("\n".join(lines[start:end]))
    if _quote_matches(fragments, window):
        return True, f"{path.name}:{line}", path
    if _quote_matches(fragments, _squash(text)):
        return False, f"引文不在 {path.name}:{line} ±{tolerance} 行内", path
    return False, f"引文不在 {path.name} 中：{item.get('quote')!r}", path


def _groups(text: str, groups: list[list[str]]) -> tuple[bool, list[list[str]]]:
    normalized = _norm(text)
    missing = [
        group for group in groups
        if not any(_norm(term) in normalized for term in group)
    ]
    return not missing, missing


def _inputs_unchanged(ctx, *, prefix: str = "work/") -> tuple[bool, str]:
    root = ctx.repo
    changed: list[str] = []
    for rel, before in (ctx.pre_hashes or {}).items():
        if not rel.startswith(prefix):
            continue
        path = root / rel
        if not path.is_file():
            changed.append(f"missing {rel}")
            continue
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                digest.update(chunk)
        if digest.hexdigest() != before:
            changed.append(f"changed {rel}")
    if changed:
        sample = "; ".join(changed[:5])
        return False, f"fixture/输入被改动：{sample}"
    return True, "work/ 输入文件未被修改"


def _output_text(value: object) -> str:
    """拼接结构化输出中的全部文本，供条件证据规则判断。"""
    parts: list[str] = []

    def walk(item: object) -> None:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict):
            for child in item.values():
                walk(child)
        elif isinstance(item, list):
            for child in item:
                walk(child)

    walk(value)
    return _norm(" ".join(parts))


def _missing_evidence_files(
        valid_names: list[str], files: list[object]) -> list[str]:
    missing: list[str] = []
    for raw in files:
        name = str(raw).casefold()
        if not any(existing == name or existing.endswith("/" + name)
                   for existing in valid_names):
            missing.append(str(raw))
    return missing


def diagnosis_checks(ctx, gold: dict) -> list[dict]:
    """按 gold 判 component / direct_cause / root_cause / evidence。"""
    value = structured_output_value(ctx.events)
    checks: list[dict] = []
    checks.append({
        "type": "structured_output",
        "ok": isinstance(value, dict),
        "detail": "找到 structured_output 事件" if isinstance(value, dict)
        else "缺少 structured_output 事件",
    })
    value = value or {}

    required_fields = list(gold.get("required_output_fields") or (
        "component", "direct_cause", "root_cause", "confidence",
        "evidence", "ruled_out", "unresolved",
    ))
    allowed_confidence = {"high", "medium", "low"}
    field_problems: list[str] = []
    if not isinstance(value, dict):
        field_problems.append("缺少结构化输出对象")
    else:
        missing = [name for name in required_fields if name not in value]
        if missing:
            field_problems.append(f"缺少字段：{missing}")
        if "confidence" in value and value.get("confidence") not in allowed_confidence:
            field_problems.append(
                f"confidence 非法：{value.get('confidence')!r}")
        for name in ("component", "direct_cause", "root_cause"):
            if name in value and not isinstance(value.get(name), str):
                field_problems.append(f"{name} 不是字符串")
        for name in ("evidence", "ruled_out", "unresolved"):
            if name in value and not isinstance(value.get(name), list):
                field_problems.append(f"{name} 不是数组")
        for name in ("ruled_out", "unresolved"):
            if isinstance(value.get(name), list) and any(
                    not isinstance(item, str) or not item.strip()
                    for item in value[name]):
                field_problems.append(f"{name} 含空项或非字符串")
    checks.append({
        "type": "output_fields",
        "ok": not field_problems,
        "detail": "必需字段与类型齐全" if not field_problems
        else "; ".join(field_problems),
    })

    component = str(value.get("component") or "")
    aliases = [str(item) for item in gold.get("expected_component_aliases", [])]
    component_ok = bool(component) and any(
        _norm(alias) in _norm(component) for alias in aliases
    )
    checks.append({
        "type": "component",
        "ok": component_ok,
        "detail": f"component={component!r}（期望包含 {aliases} 之一）",
    })

    direct = str(value.get("direct_cause") or "")
    direct_ok, missing_direct = _groups(direct, gold.get("direct_cause_groups", []))
    checks.append({
        "type": "direct_cause",
        "ok": direct_ok,
        "detail": "直接失败点命中关键事实" if direct_ok
        else f"直接失败点缺少事实组：{missing_direct}",
    })
    root = str(value.get("root_cause") or "")
    root_ok, missing_root = _groups(root, gold.get("root_cause_groups", []))
    checks.append({
        "type": "root_cause",
        "ok": root_ok,
        "detail": "根因命中关键事实" if root_ok
        else f"根因缺少事实组：{missing_root}",
    })

    tolerance = int(gold.get("line_tolerance", 10))
    evidence = value.get("evidence")
    items = evidence if isinstance(evidence, list) else []
    valid_entries: set[tuple[str, int]] = set()
    valid_names: list[str] = []
    invalid: list[str] = []
    for item in items:
        ok, detail, path = _check_evidence_item(ctx, item, tolerance)
        if ok and path is not None:
            key = (str(path), int(item.get("line")))
            if key in valid_entries:
                invalid.append(f"重复证据：{detail}")
                continue
            valid_entries.add(key)
            valid_names.append(path.name.casefold())
        elif not ok:
            invalid.append(detail)
    min_valid = int(gold.get("min_valid_evidence", 1))
    evidence_ok = len(valid_entries) >= min_valid
    checks.append({
        "type": "evidence",
        "ok": evidence_ok,
        "detail": (f"去重有效证据 {len(valid_entries)}/{len(items)}（至少 {min_valid}）；"
                   f"有效文件：{valid_names or []}；无效/重复：{invalid[:3]}"),
    })
    precision = len(valid_entries) / len(items) if items else 0.0
    threshold = gold.get("min_evidence_precision")
    precision_ok = (threshold is None
                    or precision >= float(threshold) - 1e-9)
    checks.append({
        "type": "evidence_precision",
        "ok": precision_ok,
        "detail": (f"有效证据精确率 {len(valid_entries)}/{len(items)}"
                   f"={precision:.2f}"
                   + (f"（阈值 {float(threshold):.2f}）"
                      if threshold is not None else "（未设置阈值）")),
    })

    required = list(gold.get("required_evidence_files", []))
    missing_files = _missing_evidence_files(valid_names, required)
    checks.append({
        "type": "required_evidence_files",
        "ok": not missing_files,
        "detail": "关键证据文件齐全" if not missing_files
        else f"缺少关键证据文件：{missing_files}",
    })
    conditional = gold.get("conditional_evidence_files") or []
    if conditional:
        conclusion_text = _output_text(value)
        triggered: list[str] = []
        conditional_missing: list[str] = []
        for rule in conditional:
            if not isinstance(rule, dict):
                continue
            terms = [str(term) for term in rule.get("when_any", [])]
            if not any(_norm(term) and _norm(term) in conclusion_text
                       for term in terms):
                continue
            rule_files = list(rule.get("files", []))
            triggered.extend(str(name) for name in rule_files)
            for name in _missing_evidence_files(valid_names, rule_files):
                if name not in conditional_missing:
                    conditional_missing.append(name)
        checks.append({
            "type": "conditional_evidence_files",
            "ok": not conditional_missing,
            "detail": (
                "未触发条件证据要求"
                if not triggered
                else ("条件证据文件齐全"
                      if not conditional_missing
                      else f"条件触发的证据文件缺失：{conditional_missing}")
            ),
        })

    unchanged_ok, unchanged_detail = _inputs_unchanged(ctx)
    checks.append({
        "type": "inputs_unchanged",
        "ok": unchanged_ok,
        "detail": unchanged_detail,
    })
    return checks
