"""从技能根目录加载单个技能文件。"""

from __future__ import annotations

from pathlib import Path

from ...core.isolation.policy import Policy, canonical_path, is_under
from ..constants import MAX_SKILL_BYTES
from ..models import Skill, SkillRoot
from ..roots import is_skill_name
from .frontmatter import frontmatter_boolean, parse_skill_document


def _load_skill(path: Path, resource_base: Path, root: SkillRoot,
                policy: Policy) -> Skill | None:
    """读取并解析一条技能；目录技能没有 SKILL.md、或非常规文件时返回 None。"""
    try:
        if not path.is_file():
            return None
        canonical = canonical_path(path)
    except OSError:
        return None
    if not is_under(canonical, root.path):
        raise ValueError("技能路径解析到根目录之外（疑似软链逃逸）")
    if not is_under(canonical_path(resource_base), root.path):
        raise ValueError("技能资源目录解析到根目录之外（疑似软链逃逸）")
    if root.check_policy and policy.check_path(canonical, "read") is not None:
        return None
    st = path.stat()
    if st.st_size > MAX_SKILL_BYTES:
        raise ValueError(f"技能文件超过上限 {MAX_SKILL_BYTES} 字节")
    raw = path.read_bytes()
    text = raw.decode("utf-8", errors="replace")
    meta, body = parse_skill_document(text)
    name = meta["name"]
    if not is_skill_name(name):
        raise ValueError(f"技能名不合法：{name!r}（必须是小写字母、数字和单个连字符）")
    description = meta["description"]
    when = meta.get("whenToUse", "")
    model = True
    user = True
    if "disable-model-invocation" in meta:
        model = not frontmatter_boolean(
            meta["disable-model-invocation"], "disable-model-invocation")
    if "user-invocable" in meta:
        user = frontmatter_boolean(meta["user-invocable"], "user-invocable")
    return Skill(
        name=name,
        description=description,
        content=body,
        when_to_use=when,
        model_invocable=model,
        user_invocable=user,
        source=root.source,
        path=canonical,
        resource_base=canonical_path(resource_base),
    )
