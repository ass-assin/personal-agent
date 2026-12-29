"""agent 的离线测试：不联网，用假 urlopen / 假 chat 覆盖重试与主循环。

三个套件分工：
  test_sandbox.py  —— 内核证据：bwrap 真实执行下的边界
  test_fence.py    —— 进程内工具与审批交互
  test_agent.py    —— 主循环与 LLM 容错（本文件）

运行：python3 -m tests.test_agent
"""

import io
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("COMPLETION_BASE_URL", "https://example.invalid/v1")
os.environ.setdefault("COMPLETION_API_KEY", "sk-offline")
os.environ.setdefault("COMPLETION_MODEL", "offline-model")

import urllib.error

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bwrap_agent import config, llm, loop
from bwrap_agent.core import tools
from bwrap_agent.core.isolation.policy import build_policy
from bwrap_agent.session.runlog import RunLog
from bwrap_agent.session.session import Session

config.LLM_BACKOFF = 0.0          # 测试里不退避
config.MAX_STEPS = 6

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"   [{detail}]" if detail and not cond else ""))


def msg(content="", tool_calls=None):
    m = {"role": "assistant", "content": content}
    if tool_calls:
        m["tool_calls"] = tool_calls
    return m


def http_error(code):
    return urllib.error.HTTPError("https://example.invalid/v1/chat/completions", code, "boom", {}, None)


def http_error_with_body(code, body):
    """带响应体的 HTTPError：llm.complete 要靠 body 判断「max_tokens 超限」。"""
    return urllib.error.HTTPError(
        "https://example.invalid/v1/chat/completions", code, "boom", {},
        io.BytesIO(body.encode()))


def fake_urlopen(script):
    """script 是待消费的序列：dict → 200 响应体；异常实例 → 直接抛出。"""
    calls = []

    def _open(req, timeout=None):
        calls.append(req)
        item = script.pop(0) if script else RuntimeError("script 空了")
        if isinstance(item, BaseException):
            raise item

        class Resp:
            def __enter__(self):
                return io.BytesIO(json.dumps(item).encode())

            def __exit__(self, *exc):
                return False

        return Resp()

    return _open, calls


def with_chat_retries(fn):
    """临时替换 llm.urllib.request.urlopen，跑完恢复。"""
    old = llm.urllib.request.urlopen
    try:
        return fn()
    finally:
        llm.urllib.request.urlopen = old


def t_return_value():
    def body():
        llm.urllib.request.urlopen, calls = fake_urlopen([{"choices": [{"message": msg("hi")}]}])
        return llm.complete([{"role": "user", "content": "x"}]), calls

    message, calls = with_chat_retries(body)
    check("chat 正常返回 message", message.get("content") == "hi" and len(calls) == 1)
    check("请求体带 messages 与 model", json.loads(calls[0].data)["model"] == os.environ["COMPLETION_MODEL"])


def t_retry_5xx_then_ok():
    def body():
        llm.urllib.request.urlopen, calls = fake_urlopen(
            [http_error(500), http_error(502), {"choices": [{"message": msg("ok")}]}]
        )
        return llm.complete([{"role": "user", "content": "x"}]), calls

    message, calls = with_chat_retries(body)
    check("5xx 两次后成功（重试 3 次内）", message.get("content") == "ok" and len(calls) == 3)


def t_exhaust_retries():
    def body():
        llm.urllib.request.urlopen, calls = fake_urlopen([http_error(503) for _ in range(config.LLM_RETRIES)])
        try:
            llm.complete([{"role": "user", "content": "x"}])
            return None, calls
        except RuntimeError as exc:
            return exc, calls

    exc, calls = with_chat_retries(body)
    check("重试耗尽抛 RuntimeError 且正好试 LLM_RETRIES 次",
          isinstance(exc, RuntimeError) and "LLM 调用失败" in str(exc) and len(calls) == config.LLM_RETRIES)


def t_empty_choices():
    def body():
        llm.urllib.request.urlopen, calls = fake_urlopen(
            [{"choices": []}, {"choices": [{"message": msg("恢复了")}]}]
        )
        return llm.complete([{"role": "user", "content": "x"}]), calls

    message, calls = with_chat_retries(body)
    check("空 choices 视为可重试错误", message.get("content") == "恢复了" and len(calls) == 2)


def t_4xx_no_retry():
    def body():
        llm.urllib.request.urlopen, calls = fake_urlopen([http_error(400), {"choices": [{"message": msg("不该到")}]}])
        try:
            llm.complete([{"role": "user", "content": "x"}])
            return None, calls
        except RuntimeError as exc:
            return exc, calls

    exc, calls = with_chat_retries(body)
    check("4xx 不重试（只发 1 次请求）", isinstance(exc, RuntimeError) and len(calls) == 1)


def t_400_max_tokens_shrinks_cap():
    """网关只接受较小的 max_tokens：自动减半重试，不把整轮判失败。"""
    saved = config.MAX_OUTPUT_TOKENS

    def body():
        config.MAX_OUTPUT_TOKENS = 8192
        llm.urllib.request.urlopen, calls = fake_urlopen([
            http_error_with_body(400, '{"error": {"message": "max_tokens too large"}}'),
            {"choices": [{"message": msg("ok"), "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 1, "completion_tokens": 1}},
        ])
        return llm.complete([{"role": "user", "content": "x"}]), calls

    try:
        message, calls = with_chat_retries(body)
        check("max_tokens 被拒后降档成功", message.get("content") == "ok", message)
        sent = json.loads(calls[1].data)["max_tokens"]
        check("第二次请求用减半的上限", sent == 4096, sent)
    finally:
        config.MAX_OUTPUT_TOKENS = saved


def t_main_loop_then_answer():
    policy = build_policy("read-only")
    script = [
        msg("", [{"id": "c1", "type": "function",
                  "function": {"name": "glob", "arguments": json.dumps({"pattern": "policy.py"})}}]),
        msg("完成：策略文件存在"),
    ]
    seen = []

    def fake_chat(messages, tool_specs=None, **kw):
        seen.append([m["role"] for m in messages])
        return script.pop(0)

    old = llm.complete
    llm.complete = fake_chat
    try:
        answer = loop.run_turn("列一下 policy.py", policy=policy, verbose=False)
    finally:
        llm.complete = old

    check("主循环收到最终回答后返回文本", "完成" in answer)
    check("第二轮请求里带 tool 结果消息", seen and seen[1][-1] == "tool")


def t_invalid_json_args():
    script = [
        msg("", [{"id": "c1", "type": "function",
                  "function": {"name": "write_file", "arguments": '{"path": "work/x'}}]),
        msg("参数坏了，改用短内容"),
    ]
    captured = []

    def fake_chat(messages, tool_specs=None, **kw):
        captured.append((messages[-1]["role"], messages[-1].get("content") or ""))
        return script.pop(0)

    old = llm.complete
    llm.complete = fake_chat
    try:
        loop.run_turn("写文件", policy=build_policy("read-only"), verbose=False)
    finally:
        llm.complete = old
    check("坏 JSON 参数给出明确提示且不执行工具",
          any(role == "tool" and "不是合法 JSON" in text for role, text in captured))


def t_tool_events_order():
    policy = build_policy("read-only")
    script = [
        msg("", [{"id": "c1", "type": "function",
                  "function": {"name": "glob", "arguments": json.dumps({"pattern": "policy.py"})}}]),
        msg("完成"),
    ]

    def fake_chat(messages, tool_specs=None, **kw):
        return script.pop(0)

    session = Session(log=RunLog(None))
    old = llm.complete
    llm.complete = fake_chat
    try:
        answer = loop.run_turn("列文件", policy=policy, verbose=False, turn_session=session)
    finally:
        llm.complete = old

    kinds = [event["kind"] for event in session.events]
    check("tool/call 在 tool/result 之前",
          kinds.index("tool/call") < kinds.index("tool/result"), kinds)
    check("每步都有 step/start 与 step/end",
          kinds.count("step/start") == 2 and kinds.count("step/end") == 2, kinds)
    check("turn/end 是最后一条事件", kinds[-1] == "turn/end", kinds)
    check("最终回答仍能返回", answer == "完成", answer)


def t_approval_events_agent():
    policy = build_policy("read-only")
    target = "work/.approval-never.txt"
    script = [
        msg("", [{
            "id": "w1", "type": "function",
            "function": {
                "name": "write_file",
                "arguments": json.dumps({
                    "path": target,
                    "content": "never",
                    "sandbox_permissions": "workspace-write",
                    "justification": "测试审批事件需要写入临时文件",
                }),
            },
        }]),
        msg("已拒绝，不写"),
    ]
    asked = []

    def deny(req):
        asked.append(req)
        return False

    def fake_chat(messages, tool_specs=None, **kw):
        return script.pop(0)

    session = Session(log=RunLog(None))
    old = llm.complete
    llm.complete = fake_chat
    try:
        loop.run_turn("写文件", policy=policy, verbose=False, turn_session=session, approve=deny)
    finally:
        llm.complete = old

    events = [event for event in session.events
              if event["kind"] in ("approval/asked", "approval/decided")]
    check("审批前后各落一条事件",
          [event["kind"] for event in events] == ["approval/asked", "approval/decided"], events)
    check("审批决定为 denied", events and events[-1].get("decision") == "denied")
    check("拒绝后没有写文件", not (ROOT / target).exists())


def t_step_budget_fallback():
    steps = 3
    policy = build_policy("read-only")
    tool_specs_seen = []

    def fake_chat(messages, tool_specs=None, **kw):
        tool_specs_seen.append(tool_specs)
        if tool_specs is None:
            return msg("步数用尽的兜底总结：完成")
        return msg("", [{"id": f"c{len(tool_specs_seen)}", "type": "function",
                         "function": {"name": "glob", "arguments": '{"pattern": "policy.py"}'}}])

    old = llm.complete
    llm.complete = fake_chat
    try:
        answer = loop.run_turn("x", policy=policy, verbose=False, max_steps=steps)
    finally:
        llm.complete = old
    check("步数用尽后兜底请求不再带工具且返回回答",
          answer == "步数用尽的兜底总结：完成"
          and tool_specs_seen[-1] is None
          and len(tool_specs_seen) == steps + 1)


def t_runlog_jsonl():
    path = Path(tempfile.mkdtemp()) / "logs" / "t.log"
    log = RunLog(path)
    log.event("probe", content="x" * 5000)
    log.close()
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    check("RunLog 自动建目录并写 JSONL", len(lines) == 1 and lines[0]["kind"] == "probe")
    check("RunLog 截断长字段", len(lines[0]["content"]) < 5000 and "截断" in lines[0]["content"])
    check("每行带时间戳", lines[0]["ts"].startswith("20") and "T" in lines[0]["ts"])


def t_runlog_session_file():
    """一 session 一文件：header 原子创建、同文件互斥、不再轮转。"""
    from bwrap_agent.session.runlog import SessionBusyError

    base = Path(tempfile.mkdtemp()) / "logs"
    log = RunLog.create(base)
    for i in range(5):
        log.event("probe", n=i, content="y" * 100)
    busy = False
    try:
        RunLog.open(log.path)
    except SessionBusyError:
        busy = True
    log.close()

    lines = log.path.read_text(encoding="utf-8").splitlines()
    check("会话文件第一行是 header", json.loads(lines[0])["kind"] == "session/start")
    check("事件全部追加在 header 之后", len(lines) == 6)
    check("文件在 sessions/<日期>/ 下", log.path.parent.parent.name == "sessions")
    check("同时打开同一会话被锁拒绝", busy)
    check("不再产生轮转文件", not list(base.glob("agent-*")))
    check("header 带 schema 版本", json.loads(lines[0]).get("v") == 3)

def t_resume_new_turn():
    """--resume 必须新开一个 turn：不往旧 turn 里插事件，step 在新 turn 内从 1 数。"""
    from bwrap_agent.session.session import validate_events

    policy = build_policy("read-only")
    session = Session(log=RunLog(None))
    session.turn_start("列文件", mode="read-only", max_steps=6)
    session.step_start(1, n_messages=1)
    session.assistant(msg("", [{"id": "c1", "type": "function",
                                "function": {"name": "glob", "arguments": "{}"}}]), step=1)
    session.tool_call("c1", "glob", step=1, subject="")
    session.step_end(1, outcome="aborted")
    session.turn_end("aborted", steps=1)
    first = session.events[0]["turn_id"]
    messages = session.render()

    seen = []

    def fake_chat(msgs, tool_specs=None, **kw):
        # 基线（工作区指令 / 长期记忆）是每轮注入的固定开头，不属于对话结构
        conv = [m for m in msgs
                if not str(m.get("content") or "").lstrip().startswith("<system-reminder>")]
        seen.append([m["role"] for m in conv])
        return msg("继续完成了")

    old = llm.complete
    llm.complete = fake_chat
    try:
        answer = loop.run_turn(messages=messages, task="列文件", resumed_from=first,
                           policy=policy, verbose=False, turn_session=session)
    finally:
        llm.complete = old

    events = session.events
    starts = [e for e in events if e["kind"] == "turn/start"]
    ends = [e for e in events if e["kind"] == "turn/end"]
    check("续跑新开一个 turn", len(starts) == 2 and starts[1].get("resumed_from") == first,
          starts)
    check("turn 序号 1、2", [e.get("turn") for e in starts] == [1, 2], starts)
    check("两个 turn 各有一条 turn/end", len(ends) == 2, ends)
    check("续跑 turn 的 step 从 1 数",
          [e for e in events if e["kind"] == "step/start"][-1]["step"] == 1)
    roles = seen[0] if seen else []
    check("续跑请求保留了中断占位", roles[:4] == ["system", "user", "assistant", "tool"], roles)
    # 网关不接受以 tool 结果结尾的请求：续跑必须补一条 user 输入
    check("续跑补了一条继续输入", roles[-1] == "user", roles)
    check("续跑返回最终回答", answer == "继续完成了", answer)
    check("续跑后事件链校验只有 warning",
          not [i for i in validate_events(events) if i["severity"] == "error"], validate_events(events))



def t_resume_restores_budget_anchor():
    """跨进程 --resume：估算锚点必须从日志里的 budget/observed 恢复。

    回归：RunLog.open 之后 records 是空的，Session.events 看不到前面的 turn，
    budget.restore 拿到空列表 → 估算退回 chars/4 兜底、factor 重置。cli 用
    seed_history 把已有事件链装回内存视图，这一条就是守着那行。
    """
    from bwrap_agent.session import session as sess_mod

    path = Path(tempfile.mkdtemp()) / "s.jsonl"
    log = RunLog(path)
    first = Session(log=log)
    first.turn_start("列文件", mode="read-only", max_steps=6)
    first.step_start(1, n_messages=2)
    first.assistant(msg("先看看"), step=1)
    first.event("budget/observed", step=1, tokens=91234, est=91200,
                est_raw=71000, factor=1.284)
    first.step_end(1, outcome="aborted", tool_calls=0, tool_results=0, n_messages=3)
    first.turn_end("aborted", steps=1)
    log.close()

    events = sess_mod.load(path)
    log2 = RunLog.open(path)
    sess = Session(log=log2, start_turn=1)
    sess.seed_history(events)
    runner = loop.TurnRunner(sess, build_policy("read-only"), verbose=False)
    check("续跑恢复锚点 tokens", runner.budget.anchor_tokens == 91234,
          runner.budget.anchor_tokens)
    check("续跑恢复锚点 raw", runner.budget.anchor_raw == 71000,
          runner.budget.anchor_raw)
    check("续跑恢复因子", abs(runner.budget.factor - 1.284) < 1e-6, runner.budget.factor)
    check("续跑估算走锚点", runner.budget.has_anchor)
    log2.close()

    # 没有历史链时必须老实退回兜底，而不是假装锚定在一个不存在的 usage 上
    bare = loop.TurnRunner(Session(log=RunLog(None), start_turn=1),
                           build_policy("read-only"), verbose=False)
    check("空历史不伪造锚点", not bare.budget.has_anchor)


def t_unlimited_steps():
    """--max-steps 0：步数不设上限，一直跑到模型自己给出回答。"""
    policy = build_policy("read-only")
    session = Session(log=RunLog(None))
    rounds = {"n": 0}

    def fake_chat(msgs, tool_specs=None, **kw):
        rounds["n"] += 1
        if rounds["n"] <= 15:      # 远超旧的 12 步上限
            return msg("", [{"id": f"c{rounds['n']}", "type": "function",
                             "function": {"name": "glob", "arguments":
                                          json.dumps({"pattern": f"*.py{rounds['n']}"})}}])
        return msg("做完了")

    old = llm.complete
    llm.complete = fake_chat
    try:
        answer = loop.run_turn("一直找文件", policy=policy, verbose=False,
                          turn_session=session, max_steps=0)
    finally:
        llm.complete = old

    kinds = [e["kind"] for e in session.events]
    check("0 表示不限制：能跑过 12 步", answer == "做完了" and rounds["n"] == 16, rounds)
    check("不限制时不会写步数用尽事件", "step_budget_exhausted" not in kinds, kinds)
    check("turn/end 记下预算", session.events[-1].get("max_steps") == 0,
          session.events[-1])


def t_budget_warning():
    """预算用到 80% 时提醒一次，且只提醒一次。"""
    policy = build_policy("read-only")
    session = Session(log=RunLog(None))
    seen = []

    def fake_chat(msgs, tool_specs=None, **kw):
        seen.append([m.get("content") or "" for m in msgs])
        if len(seen) <= 5:
            return msg("", [{"id": f"c{len(seen)}", "type": "function",
                             "function": {"name": "glob", "arguments":
                                          json.dumps({"pattern": f"*.p{len(seen)}"})}}])
        return msg("收口了")

    old = llm.complete
    llm.complete = fake_chat
    try:
        loop.run_turn("找点东西", policy=policy, verbose=False, turn_session=session,
                 max_steps=5)
    finally:
        llm.complete = old

    warns = [e for e in session.events if e["kind"] == "budget_warning"]
    check("80% 时写一条 budget_warning", len(warns) == 1, warns)
    check("提醒里说明还剩几步", warns and warns[0].get("left") == 2, warns)
    check("提醒以 user 消息进了请求",
          any("步数预算只剩 2 步" in text for rnd in seen for text in rnd), seen)
    notices = [e for e in session.events if e["kind"] == "notice"
               and "步数预算只剩" in (e.get("content") or "")]
    check("每个 turn 只提醒一次（事件里只有一条 notice）", len(notices) == 1, notices)


def t_repeat_stuck():
    """同工具同参数连续重复：先提醒，到阈值判定原地打转并收口。"""
    policy = build_policy("read-only")
    session = Session(log=RunLog(None))
    call = {"id": "c", "type": "function",
            "function": {"name": "glob", "arguments": '{"pattern": "*.py"}'}}
    rounds = {"n": 0}

    def fake_chat(msgs, tool_specs=None, **kw):
        if tool_specs is None:       # 收口请求：故意不给回答
            return msg("")
        rounds["n"] += 1
        return msg("", [dict(call, id=f"c{rounds['n']}")])

    old = llm.complete
    llm.complete = fake_chat
    try:
        answer = loop.run_turn("找文件", policy=policy, verbose=False,
                          turn_session=session, max_steps=20)
    finally:
        llm.complete = old

    kinds = [e["kind"] for e in session.events]
    end = session.events[-1]
    check("第 3 次重复写了 repeat_warning", "repeat_warning" in kinds, kinds)
    check("第 5 次重复判定原地打转", "turn_stuck" in kinds, kinds)
    check("turn/end 原因是 stuck", end.get("reason") == "stuck" and end.get("repeats") == 5, end)
    check("stuck 时不再继续调模型", rounds["n"] == 5, rounds)
    from bwrap_agent.session.session import validate_events
    check("stuck 之后事件链仍可校验",
          not [i for i in validate_events(session.events) if i["severity"] == "error"],
          validate_events(session.events))
    check("stuck 时返回空串", answer == "", answer)


def t_truncation_empty_answer_retries():
    """finish_reason=length 且正文为空：不能当最终回答，补问一次再收口。

    回归 20261211T104303 的 step6：reasoning 吃光输出预算，content=""，
    旧逻辑直接 final_answer("") + turn/end completed，用户看到一片空白。
    """
    policy = build_policy("read-only")
    session = Session(log=RunLog(None))
    requests = []

    def fake_chat(messages, tool_specs=None, **kw):
        requests.append(tool_specs is not None)
        fin = kw.get("finish_out")
        if len(requests) == 1:
            if fin is not None:
                fin["reason"] = "length"
            return msg("")                      # 被截断，一个字都没写出来
        if fin is not None:
            fin["reason"] = "stop"
        return msg("结论：压缩靠事件折叠。")

    old = llm.complete
    llm.complete = fake_chat
    try:
        answer = loop.run_turn("讲讲压缩", policy=policy, turn_session=session,
                          verbose=False)
    finally:
        llm.complete = old

    check("空截断后自动补问一次", len(requests) == 2, requests)
    check("补问请求不带工具", requests[1] is False, requests)
    check("补问拿到正文才算完成", "折叠" in answer, answer)
    ends = [event for event in session.events if event.get("kind") == "turn/end"]
    check("补问成功仍标 completed", ends and ends[-1].get("reason") == "completed",
          ends)
    check("日志留下截断证据",
          any(event.get("kind") == "output_truncated" for event in session.events))
    check("补问通知里带截断说明",
          any(event.get("kind") == "notice" and "截断" in (event.get("content") or "")
              for event in session.events))


def t_truncation_gives_up_as_max_tokens():
    """补问仍空：turn/end 必须标 max-tokens，不能假装 completed。"""
    policy = build_policy("read-only")
    session = Session(log=RunLog(None))

    def fake_chat(messages, tool_specs=None, **kw):
        fin = kw.get("finish_out")
        if fin is not None:
            fin["reason"] = "length"
        return msg("")

    old = llm.complete
    llm.complete = fake_chat
    try:
        answer = loop.run_turn("讲讲压缩", policy=policy, turn_session=session,
                          verbose=False)
    finally:
        llm.complete = old

    check("两次空截断后返回空串", answer == "", answer)
    ends = [event for event in session.events if event.get("kind") == "turn/end"]
    check("turn/end 标 max-tokens 而不是 completed",
          ends and ends[-1].get("reason") == "max-tokens", ends)
    check("落一条 turn_truncated 说明",
          any(event.get("kind") == "turn_truncated" for event in session.events))
    check("没有把空串当最终回答的事件",
          not [event for event in session.events
               if event.get("kind") == "final_answer" and not event.get("answer")])


def t_truncated_tool_call_not_executed():
    """finish_reason=length 且带 tool_calls：不执行半截调用，注入分块提示后重试。"""
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp).resolve()
        policy = build_policy("workspace-write", workdir=work, ro=(ROOT,))
        target = work / "truncated.txt"
        session = Session(log=RunLog(None))
        seen = []

        def fake_chat(messages, tool_specs=None, **kw):
            fin = kw.get("finish_out")
            seen.append({
                "tools": tool_specs is not None,
                "last_role": messages[-1].get("role") if messages else None,
                "last_content": messages[-1].get("content", "") if messages else "",
            })
            if len(seen) == 1:
                if fin is not None:
                    fin["reason"] = "length"
                return msg("", [{
                    "id": "cut1", "type": "function",
                    "function": {
                        "name": "write_file",
                        "arguments": json.dumps(
                            {"path": str(target), "content": "half"}),
                    },
                }])
            if fin is not None:
                fin["reason"] = "stop"
            return msg("重试成功")

        old = llm.complete
        llm.complete = fake_chat
        try:
            answer = loop.run_turn("写文件", policy=policy, turn_session=session,
                                   verbose=False, max_steps=20)
        finally:
            llm.complete = old

        kinds = [event.get("kind") for event in session.events]
        truncated = [event for event in session.events
                     if event.get("kind") == "output_truncated"]
        check("截断的工具调用不执行", not target.exists())
        check("截断后继续请求模型", len(seen) == 2, seen)
        check("截断后注入不含原参数的重试提示",
              seen[1]["last_role"] == "user" and "截断" in seen[1]["last_content"]
              and "append=true" in seen[1]["last_content"], seen)
        check("截断工具调用留下 output_truncated 证据",
              bool(truncated)
              and truncated[-1].get("truncated_tool_calls") == 1
              and truncated[-1].get("tools") == ["write_file"], truncated)
        check("截断工具调用不写 tool/call 事件", "tool/call" not in kinds, kinds)
        check("截断后重试得到最终回答", "重试成功" in answer, answer)
        ends = [event for event in session.events
                if event.get("kind") == "turn/end"]
        check("截断工具调用重试后正常完成",
              ends and ends[-1].get("reason") == "completed", ends)


def main():
    for fn in [
        t_return_value,
        t_retry_5xx_then_ok,
        t_exhaust_retries,
        t_empty_choices,
        t_4xx_no_retry,
        t_400_max_tokens_shrinks_cap,
        t_main_loop_then_answer,
        t_invalid_json_args,
        t_tool_events_order,
        t_approval_events_agent,
        t_step_budget_fallback,
        t_runlog_jsonl,
        t_runlog_session_file,
        t_resume_new_turn,
        t_resume_restores_budget_anchor,
        t_unlimited_steps,
        t_budget_warning,
        t_repeat_stuck,
        t_truncation_empty_answer_retries,
        t_truncation_gives_up_as_max_tokens,
        t_truncated_tool_call_not_executed,
    ]:
        fn()

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过")
    if failed:
        for name, _, detail in failed:
            print(f"  FAIL: {name} {detail}")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
