"""确定性组装五指山兼容 report.json。

root 只填写结构化 draft；固定标题、组件/置信度格式和 Daisy 故障定位段由本模块生成，
避免每次运行临时编写 build_report.py 或对路径做字符串替换。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .citation_resolver import (
    CITATION_RE,
    CitationIndex,
    canonicalize_citations,
    collect_citation_evidence,
    find_citation_issues,
)
from .claim_check import find_claim_issues
from .report_validation import ALLOWED_COMPONENTS, CONFIDENCE_VALUES
from .tasks import AnalysisTask, TaskError


REQUIRED_SECTION_KEYS = (
    "basis",
    "core_log_evidence",
    "log_analysis",
    "code_analysis",
    "git_analysis",
    "contradiction_analysis",
    "root_cause_inference",
)
SECTION_HEADINGS = {
    "basis": ("### 定界依据", "### 定界依据"),
    "core_log_evidence": ("### 核心日志证据", "### 核心日志证据"),
    "log_analysis": ("#### 1. 日志分析过程", "#### 1. 日志分析过程"),
    "code_analysis": ("#### 2. 代码分析过程", "#### 2. 代码分析过程"),
    "git_analysis": ("#### 3. 历史提交变更分析", "#### 3. 历史提交变更分析"),
    "contradiction_analysis": ("#### 4. 矛盾点分析", "#### 4. 矛盾点分析"),
    "root_cause_inference": ("#### 5. 关键发现和根因推断", "#### 5. 关键发现和根因推断"),
}
DAISY_FIELDS = {
    "location": "故障位置",
    "root_cause": "根本原因",
    "trigger_condition": "触发条件",
    "call_chain": "关键调用链",
}


def _text(value: object, label: str, *, required: bool = True) -> str:
    if value is None:
        if required:
            raise TaskError(f"report draft 缺少必填字段：{label}")
        return ""
    if not isinstance(value, str):
        raise TaskError(f"report draft 字段必须是字符串：{label}")
    clean = value.strip()
    if required and not clean:
        raise TaskError(f"report draft 字段不能为空：{label}")
    return clean


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8")
    temp.replace(path)


def _load_draft(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise TaskError(f"无法读取 report draft {path}：{exc}") from exc
    except json.JSONDecodeError as exc:
        raise TaskError(f"report draft 不是合法 JSON {path}：{exc}") from exc
    if not isinstance(data, dict):
        raise TaskError("report draft 顶层必须是 JSON 对象")
    return data


def _validate_draft(data: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    component = data.get("component")
    if component not in ALLOWED_COMPONENTS:
        raise TaskError(
            f"report draft component 不在允许列表：{component!r}；"
            f"允许：{', '.join(ALLOWED_COMPONENTS)}"
        )
    confidence = data.get("confidence")
    if confidence not in CONFIDENCE_VALUES:
        raise TaskError(
            f"report draft confidence 必须是高/中/低：{confidence!r}"
        )
    sections = data.get("sections")
    if not isinstance(sections, dict):
        raise TaskError("report draft 必须提供 sections 对象")
    missing = [
        key for key in REQUIRED_SECTION_KEYS
        if key not in sections or not isinstance(sections.get(key), str)
        or not sections[key].strip()
    ]
    if missing:
        raise TaskError(
            "report draft sections 缺少非空字段：" + ", ".join(missing)
        )
    _text(data.get("conclusion_summary"), "conclusion_summary", required=False)
    if component == "Daisy组件":
        daisy = data.get("daisy")
        if not isinstance(daisy, dict):
            raise TaskError("component=Daisy组件 时必须提供 daisy 对象")
        for key in DAISY_FIELDS:
            _text(daisy.get(key), f"daisy.{key}")
    else:
        daisy = data.get("daisy")
        if daisy is not None and not isinstance(daisy, dict):
            raise TaskError("report draft daisy 必须是对象")
    return str(component), str(confidence), sections


def _render_report_text(data: dict[str, Any], component: str) -> tuple[str, str]:
    sections = data["sections"]
    conclusion_summary = _text(
        data.get("conclusion_summary"), "conclusion_summary", required=False
    )
    conclusion = (
        "## 故障定界结论\n\n"
        "### 归属组件\n\n"
        f"- **组件名称**：{component}\n"
        f"- **置信度**：{data['confidence']}\n"
    )
    if conclusion_summary:
        conclusion += "\n" + conclusion_summary + "\n"

    process_parts = ["## 详细分析\n\n### 定界依据\n\n"]
    process_parts.append(sections["basis"].strip() + "\n\n")
    process_parts.append("### 核心日志证据\n\n")
    process_parts.append(sections["core_log_evidence"].strip() + "\n\n")
    process_parts.append("### 排查过程\n\n")
    for index, key in enumerate(
        (
            "log_analysis",
            "code_analysis",
            "git_analysis",
            "contradiction_analysis",
            "root_cause_inference",
        )
    ):
        heading = SECTION_HEADINGS[key][0]
        if index:
            process_parts.append("\n")
        process_parts.append(heading + "\n\n")
        process_parts.append(sections[key].strip() + "\n")

    if component == "Daisy组件":
        daisy = data["daisy"]
        process_parts.append("\n### 故障定位\n\n")
        for key, label in DAISY_FIELDS.items():
            value = _text(daisy.get(key), f"daisy.{key}")
            process_parts.append(f"- **{label}**：{value}\n")
    return conclusion, "".join(process_parts)


def _citation_error(citation_issues: list[dict[str, Any]], message: str) -> TaskError:
    details = []
    for item in citation_issues[:10]:
        suffix = (
            f"（候选：{', '.join(item['candidates'])}）"
            if item.get("candidates")
            else ""
        )
        details.append(
            f"{item['reference']} [{item['status']}] {item.get('note', '')}{suffix}"
        )
    remainder = (
        f" 等共 {len(citation_issues)} 条"
        if len(citation_issues) > 10
        else ""
    )
    return TaskError(message + "；".join(details) + remainder)


def _canonicalize_data(task: AnalysisTask, value: Any, *, resolver: CitationIndex) -> Any:
    if isinstance(value, str):
        return canonicalize_citations(task, value, resolver=resolver)
    if isinstance(value, list):
        return [_canonicalize_data(task, item, resolver=resolver) for item in value]
    if isinstance(value, dict):
        return {
            key: _canonicalize_data(task, item, resolver=resolver)
            for key, item in value.items()
        }
    return value


def preflight_report_draft(
    task: AnalysisTask,
    *,
    draft_path: Path | str | None = None,
    write: bool = True,
) -> dict[str, Any]:
    """在进入 reviewer 前确定性规范化 draft 引用并检查结构/引用错误。"""
    path = (
        Path(draft_path).expanduser().resolve()
        if draft_path is not None
        else task.output_dir / "report_draft.json"
    )
    data = _load_draft(path)
    component, confidence, _ = _validate_draft(data)
    resolver = CitationIndex(task)
    normalized = _canonicalize_data(task, data, resolver=resolver)
    changed = normalized != data
    if write and changed:
        _write_text(path, json.dumps(normalized, ensure_ascii=False, indent=2) + "\n")
    conclusion, process = _render_report_text(normalized, component)
    report_text = conclusion + "\n" + process
    evidence = collect_citation_evidence(task, report_text, resolver=resolver)
    evidence_path = task.output_dir / "artifacts" / "citation_evidence.json"
    _write_text(
        evidence_path,
        json.dumps(evidence, ensure_ascii=False, indent=2) + "\n",
    )
    issues = find_citation_issues(task, report_text, resolver=resolver)
    if issues:
        raise _citation_error(
            issues, "report draft 引用预检失败，请修正后再送审："
        )
    claim_issues = find_claim_issues(task, report_text, resolver=resolver)
    if claim_issues:
        raise _citation_error(
            claim_issues,
            "report draft 确定性主张复核失败（首条/最早引用不是最早命中行）：",
        )
    semantic_warnings = [
        f"{entry['reference']}：{entry['semantic_check']['note']}"
        for entry in evidence["citations"]
        if entry.get("semantic_check", {}).get("needs_attention")
    ]
    return {
        "status": "ok",
        "draft": str(path),
        "component": component,
        "confidence": confidence,
        "citations_normalized": changed,
        "citation_evidence": str(evidence_path),
        "citation_count": evidence["citation_count"],
        "semantic_warnings": semantic_warnings,
        "claim_issues": claim_issues,
    }


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _prefill_citations(text: str, *, limit: int) -> list[str]:
    """从 worker 产物中提取已带行号的引用，作为 draft 模板的预填证据行。"""
    refs: list[str] = []
    seen: set[str] = set()
    for match in CITATION_RE.finditer(text):
        reference = match.group(0)
        if reference in seen:
            continue
        seen.add(reference)
        refs.append(reference)
        if len(refs) >= limit:
            break
    return refs


def build_draft_template(
    task: AnalysisTask,
    *,
    component: str | None = None,
    output_path: Path | str | None = None,
) -> dict[str, Any]:
    """组装可编辑的 report_draft 模板，减少 root 手工组织字段与引用。"""
    artifacts = task.output_dir / "artifacts"
    log_text = _read_text(artifacts / "log_analysis_report.md")
    code_text = _read_text(artifacts / "code_analysis.md")
    key_facts_text = _read_text(artifacts / "log_key_facts.md")
    log_refs = _prefill_citations(log_text, limit=12)
    code_refs = _prefill_citations(code_text, limit=8)
    log_lines = "\n".join(f"- `{ref}`" for ref in log_refs)
    code_lines = "\n".join(f"- `{ref}`" for ref in code_refs)
    input_hint = (
        f"参考 artifacts/log_key_facts.md（{len(key_facts_text)} 字符）、"
        "artifacts/log_analysis_report.md、artifacts/code_analysis.md、"
        "artifacts/citation_evidence.json。"
    )
    draft: dict[str, Any] = {
        "component": component or "",
        "confidence": "中",
        "conclusion_summary": (
            "TODO：用 2-4 句写明故障现象、直接失败点、归属组件与置信度，"
            "并引用核心证据（file:line）。"
        ),
        "sections": {
            "basis": (
                "TODO：列出定界依据（每条带 file:line 引用），说明为什么归属该组件。\n"
                + input_hint
            ),
            "core_log_evidence": (
                "TODO：按时间顺序列出核心日志证据（每条保留时间戳与 file:line）。\n"
                + (f"预填候选引用（需核对其上下文后保留）：\n{log_lines}\n" if log_lines else "")
            ),
            "log_analysis": (
                "TODO：概括日志时间线、窗口边界与覆盖限制，说明已排除的候选。\n"
                + input_hint
            ),
            "code_analysis": (
                "TODO：概括代码调用链与失败点，引用 call_chains 中的 file:line。\n"
                + (f"预填候选引用（需核对后保留）：\n{code_lines}\n" if code_lines else "")
            ),
            "git_analysis": (
                "TODO：非 Daisy 组件写明未执行 Daisy 专属 Git 历史分析；"
                "Daisy 组件引用 git_history_analysis.md 结论。\n"
                + input_hint
            ),
            "contradiction_analysis": (
                "TODO：列出已排除的候选与矛盾点（例如告警是否致因、超时阈值是否正常）。"
            ),
            "root_cause_inference": (
                "TODO：给出最可能根因（标注推断/置信度）、排除项、待确认问题与证据。"
            ),
        },
    }
    if component == "Daisy组件":
        draft["daisy"] = {
            "location": "TODO：故障位置（file:line）",
            "root_cause": "TODO：根本原因（标注推断/置信度）",
            "trigger_condition": "TODO：触发条件",
            "call_chain": "TODO：关键调用链（file:line）",
        }
    output = (
        Path(output_path).expanduser().resolve()
        if output_path is not None
        else artifacts / "report_draft_template.json"
    )
    _write_text(output, json.dumps(draft, ensure_ascii=False, indent=2) + "\n")
    return {
        "path": str(output),
        "component": component,
        "log_citations_prefilled": len(log_refs),
        "code_citations_prefilled": len(code_refs),
    }


def build_report_from_draft(
    task: AnalysisTask,
    *,
    draft_path: Path | str,
    output_path: Path | str | None = None,
) -> dict[str, Any]:
    """读取结构化 draft 并写入 report.json。"""
    path = Path(draft_path).expanduser().resolve()
    data = _load_draft(path)
    component, confidence, _ = _validate_draft(data)
    conclusion, process = _render_report_text(data, component)

    resolver = CitationIndex(task)
    conclusion = canonicalize_citations(task, conclusion, resolver=resolver)
    process = canonicalize_citations(task, process, resolver=resolver)
    citation_issues = find_citation_issues(
        task, conclusion + "\n" + process, resolver=resolver
    )
    if citation_issues:
        raise _citation_error(
            citation_issues, "report 引用无法唯一解析为绝对路径，拒绝生成报告："
        )
    report = {
        "Conclusion": conclusion,
        "Process": process,
    }
    output = (
        Path(output_path).expanduser().resolve()
        if output_path is not None
        else task.output_dir / "report.json"
    )
    _write_text(output, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return {
        "report": str(output),
        "component": component,
        "confidence": confidence,
    }
