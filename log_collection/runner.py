"""日志采集与清洗的总入口。"""

from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

from .archive import extract_archives_in_tree
from .cleaner import LogCleaner
from .http_source import HttpSource
from .models import (
    CleanResult,
    LogCollectionCase,
    LogCollectionError,
    SourceResult,
)
from .ssh_source import SSHSource


def _prepare_output_dir(case: LogCollectionCase) -> Path:
    output_dir = case.output_dir.expanduser().resolve()
    if output_dir.exists() and not output_dir.is_dir():
        raise LogCollectionError(f"output_dir 不是目录: {output_dir}")
    case_file_path = case.case_file.expanduser().resolve() if case.case_file else None
    existing_entries = []
    if output_dir.exists():
        for entry in output_dir.iterdir():
            try:
                is_case_file = case_file_path is not None and entry.resolve() == case_file_path
            except OSError:
                is_case_file = False
            if not is_case_file:
                existing_entries.append(entry)
    if existing_entries and not case.overwrite:
        raise LogCollectionError(
            f"输出目录非空: {output_dir}；设置 overwrite=true 或指定新的 output_dir"
        )
    output_dir.mkdir(parents=True, exist_ok=True)
    if case.overwrite:
        for name in ("raw", "delivery", "cleaned"):
            target = output_dir / name
            if target.exists():
                shutil.rmtree(target)
        (output_dir / "manifest.json").unlink(missing_ok=True)
    return output_dir


def _relative_paths(paths: list[str], base: Path) -> list[str]:
    relative: list[str] = []
    for raw in paths:
        path = Path(raw)
        try:
            relative.append(str(path.resolve().relative_to(base)))
        except ValueError:
            relative.append(str(path))
    return relative


def collect_and_clean(case: LogCollectionCase) -> dict[str, Any]:
    """下载日志并执行清洗，返回并落盘 manifest.json。"""

    if not isinstance(case, LogCollectionCase):
        raise LogCollectionError("collect_and_clean 需要 LogCollectionCase")
    output_dir = _prepare_output_dir(case)
    raw_dir = output_dir / "raw"
    delivery_dir = output_dir / "delivery"
    cleaned_dir = output_dir / "cleaned"
    for directory in (raw_dir, delivery_dir, cleaned_dir):
        directory.mkdir(parents=True, exist_ok=True)

    source_result = SourceResult()
    try:
        source = SSHSource(case) if case.env_type == "ssh" else HttpSource(case)
        source_result = source.collect(raw_dir)
    except Exception as exc:  # noqa: BLE001 - 失败写入 manifest
        source_result.errors.append(
            {"stage": "collect", "target": "", "message": str(exc)}
        )

    if case.env_type == "ssh":
        for error in extract_archives_in_tree(raw_dir):
            source_result.errors.append(
                {
                    "stage": str(error.get("stage", "extract")),
                    "target": str(error.get("target", "")),
                    "message": str(error.get("message", "")),
                }
            )

    clean_result = CleanResult()
    try:
        cleaner = LogCleaner(case, source_result.nodes)
        clean_result = cleaner.clean(raw_dir, delivery_dir, cleaned_dir)
    except Exception as exc:  # noqa: BLE001 - 失败写入 manifest
        clean_result.errors.append(
            {"stage": "clean", "target": str(output_dir), "message": str(exc)}
        )

    errors = source_result.errors + clean_result.errors
    warnings = source_result.warnings + clean_result.warnings
    if clean_result.cleaned_files and not errors:
        status = "success"
    elif clean_result.cleaned_files:
        status = "partial"
    elif errors:
        status = "failed"
    else:
        status = "empty"

    manifest: dict[str, Any] = {
        "issue_id": case.issue_id,
        "env_type": case.env_type,
        "status": status,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "issue_info": case.issue_info.to_dict(),
        "output_dir": str(output_dir),
        "raw_dir": str(raw_dir),
        "delivery_dir": str(delivery_dir),
        "cleaned_dir": str(cleaned_dir),
        "manifest_path": str(output_dir / "manifest.json"),
        "features": clean_result.features,
        "matched_names": clean_result.matched_names,
        "master_node": clean_result.master_node,
        "secondary_master": clean_result.secondary_master,
        "nodes": [node.to_dict() for node in source_result.nodes],
        "delivered_files": sorted(clean_result.delivered_files),
        "cleaned_files": clean_result.cleaned_files,
        "downloaded": _relative_paths(source_result.downloaded, output_dir),
        "warnings": warnings,
        "errors": errors,
    }
    manifest_path = output_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest
