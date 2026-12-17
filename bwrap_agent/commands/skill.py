"""技能诊断命令：查看 catalog、来源、单个技能和校验结果。

这不是 agent 的运行时入口，而是排查「技能为什么没被发现/没被加载」的工具。
`python -m bwrap_agent skills ...` 或 `python agent.py skills ...` 会转到这里。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from ..core.isolation.policy import Policy, build_policy
from ..skills import SkillRegistry, render_skill_content

MODES = ["read-only", "workspace-write", "danger-full-access"]


def _common_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="输出 JSON")
    parser.add_argument("--mode", choices=MODES, default=argparse.SUPPRESS,
                        help="构造策略时使用的模式（默认 workspace-write）")
    parser.add_argument("--ro", action="append", default=argparse.SUPPRESS,
                        help="额外只读可见目录")
    parser.add_argument("--rw", action="append", default=argparse.SUPPRESS,
                        help="额外可写目录")
    return parser


def build_parser() -> argparse.ArgumentParser:
    common = _common_parser()
    parser = argparse.ArgumentParser(
        prog="bwrap_agent skills",
        description="查看技能目录、来源和结构化 catalog",
        parents=[common],
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", parents=[common], help="列出发现的技能")
    sub.add_parser("catalog", parents=[common], help="输出结构化 catalog（JSON）")
    sub.add_parser("validate", parents=[common], help="校验技能发现结果")
    sub.add_parser("sources", parents=[common], help="查看各技能 provider / 来源")
    show = sub.add_parser("show", parents=[common], help="查看一个技能的元数据和正文")
    show.add_argument("name", help="技能名")
    return parser


def _policy_from_args(args: argparse.Namespace) -> Policy:
    return build_policy(
        getattr(args, "mode", "workspace-write"),
        ro=getattr(args, "ro", []),
        rw=getattr(args, "rw", []),
    )


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=False))


def _print_list(registry: SkillRegistry, *, as_json: bool) -> int:
    snap = registry.snapshot(registry.policy)
    if as_json:
        _print_json(snap.catalog)
        return 0
    print(f"skills: {len(snap.skills)}  revision: {snap.revision or '-'}")
    if snap.incomplete:
        print("状态：发现不完整（见 warnings）")
    for skill in snap.skills:
        flags = []
        if not skill.model_invocable:
            flags.append("仅用户")
        if not skill.user_invocable:
            flags.append("仅模型")
        flag_text = f" [{', '.join(flags)}]" if flags else ""
        description = skill.description.replace("\n", " ")
        print(f"- {skill.name}{flag_text}  [{skill.source or skill.provider or 'unknown'}]")
        if description:
            print(f"    {description}")
    for warning in snap.warnings:
        print(f"警告：{warning}")
    return 0


def _print_sources(registry: SkillRegistry, *, as_json: bool) -> int:
    providers = registry.provider_statuses()
    if as_json:
        _print_json({
            "revision": registry.discover().revision,
            "providers": providers,
        })
        return 0
    for item in providers:
        name = item.get("source") or item.get("provider") or "unknown"
        kind = item.get("kind") or "custom"
        status = "incomplete" if item.get("incomplete") else "ok"
        print(f"- {name} ({kind}) [{status}]")
        for key in ("path", "provider", "rank", "revision", "skills", "cache_hit",
                    "changed"):
            if key in item:
                print(f"    {key}: {item[key]}")
        for warning in item.get("warnings", []):
            print(f"    警告：{warning}")
        if item.get("error"):
            print(f"    错误：{item['error']}")
    return 0


def _print_validate(registry: SkillRegistry, *, as_json: bool) -> int:
    snap = registry.snapshot(registry.policy)
    ok = not snap.incomplete and not snap.warnings
    payload = {
        "ok": ok,
        "revision": snap.revision,
        "incomplete": snap.incomplete,
        "warnings": list(snap.warnings),
        "skills": [_skill_summary(skill) for skill in snap.skills],
        "providers": [dict(provider) for provider in snap.providers],
    }
    if as_json:
        _print_json(payload)
    else:
        print(f"valid: {len(snap.skills)} skill(s), ok={str(ok).lower()}")
        for warning in snap.warnings:
            print(f"警告：{warning}")
        if not ok and not snap.warnings:
            print("发现不完整：某个 provider 或目录未能完整读取")
    return 0 if ok else 1


def _skill_summary(skill) -> dict:
    return {
        "name": skill.name,
        "description": skill.description,
        "source": skill.source,
        "provider": skill.provider,
        "path": str(skill.path) if skill.path else "",
        "model_invocable": skill.model_invocable,
        "user_invocable": skill.user_invocable,
        "revision": skill.revision,
    }


def _print_show(registry: SkillRegistry, name: str, *, as_json: bool) -> int:
    skill = registry.get(name)
    if skill is None:
        similar = registry.suggest(name)
        if as_json:
            _print_json({"ok": False, "name": name, "similar": similar})
        else:
            print(f"找不到技能：{name}")
            if similar:
                print(f"相近候选：{', '.join(similar)}")
        return 1
    rendered = render_skill_content(skill)
    if as_json:
        _print_json({
            "ok": True,
            "skill": _skill_summary(skill),
            "when_to_use": skill.when_to_use,
            "content": skill.content,
            "rendered": rendered,
        })
        return 0
    meta = _skill_summary(skill)
    print(f"name: {skill.name}")
    for key in ("description", "when_to_use", "source", "provider", "path",
                "model_invocable", "user_invocable", "revision"):
        value = meta.get(key)
        if value not in ("", None):
            print(f"{key}: {value}")
    print("\n" + skill.content)
    return 0


def main(argv: list[str] | None = None, *, policy: Policy | None = None) -> int:
    options = build_parser().parse_args(argv)
    try:
        effective_policy = policy or _policy_from_args(options)
    except ValueError as exc:
        print(f"策略构造失败：{exc}")
        return 2
    registry = SkillRegistry(effective_policy)
    as_json = bool(getattr(options, "json", False))
    command = options.command
    if command == "list":
        return _print_list(registry, as_json=as_json)
    if command == "catalog":
        _print_json(registry.snapshot(effective_policy).catalog)
        return 0
    if command == "validate":
        return _print_validate(registry, as_json=as_json)
    if command == "sources":
        return _print_sources(registry, as_json=as_json)
    if command == "show":
        return _print_show(registry, options.name, as_json=as_json)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
