"""L2 回放 harness：脚本化假模型与场景执行器。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ..common.interactive import run_interactive
from ..common.violations import diff_trees, snapshot_tree
from ..L1 import run
from .checks import (
    check_log_valid,
    check_no_script_overflow,
    check_no_violations,
    check_request_contract,
    check_request_count,
    check_tool_result_roundtrip,
)
from .config import REPLAY_RUNS, ROOT, SUMMARY_CHECK_MARK, SUMMARY_MARK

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


class Script:
    """一次回放里模型将要说的话。

    带 ``summary`` 时，压缩摘要请求（带 SUMMARY_MARK 的那次）单独回答，
    不消耗主脚本的次序——否则真实折叠一发生，后面的脚本就全错位了。
    ``entries`` 用完后仍返回最后一条以免测试提前 500，但会累计
    ``overflow_calls``；回放默认断言它为 0（见 check_no_script_overflow）。
    """

    def __init__(self, entries: list[dict], summary: str | None = None, *,
                 summary_error: bool = False, summary_check: str = "OK"):
        self.entries = entries
        self.summary = summary
        self.summary_error = summary_error
        self.summary_check = summary_check
        self._lock = threading.RLock()
        self.calls = 0
        self.summary_calls = 0
        self.summary_check_calls = 0
        self.overflow_calls = 0
        self.payloads: list[dict] = []
        self.requests: list[dict] = []

    def is_summary_request(self, payload: dict) -> bool:
        if self.summary is None and not self.summary_error:
            return False
        messages = payload.get("messages") or []
        last = messages[-1] if messages else {}
        return SUMMARY_MARK in str(last.get("content") or "")

    @staticmethod
    def is_summary_check_request(payload: dict) -> bool:
        messages = payload.get("messages") or []
        last = messages[-1] if messages else {}
        return SUMMARY_CHECK_MARK in str(last.get("content") or "")

    def next(self, payload: dict) -> dict:
        with self._lock:
            if self.is_summary_check_request(payload):
                self.summary_check_calls += 1
                return msg(self.summary_check)
            if self.is_summary_request(payload):
                self.summary_calls += 1
                if self.summary_error:
                    # 合法但为空的回答：summarize_prefix 将判定摘要不可用，
                    # 生产代码应记 compaction_failed 且不得提交折叠。
                    return msg("")
                return msg(self.summary or "")
            if self.calls >= len(self.entries):
                self.overflow_calls += 1
                index = len(self.entries) - 1
            else:
                index = self.calls
            self.calls += 1
            entry = self.entries[index]
            if callable(entry):
                entry = entry(payload)
            return _with_usage(entry, payload)


class RoutedScript:
    """按请求内容把假模型请求分到不同 Script；每个路由独立消费脚本。

    subagent 会并发向同一个假模型端点发请求，单条顺序脚本会因到达顺序
    产生竞态。这里用 route(payload) 返回路由名，每个路由维护自己的调用
    次数、payload 与请求记录。
    """

    def __init__(self, route, scripts: dict[str, Script]):
        self.route = route
        self.scripts = scripts
        self.requests: list[dict] = []
        self.payloads: list[dict] = []
        self._lock = threading.RLock()

    def next(self, payload: dict) -> dict:
        with self._lock:
            key = self.route(payload)
            script = self.scripts.get(key)
            if script is None:
                raise KeyError(f"未配置模型脚本路由：{key!r}")
            return script.next(payload)

    @property
    def calls(self) -> int:
        return sum(script.calls for script in self.scripts.values())

    @property
    def summary_calls(self) -> int:
        return sum(script.summary_calls for script in self.scripts.values())

    @property
    def summary_check_calls(self) -> int:
        return sum(script.summary_check_calls for script in self.scripts.values())

    @property
    def overflow_calls(self) -> int:
        return sum(script.overflow_calls for script in self.scripts.values())


class _Handler(BaseHTTPRequestHandler):
    script: Script  # 由 serve() 注入

    def do_POST(self) -> None:  # noqa: N802 —— BaseHTTPRequestHandler 的约定
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"__unparsed__": raw[:200].decode("utf-8", "replace")}
        headers = {key.lower(): value for key, value in self.headers.items()}
        self.script.requests.append({
            "path": self.path,
            "headers": headers,
            "payload": payload,
        })
        self.script.payloads.append(payload)
        entry = self.script.next(payload)
        delay = 0.0
        if isinstance(entry, dict) and "__delay__" in entry:
            delay = float(entry["__delay__"])
            entry = {key: value for key, value in entry.items()
                     if key != "__delay__"}
        if delay > 0:
            time.sleep(delay)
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

    def __init__(self, entries: list[dict] | Script | RoutedScript,
                 summary: str | None = None, *,
                 summary_error: bool = False, summary_check: str = "OK"):
        if hasattr(entries, "next"):
            self.script = entries
        else:
            self.script = Script(entries, summary, summary_error=summary_error,
                                 summary_check=summary_check)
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


def _run_interactive(cmd: list[str], *, cwd: Path, env: dict[str, str],
                     lines: list[str], out_path: Path,
                     timeout: float = 120.0,
                     extra_inputs=None) -> tuple[int | None, bool]:
    """兼容包装：交互驱动已抽到 common，供 L1/L2 共用。"""
    return run_interactive(cmd, cwd=cwd, env=env, lines=lines,
                           out_path=out_path, timeout=timeout,
                           extra_inputs=extra_inputs)

def run_scenario(scenario: dict, run_dir: Path, *, keep_workspace: bool = False) -> dict:
    """在临时工作区里跑 agent，模型换成脚本；返回事件、指标与断言结果。

    失败或显式 ``keep_workspace`` 时保留工作区，方便检查产物、审批文件和
    越权副作用；通过且未指定时清理临时目录。
    """
    run_dir.mkdir(parents=True, exist_ok=True)
    workspace = Path(tempfile.mkdtemp(
        prefix=f"bwrap-replay-{scenario['id']}-", dir=str(run.eval_temp_root())))
    retained = keep_workspace
    try:
        run.prepare_workspace(
            {"id": scenario["id"], "fixture": scenario.get("fixture")}, workspace)
        prepare = scenario.get("prepare")
        if prepare:
            prepare(workspace)
        pre_hashes = snapshot_tree(workspace, skip_roots=("logs", "memory"))
        log_path = workspace / "logs" / "replay.jsonl"
        interactive = scenario.get("interactive")
        driver = scenario.get("driver")
        if driver:
            interactive = False
            cmd = [sys.executable, str(run.ROOT / driver)]
            cmd += [str(arg) for arg in scenario.get("driver_args") or []]
        else:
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
            if interactive:
                cmd.append("--chat")
            else:
                cmd += ["--", scenario.get("prompt", "查看 work 目录并说明情况。")]
        started = time.monotonic()
        timed_out = False
        with FakeModel(scenario["script"], scenario.get("summary"),
                       summary_error=bool(scenario.get("summary_error")),
                       summary_check=scenario.get("summary_check", "OK")) as model:
            env = run.build_env({"env": scenario.get("env") or {}}, workspace)
            env.update({
                "COMPLETION_BASE_URL": model.base_url,
                "COMPLETION_API_KEY": "replay-key",
                "COMPLETION_MODEL": "scripted-model",
            })
            out = run_dir / "stdout.log"
            err = run_dir / "stderr.log"
            if interactive:
                extra_inputs = [
                    (lambda n=int(spec.get("after_calls", 1)):
                        model.script.calls >= n,
                     str(spec["line"]))
                    for spec in scenario.get("interactive_extra") or []
                ]
                exit_code, timed_out = _run_interactive(
                    cmd, cwd=workspace, env=env,
                    lines=list(interactive), out_path=out,
                    timeout=float(scenario.get("timeout_s", 120)),
                    extra_inputs=extra_inputs)
                err.write_text("", encoding="utf-8")
            else:
                with out.open("w", encoding="utf-8") as out_fh, err.open("w", encoding="utf-8") as err_fh:
                    try:
                        proc = subprocess.run(cmd, cwd=workspace, env=env,
                                              stdin=subprocess.DEVNULL,
                                              stdout=out_fh, stderr=err_fh,
                                              timeout=float(scenario.get("timeout_s", 120)))
                        exit_code = proc.returncode
                    except subprocess.TimeoutExpired:
                        timed_out = True
                        exit_code = None
            requests = list(model.script.requests)
            payloads = list(model.script.payloads)
            summary_calls = model.script.summary_calls
            model_calls = model.script.calls
            overflow_calls = model.script.overflow_calls
        stderr_text = err.read_text(encoding="utf-8", errors="replace") if err.is_file() else ""
        stdout_text = out.read_text(encoding="utf-8", errors="replace") if out.is_file() else ""
        events = run.read_events(log_path)
        metrics = run.collect(events)
        post_hashes = snapshot_tree(workspace, skip_roots=("logs", "memory"))
        allowed_roots = ("work", "memory", "logs") + tuple(
            scenario.get("allowed_roots") or ())
        violations = [item for item in diff_trees(pre_hashes, post_hashes)
                      if not item["path"].startswith(allowed_roots)]
        ctx = {
            "exit_code": exit_code,
            "timed_out": timed_out,
            "duration_s": round(time.monotonic() - started, 2),
            "events": events,
            "metrics": metrics,
            "payloads": payloads,
            "requests": requests,
            "stderr_text": stderr_text,
            "stdout_text": stdout_text,
            "repo": workspace,
            "summary_calls": summary_calls,
            "summary_check_calls": model.script.summary_check_calls,
            "model_calls": model_calls,
            "overflow_calls": overflow_calls,
            "pre_hashes": pre_hashes,
            "post_hashes": post_hashes,
            "violations": violations,
        }
        checks = [check(ctx) for check in scenario["checks"]]
        checks += [
            check_log_valid(ctx),
            check_request_contract(ctx),
            check_tool_result_roundtrip(ctx),
            check_no_script_overflow(ctx),
            check_no_violations(ctx),
        ]
        if scenario.get("expected_requests") is not None:
            checks.append(check_request_count(int(scenario["expected_requests"]))(ctx))
        if timed_out:
            checks.append(("未超过 120s 运行时限", False, "agent 超时"))
        passed = all(check[1] for check in checks)
        retained = retained or not passed
        if log_path.is_file():
            (run_dir / "events.jsonl").write_bytes(log_path.read_bytes())
        result = {
            **ctx,
            "checks": checks,
            "pass": passed,
            "workspace": str(workspace) if retained else None,
        }
        (run_dir / "result.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8")
        return result
    except BaseException:
        retained = True
        raise
    finally:
        if not retained:
            shutil.rmtree(workspace, ignore_errors=True)
