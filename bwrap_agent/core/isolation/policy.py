"""沙箱策略 —— 唯一真相源。

这个模块只有一件事：把「哪些路径能读、哪些能写、哪些根本看不见」写成
一份数据，并让两个执行面都从它派生：

    Policy.check_path(path, "write")      → 进程内工具（read/write/edit/glob/grep）用
    Policy.bwrap_mount_args()              → bash 子进程的挂载参数（由内核强制）

为什么要一份而不是两份：
    内核能关住「agent 启动的子进程」，关不住 agent 自己手里的 open()。
    所以 read_file 这类工具只能在代码里判（fence）。两个面各写一份规则，
    迟早会给出互相矛盾的答案（drift）：
      - 安全方向：fence 放行了 bash 看不见的 ~/.ssh  → 隔离被静默打穿
      - 宽松方向：bash 能读、fence 说不能            → 模型改用 bash 绕过工具权限

    因此可写根、可读根、隐藏前缀都只在这里定义一次。DSH 的
    `dsh-sandbox/roots.ts` 与 `dsh-fs-sandbox/containment.ts` 是同一个思路。

判定顺序（顺序错了就是漏洞）：

    ① canonical_path() 先 follow symlink
    ② deny_globs 命中 → 拒
    ③ hidden：落在隐藏前缀里 → 拒（hidden 优先级高于普通只读可见根；
       只有位于该 hidden 内部的更窄 visible root 才可重新暴露）
    ④ write：不在 writable_roots 里 → 拒
    ⑤ 放行
"""

from __future__ import annotations

import fnmatch
import os
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterable, Literal

Mode = Literal["read-only", "workspace-write", "danger-full-access"]

MODES: tuple[Mode, ...] = ("read-only", "workspace-write", "danger-full-access")

# 源码所在目录：bwrap_agent/core/isolation/policy.py → 上三级（固定不变）
SOURCE_ROOT = Path(__file__).resolve().parents[3]


def _env_path(name: str, default: Path) -> Path:
    """读路径类环境变量；未设置时用默认值。返回绝对路径。"""
    raw = os.environ.get(name, "").strip()
    path = Path(raw).expanduser() if raw else default
    try:
        return path.resolve()
    except OSError:
        return path.absolute()


# 运行态项目根：默认就是源码根；评测/沙箱场景可用 AGENT_PROJECT_ROOT 指向临时工作区，
# 这样目录、日志、记忆与源码解耦，不需要复制整个仓库。
PROJECT_ROOT = _env_path("AGENT_PROJECT_ROOT", SOURCE_ROOT)

# 默认唯一可写目录与长期记忆目录（可用 AGENT_WORK_DIR / AGENT_MEMORY_DIR 覆盖）
DEFAULT_WORKDIR = _env_path("AGENT_WORK_DIR", PROJECT_ROOT / "work")
DEFAULT_MEMORY_DIR = _env_path("AGENT_MEMORY_DIR", PROJECT_ROOT / "memory")

# 即使落在允许的根里，也一律拒绝的文件名模式（读写都拒）。
# 这些是「凭据类」文件：agent 没有任何理由需要它们，一旦读到就会进日志/上下文。
DEFAULT_DENY_GLOBS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "*.kubeconfig",
    ".git-credentials",
)

# 模式 → 授予的工具权限位（第 1 层判定）。
# net 在所有模式都授予：搜索/抓取不碰本地文件，也不算「写」。
MODE_PERMISSIONS: dict[str, frozenset[str]] = {
    # 只读模式下 bash 仍然可用（它的写会被内核拦），所以 exec 保留。
    # mcp 不放进只读：远程工具不受本地 fence 约束，等价于「拿钥匙去别处执行」。
    "read-only": frozenset({"read", "exec", "net"}),
    "workspace-write": frozenset({"read", "write", "exec", "net", "mcp"}),
    "danger-full-access": frozenset({"read", "write", "exec", "net", "mcp"}),
}


# ---------------------------------------------------------------------------
# 判定结果
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Denial:
    """一次被拒的判定。reason 给日志/测试，detail 给模型看。"""

    reason: str
    detail: str
    subject: str

    def render(self, mode: str) -> str:
        """模型看到的形式：固定标记 + 解释 + 唯一下一步。"""
        return f"[sandbox: file access denied under {mode} mode]\n{self.detail}"


# ---------------------------------------------------------------------------
# 路径工具
# ---------------------------------------------------------------------------


def canonical_path(path: Path | str) -> Path:
    """解析成真实路径（follow symlink），失败时退化成绝对路径。

    必须 follow：`work/link -> ~/.ssh/id_rsa` 这种链接，宿主 open() 会跟进去，
    不解析就会绕过 root 判定。DSH 的 containment.ts 也是先 canonical_path 再比较。
    """
    try:
        return Path(path).expanduser().resolve()
    except (OSError, RuntimeError):
        return Path(path).expanduser().absolute()


def is_under(child: Path, root: Path) -> bool:
    """child 是 root 本身或其后代（两者都必须已 canonical_path）。"""
    if child == root:
        return True
    return child.is_relative_to(root)


def _matches_deny_glob(path: Path, globs: Iterable[str]) -> bool:
    name = path.name
    return any(fnmatch.fnmatch(name, pattern) for pattern in globs)


def _unique_paths(paths: Iterable[Path]) -> tuple[Path, ...]:
    seen: list[Path] = []
    for p in paths:
        if p not in seen:
            seen.append(p)
    return tuple(seen)


# ---------------------------------------------------------------------------
# 策略
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Policy:
    """一次执行的文件策略。

    Attributes:
        mode: 三档模式。read-only 拒绝一切写入；workspace-write 允许
            writable 下的写入；danger-full-access 完全不限制。
        writable: 可写根（默认只有 work/）。工具和 bash 共用这一份。
        ro_roots: 额外只读可见的根，默认项目根 —— 默认策略下 agent 能读
            项目源码，但只有 work/ 能写。传空元组可让项目彻底不可见。
        hidden: 沙箱里被 tmpfs 掉的前缀（默认为空，家目录只读可见）。
            若显式设置隐藏前缀，bash 看不见的东西，工具也不许看得见。
        deny_globs: 即使落在允许的根里也拒绝读写的文件名模式。
        cwd: 命令的默认工作目录与相对路径基准。
        deadline: 本轮墙钟截止时刻（`time.monotonic()` 秒）；None 表示不限制。
            挂在这里是因为每个工具都拿得到 policy：shell 与 HTTP 超时都能据此
            压到剩余时间之内，而不必把预算对象一路透传下去。
    """

    mode: Mode = "workspace-write"
    writable: tuple[Path, ...] = (DEFAULT_WORKDIR,)
    ro_roots: tuple[Path, ...] = (PROJECT_ROOT,)
    hidden: tuple[Path, ...] = ()
    deny_globs: tuple[str, ...] = DEFAULT_DENY_GLOBS
    cwd: Path = PROJECT_ROOT
    deadline: float | None = None
    memory_dir: Path | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "cwd", canonical_path(self.cwd))
        object.__setattr__(self, "writable", _unique_paths(canonical_path(p) for p in self.writable))
        object.__setattr__(self, "ro_roots", _unique_paths(canonical_path(p) for p in self.ro_roots))
        object.__setattr__(self, "hidden", _unique_paths(canonical_path(p) for p in self.hidden))
        if self.memory_dir is not None:
            object.__setattr__(self, "memory_dir", canonical_path(self.memory_dir))

        if self.mode not in MODE_PERMISSIONS:
            raise ValueError(f"未知模式：{self.mode}")

        # cwd 必须在可见根下：否则 bwrap --chdir 会指向被 tmpfs 遮住的路径，
        # 整个沙箱直接启动失败（这类错误要在构造期就炸，而不是运行时）
        if not any(is_under(self.cwd, root) for root in self.visible_roots()):
            raise ValueError(f"cwd={self.cwd} 不在可见根 {self.visible_roots()} 之下")

        # 对齐 DSH roots.ts:additionalRoot —— 授权根必须是已存在的真实目录，
        # 且不接受符号链接形式（否则判定和挂载会看不同的路径）。
        for p in (*self.writable, *self.ro_roots):
            if not p.is_dir():
                raise ValueError(f"策略根不存在或不是目录：{p}")

    # -- 权限 ----------------------------------------------------------

    def permissions(self) -> frozenset[str]:
        """当前模式授予的工具权限位。"""
        return MODE_PERMISSIONS[self.mode]

    def time_left(self) -> float | None:
        """距离本轮墙钟预算用完还剩多少秒；`None` 表示不限制。"""
        if self.deadline is None:
            return None
        return max(0.0, self.deadline - time.monotonic())

    def writable_roots(self) -> tuple[Path, ...]:
        """本策略允许写入的根（含 /tmp，对齐 DSH roots.ts:writableRoots）。

        注意 read-only 与 danger-full-access 的语义由 check() 单独处理，
        这里返回的是「模式为 workspace-write 时的允许集」。
        """
        return _unique_paths((*self.writable, canonical_path("/tmp")))

    def visible_roots(self) -> tuple[Path, ...]:
        """沙箱里可见的根：可写根 ∪ 只读根。"""
        return _unique_paths((*self.ro_roots, *self.writable))

    def is_hidden(self, target: Path) -> bool:
        """判断 canonical target 是否被 hidden 遮住。

        可见根默认是项目根，不能因为它包含 hidden 就把 hidden 放出来；
        只有位于 hidden 内部、比 hidden 更窄的显式可见根才是重新暴露。
        """
        for h in self.hidden:
            if not is_under(target, h):
                continue
            if any(is_under(target, root)
                   and is_under(root, h)
                   and root != h
                   for root in self.visible_roots()):
                continue
            return True
        return False

    def with_mode(self, mode: Mode) -> "Policy":
        """升权/降权用的浅拷贝。"""
        return replace(self, mode=mode)

    # -- 判定 ----------------------------------------------------------

    def resolve_path(self, path: Path | str) -> Path:
        """把模型给的路径（可能相对）解析成 canonical_path 绝对路径。"""
        p = Path(path).expanduser()
        if not p.is_absolute():
            p = self.cwd / p
        return canonical_path(p)

    def memory_path(self) -> Path:
        """长期记忆文件路径：优先用显式 memory_dir，否则回退到 cwd/memory/MEMORY.md。"""
        if self.memory_dir is not None:
            return self.memory_dir / "MEMORY.md"
        return self.resolve_path("memory/MEMORY.md")

    def check_path(self, path: Path | str, action: Literal["read", "write"]) -> Denial | None:
        """核心判定。返回 None 表示放行。"""
        if self.mode == "danger-full-access":
            return None

        target = self.resolve_path(path)
        subject = f"{action} {target}"

        # ② 敏感文件：读写都拒
        if _matches_deny_glob(target, self.deny_globs):
            return Denial(
                "sensitive-file",
                f"路径 {target} 命中敏感文件规则（{', '.join(self.deny_globs)}），"
                f"即使是只读也不放行。请改用其他文件。",
                subject,
            )

        if self.is_hidden(target):
            return Denial(
                "hidden-path",
                f"路径 {target} 位于沙箱隐藏区（{', '.join(str(h) for h in self.hidden)}）。\n"
                f"bash 里也看不到它，所以工具同样不读写。可见范围："
                f"{', '.join(str(r) for r in self.visible_roots()) or '（无）'}",
                subject,
            )

        if action == "write":
            if self.mode == "read-only":
                return Denial(
                    "read-only-mode",
                    f"当前是 read-only 模式，任何写入都被拒绝（{target}）。\n"
                    f"只读任务无需写入；确需写入请用 workspace-write 模式重跑。",
                    subject,
                )
            if not any(is_under(target, root) for root in self.writable_roots()):
                return Denial(
                    "outside-writable",
                    f"路径 {target} 不在可写范围内。\n"
                    f"可写目录：{', '.join(str(r) for r in self.writable_roots())}",
                    subject,
                )
            return None

        return None

    # -- 挂载参数（bwrap 方言）---------------------------------------------

    def bwrap_mount_args(self) -> list[str]:
        """把策略翻译成 bwrap 挂载参数（不含命令部分）。

        顺序有讲究：先挂只读根和可写根，再 tmpfs 掉隐藏前缀；否则后挂的
        父根会重新暴露隐藏区。hidden 内部如果有更窄的显式可见根，再最后
        重新挂载，保留该根本身可见的语义。
        """
        if self.mode == "danger-full-access":
            return []
        args = ["--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
        for r in self.ro_roots:
            args += ["--ro-bind", str(r), str(r)]
        if self.mode == "workspace-write":
            for w in self.writable:
                args += ["--bind", str(w), str(w)]
        for h in self.hidden:
            if h.is_dir():
                args += ["--tmpfs", str(h)]
            elif h.exists():
                args += ["--ro-bind", "/dev/null", str(h)]
        for root in self.visible_roots():
            if not any(is_under(root, h) and root != h for h in self.hidden):
                continue
            if self.mode == "workspace-write" and root in self.writable:
                args += ["--bind", str(root), str(root)]
            else:
                args += ["--ro-bind", str(root), str(root)]
        args += ["--chdir", str(self.cwd)]
        return args

    def describe(self) -> str:
        """一句话描述，打印/写进系统提示词。"""
        visible = ", ".join(str(p) for p in self.visible_roots()) or "（无）"
        rw = (", ".join(str(p) for p in self.writable)
              if self.mode == "workspace-write" else "（无）")
        hidden = ", ".join(str(p) for p in self.hidden) or "（无）"
        return (f"mode={self.mode} | 可见={visible} | 可写={rw} | 隐藏={hidden}"
                f" | cwd={self.cwd}")


# ---------------------------------------------------------------------------
# 构造
# ---------------------------------------------------------------------------


def build_policy(
    mode: Mode,
    *,
    ro: Iterable[str] = (),
    rw: Iterable[str] = (),
    hidden: Iterable[str] = (),
    workdir: Path | str | None = None,
) -> Policy:
    """从命令行/环境变量构造策略。

    Args:
        mode: read-only / workspace-write / danger-full-access。
        ro: 额外只读可见的目录（如项目根 "."）。
        rw: 额外可写目录。
        hidden: 沙箱中不可见（tmpfs 遮住）的目录或文件。
        workdir: 可写的工作目录，默认 work/。
    """
    work = canonical_path(workdir or DEFAULT_WORKDIR)
    memory = canonical_path(DEFAULT_MEMORY_DIR)
    work.mkdir(parents=True, exist_ok=True)        # 新克隆的仓库没有 work/，必须主动建
    memory.mkdir(parents=True, exist_ok=True)      # 长期记忆的落点，必须存在才能挂
    writable = [work, memory, *(canonical_path(p) for p in rw)]
    return Policy(
        mode=mode,
        writable=tuple(writable),
        ro_roots=(canonical_path(PROJECT_ROOT), *(canonical_path(p) for p in ro)),
        hidden=tuple(canonical_path(p) for p in hidden),
        cwd=canonical_path(PROJECT_ROOT),
        memory_dir=memory,
    )


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[3]
    p = build_policy("workspace-write", ro=(str(root),))
    print(p.describe())
    print("bwrap:", " ".join(p.bwrap_mount_args()))
    probes = [
        (DEFAULT_WORKDIR / "a.txt", "write"),
        (PROJECT_ROOT / "bwrap_agent/core/isolation/sandbox.py", "write"),
        (PROJECT_ROOT / "bwrap_agent/core/isolation/sandbox.py", "read"),
        (Path.home() / ".ssh/id_rsa", "read"),
        (Path("/etc/passwd"), "read"),
    ]
    for path, action in probes:
        d = p.check_path(path, action)
        verdict = "允许" if d is None else f"拒绝({d.reason})"
        print(f"  {path}  {action:5s} -> {verdict}")
