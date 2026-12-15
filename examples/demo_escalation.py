"""升权演示：read-only 模式下写文件 → 被拒 → 带 sandbox_permissions 重试 → 真人批准。

不调 LLM，只跑 tools.run_tool()，方便单独演示/测试升权链路：

    python3 examples/demo_escalation.py            # 非交互：预期拒绝（fail-closed）
    AGENT_APPROVAL=allow python3 examples/demo_escalation.py
    script -qec "python3 examples/demo_escalation.py" /dev/null   # 真 input() 交互

关键观察点：
  1. 第一次调用没有 sandbox_permissions → 直接返回拒绝文案，文件不存在；
  2. 第二次带 sandbox_permissions=workspace-write + justification → 弹窗询问；
  3. 批准后只对这一次放宽，`policy.mode` 仍然是 read-only。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bwrap_agent.core import tools
from bwrap_agent.core.policy import DEFAULT_WORKDIR, build_policy

for _stream in (sys.stdout, sys.stderr):
    try:  # 管道/抓取场景下行缓冲，否则批准后的输出会卡在缓冲区里
        _stream.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass

TARGET = DEFAULT_WORKDIR / "ro-demo.txt"


def attempt(policy, *, escalate: bool) -> str:
    args: dict = {"path": "work/ro-demo.txt", "content": "read-only 模式下写进来的内容\n"}
    if escalate:
        args["sandbox_permissions"] = "workspace-write"
        args["justification"] = "演示用：在只读模式里写一个临时结果文件，验证升权流程"
    return tools.run_tool("write_file", args, policy)


def main() -> int:
    TARGET.unlink(missing_ok=True)
    policy = build_policy("read-only")
    print(f"策略：{policy.describe()}\n")

    print("[1] 不带升权字段，直接写：")
    print(attempt(policy, escalate=False)[:300])
    print(f"    文件存在？{TARGET.exists()}\n")

    print("[2] 带 sandbox_permissions 重试：")
    msg = attempt(policy, escalate=True)
    print(msg[:300])
    print(f"    文件存在？{TARGET.exists()}")
    print(f"    策略仍是：{policy.mode}\n")

    if TARGET.exists():
        print(f"[3] 内容：{TARGET.read_text(encoding='utf-8').strip()}")
        TARGET.unlink(missing_ok=True)
        print("    （演示文件已清理）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
