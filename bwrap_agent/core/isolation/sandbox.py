"""bubblewrap 执行器 —— 把 Policy 翻译成内核挂载，跑一条 bash 命令。

它只做一件事：把「一条 bash 命令」放进 bwrap 沙箱里跑，并如实返回结果。

    宿主进程（agent.py）
        └── bwrap ── 只读根 + 只读家目录 + 独立 /tmp + 可写 work/ ── bash -c command

**挂载参数不在这里写，全部来自 policy.py**。这个文件只负责：
namespace 开关、生命周期、环境变量白名单、超时 killpg、输出截断。

为什么是 bwrap 而不是 docker / 容器：

- 本机内核 4.19，没有 Landlock（5.13+）；docker 需要 daemon，而 docker socket
  约等于 root 权限，用来关一个「只会跑 shell 的模型」代价太大；
- bwrap 走非特权 user namespace，单次启动 5~60ms，无需守护进程；
- 实测 bwrap 0.4.0 在这台机器可用，嵌套在 DSH 自己的 bwrap 沙箱里也能起来。

## 两种执行路径

| Policy.mode | 执行方式 | 谁在管 |
|-------------|---------|--------|
| read-only / workspace-write | bwrap 子进程 | 内核 mount namespace |
| danger-full-access | 宿主直接 Popen | 无人（显式选择的裸跑） |

## 版本注意事项

本机是 bubblewrap 0.4.0（2022），没有 `--clearenv` / `--perms` / `--size`，
所以环境变量在 Python 侧过滤、/tmp 大小不可控。升级到 0.6+ 后可以简化。
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass, replace
from pathlib import Path

from .policy import Policy, build_policy

# ---------------------------------------------------------------------------
# 可调参数
# ---------------------------------------------------------------------------

# 允许用环境变量换一个 bwrap 二进制（测「沙箱不可用」时也靠它）
BWARP = os.environ.get("BWARP", "bwrap")

DEFAULT_TIMEOUT = float(os.environ.get("SANDBOX_TIMEOUT", "20"))

# 输出上限：报错通常在最后，所以保头 + 保尾
MAX_OUTPUT_CHARS = 4000
_HEAD = 2800
_TAIL = 1000
# 内存里最多留多少原始输出（spill 会把它写盘）；再大就只保留前面这段
MAX_CAPTURE_CHARS = 8 * 1024 * 1024

# 内核拒绝的签名。宿主 `/` 是 rw、沙箱内 `/` 是 ro-bind，所以
# "read-only file system" 只可能来自我们自己的挂载 —— 这是误报率最低的一条。
# 可选隐藏 `$HOME` 时给的是 ENOENT（与「文件真不存在」不可区分），普通权限
# 问题给的是 EACCES（太泛），两者刻意不认，见 _classify_denial。
# 内核拒绝的签名（小写匹配）。两条：`LC_ALL=C` 定死英文，中文兜底是给
# 那些把 locale 改回去的调用方留的 —— 少认一条就等于模型看不到升权入口。
DENIAL_SIGNATURES = ("read-only file system", "只读文件系统")

# 环境变量白名单：只透传「跑命令确实需要」的，密钥类一律不传
_ENV_ALLOW = (
    "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ",
    "http_proxy", "https_proxy", "no_proxy", "ftp_proxy",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "FTP_PROXY",
)


# ---------------------------------------------------------------------------
# 结果
# ---------------------------------------------------------------------------


@dataclass
class CommandResult:
    """一次沙箱执行的结果。"""

    command: str
    exit_code: int | None
    output: str
    elapsed: float
    timed_out: bool = False
    denied: bool = False
    sandboxed: bool = True
    # denied 为真时说明「为什么被拒」：kernel = 沙箱内的内核拒绝（可升权），
    # unavailable = 沙箱本身不可用（fail-closed，升权也没用）
    denial: str | None = None
    # 未截断的原始输出（spill 用它把全文落盘）；为省钱只留前 MAX_CAPTURE 字符
    raw_output: str = ""

    @property
    def ok(self) -> bool:
        return (
            self.sandboxed
            and not self.denied
            and not self.timed_out
            and self.exit_code == 0
        )

    def as_text(self, *, full: bool = False) -> str:
        """给模型看的紧凑形式；`full=True` 用未截断的原始输出（spill 用）。

        失败时以 `错误：` 开头（对应 loop 的 `_is_failed_reply` / `_error_signature`）：
        没有这道标记，模型和主循环会把非零退出当成普通成功结果，`ok` 恒为 True，
        同类错误统计与重复检测都看不到。
        """
        if self.denied:
            return f"[沙箱拒绝] {self.output}"
        body = self.raw_output if full and self.raw_output else self.output
        if self.timed_out:
            return (
                f"错误：命令超时：{self.command}\n"
                f"超时  耗时={self.elapsed:.2f}s\n"
                f"{body or '(无输出)'}"
            )
        if self.exit_code != 0:
            return (
                f"错误：命令失败（退出码={self.exit_code}）：{self.command}\n"
                f"$ {self.command}\n"
                f"退出码={self.exit_code}  耗时={self.elapsed:.2f}s\n"
                f"{body or '(无输出)'}"
            )
        return (
            f"$ {self.command}\n"
            f"退出码={self.exit_code}  耗时={self.elapsed:.2f}s\n"
            f"{body or '(无输出)'}"
        )


@dataclass
class RunningCommand:
    """已启动但仍可能在运行的命令，供 run_shell 超时后交接给 JobRegistry。"""

    command: str
    proc: subprocess.Popen
    log_path: Path
    started_at: float
    sandboxed: bool = True


# ---------------------------------------------------------------------------
# 内部：环境、argv、可执行性
# ---------------------------------------------------------------------------


def _truncate_output(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    omitted = len(text) - _HEAD - _TAIL
    return (
        text[:_HEAD]
        + f"\n...（输出被截断，共 {len(text)} 字符，省略中间 {omitted} 字符）...\n"
        + text[-_TAIL:]
    )


def _filtered_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """子进程环境变量：白名单 + 固定的 HOME/TMPDIR；内部可追加可信变量。"""
    env = {k: os.environ[k] for k in _ENV_ALLOW if k in os.environ}
    env.setdefault("PATH", "/usr/python/bin:/usr/local/bin:/usr/bin:/bin")
    # 强制 C locale：内核/工具的报错文本必须稳定可匹配（拒绝判定靠它）。
    # 代价是 `ls` 之类的中文提示变英文 —— 比「换个系统就认不出拒绝」划算。
    env["LANG"] = "C"
    env["LC_ALL"] = "C"
    # HOME 指向真路径；在沙箱里只读可见
    env["HOME"] = os.environ.get("HOME") or str(Path.home())
    env["TMPDIR"] = "/tmp"
    for key, value in (extra_env or {}).items():
        if key and value is not None:
            env[str(key)] = str(value)
    return env


def _bash_argv(command: str) -> list[str]:
    """bash 启动参数：开启 pipefail，并把「下游 head 提前关管道」的 SIGPIPE 当成功。

    `pipefail` 解决 `cmd 2>&1 | head` 掩盖 cmd 非零退出的问题（退出码取管道里
    最后一个非零项，而不是只看 head）。但 `... | head -1` 会让上游收到 SIGPIPE
    返回 141，这在交互里是正常现象；直接按失败上报会让模型频繁误判，所以这里
    只把 141 归一为 0，其余非零照常冒出来。

    脚本放在 `-c` 里而不是改原命令的字符串拼接：把 command 放在前面单独执行，
    保留它的引号/换行/heredoc；后面的收尾只在命令正常返回时运行（`exit`/`exec`
    会直接带着原状态退出，不会吞掉）。
    """
    script = (
        f"{command}\n"
        '__bwrap_rc=$?\n'
        'if [ "$__bwrap_rc" -eq 141 ]; then __bwrap_rc=0; fi\n'
        'exit "$__bwrap_rc"'
    )
    return ["/bin/bash", "-o", "pipefail", "-c", script]


def build_bwrap_argv(policy: Policy, command: str, *, network: bool = True,
                     die_with_parent: bool = True) -> list[str]:
    """把 Policy + 命令拼成完整 bwrap argv（命令交给 bash -c，带 pipefail）。

    挂载部分（根只读、隐藏前缀、ro/rw 根、chdir）全部来自
    `policy.bwrap_mount_args()`，这里只追加命名空间与生命周期开关。
    """
    return [
        BWARP,
        *policy.bwrap_mount_args(),
        # 命名空间：user/ipc/uts/cgroup/pid 全隔离，网络按需保留
        "--unshare-all",
        *(["--share-net"] if network else []),
        # 生命周期：普通命令跟随父进程；后台 job 由 manifest + 显式清理管理，
        # 允许父进程崩溃后由下一个 session 的 JobRegistry 校验收养或清理。
        *(["--die-with-parent"] if die_with_parent else []),
        "--new-session",
        # 真正要跑的命令
        "--", *_bash_argv(command),
    ]


def bwrap_available() -> bool:
    return shutil.which(BWARP) is not None or Path(BWARP).exists()


# ---------------------------------------------------------------------------
# 对外：跑一条命令
# ---------------------------------------------------------------------------


def run_command(
    command: str,
    *,
    policy: Policy | None = None,
    workdir: Path | str | None = None,
    timeout: float | None = None,
    network: bool = True,
    extra_env: dict[str, str] | None = None,
) -> CommandResult:
    """在 bwrap 沙箱里执行一条 bash 命令。永不抛异常。

    Args:
        command: 完整的 shell 命令。
        policy: 文件策略（可写/可见/隐藏）。None 时按环境变量
            SANDBOX_RO / SANDBOX_RW 构造默认 workspace-write 策略。
        workdir: 覆盖策略里的 cwd（脚本里很少用）。
        timeout: 超时秒数，默认取 SANDBOX_TIMEOUT（20s）。
        network: 是否保留网络命名空间（默认保留，方便走内网代理）。

    Returns:
        CommandResult。沙箱不可用时返回 denied=True（fail-closed，绝不裸跑）。
    """
    policy = _resolve_policy(policy, workdir)
    timeout = DEFAULT_TIMEOUT if timeout is None else float(timeout)
    command = str(command).strip()
    if not command:
        return CommandResult(command, None, "命令为空", 0.0, denied=True)
    # danger-full-access：显式裸跑，不走 bwrap
    if policy.mode == "danger-full-access":
        return _run_without_sandbox(command, policy.cwd, timeout, extra_env)
    blocked = _check_before_spawn(command, policy)
    if blocked is not None:
        return blocked
    return _spawn_bwrap(command, policy, timeout, network, extra_env)


def _resolve_policy(policy: Policy | None, workdir: Path | str | None) -> Policy:
    """策略缺失时按 SANDBOX_RO/SANDBOX_RW 构造；workdir 覆盖 cwd。"""
    if policy is None:
        policy = build_policy(
            "workspace-write",
            ro=_paths_from_env("SANDBOX_RO"),
            rw=_paths_from_env("SANDBOX_RW"),
        )
    if workdir is None:
        return policy
    # 只替换 cwd，保留 deadline、memory_dir 等其他策略字段。
    return replace(policy, cwd=Path(workdir))


def _check_before_spawn(command: str, policy: Policy) -> CommandResult | None:
    """起进程前的硬前提：bwrap 在、工作目录建得出来。问题即返回拒绝结果。"""
    if not bwrap_available():
        return CommandResult(
            command,
            None,
            f"沙箱不可用：找不到 bubblewrap 可执行文件（{BWARP}）。\n"
            f"为避免在没有隔离的情况下执行命令，本次调用被拒绝（fail-closed）。\n"
            f"安装后重试，或显式设置 BWARP 指向可用二进制。",
            0.0,
            denied=True,
            sandboxed=False,
            denial="unavailable",
        )
    try:
        policy.cwd.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return CommandResult(command, None, f"工作目录不可用：{exc}", 0.0,
                      denied=True, sandboxed=False, denial="unavailable")
    return None


def _spawn_bwrap(
    command: str,
    policy: Policy,
    timeout: float,
    network: bool,
    extra_env: dict[str, str] | None = None,
) -> CommandResult:
    """在 bwrap 里起进程并收尾。"""
    start = time.monotonic()
    try:
        proc = subprocess.Popen(
            build_bwrap_argv(policy, command, network=network),
            cwd=str(policy.cwd),
            stdout=subprocess.PIPE,
            # 合并 stderr：保留「错误出现在哪一行之后」的时序信息
            stderr=subprocess.STDOUT,
            # 自成进程组，超时才可以用 killpg 一锅端
            start_new_session=True,
            env=_filtered_env(extra_env),
        )
    except (OSError, ValueError) as exc:
        return CommandResult(command, None, f"沙箱启动失败：{exc}",
                      time.monotonic() - start, denied=True)
    return _classify_denial(_wait_and_collect(proc, command, timeout, start), policy)


def _classify_denial(result: CommandResult, policy: Policy) -> CommandResult:
    """认出「内核拒绝了这次写」。

    只在「不是最宽模式、不是超时」时才判：danger-full-access 没有沙箱，不该
    出现沙箱拒绝；超时是另一类失败，混进来会让模型以为可以靠升权解决超时。

    **不看退出码**：`sh` 只看最后一条命令的退出码，`echo x > work/a; echo done`
    这种写法退出码是 0，但写确实失败了。曾经用「退出码非 0」当门槛，代价是
    拒绝被埋掉——模型看不到升权提示，`CommandResult.ok` 还是 True，agent 会
    把一次失败的写当成成功。宁可误判（命令自己打印了这句话又恰好成功）也
    不能漏判：漏判是静默丢数据，误判只是多问一次人。

    stderr 被合并进 stdout（保留时序），所以这里匹配的是合并后的文本。代价是
    一条自己打印这句话、又恰好非零退出的命令会被误判 —— 换来的是不必为了
    识别拒绝而拆开两条流（拆开就没有时序了）。
    """
    if result.timed_out:
        return result
    if policy.mode == "danger-full-access":
        return result
    lowered = result.output.lower()
    if any(signature in lowered for signature in DENIAL_SIGNATURES):
        result.denied = True
        result.denial = "kernel"
    return result


def _run_without_sandbox(
    command: str,
    workdir: Path,
    timeout: float,
    extra_env: dict[str, str] | None = None,
) -> CommandResult:
    """danger-full-access：宿主直接执行（无内核隔离）。"""
    start = time.monotonic()
    try:
        proc = subprocess.Popen(
            _bash_argv(command),
            cwd=str(workdir),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=_filtered_env(extra_env),
        )
    except (OSError, ValueError) as exc:
        return CommandResult(command, None, f"启动失败：{exc}", time.monotonic() - start, denied=True)
    result = _wait_and_collect(proc, command, timeout, start)
    result.sandboxed = False
    return result


def start_command(
    command: str,
    *,
    policy: Policy | None = None,
    workdir: Path | str | None = None,
    network: bool = True,
    log_path: Path | str,
    die_with_parent: bool = True,
    extra_env: dict[str, str] | None = None,
) -> RunningCommand | CommandResult:
    """启动命令并把输出直接写入日志文件；不等待、不杀进程。

    与 `run_command` 的区别是：超时处理交给调用方。`run_shell` 在超时后把
    返回的 `RunningCommand` 交接给 JobRegistry，因此需要从一开始就把 stdout
    重定向到文件，否则接管后原管道可能被写满而阻塞。

    默认保留 `--die-with-parent`：在超时晋升前如果 agent 崩溃，不能让尚未登记
    manifest 的命令成为孤儿。显式用 `job_start` 启动的后台任务则由
    `JobRegistry.start` 关闭该参数，以便跨进程恢复。
    """
    policy = _resolve_policy(policy, workdir)
    command = str(command).strip()
    if not command:
        return CommandResult(command, None, "命令为空", 0.0, denied=True)
    log_path = Path(log_path)
    if policy.mode != "danger-full-access":
        blocked = _check_before_spawn(command, policy)
        if blocked is not None:
            return blocked
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(log_path, "wb")
    except OSError as exc:
        return CommandResult(command, None, f"无法创建输出日志：{exc}", 0.0,
                             denied=True, sandboxed=False)
    started_at = time.monotonic()
    sandboxed = policy.mode != "danger-full-access"
    try:
        if sandboxed:
            argv = build_bwrap_argv(
                policy, command, network=network, die_with_parent=die_with_parent)
        else:
            argv = _bash_argv(command)
        proc = subprocess.Popen(
            argv,
            cwd=str(policy.cwd),
            stdout=handle,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            env=_filtered_env(extra_env),
        )
    except (OSError, ValueError) as exc:
        handle.close()
        try:
            log_path.unlink()
        except OSError:
            pass
        prefix = "沙箱启动失败" if sandboxed else "启动失败"
        return CommandResult(command, None, f"{prefix}：{exc}", 0.0, denied=True)
    handle.close()
    return RunningCommand(command=command, proc=proc, log_path=log_path,
                          started_at=started_at, sandboxed=sandboxed)


def wait_command(running: RunningCommand, *, timeout: float,
                 policy: Policy) -> CommandResult | None:
    """等待已启动命令；超时返回 None 且不杀进程，交由调用方转入后台。"""
    try:
        running.proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return None
    except BaseException:
        _kill_process_group(running.proc)
        raise
    elapsed = time.monotonic() - running.started_at
    try:
        text = running.log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    result = CommandResult(
        command=running.command,
        exit_code=running.proc.returncode,
        output=_truncate_output(text),
        elapsed=elapsed,
        raw_output=text[:MAX_CAPTURE_CHARS],
        sandboxed=running.sandboxed,
    )
    return _classify_denial(result, policy)


def stop_started_command(running: RunningCommand) -> None:
    """终止尚未交接的 RunningCommand，并等待其退出。"""
    _kill_process_group(running.proc)
    try:
        running.proc.wait(timeout=5)
    except (subprocess.TimeoutExpired, OSError):
        pass


def _wait_and_collect(proc: subprocess.Popen, command: str, timeout: float, start: float) -> CommandResult:
    """收尾：限时等待、超时 killpg、截断输出。

    中断（Ctrl+C）与超时一样必须先收尸：子进程是 `start_new_session=True` 起的，
    自成进程组，不会跟着 agent 的终端信号一起死。沙箱模式还有 bwrap 的
    `--die-with-parent` 兜底，`danger-full-access` 则没有任何兜底——不收尸就会
    留下继续跑的孤儿命令。
    """
    timed_out = False
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_group(proc)
        try:
            out, _ = proc.communicate(timeout=5)
        except (subprocess.TimeoutExpired, OSError):
            out = b""
    except BaseException:      # KeyboardInterrupt / 任何异常：先杀掉进程组再往外抛
        _kill_process_group(proc)
        raise

    elapsed = time.monotonic() - start
    text = (out or b"").decode("utf-8", errors="replace")
    raw = text[:MAX_CAPTURE_CHARS]
    return CommandResult(
        command=command,
        exit_code=proc.returncode,
        output=_truncate_output(text),
        elapsed=elapsed,
        timed_out=timed_out,
        raw_output=raw,
    )


def _kill_process_group(proc: subprocess.Popen) -> None:
    """杀掉 bwrap/命令所在的整个进程组；失败再退回 kill 单个进程。"""
    # bwrap 同时是沙箱内 PID 1，杀它会连带清理整个命名空间
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


def _paths_from_env(name: str) -> list[Path]:
    """从环境变量读冒号分隔的路径列表（支持 ~ 展开）。"""
    raw = os.environ.get(name, "")
    return [Path(p).expanduser().resolve() for p in raw.split(":") if p.strip()]


def describe_policy(policy: Policy | None = None) -> str:
    """一句话描述当前策略，方便打印/写进提示词。"""
    if policy is None:
        policy = build_policy("workspace-write", ro=_paths_from_env("SANDBOX_RO"))
    return f"bwrap: 超时 {DEFAULT_TIMEOUT:.0f}s / {policy.describe()}"


if __name__ == "__main__":
    import sys

    p = build_policy(
        os.environ.get("SANDBOX_MODE", "workspace-write"),
        ro=_paths_from_env("SANDBOX_RO"),
        rw=_paths_from_env("SANDBOX_RW"),
    )
    print(describe_policy(p))
    result = run(" ".join(sys.argv[1:]) or "pwd && ls -A", policy=p)
    print(result.as_text())
    raise SystemExit(0 if result.ok else 1)
