"""沙箱内核层回归测试：不调 LLM，纯本地断言。用法：python3 -m tests.test_sandbox

只测「内核强制」的那一半（run_shell 的挂载、命名空间、超时、fail-closed）。
进程内 fence 的判定在 test_fence.py，两个面的十字比对在 test_parity.py。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bwrap_agent.core.isolation import sandbox
from bwrap_agent.core.isolation.policy import DEFAULT_WORKDIR, PROJECT_ROOT, build_policy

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


def main() -> int:
    policy = build_policy("workspace-write")
    print(f"策略：{policy.describe()}")

    print("\n[1] 基本执行")
    r = sandbox.run_command("echo hello-sandbox", policy=policy)
    check("echo 成功且退出码 0", r.ok and "hello-sandbox" in r.output, r.as_text())
    check("标记为已沙箱执行", r.sandboxed and not r.denied)

    print("\n[2] 工作目录 = 项目根（与文件工具的相对路径基准一致）")
    r = sandbox.run_command("pwd", policy=policy)
    check("cwd 是项目根", r.output.strip() == str(PROJECT_ROOT), r.output.strip())

    print("\n[3] 唯一可写目录 work/")
    r = sandbox.run_command("echo 沙箱可写 > work/probe.txt && cat work/probe.txt", policy=policy)
    check("work/ 内可写", r.ok and "沙箱可写" in r.output, r.as_text())
    check("文件确实落在宿主机 work/", (DEFAULT_WORKDIR / "probe.txt").is_file())

    print("\n[4] 项目源码只读可见（能读、不能改）")
    r = sandbox.run_command("head -1 bwrap_agent/core/isolation/sandbox.py", policy=policy)
    check("项目源码可读", "bubblewrap" in r.output, r.as_text())
    r = sandbox.run_command("echo x >> bwrap_agent/core/isolation/sandbox.py 2>&1 || echo read-only", policy=policy)
    check("项目源码不可写", "read-only" in r.output or "只读" in r.output, r.output.strip())

    print("\n[5] 家目录只读可见")
    r = sandbox.run_command('test -d "$HOME" && echo visible || echo hidden', policy=policy)
    check("家目录可见", "visible" in r.output, r.output.strip())
    r = sandbox.run_command('test -w "$HOME" && echo writable || echo readonly', policy=policy)
    check("家目录不可写", "readonly" in r.output, r.output.strip())

    print("\n[6] 系统目录只读")
    r = sandbox.run_command("touch /usr/local/x 2>&1 || echo denied", policy=policy)
    check("/usr 写入被拒", "denied" in r.output or "只读" in r.output, r.output.strip())
    r = sandbox.run_command("touch /etc/x 2>&1 || echo denied", policy=policy)
    check("/etc 写入被拒", "denied" in r.output or "只读" in r.output, r.output.strip())

    print("\n[7] 密钥不外泄")
    r = sandbox.run_command("env", policy=policy)
    leaked = [k for k in ("COMPLETION_API_KEY", "API_KEY", "DSH_") if k in r.output]
    check("环境里没有密钥变量", not leaked, f"泄漏={leaked}")

    print("\n[8] 沙箱内可用工具链")
    r = sandbox.run_command("python3 -c 'print(6*7)'", policy=policy)
    check("python3 可用", "42" in r.output, r.as_text())

    print("\n[9] 超时清理")
    r = sandbox.run_command("sleep 30", policy=policy, timeout=1)
    check("超时被标记", r.timed_out, r.as_text())
    check("1s 内返回", r.elapsed < 5, f"elapsed={r.elapsed:.2f}s")

    print("\n[10] fail-closed：没有 bwrap 就拒绝执行")
    original = sandbox.BWARP
    try:
        sandbox.BWARP = "/nonexistent/bwrap"
        r = sandbox.run_command("echo should-not-run", policy=policy)
    finally:
        sandbox.BWARP = original
    check("bwrap 缺失时 denied=True", r.denied and not r.sandboxed, r.output)
    check("bwrap 缺失时未执行命令", "should-not-run" not in r.output)

    print("\n[11] 网络命名空间可保留（--share-net 下可连回环）")
    import http.server
    import threading

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    try:
        probe = (f"python3 -c \"import urllib.request;"
                 f"o=urllib.request.build_opener(urllib.request.ProxyHandler({{}}));"
                 f"print(o.open('http://127.0.0.1:{port}/', timeout=5).status)\"")
        r = sandbox.run_command(probe, policy=policy, timeout=10)
    finally:
        srv.shutdown()
        srv.server_close()
    check("沙箱内网络可用（回环 HTTP 200）", "200" in r.output, r.as_text())

    print("\n[12] read-only 模式：内核拒绝一切写入")
    ro = build_policy("read-only")
    r = sandbox.run_command("echo x > work/ro.txt 2>&1 || echo read-only", policy=ro)
    check("read-only 下 work/ 不可写", "read-only" in r.output or "只读" in r.output, r.output.strip())
    # 回归：命令末尾接一条成功的命令时退出码是 0（`sh` 只回报最后一条），
    # 内核拒绝仍必须被认出 —— 否则模型拿不到升权提示，而且会被当成成功。
    r = sandbox.run_command("echo x > work/ro.txt; echo done", policy=ro)
    check("末尾命令成功也不掩掉内核拒绝", r.denied and r.denial == "kernel", r.as_text())
    check("内核拒绝时 ok=False（即使退出码 0）",
          r.exit_code == 0 and not r.ok, f"exit={r.exit_code} ok={r.ok}")
    check("拒绝文案里保留失败原因",
          "read-only file system" in r.output.lower() or "只读文件系统" in r.output,
          r.output.strip())
    r = sandbox.run_command("cat README.md | head -1", policy=ro)
    check("read-only 下仍可读", r.ok and r.output.strip() != "", r.as_text())

    print("\n[13] danger-full-access：显式裸跑（不走 bwrap）")
    full = build_policy("danger-full-access")
    r = sandbox.run_command("echo host-level", policy=full)
    check("裸跑结果标记 sandboxed=False", r.exit_code == 0 and not r.sandboxed, r.as_text())

    # 清理测试产生的文件
    for name in ("probe.txt",):
        (DEFAULT_WORKDIR / name).unlink(missing_ok=True)

    print(f"\n{'=' * 60}")
    if FAILED:
        print(f"失败 {len(FAILED)}/{TOTAL}：{FAILED}")
        return 1
    print(f"全部通过（{TOTAL} 项断言）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
