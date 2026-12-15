"""可复用技能：发现、解析、目录渲染与全文加载。

对齐 DSH 的 skill 复用方式，但保持纯标准库、无额外依赖：

* 每个技能是一个目录里的 ``SKILL.md``，或技能根目录下的一个 ``*.md``；
* 开头 YAML frontmatter 声明 ``name`` / ``description``，可选 ``whenToUse``、
  ``disable-model-invocation``、``user-invocable``；
* 发现顺序与优先级固定：项目 ``.dsh/skills`` → 项目 ``.agents/skills`` →
  项目 ``skills`` → 自定义目录 → 用户 ``~/.dsh/skills`` → ``~/.agents/skills``；
  同名由高优先级来源胜出；
* 坏条目隔离并记 warning，不让一个坏文件拖垮整个目录；
* 模型只看到名称 + 截断后的描述目录；调用 ``skill`` 工具才读当前正文；
* 用户直接输入 ``/技能名`` 时也允许加载 ``disable-model-invocation`` 技能。

技能正文属于仓库/用户文本，不能改写系统规则。目录和全文都放入明确的框架里，
正文里字面的框架结束标签会被转义，避免提前关掉框架。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from .core.policy import Policy, canonical_path, is_under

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


@dataclass(frozen=True)
class SkillRoot:
    """一个技能根目录及其来源信息。"""

    path: Path
    source: str
    skip_system: bool = False
    # 用户级配置目录可能位于 bwrap 隐藏的家目录里；技能加载器是 agent 自身的
    # 配置入口，可以读它，但仍然要求解析后的文件留在该根目录内。
    check_policy: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", canonical_path(self.path))


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    content: str
    when_to_use: str = ""
    model_invocable: bool = True
    user_invocable: bool = True
    source: str = ""
    path: Path | None = None
    resource_base: Path | None = None


@dataclass(frozen=True)
class DiscoverResult:
    skills: tuple[Skill, ...]
    warnings: tuple[str, ...] = ()
    incomplete: bool = False


@dataclass(frozen=True)
class SkillSnapshot:
    """一次目录快照：模型能看到的目录文本、稳定 digest 和完整发现结果。"""

    text: str
    digest: str
    skills: tuple[Skill, ...]
    entries: tuple[tuple[str, str], ...] = ()
    warnings: tuple[str, ...] = ()
    incomplete: bool = False


def is_skill_name(name: object) -> bool:
    return isinstance(name, str) and SKILL_NAME_RE.fullmatch(name) is not None


def find_project_root(cwd: Path | str) -> Path:
    """向上找最近的 `.git`（目录或 worktree 文件）；找不到就用 cwd。"""
    current = canonical_path(cwd)
    for directory in (current, *current.parents):
        if (directory / ".git").exists():
            return directory
    return current


def default_roots(project_root: Path, *, home: Path | None = None) -> tuple[SkillRoot, ...]:
    """按优先级返回默认技能根。自定义目录来自 BWRAP_SKILL_DIRS。"""
    project_root = canonical_path(project_root)
    home = canonical_path(home or Path.home())
    roots = [
        SkillRoot(project_root / ".dsh" / "skills", "project-dsh"),
        SkillRoot(project_root / ".agents" / "skills", "project-agents"),
        SkillRoot(project_root / "skills", "project-skills"),
    ]
    for env_name in ("AGENT_SKILL_DIRS", "BWRAP_SKILL_DIRS"):
        for raw in os.environ.get(env_name, "").split(os.pathsep):
            raw = raw.strip()
            if raw:
                roots.append(SkillRoot(Path(raw).expanduser(), "custom"))
    roots.extend([
        SkillRoot(home / ".dsh" / "skills", "user-dsh",
                  skip_system=True, check_policy=False),
        SkillRoot(home / ".agents" / "skills", "user-agents",
                  check_policy=False),
    ])
    return tuple(roots)


class SkillRegistry:
    """发现技能并按需加载正文。每次 snapshot / load 都重新看盘。"""

    def __init__(self, policy: Policy, *, roots: tuple[SkillRoot, ...] | list[SkillRoot] | None = None,
                 project_root: Path | None = None):
        self.policy = policy
        self.project_root = canonical_path(project_root or find_project_root(policy.cwd))
        self.roots = tuple(roots) if roots is not None else default_roots(self.project_root)

    # -- 发现 ----------------------------------------------------------
    def discover(self, policy: Policy | None = None) -> DiscoverResult:
        policy = policy or self.policy
        warnings: list[str] = []
        incomplete = False
        skills: list[Skill] = []
        seen: set[str] = set()
        for root in self.roots:
            if not root.path.is_dir():
                continue
            if root.check_policy and policy.check_path(root.path, "read") is not None:
                continue
            try:
                entries = sorted(root.path.iterdir(), key=lambda p: p.name)
            except OSError as exc:
                warnings.append(f"{root.source}: 无法列出 {root.path}: {exc}")
                incomplete = True
                continue
            for entry in entries:
                if root.skip_system and entry.name == ".system":
                    continue
                if entry.is_dir():
                    candidate = entry / SKILL_FILE
                    resource_base = entry
                elif entry.is_file() and entry.suffix == ".md":
                    candidate = entry
                    resource_base = root.path
                else:
                    continue
                try:
                    skill = _load_skill(candidate, resource_base, root, policy)
                except (OSError, ValueError) as exc:
                    if isinstance(exc, OSError):
                        incomplete = True
                    warnings.append(f"{root.source}: {candidate}: {exc}")
                    continue
                if skill is None or skill.name in seen:
                    continue
                seen.add(skill.name)
                skills.append(skill)
        skills.sort(key=lambda s: s.name)
        return DiscoverResult(tuple(skills), tuple(warnings), incomplete)

    def snapshot(self, policy: Policy | None = None) -> SkillSnapshot:
        found = self.discover(policy)
        model_skills = tuple(s for s in found.skills if s.model_invocable)
        entries = tuple(
            (s.name, catalog_description(s.description))
            for s in model_skills
        )
        digest = _catalog_digest(entries, found.incomplete)
        text = render_catalog(entries, incomplete=found.incomplete)
        return SkillSnapshot(
            text=text,
            digest=digest,
            skills=found.skills,
            entries=entries,
            warnings=found.warnings,
            incomplete=found.incomplete,
        )

    # -- 加载 ----------------------------------------------------------
    def resolve(self, name: str, policy: Policy | None = None, *,
                for_model: bool = True) -> Skill | None:
        if not is_skill_name(name):
            return None
        for skill in self.discover(policy).skills:
            if skill.name != name:
                continue
            if for_model and not skill.model_invocable:
                return None
            if not for_model and not skill.user_invocable:
                return None
            return skill
        return None

    def load_for_model(self, name: str, policy: Policy | None = None) -> str:
        """执行 `skill` 工具：只返回模型可调用技能的当前完整正文。"""
        if not is_skill_name(name):
            return f'错误：skill "{name}" is unknown or no longer available'
        found = self.discover(policy)
        skill = next((s for s in found.skills if s.name == name), None)
        if skill is None:
            return f'错误：skill "{name}" is unknown or no longer available'
        if not skill.model_invocable:
            return f'错误：skill "{name}" is not available for model invocation'
        return render_skill_content(skill)

    def resolve_user_invocations(self, text: str, policy: Policy | None = None) -> list[Skill]:
        """从用户正文中按出现顺序解析 `/name` 直接调用。"""
        found = self.discover(policy)
        by_name = {s.name: s for s in found.skills if s.user_invocable}
        out: list[Skill] = []
        seen: set[str] = set()
        for match in SKILL_GESTURE.finditer(text):
            name = match.group(2)
            if name in seen:
                continue
            seen.add(name)
            skill = by_name.get(name)
            if skill is not None:
                out.append(skill)
        return out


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


def parse_skill_document(text: str) -> tuple[dict, str]:
    """解析 `---` frontmatter，返回 (字段字典, 去首尾空白的正文)。"""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("缺少 frontmatter 起始 ---")
    close = None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            close = index
            break
    if close is None:
        raise ValueError("frontmatter 没有闭合的 ---")
    meta = _parse_simple_yaml(lines[1:close])
    for legacy in ("disableModelInvocation", "modelInvocable", "userInvocable"):
        if legacy in meta:
            raise ValueError(f"旧字段 {legacy} 不再支持，请改用 kebab-case 字段")
    name = meta.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("frontmatter 缺少非空字符串 name")
    name = name.strip()
    if not is_skill_name(name):
        raise ValueError(f"技能名不合法：{name!r}（必须是小写字母、数字和单个连字符）")
    description = meta.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ValueError("frontmatter 缺少非空字符串 description")
    description = description.strip()
    when = meta.get("whenToUse", "")
    if when is None:
        when = ""
    if not isinstance(when, str):
        raise ValueError("whenToUse 必须是字符串")
    when = when.strip()
    # 在解析阶段先校验布尔字段，防止坏值被目录阶段悄悄忽略。
    for key in ("disable-model-invocation", "user-invocable"):
        if key in meta:
            frontmatter_boolean(meta[key], key)
    parsed = dict(meta)
    parsed["name"] = name
    parsed["description"] = description
    parsed["whenToUse"] = when
    body = "\n".join(lines[close + 1:]).strip()
    return parsed, body


def frontmatter_boolean(value: object, field: str = "value") -> bool:
    """DSH 风格布尔解析：只接受明确真/假值，其余报 invalid。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if value == 1:
            return True
        if value == 0:
            return False
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("true", "yes", "on", "1"):
            return True
        if normalized in ("false", "no", "off", "0"):
            return False
    raise ValueError(f"{field} 不是合法布尔值：{value!r}")


def escape_text(text: object) -> str:
    return (str(text).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;"))


def escape_attr(text: object) -> str:
    return escape_text(text).replace('"', "&quot;")


# ---------------------------------------------------------------------------
# 最小 YAML frontmatter 解析：只支持技能声明需要的扁平标量、块标量和忽略嵌套块
# ---------------------------------------------------------------------------


def _parse_simple_yaml(lines: list[str]) -> dict:
    result: dict = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if line[0].isspace():
            # 缩进行由上一个顶层键消费；走到这里说明是不合法/孤立缩进，跳过。
            i += 1
            continue
        match = re.match(r"^([A-Za-z0-9_-]+):(?:\s*(.*))?$", line)
        if not match:
            raise ValueError(f"frontmatter 行无法解析：{line!r}")
        key = match.group(1)
        rest = (match.group(2) or "").strip()
        if rest[:1] in ("|", ">"):
            value, i = _parse_block_scalar(lines, i + 1, rest[0], rest[1:])
            result[key] = value
            continue
        if rest == "":
            # 空值：若后面跟着缩进块，忽略它（未知的嵌套字段是允许的 YAML）；
            # 已知字段留空，后续校验会报缺失。
            i += 1
            while i < len(lines) and (not lines[i].strip() or lines[i][0].isspace()):
                i += 1
            result[key] = ""
            continue
        result[key] = _parse_scalar(rest)
        i += 1
    return result


def _parse_block_scalar(lines: list[str], start: int, style: str,
                        header: str) -> tuple[str, int]:
    collected: list[str] = []
    i = start
    while i < len(lines):
        line = lines[i]
        if line.strip() and not line[0].isspace():
            break
        collected.append(line)
        i += 1
    # 去掉尾部空行（由 chomping 忽略；技能字段都会 strip）。
    while collected and not collected[-1].strip():
        collected.pop()
    nonblank = [line for line in collected if line.strip()]
    indent = min((len(line) - len(line.lstrip(" ")) for line in nonblank), default=0)
    dedented = [line[indent:] if len(line) >= indent else "" for line in collected]
    if style == "|":
        value = "\n".join(dedented)
    else:
        paragraphs: list[str] = []
        current: list[str] = []
        for line in dedented:
            if line.strip():
                current.append(line.strip())
            else:
                if current:
                    paragraphs.append(" ".join(current))
                    current = []
                paragraphs.append("")
        if current:
            paragraphs.append(" ".join(current))
        value = "\n".join(paragraphs)
    return value.strip(), i


def _parse_scalar(raw: str) -> object:
    raw = raw.strip()
    if not raw:
        return ""
    if raw.startswith('"'):
        decoder = json.JSONDecoder()
        try:
            value, index = decoder.raw_decode(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"frontmatter 双引号字符串非法：{raw!r}") from exc
        rest = raw[index:].strip()
        if rest and not rest.startswith("#"):
            raise ValueError(f"frontmatter 双引号字符串后有多余内容：{raw!r}")
        return value
    if raw.startswith("'"):
        out: list[str] = []
        index = 1
        closed = False
        while index < len(raw):
            char = raw[index]
            if char == "'":
                if index + 1 < len(raw) and raw[index + 1] == "'":
                    out.append("'")
                    index += 2
                    continue
                index += 1
                closed = True
                break
            out.append(char)
            index += 1
        if not closed:
            raise ValueError(f"frontmatter 单引号字符串没有闭合：{raw!r}")
        rest = raw[index:].strip()
        if rest and not rest.startswith("#"):
            raise ValueError(f"frontmatter 单引号字符串后有多余内容：{raw!r}")
        return "".join(out)
    # 去行尾注释（前面有空白才算注释；# 在普通文本里保留）
    raw = re.split(r"\s+#", raw, maxsplit=1)[0].strip()
    lower = raw.lower()
    if lower in ("null", "~"):
        return None
    if lower == "true":
        return True
    if lower == "false":
        return False
    if re.fullmatch(r"-?\d+", raw):
        try:
            return int(raw)
        except ValueError:
            pass
    if re.fullmatch(r"-?(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?", raw):
        try:
            return float(raw)
        except ValueError:
            pass
    return raw
