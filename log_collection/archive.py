"""安全解压日志归档。

不允许绝对路径、`..`、符号链接/硬链接，且限制解压规模，避免日志 tar 把文件写到
工作目录之外。SSH 下载的 tar 和 HTTP 下载的归档都走这里。
"""

from __future__ import annotations

import bz2
import gzip
import tarfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

MAX_MEMBERS = 200_000
MAX_TOTAL_BYTES = 4 * 1024 * 1024 * 1024
ARCHIVE_SUFFIXES = (
    ".tar.gz",
    ".tgz",
    ".tar.bz2",
    ".tbz2",
    ".tar",
    ".zip",
    ".gz",
    ".bz2",
)


class ArchiveError(Exception):
    pass


def archive_kind(path: Path) -> str | None:
    name = path.name.lower()
    if name.endswith(".tar.gz") or name.endswith(".tgz"):
        return "tar"
    if name.endswith(".tar.bz2") or name.endswith(".tbz2") or name.endswith(".tar"):
        return "tar"
    if name.endswith(".zip"):
        return "zip"
    if name.endswith(".gz"):
        return "gz"
    if name.endswith(".bz2"):
        return "bz2"
    return None


def _safe_target(root: Path, member_name: str) -> Path:
    name = PurePosixPath(member_name.replace("\\", "/"))
    if name.is_absolute() or ".." in name.parts:
        raise ArchiveError(f"归档成员路径不安全: {member_name!r}")
    target = (root / Path(*name.parts)).resolve()
    root_resolved = root.resolve()
    if target != root_resolved and root_resolved not in target.parents:
        raise ArchiveError(f"归档成员逃逸目标目录: {member_name!r}")
    return target


def safe_extract(archive: Path, dest: Path) -> list[Path]:
    """安全解压单个归档，返回新写出的文件。"""

    kind = archive_kind(archive)
    if kind is None:
        raise ArchiveError(f"不支持的归档类型: {archive.name}")
    dest.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    total_bytes = 0
    member_count = 0

    if kind == "tar":
        if not tarfile.is_tarfile(archive):
            raise ArchiveError(f"不是有效的 tar 归档: {archive.name}")
        with tarfile.open(archive, "r:*") as tar:
            for member in tar.getmembers():
                member_count += 1
                if member_count > MAX_MEMBERS:
                    raise ArchiveError("归档成员数超过限制")
                if member.issym() or member.islnk():
                    raise ArchiveError(f"归档包含链接，拒绝解压: {member.name!r}")
                if not (member.isfile() or member.isdir()):
                    continue
                target = _safe_target(dest, member.name)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                total_bytes += max(0, int(member.size))
                if total_bytes > MAX_TOTAL_BYTES:
                    raise ArchiveError("归档解压总大小超过限制")
                source = tar.extractfile(member)
                if source is None:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with source, target.open("wb") as out:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                written.append(target)
    elif kind == "zip":
        with zipfile.ZipFile(archive) as zf:
            for info in zf.infolist():
                member_count += 1
                if member_count > MAX_MEMBERS:
                    raise ArchiveError("归档成员数超过限制")
                mode = (info.external_attr >> 16) & 0o170000
                if mode == 0o120000:
                    raise ArchiveError(f"归档包含符号链接，拒绝解压: {info.filename!r}")
                target = _safe_target(dest, info.filename)
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                total_bytes += max(0, int(info.file_size))
                if total_bytes > MAX_TOTAL_BYTES:
                    raise ArchiveError("归档解压总大小超过限制")
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as source, target.open("wb") as out:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                written.append(target)
    else:
        suffix = ".gz" if kind == "gz" else ".bz2"
        output_name = archive.name[: -len(suffix)]
        if not output_name:
            raise ArchiveError(f"无法确定解压后的文件名: {archive.name}")
        target = _safe_target(dest, output_name)
        opener = gzip.open if kind == "gz" else bz2.open
        target.parent.mkdir(parents=True, exist_ok=True)
        with opener(archive, "rb") as source, target.open("wb") as out:
            while True:
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > MAX_TOTAL_BYTES:
                    raise ArchiveError("归档解压总大小超过限制")
                out.write(chunk)
        written.append(target)
    return written


def extract_archives_in_tree(root: Path) -> list[dict[str, Any]]:
    """递归解压目录中发现的归档，返回错误列表（不因单个归档失败中断）。"""

    errors: list[dict[str, Any]] = []
    processed: set[Path] = set()
    for _ in range(4):
        found = False
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path in processed:
                continue
            if archive_kind(path) is None:
                continue
            processed.add(path)
            found = True
            try:
                safe_extract(path, path.parent)
            except Exception as exc:  # noqa: BLE001 - 记录到 manifest
                errors.append(
                    {
                        "stage": "extract",
                        "target": str(path),
                        "message": str(exc),
                    }
                )
        if not found:
            break
    return errors
