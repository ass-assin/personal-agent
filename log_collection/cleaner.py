"""daisy 日志的精准投放与合并清洗。

清洗规则尽量与五指山 `LogCleanser` 保持一致：
  * 先按问题描述匹配 feature，只投放对应日志；匹配不到时只投放 daisy/api.log*；
  * api.log 按“最新一次 eventlet.wsgi.server 请求”找当前主节点，再结合 corosync
    记录找次新主节点，只合并当前主和次新主的 api 日志；
  * 描述中显式提到的节点也会被追加到 API 合并列表；
  * 其他日志类型在所有节点间合并；没有节点前缀的日志按原名复制。

本模块不修改 raw/，只读取 raw/ 并写 delivery/ 与 cleaned/。
"""

from __future__ import annotations

import os
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Iterator

from .feature_logs import LOG_TYPES, match_features, patterns_for_features
from .models import (
    CleanResult,
    LogCollectionCase,
    NodeInfo,
    ip_from_token,
    normalize_ip_token,
)
from .paths import extract_node_tokens

EXCLUDED_API_ENDPOINTS = {
    "/v2/global_config",
    "/v2/upgrade/check_thirdpkg_upgrade_result",
}
TIMESTAMP_PATTERN = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})")
TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S.%f"


def _iter_lines_reverse(path: Path, block_size: int = 1024 * 1024) -> Iterator[str]:
    """从文件末尾向前逐行读取，避免为大日志再引入第三方依赖。"""

    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        position = handle.tell()
        buffer = b""
        while position > 0:
            read_size = min(block_size, position)
            position -= read_size
            handle.seek(position)
            buffer = handle.read(read_size) + buffer
            parts = buffer.split(b"\n")
            buffer = parts[0]
            for raw_line in reversed(parts[1:]):
                yield raw_line.decode("utf-8", errors="replace")
        if buffer:
            yield buffer.decode("utf-8", errors="replace")


def _latest_eventlet_timestamp(path: Path) -> datetime | None:
    for line in _iter_lines_reverse(path):
        if "eventlet.wsgi.server" not in line:
            continue
        if any(endpoint in line for endpoint in EXCLUDED_API_ENDPOINTS):
            continue
        match = TIMESTAMP_PATTERN.search(line)
        if not match:
            return None
        try:
            return datetime.strptime(match.group(1), TIMESTAMP_FORMAT)
        except ValueError:
            return None
    return None


def _node_token(path: Path | str) -> str:
    tokens = extract_node_tokens(str(path))
    return tokens[0] if tokens else ""


def _timestamp_key(value: str) -> datetime:
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return datetime.min


def _count_file_lines(path: Path) -> int:
    if not path.exists():
        return 0
    count = 0
    last_byte = b""
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            count += chunk.count(b"\n")
            last_byte = chunk[-1:]
    if last_byte and last_byte != b"\n":
        count += 1
    return count


class LogCleaner:
    def __init__(self, case: LogCollectionCase, nodes: list[NodeInfo]):
        self.case = case
        self.nodes = nodes
        self.description = case.issue_info.search_text
        self.result = CleanResult()

    def clean(self, raw_dir: Path, delivery_dir: Path, cleaned_dir: Path) -> CleanResult:
        delivery_dir.mkdir(parents=True, exist_ok=True)
        cleaned_dir.mkdir(parents=True, exist_ok=True)
        matched = match_features(self.description)
        self.result.matched_names = [str(f.get("feature_name", "")) for f in matched]
        self.result.features = [str(f.get("description", "")) for f in matched]
        if matched:
            patterns = patterns_for_features(matched)
            self._deliver_by_patterns(raw_dir, delivery_dir, patterns)
        else:
            self.result.warnings.append(
                "未匹配到具体功能关键词，使用默认策略：只投放 daisylog/daisy/api.log*"
            )
            self._deliver_default(raw_dir, delivery_dir)
        self._rebuild_logs(delivery_dir, cleaned_dir)
        return self.result

    def _iter_raw_logs(self, raw_dir: Path) -> Iterator[Path]:
        if not raw_dir.exists():
            return
        for path in sorted(raw_dir.rglob("*.log")):
            if path.is_file():
                yield path

    def _deliver_file(self, source: Path, delivery_dir: Path) -> None:
        token = _node_token(source)
        log_type = re.sub(r"\.log.*", "", source.name)
        if "calla" in str(source).replace("\\", "/") and log_type == "api":
            log_type = "calla"
        new_name = f"{token}-{log_type}.log" if token else source.name
        destination = delivery_dir / new_name
        shutil.copy2(source, destination)
        if new_name not in self.result.delivered_files:
            self.result.delivered_files.append(new_name)

    def _deliver_by_patterns(
        self, raw_dir: Path, delivery_dir: Path, patterns: list[str]
    ) -> None:
        for source in self._iter_raw_logs(raw_dir):
            relative_path = str(source.relative_to(raw_dir)).replace("\\", "/")
            for pattern in patterns:
                if re.search(pattern, relative_path):
                    self._deliver_file(source, delivery_dir)
                    break

    def _deliver_default(self, raw_dir: Path, delivery_dir: Path) -> None:
        for source in self._iter_raw_logs(raw_dir):
            relative_path = str(source.relative_to(raw_dir)).replace("\\", "/")
            if "daisylog/daisy" not in relative_path:
                continue
            if not source.name.startswith("api.log"):
                continue
            self._deliver_file(source, delivery_dir)

    def _find_api_files(self, delivery_dir: Path) -> list[Path]:
        return sorted(
            path
            for path in delivery_dir.glob("*.log")
            if path.is_file() and path.name.endswith("-api.log")
        )

    def _get_master_token(self, api_files: list[Path]) -> str:
        latest_timestamp: datetime | None = None
        master_token = ""
        for api_file in api_files:
            token = _node_token(api_file)
            if not token:
                continue
            timestamp = _latest_eventlet_timestamp(api_file)
            if timestamp is None:
                continue
            if latest_timestamp is None or timestamp > latest_timestamp:
                latest_timestamp = timestamp
                master_token = token
        if not master_token:
            self.result.warnings.append("未能通过 api.log 确定当前主节点")
        return master_token

    def _select_api_files(
        self, api_files: list[Path], master_token: str
    ) -> list[Path]:
        master_tokens = [master_token] if master_token else []
        secondary_nodes = [
            node
            for node in self.nodes
            if node.is_master
            and normalize_ip_token(node.ip) != master_token
            and node.leave_master_timestamp
        ]
        if secondary_nodes:
            latest_node = max(
                secondary_nodes,
                key=lambda node: _timestamp_key(node.leave_master_timestamp),
            )
            secondary_token = normalize_ip_token(latest_node.ip)
            master_tokens.append(secondary_token)
            self.result.secondary_master = latest_node.ip
            self.result.warnings.append(
                f"发现切换主节点: {latest_node.ip}，"
                f"离开主节点时间: {latest_node.leave_master_timestamp}"
            )

        def matches_tokens(path: Path) -> bool:
            text = str(path)
            return any(token and token in text for token in master_tokens)

        selected = [path for path in api_files if matches_tokens(path)]
        if not selected:
            selected = list(api_files)
            if api_files:
                self.result.warnings.append(
                    "未找到目标主节点对应的 API 文件，使用所有节点的 API 文件"
                )

        description_tokens = [
            normalize_ip_token(token)
            for token in extract_node_tokens(self.description)
        ]
        collected_node_tokens = {
            normalize_ip_token(node.ip) for node in self.nodes if node.ip
        }
        for token in description_tokens:
            files = [path for path in api_files if token in str(path)]
            if files:
                for path in files:
                    if path not in selected:
                        selected.append(path)
            elif token in collected_node_tokens:
                self.result.warnings.append(
                    f"描述中提取到节点 {token}，但未找到对应 API 文件"
                )
        return selected

    def _merge_log_files(self, files: list[Path], output_path: Path) -> int:
        seen_lines: set[str] = set()
        line_count = 0
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("w", encoding="utf-8") as out:
            for file_path in files:
                try:
                    with file_path.open("r", encoding="utf-8", errors="ignore") as src:
                        for line in src:
                            if line not in seen_lines:
                                seen_lines.add(line)
                                out.write(line)
                                line_count += 1
                except OSError as exc:
                    self.result.errors.append(
                        {
                            "stage": "clean",
                            "target": str(file_path),
                            "message": f"读取日志失败: {exc}",
                        }
                    )
        return line_count

    def _record_cleaned(
        self,
        output_path: Path,
        source_files: list[Path],
        log_type: str,
        line_count: int | None = None,
    ) -> None:
        if line_count is None:
            line_count = _count_file_lines(output_path)
        self.result.cleaned_files.append(
            {
                "log_type": log_type,
                "path": str(output_path),
                "source_files": [path.name for path in source_files],
                "size_bytes": output_path.stat().st_size if output_path.exists() else 0,
                "line_count": line_count,
            }
        )

    def _rebuild_logs(self, delivery_dir: Path, cleaned_dir: Path) -> None:
        api_files = self._find_api_files(delivery_dir)
        if api_files:
            master_token = self._get_master_token(api_files)
            self.result.master_node = (
                ip_from_token(master_token) if master_token else ""
            )
            selected_api_files = self._select_api_files(api_files, master_token)
            daisy_api_path = cleaned_dir / "daisy_api.log"
            line_count = self._merge_log_files(selected_api_files, daisy_api_path)
            self._record_cleaned(
                daisy_api_path,
                selected_api_files,
                "daisy_api.log",
                line_count=line_count,
            )
        else:
            self.result.warnings.append("未发现 api.log，跳过 daisy_api.log 重建")

        delivery_files = sorted(
            path for path in delivery_dir.glob("*.log") if path.is_file()
        )
        for log_type in LOG_TYPES:
            matching = [
                path
                for path in delivery_files
                if path.name.endswith(f"-{log_type}")
            ]
            if not matching:
                continue
            output_path = cleaned_dir / log_type
            line_count = self._merge_log_files(matching, output_path)
            self._record_cleaned(output_path, matching, log_type, line_count=line_count)

        # 与五指山一致：没有节点前缀的日志不参与 API 合并，按原名保留。
        for path in delivery_files:
            if _node_token(path.name):
                continue
            destination = cleaned_dir / path.name
            if destination.exists():
                continue
            shutil.copy2(path, destination)
            self._record_cleaned(destination, [path], path.name)
