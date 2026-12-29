"""任务模式的统一规范化：prompts 与 session.compaction 共用同一份别名表。"""

from __future__ import annotations

TASK_MODE_ALIASES = {
    "investigate": "investigate",
    "investigation": "investigate",
    "fault-localization": "investigate",
    "fault_localization": "investigate",
    "故障定界": "investigate",
    "fix": "fix",
    "fault-fix": "fix",
    "fault_fix": "fix",
    "故障修改": "fix",
}


def normalize_task_mode(value: object) -> str:
    """规范化任务模式；空串/generic 表示通用，未知值抛 ValueError。"""
    if value is None:
        return ""
    text = str(value).strip().lower()
    if text in ("", "generic", "default", "general"):
        return ""
    if text in TASK_MODE_ALIASES:
        return TASK_MODE_ALIASES[text]
    raise ValueError(
        "未知 task_mode："
        f"{value!r}；支持 generic/investigate/fix 及常见别名")


def is_investigate_mode(value: object) -> bool:
    try:
        return normalize_task_mode(value) == "investigate"
    except ValueError:
        return False


def is_fix_mode(value: object) -> bool:
    """是否启用故障修改（fix）模式。"""
    try:
        return normalize_task_mode(value) == "fix"
    except ValueError:
        return False
