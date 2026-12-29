"""通过 SSH 从控制节点采集 daisy 日志。

第一版聚焦确定性日志下载：
  * 读取 meta_data.json 发现 controller_ips，也允许输入直接给 controller_ips；
  * 并行连接各 controller，打包固定日志目录并 SFTP 下载；
  * 安全解压到 raw/<ip-token>/；单节点失败不影响其他节点；
  * 通过 corosync 日志识别“曾为主节点”的节点与离开主节点时间。

本版本不处理 daisyseed 节点，输入中有 daisyseed_ip 时会在 manifest 记 warning。
"""

from __future__ import annotations

import base64
import json
import os
import re
import shlex
import socket
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from .archive import safe_extract
from .models import (
    LogCollectionCase,
    LogCollectionError,
    NodeInfo,
    SSHEnvInfo,
    SourceResult,
    normalize_ip_token,
)

LOG_DIRECTORIES = [
    "/home/daisyData/daisylog/calla",
    "/home/daisyData/daisylog/daisy",
    "/home/daisyData/daisylog/horizon",
    "/var/log/daisy",
    "/paasdata/offline/daisy_upgrade/t2t/t2t-checker/check-result",
    "/paasdata/offline/daisy_upgrade/t2t/t2t-checker/t2t-checker.log",
    "/paasdata/op-log/pacemaker_cluster/keylog/corosync.log",
]
META_DATA_CONFIG_PATH = "/etc/paas/config.d/meta_data.json"
LOG_READY_PATH = "/home/daisyData/daisylog"


class SSHAuthenticationError(LogCollectionError):
    """SSH 登录或 su 提权认证失败；应停止重试，避免连续错误认证导致账号锁定。"""

_MASTER_INFO_COMMAND = r"""
pcs_dir=/var/log/pacemaker_cluster
[ -d "$pcs_dir" ] || pcs_dir=/paasdata/op-log/pacemaker_cluster
{
  /bin/cat "$pcs_dir/corosync.log" 2>/dev/null
  zcat "$pcs_dir"/corosync.log.*gz 2>/dev/null
} | grep Leave | grep daisy_mgnt_vip | tail -n 5 | while read -r line; do
  ts=$(echo "$line" | awk '{print $1" "$2" "$3}')
  unix_ts=$(date -d "$ts" +%s 2>/dev/null)
  formatted_ts=$(date -d "$ts" "+%Y-%m-%d %H:%M:%S" 2>/dev/null)
  if [ -n "$unix_ts" ] && [ -n "$formatted_ts" ]; then
    echo "$unix_ts|$formatted_ts"
  fi
done | sort -n | tail -n 1
""".strip()


class SSHConnection:
    """单台主机的 paramiko 连接。"""

    def __init__(self, env: SSHEnvInfo, host: str):
        self.env = env
        self.host = host
        self._client = None
        self._jump_client = None
        self._jump_sock = None
        self._root_auth_failed = False

    def _build_connection_kwargs(
        self,
        *,
        hostname: str,
        port: int,
        username: str,
        password: str | None,
    ) -> dict[str, Any]:
        """只使用显式提供的单一登录凭据，不启用 agent 或本机密钥猜测。"""

        auth_kwargs: dict[str, Any] = {
            "allow_agent": False,
            "look_for_keys": False,
        }
        if self.env.private_key_path:
            auth_kwargs["key_filename"] = self.env.private_key_path
            if self.env.private_key_password:
                auth_kwargs["passphrase"] = self.env.private_key_password
        elif password:
            auth_kwargs["password"] = password
        else:
            raise SSHAuthenticationError(
                "SSH 登录认证信息缺失：请显式提供登录密码 password 或 private_key_path；"
                "不会尝试 root_password、本机密钥或 SSH agent"
            )
        return {
            "hostname": hostname,
            "port": port,
            "username": username,
            "timeout": max(5, self.env.timeout),
            "banner_timeout": max(5, self.env.timeout),
            "auth_timeout": max(5, self.env.timeout),
            **auth_kwargs,
        }

    def _should_use_jump(self) -> bool:
        """默认 jump_ip=ip 时，连接入口节点本身不应再绕一次自身。"""

        jump_ip = (self.env.jump_ip or "").strip()
        if not jump_ip:
            return False
        if jump_ip != self.host or self.env.jump_port != self.env.port:
            return True
        jump_username = self.env.jump_username or self.env.username
        if jump_username != self.env.username:
            return True
        if not self.env.private_key_path:
            jump_password = self.env.jump_password or self.env.password
            if jump_password != self.env.password:
                return True
        return False

    def __enter__(self) -> "SSHConnection":
        try:
            import paramiko
        except ImportError as exc:  # pragma: no cover - 环境依赖错误
            raise LogCollectionError("SSH 采集需要 paramiko：pip install paramiko") from exc

        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            kwargs = self._build_connection_kwargs(
                hostname=self.host,
                port=self.env.port,
                username=self.env.username,
                password=self.env.password,
            )
            if self._should_use_jump():
                jump_ip = (self.env.jump_ip or "").strip()
                jump = paramiko.SSHClient()
                jump.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                self._jump_client = jump
                jump_kwargs = self._build_connection_kwargs(
                    hostname=jump_ip,
                    port=self.env.jump_port,
                    username=self.env.jump_username or self.env.username,
                    password=self.env.jump_password or self.env.password,
                )
                try:
                    jump.connect(**jump_kwargs)
                except paramiko.AuthenticationException as exc:
                    raise SSHAuthenticationError(
                        f"跳板机 {jump_ip} SSH 认证失败，已停止重试。请核对登录密码/私钥；"
                        "不要把 root_password 当作 SSH 登录密码，连续错误认证可能导致账号锁定。"
                    ) from exc
                transport = jump.get_transport()
                if transport is None:
                    raise LogCollectionError("跳板机连接未建立 transport")
                self._jump_sock = transport.open_channel(
                    "direct-tcpip",
                    (self.host, self.env.port),
                    ("127.0.0.1", 0),
                    timeout=max(5, self.env.timeout),
                )
                kwargs["sock"] = self._jump_sock
            self._client = client
            try:
                client.connect(**kwargs)
            except paramiko.AuthenticationException as exc:
                raise SSHAuthenticationError(
                    f"SSH 登录 {self.host} 认证失败，已停止重试。请核对登录密码/私钥；"
                    "不要把 root_password 当作 SSH 登录密码，连续错误认证可能导致账号锁定。"
                ) from exc
        except LogCollectionError:
            self.close()
            raise
        except Exception as exc:
            self.close()
            raise LogCollectionError(f"SSH 连接 {self.host} 失败: {exc}") from exc
        return self

    def close(self) -> None:
        for obj in (self._client, self._jump_sock, self._jump_client):
            if obj is None:
                continue
            try:
                obj.close()
            except Exception:
                pass
        self._client = None
        self._jump_sock = None
        self._jump_client = None

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    @property
    def client(self):
        if self._client is None:
            raise LogCollectionError("SSH 连接尚未建立")
        return self._client

    def run(
        self,
        command: str,
        *,
        timeout: int | None = None,
        check: bool = True,
        sudo: bool = False,
    ) -> tuple[int, str, str]:
        """执行远程命令。

        sudo=True 表示需要 root 权限；非 root 登录时通过交互式 `su -` 提权，
        `root_password` 是 root 账户密码，不再作为 sudo 密码使用。
        """
        timeout = timeout or self.env.timeout
        use_sudo = bool(
            sudo
            and self.env.use_sudo
            and self.env.username != "root"
        )
        if use_sudo:
            code, out, err = self._run_as_root(command, timeout)
        else:
            try:
                stdin, stdout, stderr = self.client.exec_command(command, timeout=timeout)
                out = stdout.read().decode("utf-8", errors="replace")
                err = stderr.read().decode("utf-8", errors="replace")
                code = stdout.channel.recv_exit_status()
            except socket.timeout as exc:
                raise LogCollectionError(f"SSH 命令超时 ({timeout}s)") from exc
            except Exception as exc:
                raise LogCollectionError(f"SSH 命令执行失败: {exc}") from exc
        if check and code != 0:
            detail = err.strip() or out.strip()
            raise LogCollectionError(
                f"SSH 命令失败 (exit={code}): {detail[:500]}"
            )
        return code, out, err

    @staticmethod
    def _read_until(channel, patterns: list[str], timeout: float) -> tuple[str, str]:
        """从交互式 channel 读取输出，直到匹配任一正则、超时或通道关闭。"""
        deadline = time.time() + max(timeout, 0.1)
        buffer = ""
        compiled = [re.compile(p) for p in patterns]
        while time.time() < deadline:
            if channel.closed:
                break
            if channel.recv_ready():
                data = channel.recv(65536)
                if not data:
                    break
                buffer += data.decode("utf-8", errors="replace")
                for pattern in compiled:
                    if pattern.search(buffer):
                        return buffer, pattern.pattern
            else:
                try:
                    if channel.exit_status_ready():
                        break
                except Exception:
                    break
                time.sleep(0.05)
        return buffer, ""

    def _run_as_root(self, command: str, timeout: int) -> tuple[int, str, str]:
        """通过 `su -` 切到 root 后执行命令。"""
        if self._root_auth_failed:
            raise SSHAuthenticationError(
                f"SSH 提权认证已失败，已停止重试（{self.host}）"
            )
        if not self.env.root_password:
            raise LogCollectionError(
                f"SSH 提权需要 root_password（su - 登录 {self.host}）"
            )
        deadline = time.time() + timeout
        channel = None
        try:
            channel = self.client.invoke_shell(width=4096, height=200)
            try:
                channel.resize_pty(width=4096, height=200)
            except Exception:
                pass
            channel.settimeout(max(float(timeout), 10.0))
            # 清掉登录 banner / 初始提示符。
            time.sleep(0.4)
            while channel.recv_ready():
                channel.recv(65536)

            channel.send("su -\n")
            remaining = deadline - time.time()
            if remaining <= 0:
                raise LogCollectionError(f"SSH 提权超时 ({timeout}s)")
            buf, matched = self._read_until(
                channel,
                [r"(?i)(?:password|密码)\s*[:：]\s*"],
                min(15.0, remaining),
            )
            if not matched:
                raise LogCollectionError(
                    f"等待 su 密码提示超时或失败: {buf[-300:]!r}"
                )

            channel.send(self.env.root_password + "\n")
            remaining = deadline - time.time()
            if remaining <= 0:
                raise LogCollectionError(f"SSH 提权超时 ({timeout}s)")
            auth_failure_pattern = (
                r"(?i)(?:authentication failure|incorrect password|su: |密码错误)"
            )
            password_prompt_pattern = r"(?i)(?:password|密码)\s*[:：]\s*"
            prompt_pattern = r"[#$]\s*\Z"
            buf, matched = self._read_until(
                channel,
                [auth_failure_pattern, password_prompt_pattern, prompt_pattern],
                min(20.0, remaining),
            )
            if matched in (auth_failure_pattern, password_prompt_pattern):
                self._root_auth_failed = True
                raise SSHAuthenticationError(
                    f"su 提权认证失败（{self.host}），已停止重试。"
                    "请确认 root_password 是 root 登录密码；不要反复尝试候选密码。"
                )
            if not matched:
                raise LogCollectionError(
                    f"su 切换到 root 失败或等待提示符超时: {buf[-500:]!r}"
                )

            marker_b = f"__BW_AGENT_B_{uuid.uuid4().hex[:12]}__"
            marker_e = f"__BW_AGENT_E_{uuid.uuid4().hex[:12]}__"
            payload = base64.b64encode(command.encode("utf-8")).decode("ascii")
            # 通过 base64 传递多行/含引号命令；标记单独成行，避免命令回显干扰。
            channel.send(
                f"echo {marker_b}; "
                f"printf %s {payload} | base64 -d | bash; "
                f"echo {marker_e}$?\n"
            )
            remaining = deadline - time.time()
            if remaining <= 0:
                raise LogCollectionError(f"SSH 命令超时 ({timeout}s)")
            end_pattern = (
                r"(?m)^\s*(?:" + re.escape(marker_e) + r"\s*(\d+)|logout)\s*$"
            )
            raw, matched = self._read_until(channel, [end_pattern], remaining)
            if not matched:
                raise LogCollectionError(
                    f"SSH root 命令超时或未取回结束标记 ({timeout}s): {raw[-300:]!r}"
                )

            end_match = re.search(end_pattern, raw)
            code = 1
            if end_match and end_match.group(1):
                code = int(end_match.group(1))
            end_pos = end_match.start() if end_match else len(raw)
            begin_pattern = r"(?m)^\s*" + re.escape(marker_b) + r"\s*$"
            begins = list(re.finditer(begin_pattern, raw[:end_pos]))
            if begins:
                body = raw[begins[-1].end():end_pos]
            else:
                pos = raw.rfind(marker_b, 0, end_pos)
                body = raw[pos + len(marker_b):end_pos] if pos >= 0 else raw[:end_pos]
            out = body.replace("\r\n", "\n").replace("\r", "").strip("\n")
            # 交互式 shell 中 stderr 与 stdout 合并在同一 PTY；失败时把输出作为错误详情返回。
            err = out if code != 0 else ""
            return code, out, err
        except LogCollectionError:
            raise
        except socket.timeout as exc:
            raise LogCollectionError(f"SSH 命令超时 ({timeout}s)") from exc
        except Exception as exc:
            raise LogCollectionError(f"SSH su 提权执行失败: {exc}") from exc
        finally:
            if channel is not None:
                try:
                    channel.close()
                except Exception:
                    pass

    def download(self, remote_path: str, local_path: Path, *, timeout: int | None = None) -> None:
        local_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self.client.open_sftp() as sftp:
                sftp.get(remote_path, str(local_path))
        except Exception as exc:
            raise LogCollectionError(f"SFTP 下载 {remote_path} 失败: {exc}") from exc


class SSHSource:
    def __init__(self, case: LogCollectionCase):
        if case.ssh_env_info is None:
            raise LogCollectionError("SSH case 缺少 ssh_env_info")
        self.case = case
        self.env = case.ssh_env_info

    def collect(self, raw_dir: Path) -> SourceResult:
        result = SourceResult()
        try:
            self.env.validate_authentication()
        except LogCollectionError as exc:
            result.errors.append(
                {"stage": "auth", "target": "", "message": str(exc)}
            )
            return result
        if self.env.daisyseed_ip:
            result.warnings.append(
                f"daisyseed 节点 {self.env.daisyseed_ip} 的日志采集当前版本暂未实现，已跳过"
            )
        raw_dir.mkdir(parents=True, exist_ok=True)
        try:
            controller_ips = self._discover_controller_ips(result)
        except SSHAuthenticationError as exc:
            result.errors.append(
                {
                    "stage": "auth",
                    "target": self.env.ip or "",
                    "message": str(exc),
                }
            )
            return result
        if not controller_ips:
            result.errors.append(
                {
                    "stage": "discover",
                    "target": "",
                    "message": "未能获取任何控制节点 IP",
                }
            )
            return result
        if not self._preflight_authentication(controller_ips, result):
            return result
        with ThreadPoolExecutor(max_workers=min(self.case.max_workers, len(controller_ips))) as pool:
            futures = {
                pool.submit(self._collect_node, ip, raw_dir): ip
                for ip in controller_ips
            }
            for future in as_completed(futures):
                ip = futures[future]
                try:
                    node, warnings, errors, downloaded = future.result()
                except Exception as exc:  # noqa: BLE001
                    result.errors.append(
                        {"stage": "collect", "target": ip, "message": str(exc)}
                    )
                    continue
                result.warnings.extend(warnings)
                result.errors.extend(errors)
                result.downloaded.extend(downloaded)
                if node is not None:
                    result.nodes.append(node)
        result.nodes.sort(key=lambda n: n.token)
        return result

    def _preflight_authentication(
        self, controller_ips: list[str], result: SourceResult
    ) -> bool:
        """在并发采集前验证一次登录和提权，认证失败立即停止，不批量重试。"""

        target = controller_ips[0] if controller_ips else self.env.ip
        try:
            with SSHConnection(self.env, target) as conn:
                conn.run(
                    "/bin/true",
                    timeout=min(max(self.env.timeout, 10), 60),
                    check=True,
                    sudo=True,
                )
        except SSHAuthenticationError as exc:
            result.errors.append(
                {"stage": "auth", "target": target, "message": str(exc)}
            )
            return False
        except LogCollectionError:
            # 预检查的网络失败不能阻止其他节点继续尝试；认证失败才全局中止。
            return True
        return True

    def _discover_controller_ips(self, result: SourceResult) -> list[str]:
        if self.env.controller_ips:
            return _dedupe(self.env.controller_ips)
        if not self.env.ip:
            return []
        output = ""
        try:
            with SSHConnection(self.env, self.env.ip) as conn:
                code, output, err = conn.run(
                    f"/bin/cat {shlex.quote(META_DATA_CONFIG_PATH)}",
                    timeout=60,
                    check=False,
                    sudo=False,
                )
                if code != 0:
                    code, output, err = conn.run(
                        f"/bin/cat {shlex.quote(META_DATA_CONFIG_PATH)}",
                        timeout=60,
                        check=False,
                        sudo=True,
                    )
                if code != 0:
                    raise LogCollectionError(err.strip()[:300] or "读取 meta_data.json 失败")
        except SSHAuthenticationError:
            raise
        except LogCollectionError as exc:
            result.warnings.append(
                f"读取 {self.env.ip} 的 meta_data.json 失败，回退到该节点: {exc}"
            )
            return [self.env.ip]
        try:
            meta = json.loads(output)
            basic = meta.get("basic", {})
            ips = basic.get("controller_ips") or []
            if isinstance(ips, str):
                ips = [ips]
            ips = [str(x).strip() for x in ips if str(x).strip()]
        except Exception as exc:  # noqa: BLE001
            result.warnings.append(
                f"解析 {self.env.ip} 的 meta_data.json 失败，回退到该节点: {exc}"
            )
            return [self.env.ip]
        if not ips:
            result.warnings.append(
                f"{self.env.ip} 的 meta_data.json 未提供 controller_ips，回退到该节点"
            )
            return [self.env.ip]
        return _dedupe(ips)

    def _collect_node(
        self, ip: str, raw_dir: Path
    ) -> tuple[NodeInfo | None, list[str], list[dict[str, str]], list[str]]:
        warnings: list[str] = []
        errors: list[dict[str, str]] = []
        downloaded: list[str] = []
        token = normalize_ip_token(ip)
        node_dir = raw_dir / token
        remote_tar = f"/tmp/bwrap-{token}-{normalize_ip_token(self.case.issue_id)}.tar.gz"
        local_tar: Path | None = None
        try:
            with SSHConnection(self.env, ip) as conn:
                remote_tar_created = False
                try:
                    code, _, err = conn.run(
                        f"test -d {shlex.quote(LOG_READY_PATH)}",
                        timeout=30,
                        check=False,
                        sudo=True,
                    )
                    if code != 0:
                        detail = err.strip()
                        if "sudo" in detail.lower() or "password" in detail.lower():
                            raise LogCollectionError(
                                f"检查日志目录权限失败: {detail[:300]}"
                            )
                        warnings.append(f"{ip}: 未发现 {LOG_READY_PATH}，跳过该节点")
                        return None, warnings, errors, downloaded

                    is_master, leave_time = self._master_info(ip, conn)
                    directories = self.env.log_directories or LOG_DIRECTORIES
                    quoted_dirs = " ".join(shlex.quote(d) for d in directories)
                    inner = (
                        f"rm -f {shlex.quote(remote_tar)}; "
                        f"tar -czf {shlex.quote(remote_tar)} --ignore-failed-read "
                        f"--warning=no-file-changed {quoted_dirs} >/dev/null 2>&1 || true; "
                        f"chmod 644 {shlex.quote(remote_tar)} 2>/dev/null || true; "
                        f"if [ -s {shlex.quote(remote_tar)} ]; then "
                        f"stat -c%s {shlex.quote(remote_tar)}; else echo MISSING; fi"
                    )
                    remote_tar_created = True
                    code, output, err = conn.run(
                        inner,
                        timeout=max(self.env.timeout, 120),
                        check=True,
                        sudo=True,
                    )
                    size_line = (
                        output.strip().splitlines()[-1].strip()
                        if output.strip()
                        else ""
                    )
                    if (
                        size_line == "MISSING"
                        or not size_line.isdigit()
                        or int(size_line) <= 0
                    ):
                        raise LogCollectionError(
                            f"远程打包未生成有效归档: {size_line or err.strip()[:200]}"
                        )

                    fd, temp_name = tempfile.mkstemp(
                        prefix=f"bwrap-{token}-", suffix=".tar.gz"
                    )
                    os.close(fd)
                    local_tar = Path(temp_name)
                    conn.download(
                        remote_tar, local_tar, timeout=max(self.env.timeout, 120)
                    )
                    node_dir.mkdir(parents=True, exist_ok=True)
                    safe_extract(local_tar, node_dir)
                    downloaded.append(str(node_dir))
                    return (
                        NodeInfo(
                            ip=ip,
                            token=token,
                            is_master=is_master,
                            leave_master_timestamp=leave_time,
                        ),
                        warnings,
                        errors,
                        downloaded,
                    )
                finally:
                    if remote_tar_created:
                        try:
                            conn.run(
                                f"rm -f {shlex.quote(remote_tar)}",
                                timeout=30,
                                check=False,
                                sudo=True,
                            )
                        except SSHAuthenticationError:
                            warnings.append(
                                f"{ip}: 清理远程临时包时认证失败，已停止重试"
                            )
                        except Exception as exc:  # noqa: BLE001
                            warnings.append(f"{ip}: 清理远程临时包失败: {exc}")
        except SSHAuthenticationError as exc:
            errors.append({"stage": "auth", "target": ip, "message": str(exc)})
            return None, warnings, errors, downloaded
        except Exception as exc:  # noqa: BLE001 - 单节点失败不影响其他节点
            errors.append({"stage": "collect", "target": ip, "message": str(exc)})
            return None, warnings, errors, downloaded
        finally:
            if local_tar is not None:
                try:
                    local_tar.unlink(missing_ok=True)
                except Exception:
                    pass

    def _master_info(self, ip: str, conn: SSHConnection) -> tuple[bool, str]:
        try:
            code, output, _ = conn.run(
                _MASTER_INFO_COMMAND,
                timeout=60,
                check=False,
                sudo=True,
            )
        except SSHAuthenticationError:
            raise
        except LogCollectionError:
            return False, ""
        if code != 0:
            return False, ""
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        if not lines:
            return False, ""
        last = lines[-1]
        if "|" not in last:
            return False, ""
        unix_ts, formatted = last.split("|", 1)
        if not unix_ts.strip().isdigit():
            return False, ""
        return True, formatted.strip()


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        key = str(value).strip()
        if key and key not in seen:
            seen.add(key)
            out.append(key)
    return out
