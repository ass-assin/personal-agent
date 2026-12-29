"""五指山兼容 report.json 的结构校验。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from .artifact_check import DEGRADED_WORKER_STATUSES
from .code_explore import CODE_EXPLORE_ARTIFACT, validate_code_explore

REQUIRED_KEYS = frozenset({"Conclusion", "Process"})
ALLOWED_COMPONENTS = (
    "Daisy组件",
    "Cosmos组件",
    "基础网络组件",
    "OS组件",
    "CommonService组件",
    "Provide组件",
    "Pg组件",
    "hwMan组件",
    "keystone组件",
    "MSB组件",
    "环境",
    "模版",
    "t2t工具",
    "BR组件",
    "nerdctl工具",
    "上游组件",
    "人工操作或用例设计",
    "需人工介入定界",
    "非故障",
)
CONFIDENCE_VALUES = frozenset({"高", "中", "低"})
REQUIRED_PROCESS_HEADINGS = (
    "## 详细分析",
    "### 定界依据",
    "### 核心日志证据",
    "### 排查过程",
    "#### 1. 日志分析过程",
    "#### 2. 代码分析过程",
    "#### 3. 历史提交变更分析",
    "#### 4. 矛盾点分析",
    "#### 5. 关键发现和根因推断",
)
ROOT_ARTIFACTS = (
    "knowledge_summary.md",
    "log_analysis_report.md",
    "code_explore.json",
)
DAISY_ONLY_ARTIFACTS = ("code_files.md", "git_history_analysis.md")


@dataclass(frozen=True)
class ValidationResult:
    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    component: str | None
    confidence: str | None

    @property
    def valid(self) -> bool:
        return not self.errors


def _has_heading(text: str, heading: str) -> bool:
    return any(line.strip() == heading for line in text.splitlines())


def _field_value(text: str, field_name: str) -> str | None:
    pattern = re.compile(
        rf"^\s*-\s*\*\*{re.escape(field_name)}\*\*\s*[：:]\s*(.+?)\s*$",
        re.MULTILINE,
    )
    match = pattern.search(text)
    return match.group(1).strip() if match else None


def _has_degradation_disclosure(report_text: str) -> bool:
    """报告必须显式写出降级/partial，不能只泛泛写“存在限制”。"""
    lowered = report_text.lower()
    return "降级" in report_text or "partial" in lowered or "degraded" in lowered


def _validate_code_explore_artifact(path: Path) -> list[str]:
    """校验结构化代码探索产物；损坏或字段不合格都不能被报告校验放过。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"{CODE_EXPLORE_ARTIFACT} 无法读取或解析：{exc}"]
    errors = validate_code_explore(data)
    if not errors:
        return []
    return [f"{CODE_EXPLORE_ARTIFACT} 结构无效：" + "；".join(errors)]


def validate_report_file(
    report_path: Path | str,
    *,
    artifacts_dir: Path | str | None = None,
    require_artifacts: bool = False,
    allow_partial: bool = False,
) -> ValidationResult:
    path = Path(report_path)
    errors: list[str] = []
    warnings: list[str] = []
    component: str | None = None
    confidence: str | None = None
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return ValidationResult(
            (f"无法读取 report {path}：{exc}",), (), None, None
        )
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return ValidationResult(
            (f"report 不是合法 JSON {path}：{exc}",), (), None, None
        )
    if not isinstance(data, dict):
        return ValidationResult(
            (f"report 顶层必须是 JSON 对象 {path}",), (), None, None
        )
    keys = set(data)
    if keys != REQUIRED_KEYS:
        missing = sorted(REQUIRED_KEYS - keys)
        extra = sorted(keys - REQUIRED_KEYS)
        if missing:
            errors.append(f"缺少顶级字段：{', '.join(missing)}")
        if extra:
            errors.append(f"存在不允许的顶级字段：{', '.join(extra)}")

    conclusion = data.get("Conclusion")
    process = data.get("Process")
    if not isinstance(conclusion, str) or not conclusion.strip():
        errors.append("Conclusion 必须是非空字符串")
        conclusion = ""
    if not isinstance(process, str) or not process.strip():
        errors.append("Process 必须是非空字符串")
        process = ""

    for heading in ("## 故障定界结论", "### 归属组件"):
        if not _has_heading(conclusion, heading):
            errors.append(f"Conclusion 缺少章节标题：{heading}")
    component = _field_value(conclusion, "组件名称")
    if component is None:
        errors.append("Conclusion 缺少 `- **组件名称**：<组件>`")
    elif component not in ALLOWED_COMPONENTS:
        errors.append(
            f"组件名称不在允许列表：{component!r}；允许：{', '.join(ALLOWED_COMPONENTS)}"
        )
    confidence = _field_value(conclusion, "置信度")
    if confidence is None:
        errors.append("Conclusion 缺少 `- **置信度**：<高/中/低>`")
    elif confidence not in CONFIDENCE_VALUES:
        errors.append(f"置信度必须为高/中/低：{confidence!r}")

    for heading in REQUIRED_PROCESS_HEADINGS:
        if not _has_heading(process, heading):
            errors.append(f"Process 缺少章节标题：{heading}")
    if component == "Daisy组件":
        if not _has_heading(process, "### 故障定位"):
            errors.append("归属 Daisy组件 时 Process 缺少章节标题：### 故障定位")
        for term in ("根本原因", "触发条件", "关键调用链"):
            if term not in process:
                errors.append(f"归属 Daisy组件 时 Process 缺少：{term}")

    if artifacts_dir is not None:
        artifacts = Path(artifacts_dir)
        if not artifacts.is_dir():
            message = f"artifacts 目录不存在：{artifacts}"
            (errors if require_artifacts else warnings).append(message)
        else:
            required_artifacts = list(ROOT_ARTIFACTS)
            check_path = artifacts / "artifact_check.json"
            # 只以最终归属组件作为分析深度开关：Daisy 需要完整代码和 Git 历史，
            # 其他组件或“非故障”不要求这两类产物。
            if component == "Daisy组件":
                required_artifacts.extend(DAISY_ONLY_ARTIFACTS)
            for name in required_artifacts:
                artifact = artifacts / name
                if not artifact.is_file():
                    message = f"缺少分析产物：{artifact}"
                    (errors if require_artifacts else warnings).append(message)
                elif artifact.stat().st_size == 0:
                    message = f"分析产物为空：{artifact}"
                    (errors if require_artifacts else warnings).append(message)
                elif name == CODE_EXPLORE_ARTIFACT:
                    errors.extend(_validate_code_explore_artifact(artifact))

            code_explore_path = artifacts / CODE_EXPLORE_ARTIFACT
            if require_artifacts and code_explore_path.is_file():
                if not check_path.is_file():
                    errors.append(
                        "缺少 artifact_check.json；code-explore 完成后必须运行 "
                        "validate --role kb --role log --role code-explore --required"
                    )
                else:
                    try:
                        check_data = json.loads(check_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        check_data = None
                    if isinstance(check_data, dict):
                        records = check_data.get("files")
                        code_record = None
                        if isinstance(records, list):
                            code_record = next(
                                (
                                    item for item in records
                                    if isinstance(item, dict)
                                    and item.get("role") == "code-explore"
                                ),
                                None,
                            )
                        if code_record is None:
                            errors.append(
                                "artifact_check.json 未覆盖 code-explore 产物；"
                                "请在 code-explore 完成后运行 "
                                "validate --role kb --role log --role code-explore --required"
                            )
                        elif code_record.get("status") in {
                            "missing", "empty", "unverified", "attention"
                        }:
                            errors.append(
                                "artifact_check.json 的 code-explore 状态为 "
                                f"{code_record.get('status')!r}；需先处理后再生成报告"
                            )
                        gate = (
                            check_data.get("stage1_gate")
                            if isinstance(check_data, dict)
                            else None
                        )
                        if not isinstance(gate, dict) or gate.get("passed") is not True:
                            errors.append(
                                "artifact_check.json 缺少通过的 stage1_gate 记录；"
                                "必须在 code_explore.json 生成前运行 "
                                "validate --role kb --role log --required"
                            )
                    if check_path.stat().st_mtime_ns < code_explore_path.stat().st_mtime_ns:
                        errors.append(
                            "artifact_check.json 早于 code_explore.json，可能未检查最新产物；"
                            "请重新运行 validate --role kb --role log "
                            "--role code-explore --required"
                        )

            if check_path.is_file():
                try:
                    check_data = json.loads(check_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    message = f"无法读取 artifact_check.json：{exc}"
                    (errors if require_artifacts else warnings).append(message)
                else:
                    check_status = (
                        check_data.get("status")
                        if isinstance(check_data, dict) else None
                    )
                    if check_status == "attention":
                        message = "artifact_check.json 状态为 attention；需先处理产物问题"
                        (errors if require_artifacts else warnings).append(message)
                    elif check_status == "partial":
                        if require_artifacts and not allow_partial:
                            errors.append(
                                "artifact_check.json 状态为 partial；"
                                "报告需明确记录降级，或显式使用 allow_partial"
                            )
                        elif require_artifacts and allow_partial:
                            if _has_degradation_disclosure(raw):
                                warnings.append(
                                    "artifact_check.json 状态为 partial；"
                                    "已显式 allow_partial 且报告记录了降级"
                                )
                            else:
                                errors.append(
                                    "artifact_check.json 状态为 partial；"
                                    "使用 --allow-partial 时报告必须明确记录降级"
                                    "（包含“降级”或 partial/degraded）和限制范围"
                                )
                        else:
                            warnings.append(
                                "artifact_check.json 状态为 partial；"
                                "报告需明确记录降级，或显式使用 allow_partial"
                            )
                    if isinstance(check_data, dict):
                        degraded_events = [
                            item
                            for item in check_data.get("worker_history", [])
                            if isinstance(item, dict)
                            and item.get("status") in DEGRADED_WORKER_STATUSES
                        ]
                        degraded_workers = check_data.get("degraded_workers", [])
                        if (
                            (degraded_events or degraded_workers)
                            and check_status not in {"partial", "attention"}
                        ):
                            errors.append(
                                "artifact_check.json 与 worker 历史不一致："
                                "存在失败/超时记录，但总体状态不是 partial/attention"
                            )

    return ValidationResult(
        tuple(errors), tuple(warnings), component, confidence
    )
