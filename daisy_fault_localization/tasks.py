"""daisy 故障定界任务的输入校验与规范化。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class TaskError(ValueError):
    """任务输入不合法。"""


ISSUE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
ISSUE_INFO_KEYS = ("tcf_scene", "issue_involved_function", "issue_description")


def _resolve_path(value: object, label: str, base_dir: Path, *, must_exist: bool) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise TaskError(f"{label} 必须是非空路径字符串")
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    try:
        resolved = path.resolve()
    except OSError as exc:
        raise TaskError(f"{label} 无法解析：{exc}") from exc
    if must_exist:
        if not resolved.exists():
            raise TaskError(f"{label} 不存在：{resolved}")
        if not resolved.is_dir():
            raise TaskError(f"{label} 必须是目录：{resolved}")
    elif resolved.exists() and not resolved.is_dir():
        raise TaskError(f"{label} 已存在但不是目录：{resolved}")
    return resolved


def _validate_issue_info(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TaskError("issue_info 必须是 JSON 对象")
    if not any(
        isinstance(value.get(key), str) and value[key].strip()
        for key in ISSUE_INFO_KEYS
    ):
        raise TaskError(
            "issue_info 至少提供 tcf_scene、issue_involved_function、"
            "issue_description 之一"
        )
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise TaskError(f"issue_info 必须可以 JSON 序列化：{exc}") from exc
    return value


@dataclass(frozen=True)
class AnalysisTask:
    issue_id: str
    daisy_root: Path
    logs_dir: Path
    output_dir: Path
    issue_info: dict[str, Any]

    @classmethod
    def from_values(
        cls,
        *,
        issue_id: object,
        daisy_root: object,
        logs_dir: object,
        output_dir: object,
        issue_info: object,
        base_dir: Path | None = None,
    ) -> "AnalysisTask":
        base = (base_dir or Path.cwd()).expanduser().resolve()
        if not isinstance(issue_id, str) or ISSUE_ID_RE.fullmatch(issue_id.strip()) is None:
            raise TaskError(
                f"issue_id 必须匹配 {ISSUE_ID_RE.pattern}，不能包含路径分隔符"
            )
        clean_id = issue_id.strip()
        root = _resolve_path(daisy_root, "daisy_root", base, must_exist=True)
        logs = _resolve_path(logs_dir, "logs_dir", base, must_exist=True)
        output = _resolve_path(output_dir, "output_dir", base, must_exist=False)
        if output == root or output.is_relative_to(root):
            raise TaskError(f"output_dir 不能位于 daisy_root 内：{output}")
        if output == logs or output.is_relative_to(logs):
            raise TaskError(f"output_dir 不能位于 logs_dir 内：{output}")
        info = _validate_issue_info(issue_info)
        return cls(
            issue_id=clean_id,
            daisy_root=root,
            logs_dir=logs,
            output_dir=output,
            issue_info=info,
        )

    @classmethod
    def from_dict(
        cls,
        data: object,
        *,
        base_dir: Path | None = None,
    ) -> "AnalysisTask":
        if not isinstance(data, dict):
            raise TaskError("任务 JSON 顶层必须是对象")
        required = ("issue_id", "daisy_root", "logs_dir", "output_dir", "issue_info")
        missing = [key for key in required if key not in data]
        if missing:
            raise TaskError(f"任务 JSON 缺少字段：{', '.join(missing)}")
        return cls.from_values(
            issue_id=data["issue_id"],
            daisy_root=data["daisy_root"],
            logs_dir=data["logs_dir"],
            output_dir=data["output_dir"],
            issue_info=data["issue_info"],
            base_dir=base_dir,
        )

    @classmethod
    def load(cls, path: Path | str) -> "AnalysisTask":
        task_path = Path(path).expanduser().resolve()
        try:
            data = json.loads(task_path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise TaskError(f"无法读取任务文件 {task_path}：{exc}") from exc
        except json.JSONDecodeError as exc:
            raise TaskError(f"任务文件不是合法 JSON {task_path}：{exc}") from exc
        return cls.from_dict(data, base_dir=task_path.parent)

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue_id": self.issue_id,
            "daisy_root": str(self.daisy_root),
            "logs_dir": str(self.logs_dir),
            "output_dir": str(self.output_dir),
            "issue_info": self.issue_info,
        }
