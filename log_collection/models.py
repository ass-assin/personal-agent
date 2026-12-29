"""日志采集的输入/输出模型。

全部使用标准库 dataclass，避免给 bwrap-agent 核心增加依赖。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class LogCollectionError(Exception):
    """配置错误或采集过程无法继续时抛出。"""


def normalize_ip_token(value: str) -> str:
    """把 IP 规范成可安全用于目录/文件名、且便于在路径中匹配的 token。"""

    token = re.sub(r"[^0-9A-Za-z]+", "-", str(value).strip()).strip("-")
    return token or "unknown"


def ip_from_token(token: str) -> str:
    """IPv4 token 还原为点分格式；其他形式原样返回。"""

    parts = token.split("-")
    if len(parts) == 4 and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts):
        return ".".join(parts)
    return token


def _as_str(data: dict[str, Any], key: str, default: str = "") -> str:
    value = data.get(key, default)
    if value is None:
        return default
    return str(value)


def _as_int(data: dict[str, Any], key: str, default: int) -> int:
    value = data.get(key, default)
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise LogCollectionError(f"字段 {key} 必须是整数") from exc


@dataclass
class IssueInfo:
    tcf_scene: str = ""
    issue_involved_function: str = ""
    issue_description: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "IssueInfo":
        data = data or {}
        if not isinstance(data, dict):
            raise LogCollectionError("issue_info 必须是对象")
        return cls(
            tcf_scene=_as_str(data, "tcf_scene"),
            issue_involved_function=_as_str(data, "issue_involved_function"),
            issue_description=_as_str(data, "issue_description"),
        )

    @property
    def search_text(self) -> str:
        return "\n".join(
            part
            for part in (
                self.tcf_scene,
                self.issue_involved_function,
                self.issue_description,
            )
            if part
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "tcf_scene": self.tcf_scene,
            "issue_involved_function": self.issue_involved_function,
            "issue_description": self.issue_description,
        }


@dataclass
class SSHEnvInfo:
    ip: str = ""
    port: int = 22
    username: str = "ubuntu"
    password: str | None = None
    root_password: str | None = None
    private_key_path: str | None = None
    private_key_password: str | None = None
    jump_ip: str | None = None
    jump_port: int = 22
    jump_username: str | None = None
    jump_password: str | None = None
    controller_ips: list[str] = field(default_factory=list)
    log_directories: list[str] = field(default_factory=list)
    use_sudo: bool = True
    timeout: int = 120
    # 五指山输入中可能存在；当前版本只记录 warning，不静默丢弃。
    daisyseed_ip: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "SSHEnvInfo":
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise LogCollectionError("ssh_env_info 必须是对象")
        json_output = data.get("LogCollectSshJsonOutput")
        if isinstance(json_output, dict):
            merged = dict(data)
            merged.update(json_output)
            data = merged
        controller_ips = data.get("controller_ips") or []
        if isinstance(controller_ips, str):
            controller_ips = [controller_ips]
        if not isinstance(controller_ips, list):
            raise LogCollectionError("controller_ips 必须是列表")
        log_directories = data.get("log_directories") or []
        if isinstance(log_directories, str):
            log_directories = [log_directories]
        if not isinstance(log_directories, list):
            raise LogCollectionError("log_directories 必须是列表")
        ssh_ip = _as_str(data, "ip")
        jump_ip = _as_str(data, "jump_ip", "") or ssh_ip or None
        return cls(
            ip=ssh_ip,
            port=_as_int(data, "port", 22),
            username=_as_str(data, "username", "ubuntu") or "ubuntu",
            password=_as_str(data, "password", "") or None,
            root_password=_as_str(data, "root_password", "") or None,
            private_key_path=_as_str(data, "private_key_path", "") or None,
            private_key_password=_as_str(data, "private_key_password", "") or None,
            jump_ip=jump_ip,
            jump_port=_as_int(data, "jump_port", 22),
            jump_username=_as_str(data, "jump_username", "") or None,
            jump_password=_as_str(data, "jump_password", "") or None,
            controller_ips=[str(x).strip() for x in controller_ips if str(x).strip()],
            log_directories=[str(x).strip() for x in log_directories if str(x).strip()],
            use_sudo=bool(data.get("use_sudo", True)),
            timeout=_as_int(data, "timeout", 120),
            daisyseed_ip=_as_str(data, "daisyseed_ip", "") or None,
        )

    def validate_authentication(self) -> None:
        """校验 SSH 登录和 root 提权凭据是否显式提供。"""

        if not self.password and not self.private_key_path:
            raise LogCollectionError(
                "SSH 模式需要显式登录认证信息：请提供登录密码 password 或 private_key_path；"
                "不要把 root_password 当作登录密码，也不会自动尝试本机密钥或 SSH agent"
            )
        if self.use_sudo and self.username != "root" and not self.root_password:
            raise LogCollectionError(
                "SSH 模式默认需要 root 提权：请提供 root_password（su - 的 root 登录密码），"
                "或显式设置 use_sudo: false / username: root"
            )


@dataclass
class HTTPEnvInfo:
    url: str = ""
    username: str | None = None
    password: str | None = None
    timeout: int = 120
    verify_tls: bool = True
    max_depth: int = 8

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "HTTPEnvInfo":
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise LogCollectionError("ftp_env_info / http_env_info 必须是对象")
        return cls(
            url=_as_str(data, "ftp_address")
            or _as_str(data, "url")
            or _as_str(data, "address"),
            username=_as_str(data, "username", "") or None,
            password=_as_str(data, "password", "") or None,
            timeout=_as_int(data, "timeout", 120),
            verify_tls=bool(data.get("verify_tls", True)),
            max_depth=_as_int(data, "max_depth", 8),
        )


@dataclass
class LogCollectionCase:
    issue_id: str
    issue_info: IssueInfo
    env_type: str
    output_dir: Path
    ssh_env_info: SSHEnvInfo | None = None
    http_env_info: HTTPEnvInfo | None = None
    overwrite: bool = False
    max_workers: int = 4
    case_file: Path | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, base_dir: Path | None = None) -> "LogCollectionCase":
        if not isinstance(data, dict):
            raise LogCollectionError("case 文件顶层必须是对象")
        issue_id = _as_str(data, "issue_id").strip()
        if not issue_id:
            raise LogCollectionError("issue_id 不能为空")
        issue_info = IssueInfo.from_dict(data.get("issue_info"))
        if not issue_info.search_text.strip():
            raise LogCollectionError("issue_info 至少需要提供场景、功能或问题描述之一")
        env_type = _as_str(data, "env_type").strip().lower()
        if env_type in ("ftp", "http", "https", "web"):
            env_type = "http"
        elif env_type == "ssh":
            env_type = "ssh"
        else:
            raise LogCollectionError("env_type 只支持 ssh 或 ftp/http")
        ssh_info = None
        http_info = None
        if env_type == "ssh":
            ssh_info = SSHEnvInfo.from_dict(data.get("ssh_env_info"))
            if not ssh_info.ip and not ssh_info.controller_ips:
                raise LogCollectionError("SSH 模式需要 ssh_env_info.ip 或 controller_ips")
            ssh_info.validate_authentication()
        else:
            raw_http = data.get("ftp_env_info")
            if raw_http is None:
                raw_http = data.get("http_env_info")
            http_info = HTTPEnvInfo.from_dict(raw_http)
            if not http_info.url:
                raise LogCollectionError("HTTP/FTP 模式需要 ftp_env_info.ftp_address 或 url")
        output_raw = _as_str(data, "output_dir").strip()
        version_dir = _as_str(data, "version_dir").strip()
        if not output_raw:
            if version_dir:
                output_raw = str(Path(version_dir) / "work" / "faults" / issue_id)
            else:
                output_raw = str(Path("work") / "faults" / issue_id)
        output_path = Path(output_raw).expanduser()
        if not output_path.is_absolute() and base_dir is not None:
            output_path = base_dir / output_path
        max_workers = _as_int(data, "max_workers", 4)
        if max_workers < 1:
            raise LogCollectionError("max_workers 必须 >= 1")
        return cls(
            issue_id=issue_id,
            issue_info=issue_info,
            env_type=env_type,
            output_dir=output_path,
            ssh_env_info=ssh_info,
            http_env_info=http_info,
            overwrite=bool(data.get("overwrite", False)),
            max_workers=max_workers,
        )


@dataclass
class NodeInfo:
    ip: str
    token: str = ""
    is_master: bool = False
    leave_master_timestamp: str = ""

    def __post_init__(self) -> None:
        if not self.token:
            self.token = normalize_ip_token(self.ip)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ip": self.ip,
            "token": self.token,
            "is_master": self.is_master,
            "leave_master_timestamp": self.leave_master_timestamp,
        }


@dataclass
class SourceResult:
    nodes: list[NodeInfo] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    downloaded: list[str] = field(default_factory=list)


@dataclass
class CleanResult:
    features: list[str] = field(default_factory=list)
    matched_names: list[str] = field(default_factory=list)
    master_node: str = ""
    secondary_master: str = ""
    delivered_files: list[str] = field(default_factory=list)
    cleaned_files: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)
