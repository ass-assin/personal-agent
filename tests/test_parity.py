"""一致性测试（parity）：同一个问题同时问 fence 和内核，两边答案必须一样。

漂移（drift）是这套结构里最危险的 bug：

  - fence 比内核宽  → `read_file` 能读到 `run_shell` 看不见的东西 = 隔离被打穿
  - fence 比内核窄  → 模型发现"用 bash 反而能读"，工具权限形同虚设

所以每个探针都问两次：

    Policy.check_path(path, action)          文件工具会怎么判（纯 Python）
    sandbox.run_command("cat|touch path")       内核会怎么判（真跑一次 bwrap）

唯一的合法例外是 `deny_globs`（敏感文件名）——它只在 fence 层生效，
原因是"给每个 glob 做一次 --ro-bind /dev/null 覆盖"代价过高。这条
必须白纸黑字列出来，否则下次有人加规则时会以为它也会被内核强制。
"""

from __future__ import annotations

import shlex
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bwrap_agent.core.isolation import sandbox
from bwrap_agent.core.isolation.policy import DEFAULT_WORKDIR, PROJECT_ROOT, build_policy, canonical_path

FAILED: list[str] = []
TOTAL = 0

# fence 允许而内核拒绝 → 绝不允许出现
# fence 拒绝而内核允许 → 只允许出现在这里（并写明为什么）
KNOWN_STRICTER = {
    "work/.env": "deny_globs 只在 fence 层生效（bash 仍可 cat，已知取舍）",
    "~/.ssh/id_rsa": "deny_globs 敏感文件名只在 fence 层生效；家目录只读可见",
}


def check(name: str, cond: bool, detail: str = "") -> None:
    global TOTAL
    TOTAL += 1
    if cond:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name}  {detail}")
        FAILED.append(name)


def kernel_verdict(policy, action: str, target: Path) -> str:
    q = shlex.quote(str(target))
    if action == "read":
        cmd = f"( cat {q} >/dev/null 2>&1 ) && echo ALLOW || echo DENY"
    else:
        cmd = f"( : > {q} ) 2>/dev/null && echo ALLOW || echo DENY"
    out = sandbox.run_command(cmd, policy=policy, timeout=20).output.strip()
    return "ALLOW" if out.endswith("ALLOW") else "DENY"


def main() -> int:
    work = DEFAULT_WORKDIR
    work.mkdir(parents=True, exist_ok=True)
    home = canonical_path(Path.home())
    (work / ".env").write_text("PARITY=1\n")  # 只给 fence 层看的探针

    policy = build_policy("workspace-write")
    probes: list[tuple[str, Path, str]] = [
        ("read", Path("/etc/passwd"), "系统文件只读可读"),
        ("read", Path("/usr/bin/env"), "系统二进制可读"),
        ("read", PROJECT_ROOT / "bwrap_agent/core/isolation/sandbox.py", "项目源码只读可读"),
        ("read", PROJECT_ROOT / "README.md", "项目文档可读"),
        ("read", work / "a.txt", "work 里的文件可读"),
        ("read", home / ".bashrc", "家目录只读可见"),
        ("read", home / ".ssh/id_rsa", "私钥可读（fence 仍按敏感名拦）"),
        ("write", work / "parity.txt", "work 可写"),
        ("write", PROJECT_ROOT / "README.md", "项目源码不可写"),
        ("write", work / ".env", "敏感文件名（fence 更严）"),
        ("write", Path("/etc/passwd"), "系统文件不可写"),
        ("write", Path("/usr/local/parity"), "系统目录不可写"),
        ("write", Path("/tmp/parity.txt"), "沙箱 /tmp 可写（临时的）"),
        ("write", home / "parity.txt", "家目录不可写"),
    ]

    print(f"策略：{policy.describe()}\n")
    print(f"{'动作':6}{'fence':7}{'内核':7}路径")
    print("-" * 78)
    looser: list[str] = []
    stricter: list[str] = []
    for action, target, note in probes:
        d = policy.check_path(target, action)
        f = "ALLOW" if d is None else "DENY"
        k = kernel_verdict(policy, action, target)
        label = str(target).replace(str(PROJECT_ROOT), ".").replace(str(home), "~")
        if label.startswith("./work/"):
            label = "work/" + label[len("./work/"):]
        print(f"{action:6}{f:7}{k:7}{label}   ({note})")
        if f == "ALLOW" and k == "DENY":
            looser.append(label)
        if f == "DENY" and k == "ALLOW":
            stricter.append(label)

    print()
    check("没有『fence 放行、内核拒绝』的路径", not looser, str(looser))
    unexpected = [s for s in stricter if s not in KNOWN_STRICTER]
    check("『fence 更严』只出现在白名单里", not unexpected, str(unexpected))
    check("deny_globs 的已知取舍仍被记录", "work/.env" in stricter, str(stricter))

    print("\n[read-only 模式：两边都拒绝写入]")
    ro = build_policy("read-only")
    target = work / "ro_parity.txt"
    d = ro.check_path(target, "write")
    k = kernel_verdict(ro, "write", target)
    check("read-only 下 work 写入：fence 拒", d is not None, "允许")
    check("read-only 下 work 写入：内核拒", k == "DENY", k)
    check("read-only 下文件未产生", not target.exists())

    (work / ".env").unlink(missing_ok=True)
    (work / "parity.txt").unlink(missing_ok=True)

    print(f"\n{'=' * 60}")
    if FAILED:
        print(f"失败 {len(FAILED)}/{TOTAL}：{FAILED}")
        return 1
    print(f"全部通过（{TOTAL} 项断言，{len(probes)} 个探针）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
