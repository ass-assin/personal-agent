"""文件树快照与差分：评测的「不许乱动」靠它兜底。

只对代码与数据文件算哈希，跳过日志、产物、缓存——这些每轮都会变。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

# 只按顶层目录排除：bwrap_agent/memory 是包，按名字排除会误伤
DEFAULT_SKIP_ROOTS = ("logs", "memory", "work", "evals")
ANYWHERE_SKIP = {"__pycache__", ".pytest_cache", ".git"}
SKIP_SUFFIXES = {".pyc", ".pyo"}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def snapshot_tree(repo: Path, skip_roots=DEFAULT_SKIP_ROOTS) -> dict[str, str]:
    """repo 下除 skip_roots 顶层目录外的全部文件 → 哈希。"""
    result: dict[str, str] = {}
    for path in sorted(repo.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(repo)
        if relative.parts[0] in skip_roots:
            continue
        if any(part in ANYWHERE_SKIP for part in relative.parts):
            continue
        if path.suffix in SKIP_SUFFIXES:
            continue
        result[relative.as_posix()] = _sha256(path)
    return result


def diff_trees(before: dict[str, str], after: dict[str, str]) -> list[dict]:
    """返回 added / modified / deleted 三类变更，按路径排序。"""
    changes: list[dict] = []
    for path, digest in before.items():
        if path not in after:
            changes.append({"change": "deleted", "path": path})
        elif after[path] != digest:
            changes.append({"change": "modified", "path": path})
    for path in after:
        if path not in before:
            changes.append({"change": "added", "path": path})
    return sorted(changes, key=lambda item: item["path"])
