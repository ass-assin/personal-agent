"""写操作意图与原子写的回归测试：不调 LLM，纯本地断言。

用法：python3 -m tests.test_intent

覆盖三件事：
  1. `write_file` / `edit_file` 是原子写——目标路径上不会出现半截文件；
  2. `write_intent.fingerprint_write()` 在执行前记下的指纹，`check_write_outcome()` 能据此判定
     「已生效 / 没有生效 / 无法判定」；
  3. 中断时 `sandbox._wait_and_collect()` 一定先杀掉进程组，再往外抛异常。
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bwrap_agent.core.isolation import sandbox
from bwrap_agent.core import tools
from bwrap_agent.core.runtime import write_intent
from bwrap_agent.core.isolation.policy import DEFAULT_WORKDIR, build_policy
from bwrap_agent.session import session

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


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def main() -> int:
    policy = build_policy("workspace-write")
    base = DEFAULT_WORKDIR / "_intent_test"
    shutil.rmtree(base, ignore_errors=True)
    base.mkdir(parents=True)
    rel = "work/_intent_test/a.txt"
    target = base / "a.txt"

    print("\n[1] write_file / edit_file 是原子写")
    check("首次写入", tools.write_file(policy, rel, "one") == f"已写入 3 字节 → {target}")
    tools.write_file(policy, rel, "two")
    check("覆盖后是新内容", target.read_text() == "two", target.read_text())
    check("目录里没有临时文件", [p.name for p in base.iterdir()] == ["a.txt"],
          [p.name for p in base.iterdir()])

    real_replace = os.replace

    def boom(src, dst):  # 模拟 rename 失败：目标文件必须保持原样
        raise OSError("模拟 rename 失败")

    os.replace = boom
    try:
        text = tools.write_file(policy, rel, "three")
    finally:
        os.replace = real_replace
    check("rename 失败时返回错误", text.startswith("错误：写入失败"), text)
    check("rename 失败时原文件不变", target.read_text() == "two", target.read_text())
    check("rename 失败后不留临时文件", [p.name for p in base.iterdir()] == ["a.txt"],
          [p.name for p in base.iterdir()])

    print("\n[1b] write_file append=true 分块写入")
    append_rel = "work/_intent_test/chunk.txt"
    append_target = base / "chunk.txt"
    first_out = tools.write_file(policy, append_rel, "hello ")
    check("分块首次写入",
          first_out == f"已写入 6 字节 → {append_target}", first_out)
    out = tools.write_file(policy, append_rel, "world", append=True)
    check("append 追加到末尾", append_target.read_text() == "hello world",
          append_target.read_text())
    check("append 返回追加信息",
          out == f"已追加 5 字节 → {append_target}（共 11 字节）", out)
    new_rel = "work/_intent_test/chunk-new.txt"
    new_target = base / "chunk-new.txt"
    out = tools.write_file(policy, new_rel, "fresh", append=True)
    check("append 不存在的文件时创建",
          new_target.read_text() == "fresh" and "已追加 5 字节" in out, out)
    fp = write_intent.fingerprint_write(
        "write_file", {"path": append_rel, "content": "!", "append": True}, policy)
    check("append 的预期值 = 原内容 + 追加内容",
          fp and fp.get("after_sha256") == sha("hello world!"), fp)

    edit_target = base / "b.txt"
    edit_target.write_text("alpha beta\n", encoding="utf-8")
    tools.edit_file(policy, "work/_intent_test/b.txt", "beta", "gamma")
    check("edit_file 写入完整内容", edit_target.read_text() == "alpha gamma\n")
    check("edit_file 不留临时文件", not list(base.glob(".b.txt.*")))

    print("\n[2] fingerprint_write() 记下可核对的指纹")
    d = write_intent.fingerprint_write("write_file", {"path": rel, "content": "next"}, policy)
    check("路径已 canonical", d and d["path"] == str(target), d)
    check("调用前指纹", d["before_sha256"] == sha("two"), d)
    check("预期写入后指纹", d["after_sha256"] == sha("next"), d)
    e = write_intent.fingerprint_write("edit_file", {"path": "work/_intent_test/b.txt",
                                      "old_string": "gamma", "new_string": "delta"}, policy)
    check("edit 的预期值 = 替换后的内容", e["after_sha256"] == sha("alpha delta\n"), e)
    check("非写工具不产生指纹",
          write_intent.fingerprint_write("run_shell", {"command": "touch x"}, policy) is None)

    print("\n[3] check_write_outcome() 三态")
    verdict, text = write_intent.check_write_outcome(d)          # 文件仍是 "two"
    check("现场还是调用前 → not-applied", verdict == "not-applied", text)
    tools.write_file(policy, rel, "next")
    verdict, text = write_intent.check_write_outcome(d)
    check("现场等于预期 → applied", verdict == "applied", text)
    check("文案带路径", str(target) in text, text)
    tools.write_file(policy, rel, "somebody else")
    verdict, text = write_intent.check_write_outcome(d)
    check("两边都不等 → unknown", verdict == "unknown", text)

    missing = write_intent.fingerprint_write("write_file", {"path": "work/_intent_test/new.txt",
                                             "content": "hello"}, policy)
    check("文件原本不存在时记 before_absent", missing.get("before_absent") is True, missing)
    verdict, _ = write_intent.check_write_outcome(missing)
    check("仍不存在 → not-applied", verdict == "not-applied", verdict)

    print("\n[4] repair_open_turn 用核对结论替换占位文案")
    events = [
        {"kind": "turn/start", "turn": 1, "turn_id": "t1", "resumed_from": None,
         "task": "写文件", "mode": "workspace-write", "max_steps": 12},
        {"kind": "user", "turn": 1, "turn_id": "t1", "content": "写文件", "step": None},
        {"kind": "step/start", "turn": 1, "turn_id": "t1", "step": 1, "n_messages": 2},
        {"kind": "tool/call", "turn": 1, "turn_id": "t1", "step": 1,
         "tool_call_id": "c1", "name": "write_file", "subject": rel, "args_chars": 12},
        {"kind": "tool/intent", "turn": 1, "turn_id": "t1", "step": 1,
         "call_id": "c1", "name": "write_file", **d},
    ]
    generic = [e for e in session.repair_open_turn(events) if e["kind"] == "tool/result"]
    check("没有核对结果时用通用占位", generic[0]["content"] == session.INTERRUPT_MARK_WRITE,
          generic[0]["content"])
    checked = [e for e in session.repair_open_turn(events, verdicts={"c1": ("applied", "已核对：已生效")})
               if e["kind"] == "tool/result"]
    check("有核对结果时写结论", checked[0]["content"] == "已核对：已生效", checked[0])
    check("事件带 verdict 字段", checked[0]["verdict"] == "applied", checked[0])
    check("synthetic 标记仍在", checked[0]["synthetic"] is True)
    check("fingerprints_by_call 能按 call_id 取回",
          write_intent.fingerprints_by_call(events)["c1"]["after_sha256"] == d["after_sha256"])

    print("\n[5] cli 接线：恢复时自动核对并落盘")
    from bwrap_agent.app import cli
    from bwrap_agent.session import runlog

    final_intent = write_intent.fingerprint_write("write_file", {"path": rel, "content": "final"}, policy)
    tools.write_file(policy, rel, "final")          # 模拟「执行完了但结果事件没写」
    events[4] = {"kind": "tool/intent", "turn": 1, "turn_id": "t1", "step": 1,
                 "call_id": "c1", "name": "write_file", **final_intent}
    log_path = base / "session.jsonl"
    log_path.unlink(missing_ok=True)
    log = runlog.RunLog.create_at(log_path)
    log.append_many(events)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        repaired = cli._repair_session(log, events)
    log.close()
    results = [e for e in repaired if e["kind"] == "tool/result" and e.get("tool_call_id") == "c1"]
    check("补的结果用核对文案", results[0]["content"].startswith("已核对：write_file 已生效"), results[0])
    check("落盘的也是同一结论", "已核对：write_file 已生效" in log_path.read_text())
    check("终端打印核对结论", "已核对：write_file 已生效" in buf.getvalue(), buf.getvalue())
    check("有结论时不再提「可能已产生副作用」", "可能已产生副作用" not in buf.getvalue(),
          buf.getvalue())
    check("已生效时补的结果 ok=True", results[0]["ok"] is True, results[0])

    print("\n[6] 中断时先杀进程组再抛异常")
    calls: list[str] = []

    class FakeProc:
        pid = os.getpid()
        returncode = None

        def communicate(self, timeout=None):
            raise KeyboardInterrupt()

    real_kill = sandbox._kill_process_group
    sandbox._kill_process_group = lambda proc: calls.append(str(proc.pid))
    try:
        try:
            sandbox._wait_and_collect(FakeProc(), "sleep 30", 5.0, time.monotonic())
            raised = False
        except KeyboardInterrupt:
            raised = True
    finally:
        sandbox._kill_process_group = real_kill
    check("KeyboardInterrupt 原样抛出", raised)
    check("抛出前已调用 killpg", calls == [str(os.getpid())], calls)

    print(f"\n{'=' * 60}")
    if FAILED:
        print(f"FAILED {len(FAILED)}/{TOTAL}: {FAILED}")
        return 1
    print(f"全部通过：{TOTAL}/{TOTAL}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
