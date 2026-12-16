"""技能模块常量与目录提示文本。"""

from __future__ import annotations

import re

SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SKILL_FILE = "SKILL.md"
SKILL_DESCRIPTION_MAX_LENGTH = 500
MAX_SKILL_BYTES = 1 << 20
SKILL_GESTURE = re.compile(r"(^|\s)/([a-z0-9]+(?:-[a-z0-9]+)*)(?=\s|$)")
FRAME_OPEN = "<system-reminder>"
FRAME_CLOSE = "</system-reminder>"

CATALOG_INTRO = (
    "A skill is a reusable set of task-specific instructions. "
    "The following skills are available in this session:"
)
CATALOG_USAGE = (
    "If the user names a skill, or the task clearly matches a skill's description, "
    "call the `skill` tool with the exact skill name before taking task actions. "
    "Load all applicable skills, then follow their full instructions. "
    "This catalog contains summaries only; do not infer or follow a skill's "
    "instructions until it has been loaded."
)
CATALOG_DIRECT = (
    "A user may also invoke a skill directly; its <skill_content> block then "
    "appears in this conversation. Follow it, and do not call the `skill` tool "
    "again for that skill."
)
CATALOG_UPDATE = (
    "Use only names in this replacement catalog. If the user names a listed skill, "
    "or the task clearly matches its description, call the `skill` tool with the "
    "exact name before acting."
)
CATALOG_UPDATE_DIRECT = (
    "A user may also invoke a skill directly; its <skill_content> block then "
    "appears in this conversation. Follow it, and do not call the `skill` tool "
    "again for that skill."
)
CATALOG_EMPTY_UPDATE = (
    "No skills are currently available through the `skill` tool. "
    "Do not use names from earlier skill catalogs."
)
CATALOG_EMPTY_UPDATE_DIRECT = (
    "A user may still invoke a skill directly; its <skill_content> block then "
    "appears in this conversation. Follow it, and do not call the `skill` tool "
    "for it."
)
CATALOG_INCOMPLETE = (
    "Some skills could not be checked. Only confirmed skills are listed; a lower-"
    "priority definition of the same name may be selected when a preferred source "
    "is unavailable. Discovery will be retried on the next request."
)
