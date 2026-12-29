"""写操作的指纹（fingerprint）与事后核对。

中断时日志只能说「可能已生效」——因为 `tool/result` 还没落盘。这份模块在执行
**之前**把可核对的指纹记下来（目标路径、调用前内容、预期写入后的内容），恢复时
再看一眼现场，把「可能」变成「已生效 / 未生效 / 无法判定」。

只覆盖自己动文件的工具（`write_file` / `edit_file`）。`run_shell` 和 MCP 工具的
副作用在进程外，本地无法断言，仍然只报「未知」。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from ..isolation.policy import Policy

# 只有自己动文件的工具才能核对：run_shell 与 MCP 的副作用在进程外。
WRITE_INTENT_TOOLS = frozenset({"write_file", "edit_file"})

# 超过写入上限的文件不读进来算预期值（edit_file 本来也写不出去），只记调用前指纹。
MAX_FINGERPRINT_BYTES = 1_048_576


def sha256_hex(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def fingerprint_write(name: str, args: dict, policy: Policy) -> dict | None:
    """执行前生成写操作指纹；非写工具或路径不可解析时返回 None。"""
    if name not in WRITE_INTENT_TOOLS:
        return None
    try:
        target = policy.resolve_path(str(args.get("path") or ""))
    except Exception:  # noqa: BLE001 —— 记不下就不记，不能让日志影响执行
        return None
    before = _read_small_file(target)
    fingerprint: dict = {"tool": name, "path": str(target)}
    if before is not None:
        fingerprint["before_sha256"] = sha256_hex(before)
        fingerprint["before_bytes"] = len(before)
    else:
        fingerprint["before_absent"] = True
    after = _expected_content(name, args, before)
    if after is not None:
        fingerprint["after_sha256"] = sha256_hex(after)
        fingerprint["after_bytes"] = len(after)
    return fingerprint


def check_write_outcome(fingerprint: dict) -> tuple[str, str]:
    """拿现场和指纹比：返回 (verdict, 给模型看的文案)。

    verdict: `applied` / `not-applied` / `unknown`
    """
    path = Path(fingerprint.get("path") or "")
    current = _read_small_file(path)
    cur_sha = sha256_hex(current) if current is not None else None
    cur_bytes = len(current) if current is not None else 0
    after_sha = fingerprint.get("after_sha256")
    before_sha = fingerprint.get("before_sha256")
    tool = fingerprint.get("tool") or "写入"
    if after_sha and cur_sha == after_sha and cur_bytes == fingerprint.get("after_bytes"):
        return "applied", (f"已核对：{tool} 已生效（{path} 与预期一致，{cur_bytes} 字节）")
    if before_sha and cur_sha == before_sha and cur_bytes == fingerprint.get("before_bytes"):
        return "not-applied", f"已核对：{tool} 没有生效（{path} 仍是调用前的内容）"
    if not before_sha and fingerprint.get("before_absent") and current is None:
        return "not-applied", f"已核对：{tool} 没有生效（{path} 仍不存在）"
    return "unknown", (f"已核对：无法判定 {tool} 是否生效（{path} 现在既不是调用前的内容，"
                       f"也不等于预期的内容，可能被其他进程改过）")


def fingerprints_by_call(events: list[dict]) -> dict[str, dict]:
    """把日志里的 tool/intent 事件按 call_id 收起来。"""
    out: dict[str, dict] = {}
    for event in events:
        if event.get("kind") == "tool/intent":
            call_id = event.get("call_id") or ""
            if call_id:
                out[call_id] = event
    return out


def _read_small_file(path: Path) -> bytes | None:
    try:
        if not path.is_file() or path.stat().st_size > MAX_FINGERPRINT_BYTES:
            return None
        return path.read_bytes()
    except OSError:
        return None


def _expected_content(name: str, args: dict, before: bytes | None) -> bytes | None:
    """算出「这次调用完成后文件应该是什么」；算不出来就只记调用前。"""
    if name == "write_file":
        raw = str(args.get("content") or "").encode("utf-8")
        if args.get("append"):
            raw = (before or b"") + raw
        return raw if len(raw) <= MAX_FINGERPRINT_BYTES else None
    if name != "edit_file" or before is None:
        return None
    try:
        text = before.decode("utf-8")
    except UnicodeDecodeError:
        return None
    old = str(args.get("old_string") or "")
    new = str(args.get("new_string") or "")
    replace_all = bool(args.get("replace_all"))
    if not old:
        return None
    count = text.count(old)
    if count == 0 or (count > 1 and not replace_all):
        return None      # 工具自己会拒绝，这里不预测
    out = text.replace(old, new) if replace_all else text.replace(old, new, 1)
    raw = out.encode("utf-8")
    return raw if len(raw) <= MAX_FINGERPRINT_BYTES else None
