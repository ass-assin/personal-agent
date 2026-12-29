"""通过 edw/iCenter 给人工发送故障修复结果通知。"""
from __future__ import annotations

import configparser
import datetime
import os
import tempfile
from pathlib import Path
from typing import Any

from . import edw

TZ8 = datetime.timezone(datetime.timedelta(hours=8))
NOTIFIABLE_STATUSES = frozenset({"passed", "failed", "waiting_human", "blocked"})
MAX_REASON_CHARS = 500


def _now() -> datetime.datetime:
    return datetime.datetime.now(TZ8)


def _one_line(text: Any, limit: int = MAX_REASON_CHARS) -> str:
    value = " ".join(str(text or "").split())
    if len(value) > limit:
        return value[: limit - 1] + "…"
    return value


def notifiable_items(items: list[dict]) -> list[dict]:
    """只通知真正执行过、有明确结果的工单；busy/skipped 不重复打扰人工。"""
    return [
        item
        for item in items
        if isinstance(item, dict)
        and item.get("status") in NOTIFIABLE_STATUSES
        and not item.get("busy")
        and not item.get("skipped")
    ]


def _detail(item: dict) -> str:
    status = item.get("status")
    reason = _one_line(item.get("reason"))
    blocked_reason = _one_line(item.get("blocked_reason"))
    next_action = _one_line(item.get("next_action"), 80)
    last_turn_reason = _one_line(item.get("last_turn_reason"), 80)
    parts: list[str] = []
    if status in ("waiting_human", "blocked"):
        if blocked_reason:
            parts.append(blocked_reason)
        elif reason:
            parts.append(reason)
        if next_action:
            parts.append(f"next_action={next_action}")
    else:
        if reason:
            parts.append(reason)
        if status == "failed" and last_turn_reason:
            parts.append(f"turn/end={last_turn_reason}")
    if not parts:
        parts.append("无详细信息")
    # 去重后拼接，避免 blocked_reason 与 reason 完全相同。
    seen: set[str] = set()
    unique = []
    for part in parts:
        if part and part not in seen:
            seen.add(part)
            unique.append(part)
    detail = "；".join(unique)
    if len(detail) > MAX_REASON_CHARS * 2:
        detail = detail[: MAX_REASON_CHARS * 2 - 1] + "…"
    return detail


def format_results(
    items: list[dict],
    *,
    now: datetime.datetime | None = None,
) -> str:
    """生成参考每日进展风格的修复结果文本。"""
    selected = notifiable_items(items)
    if not selected:
        return ""
    dt = now or _now()
    passed = sum(1 for item in selected if item.get("status") == "passed")
    failed = sum(1 for item in selected if item.get("status") == "failed")
    manual = len(selected) - passed - failed
    counts = []
    if passed:
        counts.append(f"成功 {passed}")
    if failed:
        counts.append(f"失败 {failed}")
    if manual:
        counts.append(f"待人工处理 {manual}")
    header = (
        f"【故障自动修复 {dt.strftime('%Y%m%d %H:%M')}】"
        f"共 {len(selected)} 单"
        + (f"：{'，'.join(counts)}" if counts else "")
    )
    labels = {
        "passed": "成功",
        "failed": "失败",
        "waiting_human": "待人工处理",
        "blocked": "阻塞",
    }
    lines = [header]
    for item in selected:
        ticket = _one_line(item.get("ticket") or "未知工单", 80)
        status = str(item.get("status") or "")
        label = labels.get(status, status or "未知")
        lines.append(f"- {ticket} | {label} | {_detail(item)}")
    return "\n".join(lines)


def _read_icenter_emp_no() -> str:
    path = Path.home() / ".config/iCenter/electron/GlobalUserConfig.ini"
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(path, encoding="utf-8")
    except (OSError, configparser.Error):
        return ""
    try:
        return parser.get("Normal", "csNormal_UserID").strip()
    except (configparser.Error, KeyError):
        return ""


def default_receivers() -> str:
    """优先环境变量，其次当前登录 iCenter 账号；返回 edw 需要的 receiver。"""
    for key in (
        "FAULT_FIX_NOTIFY_RECEIVERS",
        "FAULT_FIX_NOTIFY_RECEIVER",
        "ICENTER_EMP_NO",
    ):
        value = os.environ.get(key, "").strip()
        if value:
            return value if ":" in value else f"person:{value}"
    emp_no = _read_icenter_emp_no()
    if emp_no:
        return emp_no if ":" in emp_no else f"person:{emp_no}"
    raise RuntimeError(
        "无法确定通知收件人：请设置 FAULT_FIX_NOTIFY_RECEIVERS 或 ICENTER_EMP_NO"
    )


def _write_message(text: str) -> Path:
    fh = tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        prefix="fault-fix-notify-",
        suffix=".txt",
        delete=False,
    )
    try:
        fh.write(text)
        fh.write("\n")
        fh.flush()
    finally:
        fh.close()
    return Path(fh.name)


def send_results(
    items: list[dict],
    *,
    receivers: str | None = None,
    now: datetime.datetime | None = None,
    headline: str = "",
) -> dict[str, Any]:
    """发送一批修复结果；任何发送异常都返回 failed，不向上抛出。"""
    selected = notifiable_items(items)
    if not selected:
        return {
            "status": "not_required",
            "receivers": "",
            "tickets": [],
            "message": "",
            "error": "",
            "sent_at": None,
        }
    text = format_results(selected, now=now)
    if headline:
        text = _one_line(headline, 200) + "\n" + text
    receiver = (receivers or "").strip()
    path: Path | None = None
    try:
        receiver = receiver or default_receivers()
        path = _write_message(text)
        edw.run_text(
            "send_message",
            "--receivers",
            receiver,
            "--message",
            f"@{path}",
        )
    except Exception as exc:
        return {
            "status": "failed",
            "receivers": receiver,
            "tickets": [str(item.get("ticket") or "") for item in selected],
            "message": text,
            "error": f"{type(exc).__name__}: {exc}",
            "sent_at": None,
        }
    finally:
        if path is not None:
            try:
                path.unlink()
            except OSError:
                pass
    return {
        "status": "sent",
        "receivers": receiver,
        "tickets": [str(item.get("ticket") or "") for item in selected],
        "message": text,
        "error": "",
        "sent_at": (now or _now()).isoformat(timespec="seconds"),
    }
