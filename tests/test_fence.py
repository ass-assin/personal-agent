"""进程内 fence 回归测试：不调 LLM，纯本地断言。用法：python3 -m tests.test_fence

测的是 `Policy.check_path()` 和 `tools.run_tool()` —— 也就是 bash 之外、agent 自己的
open() 那一半。内核那一半在 test_sandbox.py，两边一致性在 test_parity.py。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bwrap_agent.core.isolation import escalation
from bwrap_agent.core import tools
from bwrap_agent.core.isolation.policy import DEFAULT_WORKDIR, PROJECT_ROOT, build_policy, canonical_path

FAILED: list[str] = []
TOTAL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global TOTAL
    TOTAL += 1
    if cond:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name}  {detail}")
        FAILED.append(name)


def denied(text: str) -> bool:
    return text.startswith("[sandbox: file access denied")


def main() -> int:
    work = DEFAULT_WORKDIR
    work.mkdir(parents=True, exist_ok=True)
    home = canonical_path(Path.home())
    policy = build_policy("workspace-write")
    print(f"策略：{policy.describe()}")

    print("\n[1] 模式 → 权限位")
    check("read-only 授予 read+exec+net",
          build_policy("read-only").permissions() == {"read", "exec", "net"})
    check("workspace-write 全授予", policy.permissions() == {"read", "write", "exec", "net", "mcp"})
    check("只读模式不给 mcp（远程执行不受本地 fence 约束）",
          "mcp" not in build_policy("read-only").permissions())

    print("\n[2] 可写根 = work/ + /tmp")
    roots = [str(r) for r in policy.writable_roots()]
    check("含 work/", str(work) in roots, roots)
    check("含 /tmp", "/tmp" in roots, roots)

    print("\n[3] 写入判定")
    check("work/ 内可写", policy.check_path(work / "ok.txt", "write") is None)
    check("项目源码不可写", policy.check_path(PROJECT_ROOT / "bwrap_agent/core/isolation/sandbox.py", "write") is not None)
    check("/etc 不可写", policy.check_path("/etc/passwd", "write") is not None)

    print("\n[4] 读取判定")
    check("项目源码可读", policy.check_path(PROJECT_ROOT / "bwrap_agent/core/isolation/sandbox.py", "read") is None)
    check("~/.bashrc 只读可见", policy.check_path(home / ".bashrc", "read") is None)
    d = policy.check_path(home / ".ssh/id_rsa", "read")
    check("~/.ssh 命中敏感文件规则", d is not None and d.reason == "sensitive-file",
          d.reason if d else "允许")

    print("\n[5] 软链按 canonical_path 判定（这是最容易漏的一条）")
    link = work / "_link_etc"
    link.unlink(missing_ok=True)
    link.symlink_to("/etc/passwd")
    d = policy.check_path(link, "write")
    check("work/ 里的软链不能写到 /etc", d is not None, d.reason if d else "允许")
    check("软链读 /etc 仍允许（指向只读系统文件）", policy.check_path(link, "read") is None)
    link.unlink(missing_ok=True)

    print("\n[6] read-only 模式拒绝一切写入")
    ro = build_policy("read-only")
    d = ro.check_path(work / "x.txt", "write")
    check("write 被拒且原因是 read-only", d is not None and d.reason == "read-only-mode",
          d.reason if d else "允许")
    check("read 仍放行", ro.check_path(PROJECT_ROOT / "bwrap_agent/core/isolation/policy.py", "read") is None)

    print("\n[7] danger-full-access 不判定、无挂载参数")
    full = build_policy("danger-full-access")
    check("*.env 也放行", full.check_path(work / ".env", "read") is None)
    check("bwrap_args 为空", full.bwrap_mount_args() == [], str(full.bwrap_mount_args()[:3]))

    print("\n[8] bwrap_args：家目录只读可见，ro 项目在 rw work 之前")
    args = policy.bwrap_mount_args()
    check("默认不隐藏家目录", args.count("--tmpfs") == 1, str(args))
    i_ro = args.index(str(PROJECT_ROOT))
    i_rw = args.index(str(work))
    check("ro 项目在 rw work 之前", i_ro < i_rw, f"{i_ro} < {i_rw}")
    check("read-only 不挂可写根", "--bind" not in ro.bwrap_mount_args())


    print("\n[9] write_file / read_file")
    (work / "_f1.txt").unlink(missing_ok=True)
    msg = tools.run_tool("write_file", {"path": "work/_f1.txt", "content": "hello"}, policy)
    check("work/ 写入成功", "已写入" in msg, msg)
    check("文件落盘", (work / "_f1.txt").is_file())
    msg = tools.run_tool("write_file", {"path": "README.md", "content": "x"}, policy)
    check("项目源码写入被拒", denied(msg), msg[:80])
    msg = tools.run_tool("read_file", {"path": "work/_f1.txt", "offset": 1, "limit": 5}, policy)
    check("read_file 带行号", "1\thello" in msg, msg[:80])
    msg = tools.run_tool("write_file", {"path": "work/_big.txt", "content": "x" * 1_100_000}, policy)
    check("超过 1MiB 被拒", "上限" in msg, msg[:80])

    print("\n[10] 敏感文件名（fence 比内核更严：bash 仍能 cat 它）")
    (work / ".env").write_text("SECRET=1\n")
    msg = tools.run_tool("read_file", {"path": "work/.env"}, policy)
    check("work/.env 被 fence 拒绝", denied(msg), msg[:80])
    (work / ".env").unlink(missing_ok=True)

    print("\n[11] edit_file 唯一命中")
    target = work / "_f2.txt"
    target.write_text("a\nb\na\n")
    msg = tools.run_tool("edit_file", {"path": "work/_f2.txt", "old_string": "a", "new_string": "X"}, policy)
    check("多处命中时报错", "出现 2 次" in msg, msg[:80])
    msg = tools.run_tool(
        "edit_file",
        {"path": "work/_f2.txt", "old_string": "a", "new_string": "X", "replace_all": True},
        policy,
    )
    check("replace_all 替换 2 处", "已替换 2 处" in msg, msg[:80])
    msg = tools.run_tool("edit_file", {"path": "work/_f2.txt", "old_string": "zzz", "new_string": "X"}, policy)
    check("找不到时明确报错", "找不到" in msg, msg[:80])

    print("\n[12] glob / grep")
    msg = tools.run_tool("glob", {"pattern": "*.py"}, policy)
    check("glob 找到项目 py 文件", "sandbox.py" in msg, msg[:120])
    msg = tools.run_tool("glob", {"pattern": "**/*.md"}, policy)
    check("** 模式可用", "README.md" in msg, msg[:120])
    msg = tools.run_tool("grep", {"pattern": "bubblewrap", "include": "*.py"}, policy)
    check("grep 命中 sandbox.py", "sandbox.py" in msg, msg[:120])
    msg = tools.run_tool("grep", {"pattern": "(", "include": "*.py"}, policy)
    check("非法正则报错不崩", "正则非法" in msg, msg[:80])

    print("\n[13] glob 不跟随软链目录")
    sub = work / "_sub"
    sub.mkdir(exist_ok=True)
    (sub / "inner.txt").write_text("x")
    link_dir = work / "_etc_link"
    link_dir.unlink(missing_ok=True)
    link_dir.symlink_to("/etc")
    msg = tools.run_tool("glob", {"pattern": "**/*"}, policy)
    check("软链目录未展开", "_etc_link/passwd" not in msg, msg[:200])

    print("\n[14] 权限位：未授予的工具拒绝执行")
    msg = tools.run_tool("write_file", {"path": "work/_x.txt", "content": "x"}, ro)
    check("read-only 下 write_file 被授予集拒绝", "未授予 write 权限" in msg, msg[:80])

    print("\n[15] 升权：只能往宽里走、理由要够长")
    check("read-only 可升到 workspace-write",
          escalation.resolve_target_mode("read-only", "workspace-write", "演示需要写一个临时文件") == "workspace-write")
    try:
        escalation.resolve_target_mode("workspace-write", "read-only", "降权不需要批准")
        ok = False
    except ValueError:
        ok = True
    check("往窄里走被拒", ok)
    try:
        escalation.resolve_target_mode("read-only", "workspace-write", "please")
        ok = False
    except ValueError:
        ok = True
    check("理由太短被拒", ok)

    print("\n[16] 升权：真人拒绝 → fail-closed；批准 → 只对本次生效")
    os.environ["AGENT_APPROVAL"] = "deny"
    try:
        (work / "_esc.txt").unlink(missing_ok=True)
        msg = tools.run_tool(
            "write_file",
            {
                "path": "work/_esc.txt",
                "content": "esc",
                "sandbox_permissions": "workspace-write",
                "justification": "演示需要写一个临时结果文件",
            },
            ro,
        )
        check("拒绝时返回 escalation denied", "escalation denied" in msg, msg[:80])
        check("拒绝时没写文件", not (work / "_esc.txt").exists())
    finally:
        os.environ.pop("AGENT_APPROVAL", None)

    os.environ["AGENT_APPROVAL"] = "allow"
    try:
        msg = tools.run_tool(
            "write_file",
            {
                "path": "work/_esc.txt",
                "content": "esc",
                "sandbox_permissions": "workspace-write",
                "justification": "演示需要写一个临时结果文件",
            },
            ro,
        )
        check("批准后写入成功", "已写入" in msg, msg[:80])
        check("文件确实落盘", (work / "_esc.txt").is_file())
        check("策略本身没有被改宽", ro.mode == "read-only")
    finally:
        os.environ.pop("AGENT_APPROVAL", None)

    print("\n[17] 参数不合法：先校验、不消耗人工批准")
    asked = []
    msg = tools.run_tool(
        "write_file",
        {"path": "work/_bad.txt", "sandbox_permissions": "workspace-write",
         "justification": "用户要求写入测试文件，这里故意少给 content"},
        ro,
        approve=lambda req: asked.append(req) or True,
    )
    check("缺 content 报参数不合法", "参数不合法" in msg and "必填" in msg, msg[:80])
    check("没有发起升权询问", asked == [], str(asked))

    print("\n[18] 升权提问：超时 / EOF 都不挂住、按拒绝处理")
    import time as _time
    r, w = os.pipe()
    stream = os.fdopen(r)
    t0 = _time.monotonic()
    ans = escalation._read_answer_line("? ", timeout=0.05, stream=stream)
    elapsed = _time.monotonic() - t0
    check("超时返回 None", ans is None, repr(ans))
    check("按超时时间返回", elapsed < 1.0, f"{elapsed:.2f}s")
    os.close(w)
    stream.close()

    r2, w2 = os.pipe()
    os.close(w2)  # 没有写端 → 读到 EOF
    s2 = os.fdopen(r2)
    ans = escalation._read_answer_line("? ", timeout=0.5, stream=s2)
    check("EOF 返回空串而不是挂住", ans == "", repr(ans))
    s2.close()

    # 清理
    for name in ("_f1.txt", "_f2.txt", "_esc.txt", "_big.txt", "_x.txt", "_bad.txt"):
        (work / name).unlink(missing_ok=True)
    for d in (work / "_sub", work / "_etc_link"):
        if d.is_symlink():
            d.unlink()
        elif d.is_dir():
            (d / "inner.txt").unlink(missing_ok=True)
            d.rmdir()

    print(f"\n{'=' * 60}")
    if FAILED:
        print(f"失败 {len(FAILED)}/{TOTAL}：{FAILED}")
        return 1
    print(f"全部通过（{TOTAL} 项断言）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
