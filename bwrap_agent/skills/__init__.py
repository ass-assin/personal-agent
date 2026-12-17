"""可复用技能：发现、解析、目录渲染与全文加载。

对齐 DSH 的 skill 复用方式，但保持纯标准库、无额外依赖。实现拆分为
constants/models/roots/watcher/catalog/document；本模块保留 provider、
registry 及对外的稳定导出。Mock 兼容点：``bwrap_agent.skills._load_skill``。
"""

from __future__ import annotations

import difflib
from dataclasses import replace
from pathlib import Path
from typing import Iterable

from ..core.isolation.policy import Policy, canonical_path
from .catalog import (
    _catalog_digest, _skill_metadata, _structured_catalog,
    _unknown_skill_message, catalog_description, render_catalog,
    render_skill_content,
)
from .constants import (
    CATALOG_DIRECT, CATALOG_EMPTY_UPDATE, CATALOG_EMPTY_UPDATE_DIRECT,
    CATALOG_INCOMPLETE, CATALOG_INTRO, CATALOG_UPDATE, CATALOG_UPDATE_DIRECT,
    CATALOG_USAGE, FRAME_CLOSE, FRAME_OPEN, MAX_SKILL_BYTES,
    SKILL_DESCRIPTION_MAX_LENGTH, SKILL_FILE, SKILL_GESTURE, SKILL_NAME_RE,
)
from .document import (
    _load_skill, escape_attr, escape_text, frontmatter_boolean,
    parse_skill_document,
)
from .models import (
    DiscoverResult, Skill, SkillProviderResult, SkillRoot, SkillSnapshot,
)
from .roots import default_roots, find_project_root, is_skill_name
from .watcher import (
    _policy_cache_key, _revision_from_signature, _stat_signature,
    _watch_signature,
)


class SkillProvider:
    """技能来源接口。

    本地目录只是其中一种 provider；以后可以接远程、组织级或 MCP 技能源，
    而不必修改 registry 和 loop。
    """

    id = "custom"
    source = "custom"
    kind = "custom"

    def list(self, policy: Policy) -> SkillProviderResult:
        raise NotImplementedError

    def get(self, name: str, policy: Policy) -> Skill | None:
        for skill in self.list(policy).skills:
            if skill.name == name:
                return skill
        return None

    def status(self, policy: Policy) -> dict:
        result = self.list(policy)
        details = dict(result.details or {})
        details.setdefault("provider", result.provider or self.id)
        details.setdefault("source", result.source or self.source)
        details.setdefault("kind", result.kind or self.kind)
        details.setdefault("revision", result.revision)
        details.setdefault("incomplete", result.incomplete)
        details.setdefault("warnings", list(result.warnings))
        return details

    def watch(self, policy: Policy) -> dict:
        """轮询一次并返回当前状态；本地 provider 基于 stat 签名实现。"""
        return self.status(policy)

class LocalSkillProvider(SkillProvider):
    """兼容原有本地目录语义的 provider，带 stat watcher 和结果缓存。"""

    kind = "local"

    def __init__(self, root: SkillRoot):
        self.root = root
        self.source = root.source
        self.id = f"local:{root.source}"
        self._cache_key: tuple | None = None
        self._cache_result: SkillProviderResult | None = None
        self._last_revision = ""
        self._last_changed = False
        self._last_cache_hit = False

    def invalidate(self) -> None:
        self._cache_key = None
        self._cache_result = None

    def list(self, policy: Policy) -> SkillProviderResult:
        signature = _watch_signature(self.root, policy)
        cache_key = (_policy_cache_key(policy), signature)
        if self._cache_key == cache_key and self._cache_result is not None:
            self._last_cache_hit = True
            return self._cache_result
        self._last_cache_hit = False
        revision = _revision_from_signature(signature)
        result = self._discover_root(policy, revision)
        self._last_changed = bool(self._last_revision
                                  and self._last_revision != revision)
        self._last_revision = revision
        self._cache_key = cache_key
        self._cache_result = result
        return result

    def _discover_root(self, policy: Policy, revision: str) -> SkillProviderResult:
        warnings: list[str] = []
        incomplete = False
        skills: list[Skill] = []
        root = self.root
        if not root.path.is_dir():
            return self._result((), (), False, revision, {})
        if root.check_policy and policy.check_path(root.path, "read") is not None:
            return self._result((), (), False, revision, {})
        try:
            entries = sorted(root.path.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            warnings.append(f"{root.source}: 无法列出 {root.path}: {exc}")
            incomplete = True
            return self._result((), tuple(warnings), incomplete, revision, {})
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
            if skill is None:
                continue
            skills.append(replace(skill, provider=self.id, revision=revision))
        skills.sort(key=lambda s: s.name)
        return self._result(tuple(skills), tuple(warnings), incomplete, revision, {})

    def _result(self, skills, warnings, incomplete, revision, details):
        info = {
            "provider": self.id,
            "kind": self.kind,
            "source": self.source,
            "path": str(self.root.path),
            "rank": self.root.rank,
            "skip_system": self.root.skip_system,
            "check_policy": self.root.check_policy,
            "revision": revision,
            "incomplete": incomplete,
            "warnings": list(warnings),
            "skills": [s.name for s in skills],
        }
        info.update(details)
        return SkillProviderResult(
            skills=tuple(skills), warnings=warnings, incomplete=incomplete,
            revision=revision, provider=self.id, source=self.source,
            kind=self.kind, details=info,
        )

    def get(self, name: str, policy: Policy) -> Skill | None:
        if not is_skill_name(name):
            return None
        found = self.list(policy)
        match = next((s for s in found.skills if s.name == name), None)
        if match is None:
            return None
        try:
            fresh = _load_skill(match.path, match.resource_base, self.root, policy)
        except (OSError, ValueError):
            fresh = None
        if fresh is not None and fresh.name == name:
            return replace(fresh, provider=self.id, revision=found.revision)
        self.invalidate()
        refreshed = self.list(policy)
        return next((s for s in refreshed.skills if s.name == name), None)

    def watch(self, policy: Policy) -> dict:
        result = self.list(policy)
        details = dict(result.details)
        details["cache_hit"] = self._last_cache_hit
        details["changed"] = self._last_changed
        return details

class SkillRegistry:
    """组合 provider 发现技能并按需加载正文。

    本地目录 provider 保留原有发现顺序、错误隔离和覆盖规则；snapshot 使用
    provider 缓存，正文加载仍会重新读取文件。
    """

    def __init__(self, policy: Policy, *, roots: tuple[SkillRoot, ...] | list[SkillRoot] | None = None,
                 project_root: Path | None = None,
                 providers: Iterable[SkillProvider] | None = None):
        self.policy = policy
        self.project_root = canonical_path(project_root or find_project_root(policy.cwd))
        if providers is not None:
            self.providers = tuple(providers)
            self.roots = tuple(
                p.root for p in self.providers
                if isinstance(p, LocalSkillProvider)
            )
        else:
            self.roots = tuple(roots) if roots is not None else default_roots(self.project_root)
            self.providers = tuple(LocalSkillProvider(root) for root in self.roots)

    def add_provider(self, provider: SkillProvider) -> None:
        self.providers = (*self.providers, provider)

    def provider_statuses(self, policy: Policy | None = None) -> list[dict]:
        policy = policy or self.policy
        out: list[dict] = []
        for provider in self.providers:
            try:
                out.append(provider.watch(policy))
            except Exception as exc:
                label = getattr(provider, "source", "") or getattr(provider, "id", "provider")
                out.append({
                    "provider": getattr(provider, "id", label),
                    "source": getattr(provider, "source", label),
                    "kind": getattr(provider, "kind", "custom"),
                    "revision": "",
                    "incomplete": True,
                    "warnings": [f"{label}: {exc}"],
                    "error": f"{type(exc).__name__}: {exc}",
                })
        return out

    # -- 发现 ----------------------------------------------------------
    def discover(self, policy: Policy | None = None) -> DiscoverResult:
        policy = policy or self.policy
        warnings: list[str] = []
        incomplete = False
        skills: list[Skill] = []
        seen: set[str] = set()
        provider_statuses: list[dict] = []
        provider_revisions: list[tuple] = []
        for provider in self.providers:
            label = getattr(provider, "source", "") or getattr(provider, "id", "provider")
            try:
                result = provider.list(policy)
            except Exception as exc:
                warnings.append(f"{label}: provider failed: {exc}")
                incomplete = True
                provider_statuses.append({
                    "provider": getattr(provider, "id", label),
                    "source": getattr(provider, "source", label),
                    "kind": getattr(provider, "kind", "custom"),
                    "revision": "",
                    "incomplete": True,
                    "warnings": [f"{label}: {exc}"],
                    "error": f"{type(exc).__name__}: {exc}",
                })
                provider_revisions.append((getattr(provider, "id", label), "error"))
                continue
            warnings.extend(result.warnings)
            incomplete |= result.incomplete
            details = dict(result.details or {})
            details.setdefault("provider", result.provider or getattr(provider, "id", label))
            details.setdefault("source", result.source or getattr(provider, "source", label))
            details.setdefault("kind", result.kind or getattr(provider, "kind", "custom"))
            details.setdefault("revision", result.revision)
            details.setdefault("incomplete", result.incomplete)
            details.setdefault("warnings", list(result.warnings))
            details.setdefault("skills", [s.name for s in result.skills])
            provider_statuses.append(details)
            provider_revisions.append((details["provider"], result.revision))
            for skill in result.skills:
                if not skill.provider or not skill.revision:
                    skill = replace(
                        skill,
                        provider=skill.provider or details["provider"],
                        revision=skill.revision or result.revision,
                    )
                if skill.name in seen:
                    continue
                seen.add(skill.name)
                skills.append(skill)
        skills.sort(key=lambda s: s.name)
        revision = _revision_from_signature(("registry", tuple(provider_revisions)))
        return DiscoverResult(tuple(skills), tuple(warnings), incomplete,
                              tuple(provider_statuses), revision)

    def snapshot(self, policy: Policy | None = None) -> SkillSnapshot:
        found = self.discover(policy)
        model_skills = tuple(s for s in found.skills if s.model_invocable)
        entries = tuple(
            (s.name, catalog_description(s.description))
            for s in model_skills
        )
        digest = _catalog_digest(entries, found.incomplete)
        text = render_catalog(entries, incomplete=found.incomplete)
        catalog = _structured_catalog(found, digest)
        return SkillSnapshot(
            text=text,
            digest=digest,
            skills=found.skills,
            entries=entries,
            warnings=found.warnings,
            incomplete=found.incomplete,
            providers=found.providers,
            revision=found.revision,
            catalog=catalog,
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
        """执行 `skill` 工具：只返回模型可调用技能的当前完整正文。

        未命中时给出可用列表与相近名称：用户常说技能族简称（如 "edw"），
        只说 unknown 会逼模型猜；列出候选后可以明确选择或向用户确认。
        """
        found = self.discover(policy)
        if not is_skill_name(name):
            return _unknown_skill_message(str(name), found.skills)
        skill = next((s for s in found.skills if s.name == name), None)
        if skill is None:
            return _unknown_skill_message(name, found.skills)
        if not skill.model_invocable:
            return f'错误：skill "{name}" is not available for model invocation'
        fresh = self._fresh_skill(name, skill, policy or self.policy)
        return render_skill_content(fresh or skill)

    def _fresh_skill(self, name: str, selected: Skill,
                     policy: Policy) -> Skill | None:
        for provider in self.providers:
            provider_id = getattr(provider, "id", "")
            if selected.provider and provider_id != selected.provider:
                continue
            try:
                fresh = provider.get(name, policy)
            except Exception:
                fresh = None
            if fresh is not None and fresh.name == name:
                return fresh
        return None

    def get(self, name: str, policy: Policy | None = None) -> Skill | None:
        """诊断用：按名称返回有效技能，不限制 model/user 调用标志。"""
        if not is_skill_name(name):
            return None
        for skill in self.discover(policy).skills:
            if skill.name == name:
                return skill
        return None

    def suggest(self, name: str, policy: Policy | None = None) -> list[str]:
        """诊断用：返回名称前缀/包含/difflib 相近的候选。"""
        found = self.discover(policy)
        available = sorted(skill.name for skill in found.skills)
        lowered = name.lower()
        related = [
            skill_name for skill_name in available
            if skill_name.startswith(lowered) or lowered.startswith(skill_name)
            or lowered in skill_name or skill_name in lowered
        ]
        for candidate in difflib.get_close_matches(lowered, available, n=5, cutoff=0.3):
            if candidate not in related:
                related.append(candidate)
        return related[:6]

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

    def status(self, policy: Policy | None = None) -> dict:
        found = self.discover(policy)
        return {
            "revision": found.revision,
            "incomplete": found.incomplete,
            "warnings": list(found.warnings),
            "providers": list(found.providers),
        }

__all__ = [
    "LocalSkillProvider", "Skill", "SkillProvider", "SkillProviderResult",
    "SkillRegistry", "SkillRoot", "SkillSnapshot", "DiscoverResult",
    "catalog_description", "default_roots", "find_project_root",
    "frontmatter_boolean", "is_skill_name", "parse_skill_document",
    "render_catalog", "render_skill_content",
]
