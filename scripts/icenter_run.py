#!/usr/bin/env python3.11
"""兴小助(云端 Co-Claw) -> bwrap-agent 桥：节点侧 wrapper。

用法：
    python3.11 scripts/icenter_run.py --b64 <base64(JSON请求)> [--rid <运行ID>]

请求 JSON（除 task 外均可省略，省略即用 agent 自身默认）：
    task        : str   任务描述（必填）
    mode        : str   read-only | workspace-write | danger-full-access
                          （省略 = agent 默认 workspace-write）
    max_steps   : int   （省略 = agent 默认）
    max_seconds : float （省略 = agent 默认）
    mcp         : bool  默认 True；False 时传 --no-mcp
    task_mode   : str   generic | investigate（可选）
    session     : str   会话名，仅用于日志文件名
    timeout_s   : float wrapper 侧兜底超时（省略则按 max_seconds+120，或 1900）

成功跑完会自动清掉中间产物（<rid>.jsonl / <rid>.stdout / 本次新增 jobs 目录与 spill），
只保留 work/icenter/<rid>.result.json；失败则全部保留，加 --keep-log 可强制保留。

向 stdout 打印一行 JSON，并同时写入 work/icenter/<rid>.result.json：
    {"ok":bool,"reply":str,"reason":str,"steps":int|None,"elapsed_s":float|None,
     "log":str,"exit":int|None,"error":str|None,"stdout_tail":str,"stderr_tail":str,"rid":str}
"""
import argparse
import base64
import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGENT = ROOT / "agent.py"
LOG_DIR = ROOT / "work" / "icenter"
LOCK = LOG_DIR / ".run.lock"
DEFAULT_MAX_SECONDS = 1800  # 与 bwrap_agent/config MAX_SECONDS 默认一致


# ---- 运行结束后的中间产物清理（2026-12-27 加）----
SPILL_DIR = ROOT / "logs" / "spill"


def _snap_files(root: Path):
    """快照目录下所有文件（用于跑完 diff 出本次新增的 spill）。"""
    try:
        return {p for p in root.rglob("*") if p.is_file()}
    except Exception:  # noqa: BLE001
        return set()


def _snap_dirs(root: Path):
    try:
        return {p for p in root.iterdir() if p.is_dir()}
    except Exception:  # noqa: BLE001
        return set()


def cleanup_run(log_abs: Path, stdout_abs: Path, jobs_dir: Path,
                jobs_before: set, spill_before: set) -> dict:
    """清掉本次运行的中间产物：jsonl、stdout 快照、新增 jobs 目录、新增 spill 文件。"""
    cleaned = {"log": False, "stdout": False, "jobs": 0, "spill": 0}
    if log_abs.exists():
        try:
            log_abs.unlink()
            cleaned["log"] = True
        except Exception:  # noqa: BLE001
            pass
    if stdout_abs.exists():
        try:
            stdout_abs.unlink()
            cleaned["stdout"] = True
        except Exception:  # noqa: BLE001
            pass
    for d in sorted(_snap_dirs(jobs_dir) - jobs_before):
        try:
            shutil.rmtree(d)
            cleaned["jobs"] += 1
        except Exception:  # noqa: BLE001
            pass
    for f in sorted(_snap_files(SPILL_DIR) - spill_before):
        try:
            f.unlink()
            cleaned["spill"] += 1
        except Exception:  # noqa: BLE001
            pass
    return cleaned


def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--b64", required=True, help="base64(UTF-8 JSON)")
    ap.add_argument("--rid", default=None, help="运行ID（省略则自动生成）")
    ap.add_argument("--keep-log", action="store_true",
                    help="保留本次会话日志/jobs/spill（默认：成功跑完即清，失败保留）")
    return ap.parse_args()


def gen_rid(session):
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    tag = "".join(c for c in (session or "s") if c.isalnum() or c in "-_")[:24] or "s"
    return f"{ts}-{tag}"


def read_final(log_path: Path):
    """从会话日志里取最后一条 final_answer 及 turn/end 元信息。"""
    answer = None
    reason = None
    steps = None
    elapsed = None
    last_assistant = None
    try:
        with open(log_path, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                kind = r.get("kind")
                if kind == "final_answer" and r.get("answer") is not None:
                    answer = r.get("answer")
                elif kind == "assistant":
                    msg = r.get("message")
                    if isinstance(msg, dict) and msg.get("role") == "assistant" and msg.get("content"):
                        last_assistant = msg.get("content")
                elif kind == "turn/end":
                    reason = r.get("reason") or reason
                    steps = r.get("steps_run", r.get("steps", steps))
                    try:
                        elapsed = float(r.get("elapsed_s", elapsed))
                    except Exception:
                        pass
    except FileNotFoundError:
        pass
    if answer is None:
        answer = last_assistant
    return answer, reason, steps, elapsed


def main() -> int:
    args = parse_args()
    rid = args.rid or gen_rid(None)
    try:
        raw = base64.b64decode(args.b64).decode("utf-8")
        req = json.loads(raw)
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"ok": False, "rid": rid, "error": f"bad request: {e}"}, ensure_ascii=False))
        return 0

    if req.get("keep_log"):
        args.keep_log = True

    if not rid or rid == "auto":
        rid = gen_rid(req.get("session"))

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    result_path = LOG_DIR / f"{rid}.result.json"

    def emit(out: dict) -> None:
        try:
            with open(result_path, "w", encoding="utf-8") as f:
                json.dump(out, f, ensure_ascii=False)
                f.write("\n")
        except Exception:
            pass
        print(json.dumps(out, ensure_ascii=False))

    task = (req.get("task") or "").strip()
    if not task:
        emit({"ok": False, "rid": rid, "error": "task is empty", "reply": ""})
        return 0

    log_rel = f"work/icenter/{rid}.jsonl"
    log_abs = ROOT / log_rel

    cmd = [sys.executable, str(AGENT)]
    if req.get("mode"):
        cmd += ["--mode", str(req["mode"])]
    if req.get("max_steps") is not None:
        cmd += ["--max-steps", str(int(req["max_steps"]))]
    if req.get("max_seconds") is not None:
        cmd += ["--max-seconds", str(float(req["max_seconds"]))]
    if req.get("task_mode"):
        cmd += ["--task-mode", str(req["task_mode"])]
    if req.get("mcp") is False:
        cmd += ["--no-mcp"]
    cmd += ["--log", log_rel, task]

    env = dict(os.environ)
    env.setdefault("AGENT_APPROVAL", "deny")

    timeout_s = req.get("timeout_s")
    if timeout_s is None:
        ms = req.get("max_seconds")
        timeout_s = (float(ms) if ms else DEFAULT_MAX_SECONDS) + 120.0

    spill_before = _snap_files(SPILL_DIR)
    jobs_dir = LOG_DIR / "jobs"
    jobs_before = _snap_dirs(jobs_dir)

    started = time.time()
    timed_out = False
    with open(LOCK, "w") as lockf:
        fcntl.flock(lockf, fcntl.LOCK_EX)
        try:
            p = subprocess.run(
                cmd, cwd=str(ROOT), env=env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=timeout_s, text=True, errors="replace",
            )
            stdout, stderr, rc = p.stdout or "", p.stderr or "", p.returncode
        except subprocess.TimeoutExpired as e:
            timed_out = True
            stdout = (e.stdout or b"").decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
            stderr = (e.stderr or b"").decode("utf-8", "replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
            rc = None

    answer, reason, steps, elapsed = read_final(log_abs)
    ok = bool(answer) and not timed_out and (rc in (0, None))

    cleaned = {}
    if ok and not args.keep_log:
        cleaned = cleanup_run(log_abs, LOG_DIR / f"{rid}.stdout", jobs_dir,
                              jobs_before, spill_before)

    out = {
        "ok": ok,
        "rid": rid,
        "reply": answer or "",
        "reason": reason or ("timeout" if timed_out else ""),
        "steps": steps,
        "elapsed_s": elapsed if elapsed is not None else round(time.time() - started, 2),
        "log": log_rel,
        "exit": rc,
        "timed_out": timed_out,
        "error": None if ok else ("timeout" if timed_out else "agent produced no final answer"),
        "stdout_tail": (stdout or "")[-1500:],
        "stderr_tail": (stderr or "")[-1500:],
        "cleaned": cleaned,
    }
    emit(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
