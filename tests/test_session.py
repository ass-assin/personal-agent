"""session.py 的离线测试：事件 → messages 的渲染、配对、轮转后仍可恢复。

不联网：全部用内存 RunLog / 临时文件。
"""

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bwrap_agent.session.runlog import RunLog, SessionBusyError, list_sessions
from bwrap_agent.session.session import (
    INTERRUPT_MARK,
    INTERRUPT_MARK_STARTED,
    INTERRUPT_MARK_WRITE,
    Session,
    effective_mode,
    turn_chain,
    repair_open_turn,
    format_validation_report,
    is_turn_closed,
    last_turn,
    last_turn_end,
    load,
    render,
    group_turns,
    calls_without_result,
    validate_events,
)

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else f"  {detail}"))


def _events(path=None):
    """手工造一个最小 turn：读一个文件 → 回答。"""
    log = RunLog(path)
    s = Session(log=log)
    s.turn_start("看看 policy.py", mode="workspace-write", max_steps=3)
    s.assistant({
        "role": "assistant",
        "content": "",
        "tool_calls": [{
            "id": "call_1", "type": "function",
            "function": {"name": "read_file", "arguments": '{"path": "policy.py"}'},
        }],
    }, step=1)
    s.tool_result("call_1", "read_file", "1: 行一\n2: 行二", step=1, ok=True)
    s.assistant({"role": "assistant", "content": "它负责路径判定。"}, step=2)
    s.turn_end("completed", steps=2)
    return s


def t_render_roundtrip():
    s = _events()
    msgs = s.render()
    check("渲染出 4 条消息（user/assistant/tool/assistant）", len(msgs) == 4, msgs)
    check("第一条是原始任务", msgs[0] == {"role": "user", "content": "看看 policy.py"})
    check("assistant 保留 tool_calls 和 id",
          msgs[1]["tool_calls"][0]["id"] == "call_1"
          and msgs[1]["tool_calls"][0]["function"]["name"] == "read_file")
    check("tool 消息用 tool_call_id 配对",
          msgs[2]["role"] == "tool" and msgs[2]["tool_call_id"] == "call_1")
    check("is_turn_closed 认出已收口", is_turn_closed(msgs))


def t_render_missing_result():
    s = _events()
    s.assistant({
        "role": "assistant", "content": "",
        "tool_calls": [
            {"id": "a", "type": "function", "function": {"name": "glob", "arguments": "{}"}},
            {"id": "b", "type": "function", "function": {"name": "grep", "arguments": "{}"}},
        ],
    })
    s.tool_result("a", "glob", "x.py")
    msgs = s.render()
    tool_msgs = [m for m in msgs if m["role"] == "tool"]
    check("缺结果的 tool_call 自动补占位", len(tool_msgs) == 3, tool_msgs)
    check("占位内容可辨识", tool_msgs[-1]["content"] == INTERRUPT_MARK)
    check("进行中的 turn 不会被误判为已收口", not is_turn_closed(msgs))


def t_no_truncation():
    long_text = "长" * 5000
    s = Session(log=RunLog(None))
    s.turn_start("写长文件")
    s.assistant({"role": "assistant", "content": "",
                 "tool_calls": [{"id": "c", "type": "function",
                                 "function": {"name": "write_file", "arguments": "{}"}}]})
    s.tool_result("c", "write_file", long_text)
    msgs = s.render()
    check("结构事件的 content 不被截断", len(msgs[-1]["content"]) == 5000)
    check("诊断事件仍然截断（保护日志体积）",
          (lambda: (s.event("tool_args_invalid", args="a" * 5000),
                    len(s.events[-1]["args"]) < 5000)[1])())


def t_last_turn():
    s = Session(log=RunLog(None))
    s.turn_start("第一轮")
    s.assistant({"role": "assistant", "content": "旧回答"})
    s.turn_end("completed")
    s.turn_start("第二轮")
    s.assistant({"role": "assistant", "content": "新回答"})
    msgs = s.render()
    check("只渲染最后一个 turn", msgs[0]["content"] == "第二轮" and len(msgs) == 2)
    check("last_turn 只取最后一轮的事件", len(last_turn(s.events)) == 3)


def t_notice_replay():
    s = Session(log=RunLog(None))
    s.turn_start("t")
    s.assistant({"role": "assistant", "content": "",
                 "tool_calls": [{"id": "c", "type": "function",
                                 "function": {"name": "glob", "arguments": "{}"}}]})
    s.tool_result("c", "glob", "[sandbox: file access denied]", ok=False)
    s.notice("已连续 3 次被沙箱拒绝，不要再试同一路径")
    s.assistant({"role": "assistant", "content": "好的"})
    msgs = s.render()
    check("运行时提示（熔断/步数）以 user 消息重放",
          msgs[3] == {"role": "user", "content": "已连续 3 次被沙箱拒绝，不要再试同一路径"})
    check("提示之后的消息顺序不变", [m["role"] for m in msgs] ==
          ["user", "assistant", "tool", "user", "assistant"])


def t_file_roundtrip():
    path = Path(tempfile.mkdtemp()) / "logs" / "agent.log"
    _events(path).close()
    events = load(path)
    msgs = render(events)
    check("落盘后 load() 能恢复事件", len(events) == 7)
    check("落盘后 render() 与内存一致", len(msgs) == 4 and is_turn_closed(msgs))


def t_session_file():
    tmp = Path(tempfile.mkdtemp())
    log = RunLog.create(tmp / "logs")
    s = Session(log=log)
    s.turn_start("一会话一文件", mode="read-only", max_steps=2)
    s.assistant({"role": "assistant", "content": "答"})
    s.turn_end("completed")

    try:
        RunLog.open(log.path)
        busy = False
    except SessionBusyError:
        busy = True
    check("同一会话文件二次打开会被锁拒绝", busy)
    s.close()

    check("会话文件在 sessions/<日期>/ 下",
          log.path.parent.parent.name == "sessions", log.path)
    latest = tmp / "logs" / "latest.jsonl"
    check("latest.jsonl 指向最新会话",
          latest.is_symlink() and latest.resolve() == log.path.resolve(), latest)
    raw = log.path.read_text(encoding="utf-8").splitlines()
    header = json.loads(raw[0])
    check("第一行是 session/start header", header.get("kind") == "session/start"
          and header.get("session_id") == log.path.stem, header)
    check("header 不是 turn 事件", group_turns(load(log.path))[0]["task"] == "一会话一文件")
    check("文件名等于 session_id", log.path.stem == header["session_id"])

    log2 = RunLog.create(tmp / "logs")
    check("同一目录可开多个会话文件", log2.path != log.path)
    check("list_sessions 按时间排序含两个", len(list_sessions(tmp / "logs")) == 2)


def t_turn_numbering():
    s = Session(log=RunLog(None))
    s.turn_start("第一轮", max_steps=3)
    s.step_start(1)
    s.assistant({"role": "assistant", "content": "答1"}, step=1)
    s.step_end(1, outcome="completed")
    s.turn_end("completed", steps=1)
    s.turn_start("续", max_steps=3, resumed_from=s.events[0]["turn_id"])
    s.step_start(1)
    s.assistant({"role": "assistant", "content": "答2"}, step=1)
    s.step_end(1, outcome="completed")
    s.turn_end("completed", steps=1)

    turn_rows = group_turns(s.events)
    check("turn 序号 1..n", [t["turn"] for t in turn_rows] == [1, 2])
    second = [event for event in turn_rows[1]["events"] if event["kind"] == "step/start"]
    check("step 在每个 turn 内从 1 数", [event["step"] for event in second] == [1])
    check("steps_run 是统计字段", [t["events"][-1]["steps_run"] for t in turn_rows] == [1, 1])
    check("turn 序号编号日志校验通过",
          not [i for i in validate_events(s.events) if i["severity"] == "error"],
          validate_events(s.events))

    bad = [dict(event) for event in s.events[:4]]
    bad[0] = {**bad[0], "turn": 5}
    check("turn 序号跳号被报 error",
          any("turn 序号" in i["msg"] for i in validate_events(bad)))


def t_repair_open_turn():
    s = Session(log=RunLog(None))
    s.turn_start("写一半", max_steps=4)
    s.step_start(1, n_messages=1)
    s.assistant({"role": "assistant", "content": "", "tool_calls": [
        {"id": "w1", "type": "function",
         "function": {"name": "write_file", "arguments": "{}"}},
        {"id": "r1", "type": "function",
         "function": {"name": "read_file", "arguments": "{}"}},
    ]}, step=1)
    s.tool_call("w1", "write_file", step=1, subject="work/x.txt")
    # 没有 tool/result、没有 step/end、没有 turn/end

    closers = repair_open_turn(s.events, cause="recovered")
    kinds = [event["kind"] for event in closers]
    check("补齐两个 tool/result + step/end + turn/end",
          kinds.count("tool/result") == 2 and "step/end" in kinds
          and "turn/end" in kinds, kinds)
    check("收口事件标记 synthetic",
          all(event.get("synthetic") for event in closers))
    by_id = {event["tool_call_id"]: event["content"] for event in closers
             if event["kind"] == "tool/result"}
    check("已派发的写操作保留写占位", by_id["w1"] == INTERRUPT_MARK_WRITE, by_id)
    check("只请求未派发用普通占位", by_id["r1"] == INTERRUPT_MARK, by_id)

    merged = s.events + [dict(event) for event in closers]
    check("补完收口事件后校验无 error",
          not [i for i in validate_events(merged) if i["severity"] == "error"],
          validate_events(merged))
    msgs = render(merged)
    check("渲染时占位来自落盘事件", msgs[-2]["content"] == INTERRUPT_MARK_WRITE
          and msgs[-1]["content"] == INTERRUPT_MARK)


def t_event_boundaries():
    s = Session(log=RunLog(None))
    s.turn_start("写文件")
    s.step_start(1, n_messages=1)
    s.assistant({
        "role": "assistant", "content": "",
        "tool_calls": [{"id": "c1", "type": "function",
                        "function": {"name": "write_file", "arguments": "{}"}}],
    }, step=1)
    s.tool_call("c1", "write_file", step=1, subject="work/a.txt", args_chars=20)
    s.tool_result("c1", "write_file", "已写入", step=1)
    s.step_end(1, outcome="completed", tool_calls=1, tool_results=1)
    s.step_end(1, outcome="completed")  # 重复关闭应 no-op
    s.assistant({"role": "assistant", "content": "完成"}, step=2)
    s.turn_end("completed")

    kinds = [event["kind"] for event in s.events]
    check("结构事件顺序固定", kinds == [
        "turn/start", "user", "step/start", "assistant", "tool/call",
        "tool/result", "step/end", "assistant", "turn/end",
    ], kinds)
    check("重复 step/end 不重复落盘",
          sum(1 for event in s.events if event["kind"] == "step/end") == 1)
    check("turn/end 可被 last_turn_end 找到",
          (last_turn_end(s.events) or {}).get("reason") == "completed")
    check("已完成的 turn 没有未配对调用", calls_without_result(s.events) == [])


def t_interrupt_marks():
    s = Session(log=RunLog(None))
    s.turn_start("写一半被打断")
    s.step_start(1)
    s.assistant({
        "role": "assistant", "content": "",
        "tool_calls": [{"id": "w", "type": "function",
                        "function": {"name": "write_file", "arguments": "{}"}}],
    }, step=1)
    s.tool_call("w", "write_file", step=1, subject="work/a.txt")
    s.step_end(1, outcome="aborted")
    s.turn_end("aborted")

    msgs = s.render()
    check("已派发的写操作使用更明确的占位",
          msgs[-1]["content"] == INTERRUPT_MARK_WRITE, msgs[-1])
    check("已派发无结果能被 resume 发现",
          [event["name"] for event in calls_without_result(s.events)] == ["write_file"])

    s2 = Session(log=RunLog(None))
    s2.turn_start("只请求未派发")
    s2.assistant({
        "role": "assistant", "content": "",
        "tool_calls": [{"id": "r", "type": "function",
                        "function": {"name": "read_file", "arguments": "{}"}}],
    })
    s2.turn_end("aborted")
    check("未派发的调用仍是普通占位",
          s2.render()[-1]["content"] == INTERRUPT_MARK)
    check("未派发的调用不算副作用", calls_without_result(s2.events) == [])

    s3 = Session(log=RunLog(None))
    s3.turn_start("读一半被打断")
    s3.step_start(1)
    s3.assistant({
        "role": "assistant", "content": "",
        "tool_calls": [{"id": "r", "type": "function",
                        "function": {"name": "read_file", "arguments": "{}"}}],
    }, step=1)
    s3.tool_call("r", "read_file", step=1)
    check("已派发的读操作使用 started 占位",
          s3.render()[-1]["content"] == INTERRUPT_MARK_STARTED)


def t_turn_end_closes_step():
    s = Session(log=RunLog(None))
    s.turn_start("异常退出")
    s.step_start(2)
    s.turn_end("aborted", error="KeyboardInterrupt")
    tail = s.events[-2:]
    check("turn/end 会先补 step/end", [event["kind"] for event in tail] ==
          ["step/end", "turn/end"], tail)
    check("补的 step/end 继承 aborted",
          tail[0].get("outcome") == "aborted" and tail[0].get("step") == 2)


def t_approval_events_not_rendered():
    from bwrap_agent.core.isolation.escalation import EscalationRequest

    req = EscalationRequest("write_file", "work/a.txt", "read-only",
                            "workspace-write", "需要写测试结果")
    s = Session(log=RunLog(None))
    s.turn_start("审批")
    s.step_start(1)
    s.approval_asked(req, step=1)
    s.approval_decided(req, "denied", step=1)
    s.step_end(1, outcome="completed")
    s.turn_end("completed")

    kinds = [event["kind"] for event in s.events]
    check("审批前后各有一条事件", kinds[3:5] == ["approval/asked", "approval/decided"], kinds)
    check("审批事件不进入 messages", [m["role"] for m in s.render()] == ["user"])
    check("拒绝决定被如实记录",
          s.events[4].get("decision") == "denied"
          and s.events[4].get("tool") == "write_file")

def t_schema_and_turn_id():
    s = _events()
    check("每个事件都带 v=3", all(event.get("v") == 3 for event in s.events),
          set(event.get("v") for event in s.events))
    tid = s.events[0].get("turn_id") or ""
    check("turn/start 带 turn_id", len(tid) > 8, s.events[0])
    check("结构事件都带同一个 turn_id",
          all(event.get("turn_id") == tid for event in s.events), s.events)
    check("turn/end 带 steps_run", "steps_run" in s.events[-1], s.events[-1])


def t_single_turn_end():
    s = _events()
    check("重复 turn_end 是 no-op", s.turn_end("completed") is False)
    check("每个 turn 只有一条 turn/end",
          sum(event["kind"] == "turn/end" for event in s.events) == 1)


def t_resume_chain():
    s = Session(log=RunLog(None))
    s.turn_start("原任务", mode="read-only", max_steps=6)
    s.assistant({"role": "assistant", "content": "", "tool_calls": [{
        "id": "c1", "type": "function",
        "function": {"name": "read_file", "arguments": "{}"},
    }]}, step=1)
    s.turn_end("aborted", steps=1)
    first = s.events[0]["turn_id"]

    s.turn_start("原任务", mode="read-only", max_steps=6, resumed_from=first)
    s.assistant({"role": "assistant", "content": "做完了"}, step=2)
    s.turn_end("completed", steps=2)

    msgs = render(s.events)
    check("turn 链渲染顺序正确",
          [m["role"] for m in msgs] == ["user", "assistant", "tool", "assistant"], msgs)
    check("root 任务只出现一次",
          sum(1 for m in msgs if m["role"] == "user") == 1)
    check("被打断的调用补占位", msgs[2]["tool_call_id"] == "c1")
    check("resumed_from 指向前一个 turn", group_turns(s.events)[1]["resumed_from"] == first)
    check("链渲染已收口", is_turn_closed(msgs))
    check("续跑日志校验无 error",
          not [i for i in validate_events(s.events) if i["severity"] == "error"],
          validate_events(s.events))
    check("按 tip turn_id 渲染也走整条链",
          render(s.events, group_turns(s.events)[1]["turn_id"])[0]["content"] == "原任务")

def t_validate_flags():
    def clean():
        s = Session(log=RunLog(None))
        s.turn_start("t", max_steps=3)
        s.step_start(1, n_messages=1)
        s.assistant({"role": "assistant", "content": "答"}, step=1)
        s.turn_end("completed", steps=1)
        return s.events

    events = clean()
    check("干净日志校验通过",
          format_validation_report(validate_events(events)) == "校验通过：事件链完整，没有发现问题。",
          validate_events(events))

    dup = events + [dict(events[-1])]
    check("重复 turn/end 被报 error",
          any(i["severity"] == "error" and "出现 2 次" in i["msg"] for i in validate_events(dup)))

    s2 = Session(log=RunLog(None))
    s2.turn_start("t", max_steps=3)
    s2.step_start(1)
    issues = validate_events(s2.events)
    check("缺 turn/end 被报 error", any("缺少 turn/end" in i["msg"] for i in issues))
    check("未闭合 step 被报 error", any("未闭合" in i["msg"] for i in issues))

    s3 = Session(log=RunLog(None))
    s3.turn_start("t", max_steps=3)
    s3.step_start(1)
    s3.assistant({"role": "assistant", "content": "", "tool_calls": [{
        "id": "c9", "type": "function",
        "function": {"name": "write_file", "arguments": "{}"},
    }]}, step=1)
    s3.tool_call("c9", "write_file", step=1, subject="work/x")
    s3.step_end(1)
    s3.turn_end("completed", steps=1)
    check("completed 的 turn 里未落结果的派发被报 error",
          any(i["severity"] == "error" and "未落结果" in i["msg"]
              for i in validate_events(s3.events)), validate_events(s3.events))

def t_retention():
    import datetime as _dt
    from bwrap_agent.commands import retention

    with tempfile.TemporaryDirectory() as td:
        base = Path(td) / "logs"
        root = base / "sessions"
        old = root / "2026-01-01"
        mid = root / "2026-02-15"
        recent = root / "2026-12-09"
        for d in (old, mid, recent):
            d.mkdir(parents=True)
            (d / "s.jsonl").write_text("{}\n", encoding="utf-8")
        now = _dt.datetime(2026, 12, 10, 12, 0)
        dirs = retention.plan_cleanup(base, days=30, now=now)
        check("只挑 30 天前的日期目录",
              [d.name for d in dirs] == ["2026-01-01", "2026-02-15"], dirs)
        files, size = retention.stats_cleanup(dirs)
        check("统计文件数与字节", files == 2 and size == 6, (files, size))

        link = base / "latest.jsonl"
        link.symlink_to(old / "s.jsonl")
        removed = retention.apply_cleanup(dirs, log_dir=base)
        check("删除 2 个目录", removed == 2)
        check("旧目录已删", not old.exists() and not mid.exists())
        check("新目录还在", (recent / "s.jsonl").exists())
        check("指向已删目录的 latest 软链被清理", not link.is_symlink())

        # spill/ 与 jobs/ 与 sessions/ 同一套日期规则
        multi = Path(td) / "multi" / "logs"
        for category, name in (("spill", "1.txt"), ("jobs", "1.log")):
            for day in ("2026-01-01", "2026-12-09"):
                d = multi / category / day
                d.mkdir(parents=True)
                (d / name).write_text("x", encoding="utf-8")
        dirs = retention.plan_cleanup(multi, days=30, now=now)
        check("spill/jobs 目录也参与清理",
              [d.relative_to(multi).as_posix() for d in dirs]
              == ["spill/2026-01-01", "jobs/2026-01-01"], dirs)
        rc = retention.main(["--log-dir", str(multi), "--days", "30", "--delete"])
        check("真删返回 0", rc == 0)
        check("旧 jobs 目录已删", not (multi / "jobs" / "2026-01-01").exists())
        check("旧 spill 目录已删", not (multi / "spill" / "2026-01-01").exists())
        check("新 jobs 目录还在", (multi / "jobs" / "2026-12-09").exists())
        check("默认保留天数", retention.DEFAULT_DAYS == 4, retention.DEFAULT_DAYS)

        # 干跑：main 只打印不删除
        dry = Path(td) / "dry" / "logs"
        (dry / "sessions" / "2000-01-01").mkdir(parents=True)
        (dry / "sessions" / "2000-01-01" / "s.jsonl").write_text("x", encoding="utf-8")
        rc = retention.main(["--log-dir", str(dry), "--days", "30"])
        check("干跑返回 0", rc == 0)
        check("干跑不删文件", (dry / "sessions" / "2000-01-01" / "s.jsonl").exists())

        try:
            retention.plan_cleanup(base, days=0)
            check("days<1 应报错", False)
        except ValueError:
            check("days<1 应报错", True)


def t_render_skips_empty_assistant():
    """空 assistant（输出被截断的残留）不进历史，也不把 turn 判成已收口。"""
    s = Session(log=RunLog(None))
    s.turn_start("看看", mode="read-only", max_steps=6)
    s.step_start(1, n_messages=2)
    s.assistant({"role": "assistant", "content": ""}, step=1)
    s.step_end(1, outcome="truncated", tool_calls=0, tool_results=0, n_messages=3)
    s.turn_end("max-tokens", steps=1)
    msgs = s.render()
    check("空 assistant 不渲染", [m["role"] for m in msgs] == ["user"], msgs)
    check("空回答的 turn 不算收口", not is_turn_closed(msgs), msgs)

    # 有正文的空调用 assistant 仍要保留（正常最终回答不受影响）
    s2 = Session(log=RunLog(None))
    s2.turn_start("看看", mode="read-only", max_steps=6)
    s2.assistant({"role": "assistant", "content": "有答案"}, step=1)
    s2.turn_end("completed", steps=1)
    msgs2 = s2.render()
    check("正常 final assistant 照常渲染", msgs2[-1]["content"] == "有答案", msgs2)


def t_latest_follows_writes():
    """latest.jsonl 必须指向「最近写入」的会话，而不是「最后创建」的。

    --resume / --log 都是往旧文件追加：那之后 latest 要跟着旧文件走，否则
    logview -f 会一直停在别的会话上（真实踩过的坑）。
    """
    import time as _time

    from bwrap_agent.session import runlog

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp) / "logs"
        # 显式给 session_id：同一秒内两次创建，文件系统 mtime 可能相同，
        # 靠随机后缀决胜会让这条断言偶发失败（产品行为是「最近写入优先」）。
        a = RunLog.create(base, session_id="20261212T000001-aaaa")
        a.append({"kind": "turn/start", "turn": 1})
        a.close()
        b = RunLog.create(base, session_id="20261212T000002-bbbb")
        b.append({"kind": "turn/start", "turn": 1})
        b.close()
        check("默认选最后创建的", runlog.latest_session(base) == b.path,
              runlog.latest_session(base))

        reopened = RunLog.open(a.path)          # 等价于 --resume 旧会话
        reopened.append({"kind": "notice", "text": "续跑"})
        reopened.close()
        check("打开旧会话后 _touch_latest 生效",
              runlog.latest_link_target(base) == a.path.resolve(), runlog.latest_link_target(base))

        # 软链被人为弄旧：读命令要能自己修正（refresh_latest）
        runlog._update_latest(base, b.path)     # noqa: SLF001  测试里直接造「滞后」
        newer = _time.time() + 5
        os.utime(a.path, (newer, newer))
        check("refresh 之前软链是滞后的", runlog.latest_link_target(base) == b.path.resolve())
        runlog.refresh_latest(base)
        check("refresh 之后指向最近写入",
              runlog.latest_link_target(base) == a.path.resolve(), runlog.latest_link_target(base))

        # create_at（--log 显式路径）也要重指，并且拒绝覆盖已有文件
        day = base / "sessions" / "2026-12-12"
        day.mkdir(parents=True, exist_ok=True)
        target = day / "20261212T000000-abcd.jsonl"
        created = RunLog.create_at(target)
        created.close()
        check("create_at 重指 latest", runlog.latest_link_target(base) == target.resolve())
        try:
            RunLog.create_at(target)
        except FileExistsError:
            check("create_at 拒绝覆盖已有会话", True)
        else:
            check("create_at 拒绝覆盖已有会话", False)


def t_latest_ignores_subagents():
    """subagent 的会话日志不能抢占 latest.jsonl，也不能被当作默认最新会话。"""
    from bwrap_agent.core.runtime.agent import AgentDescriptor
    from bwrap_agent.session import runlog
    from bwrap_agent.session.runlog import latest_link_target, newest_session

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp) / "logs"
        parent = RunLog.create(base, session_id="20261212T000001-aaaa")
        parent.append({"kind": "turn/start", "turn": 1})
        parent_path = parent.path.resolve()
        parent.close()

        parent_desc = AgentDescriptor.root(session_id=parent.session_id)
        child = RunLog.create(
            base, session_id="20261212T000002-bbbb",
            agent=AgentDescriptor.child(parent_desc, name="worker"))
        # 让子会话的 mtime 明显晚于父会话
        child.append({"kind": "turn/start", "turn": 1})
        child_path = child.path.resolve()
        child.close()
        os.utime(child_path, (parent_path.stat().st_atime + 10,
                              parent_path.stat().st_mtime + 10))

        check("创建子会话后 latest 仍指向父会话",
              latest_link_target(base) == parent_path, latest_link_target(base))
        check("latest_session 选父会话而不是更新写入的子会话",
              runlog.latest_session(base) == parent_path.resolve(),
              runlog.latest_session(base))
        check("newest_session 忽略子会话",
              newest_session(base) == parent_path.resolve(),
              newest_session(base))

        reopened = RunLog.open(child_path)
        reopened.append({"kind": "notice", "text": "子会话续写"})
        reopened.close()
        check("打开/写子会话后 latest 仍指向父会话",
              latest_link_target(base) == parent_path, latest_link_target(base))

        # 模拟旧行为留下的滞后软链：人工指向子会话，再 refresh_latest
        link = base / "latest.jsonl"
        link.unlink()
        link.symlink_to(os.path.relpath(child_path, base))
        check("人为把 latest 指向子会话",
              latest_link_target(base) == child_path, latest_link_target(base))
        runlog.refresh_latest(base)
        check("refresh_latest 把 latest 修正回父会话",
              latest_link_target(base) == parent_path, latest_link_target(base))
        runlog._update_latest(base, child_path)     # noqa: SLF001
        check("_update_latest 拒绝把 latest 指向子会话",
              latest_link_target(base) == parent_path, latest_link_target(base))

        events = load(base)
        check("目录读取取的是父会话",
              events[0].get("session_id") == parent.session_id, events[0])


def t_mode_events():
    s = Session(log=RunLog(None))
    s.turn_start("任务", mode="workspace-write", max_steps=2)
    s.turn_end("aborted")
    mode_events = [e for e in s.events if e.get("kind") == "sandbox/mode"]
    check("turn_start 写首条模式事件", len(mode_events) == 1, mode_events)
    check("模式事件记录来源与旧模式",
          mode_events[0].get("source") == "turn-start" and
          mode_events[0].get("from_mode") == "workspace-write", mode_events)
    check("模式事件带 agent_id 与 turn_id",
          bool(mode_events[0].get("agent_id")) and
          mode_events[0].get("turn_id") == s.events[0]["turn_id"])
    check("模式事件不进 messages", len(render(s.events)) == 1)
    check("无 error 校验", not [i for i in validate_events(s.events)
                                if i["severity"] == "error"])

    s.record_mode("read-only", source="user")
    check("record_mode 更新生效模式", effective_mode(s.events) == "read-only")
    s.record_mode("read-only", source="user")
    check("相同模式不重复写事件",
          len([e for e in s.events if e["kind"] == "sandbox/mode"]) == 2)
    s.record_mode("danger-full-access", source="cli")
    check("最后一条 sandbox/mode 生效",
          effective_mode(s.events) == "danger-full-access")
    check("effective_mode 不回退 turn/start",
          effective_mode([{"kind": "turn/start", "mode": "read-only"}]) == "workspace-write")
    try:
        s.record_mode("bad")
    except ValueError:
        check("非法模式被拒绝", True)
    else:
        check("非法模式被拒绝", False)


def main():
    for fn in [t_render_roundtrip, t_render_missing_result, t_no_truncation,
               t_notice_replay, t_last_turn, t_file_roundtrip,
               t_session_file, t_turn_numbering, t_repair_open_turn,
               t_event_boundaries, t_interrupt_marks,
               t_turn_end_closes_step, t_approval_events_not_rendered,
               t_schema_and_turn_id, t_single_turn_end, t_resume_chain,
               t_mode_events,
               t_validate_flags, t_retention, t_render_skips_empty_assistant,
               t_latest_follows_writes, t_latest_ignores_subagents]:
        fn()

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过")
    if failed:
        for name, _, detail in failed:
            print(f"  FAIL: {name} {detail}")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
