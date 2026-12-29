"""edw CLI 的最小封装：统一 JSON/TSV 解析与有限重试。

不依赖 bwrap_agent 内部模块；所有失败只抛 RuntimeError，且错误文本会截断，
避免把完整命令输出（可能含日志/凭据）写进上下文或审计文件。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV_CANDIDATES = [
    Path.home() / "tmp/venv/log/agent/.env",
    ROOT / ".env",
]
THROTTLE_RE = re.compile(
    r"429|Too Many Requests|限流|频繁|too many|timeout|timed out|超时|系统繁忙|rate limit",
    re.I,
)


def _load_env_file(path: Path) -> None:
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
    except OSError:
        pass


def load_env() -> None:
    for p in ENV_CANDIDATES:
        if p.exists():
            _load_env_file(p)


def edw_path() -> str:
    found = shutil.which("edw")
    if found:
        return found
    candidate = Path.home() / ".local/bin/edw"
    if candidate.exists():
        return str(candidate)
    return "edw"


def _run_edw(*args: str, timeout: int = 180) -> subprocess.CompletedProcess:
    load_env()
    return subprocess.run(
        [edw_path(), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
    )


def json_from(text: str | None):
    """从可能带日志前缀的 stdout 里提取最后一个合法 JSON 值。"""
    s = (text or "").strip()
    # RDC 的部分字段值会带未转义的控制字符（例如换行），严格模式会整段解析失败。
    dec = json.JSONDecoder(strict=False)
    best = None
    for i, ch in enumerate(s):
        if ch not in "{[":
            continue
        try:
            obj, end = dec.raw_decode(s[i:])
        except Exception:
            continue
        pos = i + end
        if best is None or pos > best[1]:
            best = (obj, pos)
    if best is None:
        raise ValueError("输出中没有合法 JSON")
    return best[0]


def _brief(proc: subprocess.CompletedProcess) -> str:
    out = (proc.stderr or proc.stdout or "").strip()
    return out[-300:] if out else ""


def edw_retry(*args: str, tries: int = 3, delays=(5, 12, 25), timeout: int = 180):
    """对 edw 调用做有限重试；返回最后一次 CompletedProcess。"""
    tries = max(1, int(tries))
    last = None
    for i in range(tries):
        try:
            last = _run_edw(*args, timeout=timeout)
        except Exception as e:
            last = subprocess.CompletedProcess([edw_path(), *args], 1, "", f"{type(e).__name__}: {e}")
        if last.returncode == 0 and not THROTTLE_RE.search((last.stdout or "") + (last.stderr or "")):
            return last
        if i < tries - 1:
            time.sleep(delays[i] if i < len(delays) else delays[-1])
    return last


def run_json(*args: str, tries: int = 3, delays=(5, 12), timeout: int = 180):
    """调用返回 JSON 的 edw 命令；接口错误/不可解析时按次数重试。"""
    tries = max(1, int(tries))
    last_err = "未知错误"
    for i in range(tries):
        try:
            proc = _run_edw(*args, timeout=timeout)
            if proc.returncode != 0:
                raise RuntimeError(f"rc={proc.returncode} {_brief(proc)[:200]}")
            data = json_from(proc.stdout)
            if isinstance(data, dict) and data.get("error"):
                raise RuntimeError(str(data.get("error"))[:200])
            return data
        except Exception as e:
            last_err = f"{type(e).__name__}: {str(e)[:200]}"
            if i < tries - 1:
                time.sleep(delays[i] if i < len(delays) else delays[-1])
    raise RuntimeError(f"edw 调用失败（已尝试 {tries} 次）: {last_err}")


def run_text(*args: str, tries: int = 3, delays=(5, 12, 25), timeout: int = 180):
    proc = edw_retry(*args, tries=tries, delays=delays, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"edw 调用失败 rc={proc.returncode}: {_brief(proc)[:200]}")
    return proc.stdout or ""
