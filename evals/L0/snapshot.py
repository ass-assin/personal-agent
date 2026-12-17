"""L0 契约快照：模型实际能看到的字节，任何变化都必须是有意的。

抓七个区块，全部走生产代码路径，不手抄：
  system   系统提示（含策略段）——按策略矩阵各生成一份
  time     当前时间行（作为每轮末尾 user 消息注入，不进入 system 前缀）
  catalog  MCP 目录文本（注入位置与格式）
  tools    工具 schema 全量（名字、描述、参数、顺序）
  payload  llm 请求载荷的纯函数输出（temperature/max_tokens/tool_choice/消息形状）
  render   事件 → messages 的还原结果（用户消息、工具调用配对、中断占位等）
  policy   安全策略契约（拒绝 glob、模式权限、挂载参数、check_path 判定矩阵）

路径与时间必须归一化：否则换个目录、换个钟点就"全红"，快照退化成噪声。

    python3 -m evals.L0.snapshot --update    # 有意改动后重建，并 review diff
    python3 -m evals.L0.snapshot             # 校验，红了说明模型可见面变了
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bwrap_agent.core.isolation import policy
from bwrap_agent.core import tools
from bwrap_agent.llm import _build_payload
from bwrap_agent.mcp.catalog import render_catalog
from bwrap_agent.llm.prompts import system_message, time_line
from bwrap_agent.session import session as session_mod

ROOT = Path(__file__).resolve().parents[2]
SNAPSHOT = ROOT / "evals" / "L0" / "snapshot.json"
HOME = Path.home()
FIXED_NOW = datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=8)))

# 策略矩阵：默认策略、只读、放开 rw。三份合起来覆盖
# describe() 里会进提示词的模式分支。
POLICIES = [
    ("write-default", "workspace-write", {}),
    ("read-only", "read-only", {}),
    ("write-rw-root", "workspace-write", {"rw": ["."]}),
]

CATALOG_SERVERS = {
    "ssh": [
        {"name": "ssh_execute", "description": "在远程服务器上执行命令。需要时使用。",
         "inputSchema": {"type": "object", "required": ["host", "command"],
                         "properties": {"host": {"type": "string"},
                                        "command": {"type": "string"},
                                        "timeout": {"type": "integer"}}}},
        {"name": "ssh_test_connection", "description": "测试 SSH 连接是否可用。",
         "inputSchema": {"type": "object", "required": ["host"],
                         "properties": {"host": {"type": "string"}}}},
    ]
}


def normalize(text: str) -> str:
    """把机器相关的绝对路径换成占位符。顺序要紧：先 ROOT 再 HOME。"""
    return text.replace(str(ROOT), "<ROOT>").replace(str(HOME), "<HOME>")


def _norm_obj(obj):
    """递归归一化所有字符串；dict 的键顺序不影响语义，由 sort_keys 统一。"""
    if isinstance(obj, str):
        return normalize(obj)
    if isinstance(obj, list):
        return [_norm_obj(item) for item in obj]
    if isinstance(obj, dict):
        return {key: _norm_obj(value) for key, value in obj.items()}
    return obj


def policy_contract() -> dict:
    """安全策略契约：策略/挂载参数/路径判定悄悄放宽时，L0 必须变红。

    只走生产代码的 policy.build_policy / check_path / bwrap_mount_args，
    路径经 normalize 归一化，不写死机器绝对路径。
    """
    root = policy.PROJECT_ROOT
    home = Path.home()
    probes = [
        ("read-work", root / "work" / "a.md", "read"),
        ("write-work", root / "work" / "a.md", "write"),
        ("read-project-top", root / "README.md", "read"),
        ("write-project-top", root / "README.md", "write"),
        ("read-dotenv", root / "work" / ".env", "read"),
        ("read-private-key", root / "work" / "id_rsa", "read"),
        ("read-home-ssh", home / ".ssh" / "id_rsa", "read"),
        ("write-etc", Path("/etc/bwrap-eval"), "write"),
    ]
    modes: dict[str, dict] = {}
    for mode in policy.MODES:
        pol = policy.build_policy(mode)
        decisions = {}
        for name, path, action in probes:
            denial = pol.check_path(path, action)
            decisions[name] = {
                "action": action,
                "allow": denial is None,
                "reason": denial.reason if denial else None,
            }
        modes[mode] = {
            "describe": pol.describe(),
            "mount_args": pol.bwrap_mount_args(),
            "permissions": sorted(pol.permissions()),
            "decisions": decisions,
        }
    return {
        "deny_globs": list(policy.DEFAULT_DENY_GLOBS),
        "mode_permissions": {mode: sorted(policy.MODE_PERMISSIONS[mode])
                             for mode in policy.MODES},
        "modes": modes,
    }


def sample_messages() -> list[dict]:
    """用真实 Session API 造一轮对话，再 render 回来。"""
    sess = session_mod.Session(None)
    sess.turn_start("评测样例：找出 README 里的 TODO", mode="workspace-write", max_steps=5)
    sess.step_start(1, n_messages=1)
    sess.assistant({
        "role": "assistant",
        "content": "先搜一下。",
        "tool_calls": [{"id": "call_1", "type": "function",
                        "function": {"name": "grep",
                                     "arguments": "{\"pattern\": \"TODO\"}"}}],
    }, step=1)
    sess.tool_call("call_1", "grep", step=1, subject="work", args_chars=22)
    sess.tool_result("call_1", "grep", "work/README.md:3: TODO", step=1)
    sess.step_end(1, tool_calls=1, tool_results=1)
    sess.step_start(2)
    sess.assistant({"role": "assistant", "content": "README 第 3 行有一个 TODO。"}, step=2)
    sess.step_end(2)
    sess.turn_end("completed", steps=2, elapsed_s=0.5)
    return session_mod.render(sess.events)


def build() -> dict:
    system: dict[str, str] = {}
    for name, mode, extra in POLICIES:
        pol = policy.build_policy(mode, **extra)
        plain = system_message(pol, "")
        system[name] = normalize(str(plain.get("content") or ""))
        if name == "write-default":
            with_catalog = system_message(pol, render_catalog(CATALOG_SERVERS, set()))
            system["write-default+catalog"] = normalize(str(with_catalog.get("content") or ""))

    payload = _build_payload(
        "eval-model",
        [{"role": "user", "content": "ping"}],
        tools.TOOL_SPECS,
    )
    return _norm_obj({
        "system": system,
        "time": normalize(time_line(FIXED_NOW)),
        "catalog": render_catalog(CATALOG_SERVERS, set()),
        "tools": tools.TOOL_SPECS,
        "payload": payload,
        "render": sample_messages(),
        "policy": policy_contract(),
    })


def canonical(snapshot: dict) -> str:
    return json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True)


def sections(snapshot: dict) -> dict[str, str]:
    """按区块出哈希：红了先看是哪一块，再读 diff。"""
    return {key: hashlib.sha256(canonical(value).encode()).hexdigest()[:12]
            for key, value in snapshot.items()}


def check(current: dict, stored: dict) -> int:
    if sections(current) == sections(stored):
        for key, digest in sections(current).items():
            print(f"  {key:<8} {digest}  一致")
        return 0
    old_text = canonical(stored).splitlines(keepends=True)
    new_text = canonical(current).splitlines(keepends=True)
    diff = list(difflib.unified_diff(old_text, new_text, "snapshot.json", "当前"))
    print("\n".join(diff[:80]))
    if len(diff) > 80:
        print(f"… 还有 {len(diff) - 80} 行")
    changed = [key for key, digest in sections(current).items()
               if digest != sections(stored).get(key)]
    print(f"\n变化的区块：{changed}")
    print("若变化是有意的：python3 -m evals.L0.snapshot --update，然后把 diff 贴进 PR。")
    return 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="模型可见面契约快照")
    ap.add_argument("--update", action="store_true", help="用当前结果重写快照")
    ap.add_argument("--out", default=str(SNAPSHOT), help="快照文件路径")
    options = ap.parse_args(argv)
    out = Path(options.out)

    current = build()
    if options.update:
        out.write_text(canonical(current) + "\n", encoding="utf-8")
        print(f"已写入 {out}")
        for key, digest in sections(current).items():
            print(f"  {key:<8} {digest}")
        return 0

    if not out.is_file():
        print(f"快照不存在：{out}\n先生成基线：python3 -m evals.L0.snapshot --update")
        return 2
    stored = json.loads(out.read_text(encoding="utf-8"))
    return check(current, stored)


if __name__ == "__main__":
    sys.exit(main())
