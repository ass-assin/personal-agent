"""本地技能根的 stat watcher 与 revision 计算。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from ..core.isolation.policy import Policy
from .constants import SKILL_FILE
from .models import SkillRoot


def _policy_cache_key(policy: Policy) -> tuple:
    return (policy.mode, policy.cwd, policy.ro_roots, policy.writable,
            policy.hidden, policy.deny_globs, policy.memory_dir)


def _stat_signature(path: Path) -> tuple:
    try:
        st = path.stat()
    except OSError as exc:
        return ("error", type(exc).__name__, str(exc))
    return ("file", st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns,
            st.st_ino)


def _watch_signature(root: SkillRoot, policy: Policy) -> tuple:
    """本地目录的轻量 stat watcher 签名，不读取技能正文。"""
    path = root.path
    if root.check_policy and policy.check_path(path, "read") is not None:
        return ("denied", str(path))
    try:
        if not path.is_dir():
            return ("missing", str(path))
    except OSError as exc:
        return ("error", str(path), type(exc).__name__, str(exc))
    try:
        entries = sorted(path.iterdir(), key=lambda p: p.name)
        root_stat = _stat_signature(path)
    except OSError as exc:
        return ("error", str(path), type(exc).__name__, str(exc))
    items: list[tuple] = []
    for entry in entries:
        if root.skip_system and entry.name == ".system":
            continue
        try:
            if entry.is_dir():
                candidate = entry / SKILL_FILE
            elif entry.is_file() and entry.suffix == ".md":
                candidate = entry
            else:
                continue
            items.append((entry.name, _stat_signature(entry),
                          _stat_signature(candidate)))
        except OSError as exc:
            items.append((entry.name, "error", type(exc).__name__, str(exc)))
    return ("dir", str(path), root_stat, tuple(items))


def _revision_from_signature(signature: tuple) -> str:
    return hashlib.sha256(
        json.dumps(signature, ensure_ascii=False, sort_keys=True,
                   default=str).encode("utf-8")
    ).hexdigest()
