"""日志采集结果的终端摘要。"""

from __future__ import annotations

import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def _relative_display(path: str, output_dir: str) -> str:
    if not path:
        return path
    try:
        return str(Path(path).resolve().relative_to(Path(output_dir).resolve()))
    except (OSError, ValueError):
        return path


def format_manifest_summary(manifest: Mapping[str, Any]) -> str:
    """把 manifest 转成 agent 可直接汇报的紧凑摘要。"""

    lines = [
        f"[logs] issue_id={manifest.get('issue_id', '')} "
        f"env_type={manifest.get('env_type', '')} "
        f"status={manifest.get('status', '')}",
        f"[logs] output_dir={manifest.get('output_dir', '')}",
        f"[logs] nodes={len(manifest.get('nodes', []))} "
        f"delivered={len(manifest.get('delivered_files', []))} "
        f"cleaned={len(manifest.get('cleaned_files', []))} "
        f"warnings={len(manifest.get('warnings', []))} "
        f"errors={len(manifest.get('errors', []))}",
    ]
    master = manifest.get("master_node")
    if master:
        lines.append(f"[logs] master_node={master}")
    matched = manifest.get("matched_names") or []
    features = manifest.get("features") or []
    if matched or features:
        lines.append(
            f"[logs] matched={','.join(str(item) for item in matched) or '-'} "
            f"features={','.join(str(item) for item in features) or '-'}"
        )
    output_dir = str(manifest.get("output_dir", ""))
    for item in manifest.get("cleaned_files", []):
        if not isinstance(item, Mapping):
            continue
        path = str(item.get("path", ""))
        detail = (
            f"[logs] cleaned: {_relative_display(path, output_dir)} "
            f"bytes={item.get('size_bytes', 0)}"
        )
        if "line_count" in item:
            detail += f" lines={item.get('line_count', 0)}"
        lines.append(detail)
    lines.append(f"[logs] manifest={manifest.get('manifest_path', '')}")
    return "\n".join(lines)


def print_manifest_summary(manifest: Mapping[str, Any]) -> None:
    """打印统一摘要；warning/error 走 stderr，保持 stdout 可解析。"""

    print(format_manifest_summary(manifest))
    for warning in manifest.get("warnings", []):
        print(f"[logs] warning: {warning}", file=sys.stderr)
    for error in manifest.get("errors", []):
        print(
            f"[logs] error: stage={error.get('stage', '')} "
            f"target={error.get('target') or ''} message={error.get('message', '')}",
            file=sys.stderr,
        )
