"""技能目录渲染、元数据与未知技能提示。"""

from __future__ import annotations

import difflib
import hashlib
import json

from .constants import (
    CATALOG_DIRECT, CATALOG_EMPTY_UPDATE, CATALOG_EMPTY_UPDATE_DIRECT,
    CATALOG_INCOMPLETE, CATALOG_INTRO, CATALOG_UPDATE, CATALOG_UPDATE_DIRECT,
    CATALOG_USAGE, FRAME_CLOSE, FRAME_OPEN, SKILL_DESCRIPTION_MAX_LENGTH,
)
from .document import escape_attr, escape_text
from .models import DiscoverResult, Skill


def _skill_metadata(skill: Skill) -> dict:
    return {
        "name": skill.name,
        "description": skill.description,
        "catalog_description": catalog_description(skill.description),
        "when_to_use": skill.when_to_use,
        "source": skill.source,
        "provider": skill.provider,
        "path": str(skill.path) if skill.path else "",
        "resource_base": str(skill.resource_base) if skill.resource_base else "",
        "model_invocable": skill.model_invocable,
        "user_invocable": skill.user_invocable,
        "revision": skill.revision,
    }


def _structured_catalog(found: DiscoverResult, digest: str) -> dict:
    return {
        "kind": "skill-catalog",
        "version": 2,
        "digest": digest,
        "revision": found.revision,
        "complete": not found.incomplete,
        "incomplete": found.incomplete,
        # 模型目录是 skills 中 model_invocable 项的派生视图，不再重复存一份
        # entries 元数据；需要判断模型可见性时看 skills[].model_invocable。
        "skills": [_skill_metadata(skill) for skill in found.skills],
        "providers": [dict(provider) for provider in found.providers],
        "warnings": list(found.warnings),
    }


def _unknown_skill_message(requested: str, skills: tuple[Skill, ...]) -> str:
    """未命中技能时的可操作错误：列出可用项与相近候选。"""
    available = sorted(s.name for s in skills if s.model_invocable)
    base = f'错误：skill "{requested}" is unknown or no longer available。'
    if not available:
        return base + "当前没有可供模型调用的技能。"
    lowered = requested.lower()
    related = [
        skill_name for skill_name in available
        if skill_name.startswith(lowered) or lowered.startswith(skill_name)
        or lowered in skill_name or skill_name in lowered
    ]
    for candidate in difflib.get_close_matches(lowered, available, n=5, cutoff=0.3):
        if candidate not in related:
            related.append(candidate)
    parts = [base, f"可用技能：{', '.join(available)}。"]
    if related:
        parts.append(f"相近技能：{', '.join(related[:6])}。")
    parts.append(
        "请根据用户意图从目录中选择最匹配的技能并向用户说明选择；"
        "有多个候选或不确定时先向用户确认，不要盲目加载无关技能。"
    )
    return "".join(parts)


def catalog_description(value: str, max_length: int = SKILL_DESCRIPTION_MAX_LENGTH) -> str:
    """目录摘要：空白归一化，超出上限截断到 max_length（含省略号）。"""
    normalized = " ".join(str(value).split())
    if max_length < 3:
        max_length = 3
    if len(normalized) <= max_length:
        return normalized
    return normalized[:max_length - 3] + "..."


def render_catalog(entries: tuple[tuple[str, str], ...] | list[tuple[str, str]], *,
                   incomplete: bool = False, update: bool = False) -> str:
    """渲染目录 user 消息；空且完整时返回空串（无需注入）。"""
    entries = tuple(entries)
    if not entries and not incomplete and not update:
        return ""
    lines = [FRAME_OPEN]
    if update:
        if incomplete:
            lines.append(
                "Skill discovery is incomplete. This catalog of currently available "
                "skills replaces every earlier available-skills list in this session:"
            )
        else:
            lines.append(
                "The available skill catalog changed. This complete catalog replaces "
                "every earlier available-skills list in this session:"
            )
    else:
        if entries:
            lines.append(CATALOG_INTRO)
        else:
            lines.append("No skills could be confirmed in this discovery attempt.")
    lines += ["", "<available_skills>"]
    lines += [
        f"- `{name}`: {escape_text(catalog_description(description))}"
        for name, description in entries
    ]
    lines += ["</available_skills>", ""]
    if incomplete:
        lines += [CATALOG_INCOMPLETE, ""]
    if update:
        if entries:
            lines += [CATALOG_UPDATE, CATALOG_UPDATE_DIRECT]
        else:
            lines += [CATALOG_EMPTY_UPDATE, CATALOG_EMPTY_UPDATE_DIRECT]
    else:
        if entries:
            lines.append(CATALOG_USAGE)
        else:
            lines.append(
                "Wait for an updated catalog before calling the `skill` tool. "
                "Do not infer skill instructions from an empty catalog."
            )
        lines.append(CATALOG_DIRECT)
    lines.append(FRAME_CLOSE)
    return "\n".join(lines)


def render_skill_content(skill: Skill) -> str:
    base = skill.resource_base or (skill.path.parent if skill.path else None)
    lines = [f'<skill_content name="{escape_attr(skill.name)}">', "<skill_resources>"]
    if base is not None:
        lines.append(f"Base directory for this skill: {escape_text(str(base))}")
        lines.append(
            "Resolve relative paths mentioned by this skill against the base directory "
            "before using them. Load referenced resources only as needed."
        )
    else:
        lines.append("Load referenced resources only as needed.")
    lines += [
        "</skill_resources>",
        "",
        "<skill_instructions>",
        skill.content.replace("</skill_instructions>", r"<\/skill_instructions>")
                     .replace("</skill_content>", r"<\/skill_content>"),
        "</skill_instructions>",
        "</skill_content>",
    ]
    return "\n".join(lines)


def _catalog_digest(entries: tuple[tuple[str, str], ...], incomplete: bool) -> str:
    payload = {"entries": [list(e) for e in entries], "incomplete": incomplete}
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
