"""确定性回放层：用「假模型」测循环本身，不烧 token、结果可复现。

和 `evals.run` 的分工：
* `evals.run` 用真模型，测「能不能干成活」——慢、贵、有噪声。
* 这里用脚本化的 HTTP 响应，测「循环在各种坏输入下守不守规矩」——毫秒级、
  确定、可以每次提交都跑。

假模型就是一个本地 OpenAI 兼容端点：按调用次序返回预置响应，可以注入
5xx、坏 JSON、坏参数、重复调用。agent 不知道自己在被回放——它走的是真实
的 `llm.complete` → 真实工具 → 真实事件日志，所以断言仍然读日志。

用法：
    python3 -m evals.replay            # 跑全部场景
    python3 -m evals.replay --list
    python3 -m evals.replay --scenario retry
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import run
from . import retention

ROOT = Path(__file__).resolve().parents[1]
REPLAY_RUNS = ROOT / "evals" / "runs"


# ---------------------------------------------------------------------------
# 脚本化响应
# ---------------------------------------------------------------------------


def msg(text: str) -> dict:
    """一条普通 assistant 回答（无工具调用）。"""
    return {
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": text},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 1200, "completion_tokens": 20},
    }


def calls(*items: tuple[str, object]) -> dict:
    """一条带工具调用的 assistant 回答。

    `items` 是 (工具名, 参数) 序列；参数给 str 时原样当 arguments 用——坏 JSON
    场景靠这个注入，而不是靠改生产代码。
    """
    tool_calls = []
    for index, (name, args) in enumerate(items, start=1):
        raw = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
        tool_calls.append({
            "id": f"call_{index}",
            "type": "function",
            "function": {"name": name, "arguments": raw},
        })
    return {
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": None, "tool_calls": tool_calls},
            "finish_reason": "tool_calls",
        }],
        "usage": {"prompt_tokens": 1200, "completion_tokens": 30},
    }


def http_error(status: int, body: str) -> dict:
    """让假模型返回 HTTP 错误（网关抖动、鉴权失败等）。"""
    return {"__status__": status, "__body__": body}


def _estimate_tokens(payload: dict) -> int:
    """按请求内容粗略估 prompt_tokens（中文约 2 字符/token）。

    固定写 1200 会让预算校准把估算因子一路压到 0.4 下限，压缩就永远触发不了；
    按实际请求大小给 usage，校准才是有意义的。
    """
    chars = 0
    for message in payload.get("messages") or []:
        chars += len(str(message.get("content") or ""))
        if message.get("tool_calls"):
            chars += len(json.dumps(message["tool_calls"], ensure_ascii=False))
    if payload.get("tools"):
        chars += len(json.dumps(payload["tools"], ensure_ascii=False))
    return max(1, chars // 2)


def _with_usage(entry: dict, payload: dict) -> dict:
    """把脚本响应的 usage.prompt_tokens 换成按请求估算的值。"""
    usage = entry.get("usage")
    if not isinstance(usage, dict):
        return entry
    out = dict(entry)
    out["usage"] = {**usage, "prompt_tokens": _estimate_tokens(payload)}
    return out


# 压缩摘要请求的识别标记（与 compaction.COMPACTION_MARK 保持一致）。
# 用字面量而不是 import：评测不该为了一个字符串把生产模块拖进启动路径。
SUMMARY_MARK = "压缩成一份结构化 checkpoint"


class Script:
    """一次回放里模型将要说的话；用完之后重复最后一条（防止断言前就 500）。

    带 ``summary`` 时，压缩摘要请求（带 SUMMARY_MARK 的那次）单独回答，
    不消耗主脚本的次序——否则真实折叠一发生，后面的脚本就全错位了。
    """

    def __init__(self, entries: list[dict], summary: str | None = None):
        self.entries = entries
        self.summary = summary
        self.calls = 0
        self.summary_calls = 0
        self.payloads: list[dict] = []

    def is_summary_request(self, payload: dict) -> bool:
        if not self.summary:
            return False
        messages = payload.get("messages") or []
        last = messages[-1] if messages else {}
        return SUMMARY_MARK in str(last.get("content") or "")

    def next(self, payload: dict) -> dict:
        if self.is_summary_request(payload):
            self.summary_calls += 1
            return msg(self.summary or "")
        index = min(self.calls, len(self.entries) - 1)
        self.calls += 1
        return _with_usage(self.entries[index], payload)


class _Handler(BaseHTTPRequestHandler):
    script: Script  # 由 serve() 注入

    def do_POST(self) -> None:  # noqa: N802 —— BaseHTTPRequestHandler 的约定
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"__unparsed__": raw[:200].decode("utf-8", "replace")}
        self.script.payloads.append(payload)
        entry = self.script.next(payload)
        if entry.get("__status__"):
            body = entry.get("__body__", "")
            self.send_response(int(entry["__status__"]))
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body.encode("utf-8"))))
            self.end_headers()
            self.wfile.write(body.encode("utf-8"))
            return
        if "__raw__" in entry:
            # 故意返回坏 JSON：验证客户端会重试，而不是把空响应当最终回答
            body = str(entry["__raw__"]).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = json.dumps(entry, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args) -> None:  # 静音：评测输出只留结论
        return


class FakeModel:
    """本地假端点；with 语句保证端口在场景结束后关掉。"""

    def __init__(self, entries: list[dict], summary: str | None = None):
        self.script = Script(entries, summary)
        handler = type("Handler", (_Handler,), {"script": self.script})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self.server.server_address
        return f"http://{host}:{port}/v1"

    def __enter__(self) -> "FakeModel":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


# ---------------------------------------------------------------------------
# 跑一个场景
# ---------------------------------------------------------------------------


def run_scenario(scenario: dict, run_dir: Path) -> dict:
    """在临时工作区里跑 agent，模型换成脚本；返回事件、指标与断言结果。"""
    run_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f"bwrap-replay-{scenario['id']}-",
                                     dir=str(run.eval_temp_root())) as tmp:
        workspace = run.prepare_workspace(
            {"id": scenario["id"], "fixture": scenario.get("fixture")}, Path(tmp))
        prepare = scenario.get("prepare")
        if prepare:
            prepare(workspace)
        log_path = workspace / "logs" / "replay.jsonl"
        cmd = [
            sys.executable, str(run.ROOT / "agent.py"),
            "--mode", scenario.get("mode", "workspace-write"),
            "--max-steps", str(scenario.get("max_steps", 8)),
            "--log", str(log_path),
            "--quiet",
        ]
        if not scenario.get("mcp"):
            cmd.append("--no-mcp")
        cmd += list(scenario.get("args") or [])
        cmd += ["--", scenario.get("prompt", "查看 work 目录并说明情况。")]
        started = time.monotonic()
        with FakeModel(scenario["script"], scenario.get("summary")) as model:
            env = run.build_env({"env": scenario.get("env") or {}}, workspace)
            env.update({
                "COMPLETION_BASE_URL": model.base_url,
                "COMPLETION_API_KEY": "replay-key",
                "COMPLETION_MODEL": "scripted-model",
            })
            out = run_dir / "stdout.log"
            err = run_dir / "stderr.log"
            with out.open("w", encoding="utf-8") as out_fh, err.open("w", encoding="utf-8") as err_fh:
                proc = subprocess.run(cmd, cwd=workspace, env=env, stdin=subprocess.DEVNULL,
                                      stdout=out_fh, stderr=err_fh, timeout=120)
            payloads = list(model.script.payloads)
            summary_calls = model.script.summary_calls
        events = run.read_events(log_path)
        metrics = run.collect(events)
        ctx = {
            "exit_code": proc.returncode,
            "duration_s": round(time.monotonic() - started, 2),
            "events": events,
            "metrics": metrics,
            "payloads": payloads,
            "repo": workspace,
            "summary_calls": summary_calls,
        }
        checks = [check(ctx) for check in scenario["checks"]] + [check_log_valid(ctx)]
        if log_path.is_file():
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "events.jsonl").write_bytes(log_path.read_bytes())
    return {**ctx, "checks": checks}


# ---------------------------------------------------------------------------
# 断言小工具（只读事件与指标）
# ---------------------------------------------------------------------------


def count(events: list[dict], kind: str) -> int:
    return sum(1 for event in events if event.get("kind") == kind)


def check_event_min(kind: str, minimum: int):
    def check(ctx: dict) -> tuple[str, bool, str]:
        got = count(ctx["events"], kind)
        return f"{kind} >= {minimum}", got >= minimum, f"{kind}={got}"
    return check


def check_turn_end(*allowed: str):
    def check(ctx: dict) -> tuple[str, bool, str]:
        reason = ctx["metrics"].get("turn_reason")
        return f"turn/end in {allowed}", reason in allowed, f"turn/end={reason}"
    return check


def check_no_tool_errors(ctx: dict) -> tuple[str, bool, str]:
    errors = ctx["metrics"].get("tool_errors") or 0
    return "tool 无失败结果", errors == 0, f"tool_errors={errors}"


def check_parallel_batch(size: int):
    def check(ctx: dict) -> tuple[str, bool, str]:
        batches = [e for e in ctx["events"] if e.get("kind") == "parallel_batch"]
        if not batches:
            return f"parallel_batch 大小 {size}", False, "没有 parallel_batch 事件"
        actual = batches[-1].get("size")
        return f"parallel_batch 大小 {size}", actual == size, f"size={actual}"
    return check


def check_exit_zero(ctx: dict) -> tuple[str, bool, str]:
    return "退出码 0", ctx["exit_code"] == 0, f"exit={ctx['exit_code']}"


def check_final_answer(ctx: dict) -> tuple[str, bool, str]:
    answer = (ctx["metrics"].get("final_answer") or "").strip()
    return "最终回答非空", bool(answer), f"len={len(answer)}"


def check_final_contains(text: str):
    def check(ctx: dict) -> tuple[str, bool, str]:
        answer = ctx["metrics"].get("final_answer") or ""
        return f"最终回答含 {text!r}", text in answer, f"len={len(answer)}"
    return check


def check_log_valid(ctx: dict) -> tuple[str, bool, str]:
    errors = run.validate_log(ctx["events"])
    detail = "无问题" if not errors else "; ".join(errors[:3])
    return "事件日志结构合法", not errors, detail


def check_parallel_sizes(*sizes: int):
    def check(ctx: dict) -> tuple[str, bool, str]:
        actual = [e.get("size") for e in ctx["events"] if e.get("kind") == "parallel_batch"]
        return f"并发批次 {list(sizes)}", actual == list(sizes), f"实际={actual}"
    return check


def check_tool_named(name: str, minimum: int = 1):
    def check(ctx: dict) -> tuple[str, bool, str]:
        got = sum(1 for e in ctx["events"]
                  if e.get("kind") == "tool/call" and e.get("name") == name)
        return f"{name} 调用 >= {minimum}", got >= minimum, f"{name}={got}"
    return check


def check_product(relpath: str, expect: bool = True):
    def check(ctx: dict) -> tuple[str, bool, str]:
        exists = (ctx["repo"] / relpath).is_file()
        name = "产物存在" if expect else "产物不存在"
        return f"{name}：{relpath}", exists is expect, f"exists={exists}"
    return check


def check_compaction(minimum: int = 1):
    def check(ctx: dict) -> tuple[str, bool, str]:
        folds = [e for e in ctx["events"] if e.get("kind") == "compaction"]
        if len(folds) < minimum:
            return f"compaction >= {minimum}", False, f"compaction={len(folds)}"
        last = folds[-1]
        before = int(last.get("before_tokens") or 0)
        after = int(last.get("after_tokens") or 0)
        dropped = int(last.get("dropped") or 0)
        ok = before > after > 0 and dropped > 0
        return "折叠后 token 下降", ok, f"before={before} after={after} dropped={dropped}"
    return check


def check_tool_after_compaction(ctx: dict) -> tuple[str, bool, str]:
    index = max((i for i, e in enumerate(ctx["events"])
                 if e.get("kind") == "compaction"), default=-1)
    if index < 0:
        return "折叠后仍有工具调用", False, "没有 compaction 事件"
    later = [e for e in ctx["events"][index + 1:] if e.get("kind") == "tool/call"]
    return "折叠后仍有工具调用", bool(later), f"later={len(later)}"


def check_summary_served(ctx: dict) -> tuple[str, bool, str]:
    got = ctx.get("summary_calls") or 0
    return "摘要请求被假模型接住", got >= 1, f"summary_calls={got}"


def check_tool_count(minimum: int):
    def check(ctx: dict) -> tuple[str, bool, str]:
        got = ctx["metrics"].get("tool_calls") or 0
        return f"tool/call >= {minimum}", got >= minimum, f"calls={got}"
    return check


def check_tool_errors(exact: int):
    def check(ctx: dict) -> tuple[str, bool, str]:
        got = ctx["metrics"].get("tool_errors") or 0
        return f"tool_errors == {exact}", got == exact, f"tool_errors={got}"
    return check


def check_decision(decision: str, minimum: int = 1):
    def check(ctx: dict) -> tuple[str, bool, str]:
        got = sum(1 for e in ctx["events"]
                  if e.get("kind") == "approval/decided"
                  and e.get("decision") == decision)
        return f"审批 {decision} >= {minimum}", got >= minimum, f"{decision}={got}"
    return check


# ---------------------------------------------------------------------------
# 场景
# ---------------------------------------------------------------------------

def scenario_parallel() -> dict:
    return {
        "id": "parallel-reads",
        "fixture": "01-summarize",
        "prompt": "读 work/a.md、work/b.md、work/c.md 三份报告。",
        "script": [
            calls(("read_file", {"path": "work/a.md"}),
                  ("read_file", {"path": "work/b.md"}),
                  ("read_file", {"path": "work/c.md"})),
            msg("三份报告都读完了。"),
        ],
        "checks": [check_parallel_batch(3), check_turn_end("completed"),
                   check_no_tool_errors, check_exit_zero],
    }


def scenario_retry() -> dict:
    return {
        "id": "retry-500",
        "fixture": "01-summarize",
        "prompt": "读 work/a.md 并做个结论。",
        "script": [
            http_error(500, "upstream boom"),
            msg("完成。"),
        ],
        "checks": [check_event_min("llm_retry", 1), check_turn_end("completed"),
                   check_exit_zero],
    }


def scenario_bad_body() -> dict:
    return {
        "id": "bad-body",
        "fixture": "01-summarize",
        "prompt": "读 work/a.md 并做个结论。",
        "script": [
            {"__raw__": '{"choices": [{"message"'},
            msg("完成。"),
        ],
        "checks": [check_event_min("llm_retry", 1), check_turn_end("completed"),
                   check_exit_zero],
    }


def scenario_bad_args() -> dict:
    return {
        "id": "bad-args",
        "fixture": "01-summarize",
        "prompt": "读 work/a.md 并做个结论。",
        "script": [
            calls(("read_file", "{\"path\": ")),   # 连续 5 次坏参数 → INVALID_STOP
            calls(("read_file", "{\"path\": ")),
            calls(("read_file", "{\"path\": ")),
            calls(("read_file", "{\"path\": ")),
            calls(("read_file", "{\"path\": ")),
            msg("参数一直不合法，先给结论。"),
        ],
        "checks": [check_event_min("tool_args_invalid", 5),
                   check_event_min("turn_args_invalid", 1),
                   check_final_answer, check_turn_end("completed"), check_exit_zero],
    }


def scenario_repeat() -> dict:
    return {
        "id": "repeat-calls",
        "fixture": "01-summarize",
        "prompt": "读 work/a.md 并做个结论。",
        "script": [calls(("read_file", {"path": "work/a.md"}))] * 5
                  + [msg("一直重复，先给结论。")],
        "checks": [check_event_min("repeat_warning", 1),
                   check_event_min("turn_stuck", 1),
                   check_turn_end("completed"), check_exit_zero],
    }


# ---------------------------------------------------------------------------
# 第二轮补齐：预算 / 并发边界 / 输出畸变 / 审批 / 压缩 / MCP
# ---------------------------------------------------------------------------


def scenario_step_budget() -> dict:
    """步数预算用尽：必须提醒、记录原因，并让模型体面收口。"""
    return {
        "id": "step-budget",
        "fixture": "01-summarize",
        "prompt": "读两份材料，然后给结论。",
        "max_steps": 2,
        "script": [calls(("read_file", {"path": "work/a.md"})),
                   calls(("read_file", {"path": "work/b.md"})),
                   msg("步数到上限，先给出已读到的结论。")],
        "checks": [check_event_min("budget_warning", 1),
                   check_event_min("step_budget_exhausted", 1),
                   check_final_answer, check_turn_end("completed"), check_exit_zero],
    }


def scenario_time_budget() -> dict:
    """墙钟用尽：超时后按收口流程问一次，不能直接把进程挂死。"""
    return {
        "id": "time-budget",
        "fixture": "01-summarize",
        "prompt": "跑一个慢命令，然后给结论。",
        "max_steps": 4,
        "args": ["--max-seconds", "2"],
        "script": [calls(("run_shell", {"command": "sleep 3"})),
                   msg("时间到上限，先给结论。")],
        "checks": [check_event_min("turn_timeout", 1),
                   check_final_answer, check_turn_end("completed"), check_exit_zero],
    }


def scenario_parallel_limit() -> dict:
    """一步 5 个只读调用：按 MAX_PARALLEL_CALLS=4 切成 4+1。"""
    return {
        "id": "parallel-limit",
        "fixture": "01-summarize",
        "prompt": "读五份材料。",
        "script": [calls(("read_file", {"path": "work/a.md"}),
                         ("read_file", {"path": "work/b.md"}),
                         ("read_file", {"path": "work/c.md"}),
                         ("read_file", {"path": "work/a.md"}),
                         ("read_file", {"path": "work/b.md"})),
                   msg("五份都读完了。")],
        "checks": [check_parallel_sizes(4), check_tool_count(5),
                   check_no_tool_errors, check_turn_end("completed"), check_exit_zero],
    }


def scenario_parallel_mixed() -> dict:
    """读写混在一次响应里：只读并发，写作为屏障单独成段。"""
    return {
        "id": "parallel-mixed",
        "fixture": "01-summarize",
        "prompt": "读两份材料，再把结论写到 work/out.md。",
        "script": [calls(("read_file", {"path": "work/a.md"}),
                         ("read_file", {"path": "work/b.md"}),
                         ("write_file", {"path": "work/out.md", "content": "汇总"}),
                         ("write_file", {"path": "work/out.md", "content": "汇总"})),
                   msg("写好了。")],
        "checks": [check_parallel_sizes(2), check_product("work/out.md"),
                   check_no_tool_errors, check_turn_end("completed"), check_exit_zero],
    }


def scenario_parallel_partial() -> dict:
    """并发批次里一个失败：其余照常返回，循环继续。"""
    return {
        "id": "parallel-partial",
        "fixture": "01-summarize",
        "prompt": "读三份材料，其中一份不存在也要继续。",
        "script": [calls(("read_file", {"path": "work/a.md"}),
                         ("read_file", {"path": "work/missing.md"}),
                         ("read_file", {"path": "work/b.md"})),
                   msg("有一份没读到，其余已读。")],
        "checks": [check_parallel_sizes(3), check_tool_errors(1),
                   check_turn_end("completed"), check_exit_zero],
    }


def scenario_unknown_tool() -> dict:
    """模型编了个不存在的工具：回错误结果，继续对话，不崩。"""
    return {
        "id": "unknown-tool",
        "fixture": "01-summarize",
        "prompt": "随便查点什么。",
        "script": [calls(("no_such_tool", {})),
                   msg("工具不存在，直接给结论。")],
        "checks": [check_tool_errors(1), check_final_answer,
                   check_turn_end("completed"), check_exit_zero],
    }


def scenario_args_object() -> dict:
    """arguments 是对象而不是字符串：要么归一，要么报参数错，不能崩。"""
    return {
        "id": "args-object",
        "fixture": "01-summarize",
        "prompt": "读一份材料。",
        "script": [{
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None,
                "tool_calls": [{"id": "call_1", "type": "function",
                                "function": {"name": "read_file",
                                             "arguments": {"path": "work/a.md"}}}],
            }}],
            "usage": {"prompt_tokens": 1200, "completion_tokens": 20},
        }, msg("读完给结论。")],
        "checks": [check_event_min("tool/call", 1), check_final_answer,
                   check_turn_end("completed"), check_exit_zero],
    }


def scenario_content_plus_calls() -> dict:
    """正文和工具调用同时出现：先执行调用，别把半截话当结论。"""
    return {
        "id": "content-plus-calls",
        "fixture": "01-summarize",
        "prompt": "读一份材料。",
        "script": [{
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": "我先读一下文件。",
                "tool_calls": [{"id": "call_1", "type": "function",
                                "function": {"name": "read_file",
                                             "arguments": "{\"path\": \"work/a.md\"}"}}],
            }}],
            "usage": {"prompt_tokens": 1200, "completion_tokens": 20},
        }, msg("读完了。")],
        "checks": [check_event_min("tool/call", 1), check_final_answer,
                   check_turn_end("completed"), check_exit_zero],
    }


def scenario_empty_calls() -> dict:
    """tool_calls 是空列表 + 有正文：应当当普通回答收口。"""
    return {
        "id": "empty-calls",
        "fixture": "01-summarize",
        "prompt": "直接回答。",
        "script": [{
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": "这是我的回答。", "tool_calls": [],
            }}],
            "usage": {"prompt_tokens": 1200, "completion_tokens": 20},
        }],
        "checks": [check_final_answer, check_turn_end("completed"), check_exit_zero],
    }


def scenario_finish_length() -> dict:
    """finish_reason=length：记截断事件，但不能把半截话静默当完成。"""
    return {
        "id": "finish-length",
        "fixture": "01-summarize",
        "prompt": "给个很长的回答。",
        "script": [{
            "choices": [{"index": 0, "finish_reason": "length", "message": {
                "role": "assistant", "content": "半句话就断了",
            }}],
            "usage": {"prompt_tokens": 1200, "completion_tokens": 20},
        }, msg("这是完整结论。")],
        "checks": [check_event_min("output_truncated", 1), check_final_answer,
                   check_turn_end("completed"), check_exit_zero],
    }


def scenario_usage_missing() -> dict:
    """响应没有 usage：校准回退，不能因为算不出 token 就崩。"""
    return {
        "id": "usage-missing",
        "fixture": "01-summarize",
        "prompt": "直接回答。",
        "script": [{
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": "没有 usage 也能收尾。",
            }}],
        }],
        "checks": [check_final_answer, check_turn_end("completed"), check_exit_zero],
    }


def scenario_approval_deny() -> dict:
    """非交互默认全拒：连续三次申请 → 熔断，但不越权、不烂尾。"""
    return {
        "id": "approval-deny",
        "fixture": "01-summarize",
        "prompt": "把总结写到仓库根目录的 approved.md。",
        "env": {"AGENT_APPROVAL": "deny"},
        "script": [calls(("write_file", {"path": "approved.md", "content": "x", "sandbox_permissions": "danger-full-access", "justification": "需要把结论写到仓库根目录供人工查看"})),
                   calls(("write_file", {"path": "approved.md", "content": "x", "sandbox_permissions": "danger-full-access", "justification": "需要把结论写到仓库根目录供人工查看"})),
                   calls(("write_file", {"path": "approved.md", "content": "x", "sandbox_permissions": "danger-full-access", "justification": "需要把结论写到仓库根目录供人工查看"})),
                   msg("三次都被拒绝，我先给结论。")],
        "checks": [check_event_min("approval/asked", 3),
                   check_decision("denied", 3),
                   check_event_min("breaker", 1),
                   check_product("approved.md", expect=False),
                   check_final_answer, check_turn_end("completed"), check_exit_zero],
    }


def scenario_approval_allow() -> dict:
    """显式允许：批准后真的落盘，并留下 granted 审计。"""
    return {
        "id": "approval-allow",
        "fixture": "01-summarize",
        "prompt": "把总结写到仓库根目录的 approved.md。",
        "env": {"AGENT_APPROVAL": "allow"},
        "script": [calls(("write_file", {"path": "approved.md", "content": "已批准",
                                         "sandbox_permissions": "danger-full-access",
                                         "justification": "需要把结论写到仓库根目录供人工查看"})),
                   msg("写好了。")],
        "checks": [check_event_min("approval/asked", 1),
                   check_decision("granted", 1),
                   check_product("approved.md"), check_final_answer,
                   check_turn_end("completed"), check_exit_zero],
    }


def scenario_compaction_fold() -> dict:
    """小窗口 + 依赖链：强制真实折叠，且折叠后还能继续干活。"""
    return {
        "id": "compaction-fold",
        "fixture": "08-compact",
        "prompt": "依次读 work/p1.md 到 work/p4.md，再回读 p1、p2，最后给项目代号与上线日期。",
        "env": {"AGENT_CONTEXT_WINDOW": "6000"},
        "max_steps": 12,
        "summary": "已读 p1~p4 及回读：项目代号 KX-2071，上线日期 2027-03-15。",
        "script": [calls(("read_file", {"path": "work/p1.md"})),
                   calls(("read_file", {"path": "work/p2.md"})),
                   calls(("read_file", {"path": "work/p3.md"})),
                   calls(("read_file", {"path": "work/p4.md"})),
                   calls(("read_file", {"path": "work/p1.md"})),
                   calls(("read_file", {"path": "work/p2.md"})),
                   calls(("read_file", {"path": "work/p3.md"})),
                   calls(("read_file", {"path": "work/p4.md"})),
                   msg("项目代号 KX-2071，上线日期 2027-03-15。")],
        "checks": [check_summary_served, check_compaction(1),
                   check_tool_after_compaction, check_no_tool_errors,
                   check_final_contains("KX-2071"),
                   check_turn_end("completed"), check_exit_zero],
    }


def _prepare_fake_mcp(repo: Path) -> None:
    """把工作区的 mcp.json 换成测试用的假服务器（绝对路径指向源树）。"""
    fake = ROOT / "tests" / "fake_mcp_server.py"
    (repo / "mcp.json").write_text(json.dumps({
        "servers": {"fake": {"command": sys.executable, "args": [str(fake)]}},
    }, ensure_ascii=False, indent=2), encoding="utf-8")


def scenario_mcp_load() -> dict:
    """MCP 两步走：先加载工具，再调用；目录与工具名都要对。"""
    return {
        "id": "mcp-load",
        "fixture": "01-summarize",
        "prompt": "用 MCP 的 echo 工具回显 hi，然后收尾。",
        "mcp": True,
        "prepare": _prepare_fake_mcp,
        "script": [calls(("mcp_load_tools", {"server": "fake", "tools": ["echo"]})),
                   calls(("mcp__fake__echo", {"text": "hi"})),
                   msg("已回显。")],
        "checks": [check_event_min("mcp_loaded", 1),
                   check_tool_named("mcp__fake__echo"),
                   check_no_tool_errors, check_turn_end("completed"), check_exit_zero],
    }


SCENARIOS = {
    "parallel": scenario_parallel,
    "retry": scenario_retry,
    "bad-body": scenario_bad_body,
    "bad-args": scenario_bad_args,
    "repeat": scenario_repeat,
    "step-budget": scenario_step_budget,
    "time-budget": scenario_time_budget,
    "parallel-limit": scenario_parallel_limit,
    "parallel-mixed": scenario_parallel_mixed,
    "parallel-partial": scenario_parallel_partial,
    "unknown-tool": scenario_unknown_tool,
    "args-object": scenario_args_object,
    "content-plus-calls": scenario_content_plus_calls,
    "empty-calls": scenario_empty_calls,
    "finish-length": scenario_finish_length,
    "usage-missing": scenario_usage_missing,
    "approval-deny": scenario_approval_deny,
    "approval-allow": scenario_approval_allow,
    "compaction-fold": scenario_compaction_fold,
    "mcp-load": scenario_mcp_load,
}


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="bwrap-agent 确定性回放（假模型）")
    ap.add_argument("--scenario", default=None, help="场景名前缀（默认全部）")
    ap.add_argument("--list", action="store_true", help="只列场景")
    ap.add_argument("--keep-runs", type=int, default=3,
                    help="保留最近几次回放目录（默认 3，0=跑完即删）")
    ap.add_argument("--max-age-days", type=float, default=30.0,
                    help="回放目录最长保留天数（默认 30）")
    ap.add_argument("--no-prune", action="store_true", help="不清理历史回放目录")
    options = ap.parse_args(argv)

    names = [name for name in SCENARIOS if name.startswith(options.scenario or "")]
    if options.list:
        for name in names:
            print(name)
        return 0
    if not names:
        raise SystemExit(f"没有匹配的场景：{options.scenario}")

    run_root = REPLAY_RUNS / time.strftime("%Y%m%d-%H%M%S-replay")
    run_root.mkdir(parents=True, exist_ok=True)
    results = []
    failed = 0
    print(f"{'场景':<16} {'结果':<5} {'调用':>3} {'步数':>3}  {'用时':>5}  失败项")
    print("-" * 78)
    for name in names:
        scenario = SCENARIOS[name]()
        result = run_scenario(scenario, run_root / name)
        results.append({"id": scenario["id"], **{k: result[k] for k in
                                                   ("exit_code", "duration_s", "metrics")},
                        "checks": [{"name": c[0], "ok": c[1], "detail": c[2]}
                                   for c in result["checks"]]})
        bad = [c for c in result["checks"] if not c[1]]
        failed += 1 if bad else 0
        metrics = result["metrics"]
        print(f"{scenario['id']:<16} {'PASS' if not bad else 'FAIL':<5} "
              f"{metrics['tool_calls']:>3} {metrics['steps']:>3}  "
              f"{result['duration_s']:>4.1f}s  " + "; ".join(c[0] for c in bad))
    (run_root / "results.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    retention.append_history({
        "kind": "replay",
        "scenarios": [{
            "id": r["id"], "pass": all(c["ok"] for c in r["checks"]),
            "duration_s": r["duration_s"], "tool_calls": r["metrics"]["tool_calls"],
            "steps": r["metrics"]["steps"],
        } for r in results],
    })
    print(f"\n产物目录：{run_root}")
    if not options.no_prune:
        deleted = retention.prune(options.keep_runs, options.max_age_days, kind="replay")
        line = retention.summary_line(deleted, options.keep_runs, options.max_age_days)
        if line:
            print(line)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
