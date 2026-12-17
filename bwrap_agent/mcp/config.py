"""MCP 服务器配置（mcp.json）：只描述「怎么把服务器拉起来」。

配置文件长这样（只写要用的服务器）：

    {
      "servers": {
        "ssh": {
          "command": "/usr/python/bin/python3",
          "args": ["-m", "ssh_mcp"],
          "cwd": "/path/to/mcp",
          "env": {"SSH_MCP_LOG": "debug"}
        }
      }
    }

`enabled: false` 可以临时关掉一个服务器而不删配置。文件不存在就等于「没有
MCP」，agent 照常工作 —— 这是默认状态，不强制任何人装外部服务器。

`env` 的值支持 `${NAME}` 占位符：优先取同名环境变量；`${ICENTER_EMP_NO}`
在环境变量未设置时从 `~/.config/iCenter/electron/GlobalUserConfig.ini`
（`csNormal_UserID`）或 `~/.config/UDS/login.conf`（`account`）读取工号；
`${EDW_TOKEN}` 从 `~/.edw/config.json` 的
`environment_variables.coclaw_token` 读取（EDW 自己的登录缓存），
避免把个人工号和密钥写死在仓库里的 `mcp.json`。
"""

from __future__ import annotations

import configparser
import json
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from ..core.isolation.policy import PROJECT_ROOT

DEFAULT_CONFIG_PATH = PROJECT_ROOT / "mcp.json"

# env 值里的占位符：`${NAME}`（NAME 只允许大写字母、数字、下划线）
_PLACEHOLDER = re.compile(r"\$\{([A-Z][A-Z0-9_]*)\}")

# iCenter / UDS 里保存当前登录工号的本地配置文件（相对家目录）
_ICENTER_CONFIG = Path(".config/iCenter/electron/GlobalUserConfig.ini")
_UDS_CONFIG = Path(".config/UDS/login.conf")
# EDW 自己的登录缓存（environment_variables.coclaw_token）
_EDW_CONFIG = Path(".edw/config.json")

# 超时：握手/列工具要快；工具调用可能是一条慢命令，给足时间。
START_TIMEOUT = 30.0
CALL_TIMEOUT = 120.0
# 单次工具结果的字符上限（ssh 命令输出可能是几百 KB，不能整段塞回模型）

# 继承给服务器子进程的环境里去掉这些（对齐 DSH subprocess 的 scrubbedParentEnv）：
# 服务器不需要 agent 自己的模型凭据，而 KEY/PASSWORD/SECRET/TOKEN 恰是密钥命名习惯。
_SENSITIVE_ENV = re.compile(r"KEY|PASSWORD|SECRET|TOKEN", re.IGNORECASE)

# 本机 no_proxy 里有 `[::1]` 这种带方括号的 IPv6 写法，httpx 8.x 会把它当 proxy
# URL 解析并抛 InvalidURL（EDW 的 fastmcp 启动横幅就要联网查版本），整个服务器
# 直接起不来。清掉方括号项，其余照旧。
_BRACKETED = re.compile(r"[\[\]]")


@dataclass(frozen=True)
class ServerConfig:
    """一个 MCP 服务器的启动参数。"""

    name: str
    command: str
    args: tuple[str, ...] = ()
    cwd: str | None = None
    env: dict[str, str] = field(default_factory=dict)

    def child_env(self) -> dict[str, str]:
        """子进程环境：敏感变量清掉，再叠加配置里显式给的。"""
        env = {key: value for key, value in os.environ.items()
               if not _SENSITIVE_ENV.search(key) and not key.startswith("DSH_")}
        env.update(self.env)
        for key in ("no_proxy", "NO_PROXY"):
            if key in env:
                env[key] = _without_bracketed_hosts(env[key])
        return env

    def resolved_command(self) -> str | None:
        """命令存在就返回可执行路径；找不到返回 None（启动时再报错）。"""
        found = shutil.which(self.command)
        if found:
            return found
        path = Path(self.command).expanduser()
        return str(path) if path.is_file() else None


def _without_bracketed_hosts(value: str) -> str:
    """去掉 no_proxy 里 `[::1]` 这类带方括号的项（httpx 解析不了）。"""
    keep = [item for item in str(value).split(",") if not _BRACKETED.search(item)]
    return ",".join(keep).strip(",")


def load_servers(path: str | Path | None = None) -> dict[str, ServerConfig]:
    """读配置：文件不存在返回空字典，格式错误抛 ValueError（带位置）。"""
    config_path = Path(path).expanduser() if path else DEFAULT_CONFIG_PATH
    if not config_path.is_file():
        return {}
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{config_path}: 不是合法 JSON：{exc}") from exc
    servers = raw.get("servers") if isinstance(raw, dict) else None
    if not isinstance(servers, dict):
        raise ValueError(f'{config_path}: 顶层需要一个 "servers" 对象')
    return {name: _parse_server(config_path, name, entry)
            for name, entry in servers.items() if _is_enabled(entry)}


def _is_enabled(entry: object) -> bool:
    return not (isinstance(entry, dict) and entry.get("enabled") is False)


def _parse_server(path: Path, name: str, entry: object) -> ServerConfig:
    """单条配置 → ServerConfig；字段类型不对就当场说清楚是哪一条。"""
    if not isinstance(entry, dict):
        raise ValueError(f'{path}: servers.{name} 应该是一个对象')
    command = entry.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ValueError(f'{path}: servers.{name}.command 必须是非空字符串')
    return ServerConfig(
        name=name,
        command=command.strip(),
        args=_string_tuple(path, name, "args", entry.get("args")),
        cwd=_optional_string(path, name, "cwd", entry.get("cwd")),
        env=_string_map(path, name, entry.get("env")),
    )


def _string_tuple(path: Path, server: str, field_name: str, value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{path}: servers.{server}.{field_name} 应该是字符串数组")
    return tuple(value)


def _optional_string(path: Path, server: str, field_name: str, value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{path}: servers.{server}.{field_name} 应该是字符串")
    return str(Path(value).expanduser())


def _string_map(path: Path, server: str, value: object) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(isinstance(item, str) for item in value.values()):
        raise ValueError(f"{path}: servers.{server}.env 应该是字符串到字符串的对象")
    return {key: _expand_placeholders(path, server, key, item) for key, item in value.items()}


def read_icenter_emp_no(home: Path | None = None) -> str | None:
    """从 ~/.config 下的 iCenter / UDS 配置里读当前登录工号；读不到返回 None。"""
    base = Path(home) if home is not None else Path.home()
    for relative, section, option in (
        (_ICENTER_CONFIG, "Normal", "csNormal_UserID"),
        (_UDS_CONFIG, "General", "account"),
    ):
        candidate = base / relative
        if not candidate.is_file():
            continue
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read(candidate, encoding="utf-8")
        except (OSError, configparser.Error):
            continue
        value = parser.get(section, option, fallback="").strip()
        if value:
            return value
    return None


def read_edw_token(home: Path | None = None) -> str | None:
    """从 ~/.edw/config.json 的 environment_variables.coclaw_token 读 token。"""
    base = Path(home) if home is not None else Path.home()
    candidate = base / _EDW_CONFIG
    if not candidate.is_file():
        return None
    try:
        raw = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    variables = raw.get("environment_variables") if isinstance(raw, dict) else None
    if not isinstance(variables, dict):
        return None
    token = variables.get("coclaw_token")
    return str(token).strip() if isinstance(token, str) and token.strip() else None


def _expand_placeholders(path: Path, server: str, key: str, value: str) -> str:
    """展开 env 值里的 `${NAME}`；`ICENTER_EMP_NO` / `EDW_TOKEN` 回退到本地配置。"""
    def replace(match: re.Match) -> str:
        name = match.group(1)
        resolved = os.environ.get(name, "").strip()
        if not resolved and name == "ICENTER_EMP_NO":
            resolved = read_icenter_emp_no() or ""
        if not resolved and name == "EDW_TOKEN":
            resolved = read_edw_token() or ""
        if not resolved:
            raise ValueError(
                f'{path}: servers.{server}.env.{key} 的占位符 "${{{name}}}" 无法解析'
                "（环境变量未设置；ICENTER_EMP_NO 查 ~/.config/iCenter/electron/"
                "GlobalUserConfig.ini 与 ~/.config/UDS/login.conf，"
                "EDW_TOKEN 查 ~/.edw/config.json 的 environment_variables.coclaw_token）"
            )
        return resolved
    return _PLACEHOLDER.sub(replace, value)
