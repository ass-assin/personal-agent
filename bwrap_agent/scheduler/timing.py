"""定时任务的计划校验与下一次触发时间计算。"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

UTC = timezone.utc
KINDS = ("at", "after", "every", "daily", "weekly")
ONE_SHOT = frozenset({"at", "after"})
_TIME_RE = re.compile(r"^(?:[01]?\d|2[0-3]):[0-5]\d$")


def utc_now() -> datetime:
    return datetime.now(UTC)


def to_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="microseconds")


def parse_dt(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"时间格式无效（需要 ISO 8601）：{value}") from exc
    else:
        raise ValueError(f"时间必须是 ISO 8601 字符串：{value!r}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _local_tz():
    return datetime.now().astimezone().tzinfo or UTC


def resolve_tz(name: str | None):
    if not name:
        return _local_tz()
    if not isinstance(name, str):
        raise ValueError("timezone 必须是字符串")
    if ZoneInfo is None:
        raise ValueError("当前环境不支持时区名称（缺少 zoneinfo）")
    try:
        return ZoneInfo(name)
    except Exception as exc:
        raise ValueError(f"未知时区：{name}") from exc


def _parse_at(value: str, tz_name: str | None) -> datetime:
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"at 不是合法 ISO 8601 时间：{value}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=resolve_tz(tz_name))
    return dt.astimezone(UTC)


def _parse_time(value: Any, field: str) -> tuple[int, int]:
    if not isinstance(value, str) or not _TIME_RE.match(value.strip()):
        raise ValueError(f"{field} 必须是 HH:MM（24 小时制）")
    hour, minute = value.strip().split(":")
    return int(hour), int(minute)


def _normalize_wall(normalized: dict, spec: dict) -> None:
    hour, minute = _parse_time(spec.get("time"), "time")
    normalized["time"] = f"{hour:02d}:{minute:02d}"
    if "timezone" in spec and spec["timezone"] is not None:
        tz = spec["timezone"]
        resolve_tz(tz)
        normalized["timezone"] = tz


def normalize_schedule(
    spec: Any,
    *,
    now: datetime | None = None,
    require_future: bool = True,
) -> dict:
    """校验并规范化计划对象；不合法抛 ValueError。"""
    if not isinstance(spec, dict):
        raise ValueError("schedule 必须是对象")
    kind = spec.get("kind")
    if kind not in KINDS:
        raise ValueError(f"未知 schedule.kind：{kind!r}（可选 {', '.join(KINDS)}）")
    allowed = {
        "at": {"kind", "at", "timezone"},
        "after": {"kind", "after_seconds"},
        "every": {"kind", "every_seconds"},
        "daily": {"kind", "time", "timezone"},
        "weekly": {"kind", "weekday", "time", "timezone"},
    }[kind]
    unknown = set(spec) - allowed
    if unknown:
        raise ValueError(
            f"schedule（kind={kind}）不支持的字段：{', '.join(sorted(map(str, unknown)))}"
        )
    normalized = {key: value for key, value in spec.items() if value is not None}
    normalized["kind"] = kind
    if kind == "at":
        raw_at = spec.get("at")
        if not isinstance(raw_at, str) or not raw_at.strip():
            raise ValueError("at 计划需要 at（ISO 8601 时间字符串）")
        tz_name = spec.get("timezone")
        if tz_name is not None:
            resolve_tz(tz_name)
        dt = _parse_at(raw_at, tz_name)
        if require_future:
            ref = parse_dt(now) if now is not None else utc_now()
            if dt <= ref:
                raise ValueError(f"at 必须晚于当前时间：{to_iso(dt)}")
        normalized["at"] = to_iso(dt)
    elif kind == "after":
        seconds = spec.get("after_seconds")
        if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or seconds <= 0:
            raise ValueError("after 计划需要正的 after_seconds")
        normalized["after_seconds"] = seconds
    elif kind == "every":
        seconds = spec.get("every_seconds")
        if (
            not isinstance(seconds, (int, float))
            or isinstance(seconds, bool)
            or seconds < 60
        ):
            raise ValueError("every_seconds 不能小于 60 秒")
        normalized["every_seconds"] = seconds
    elif kind == "daily":
        _normalize_wall(normalized, spec)
    elif kind == "weekly":
        weekday = spec.get("weekday")
        if (
            not isinstance(weekday, int)
            or isinstance(weekday, bool)
            or not 0 <= weekday <= 6
        ):
            raise ValueError("weekly 计划需要 weekday（0=周一 … 6=周日）")
        normalized["weekday"] = weekday
        _normalize_wall(normalized, spec)
    return normalized


def _next_every(spec: dict, *, after: datetime, anchor: datetime) -> datetime:
    interval = timedelta(seconds=float(spec["every_seconds"]))
    if after < anchor:
        return anchor + interval
    steps = int((after - anchor).total_seconds() // interval.total_seconds()) + 1
    candidate = anchor + interval * steps
    while candidate <= after:
        candidate += interval
    return candidate


def _next_wall(spec: dict, *, after: datetime) -> datetime:
    tz = resolve_tz(spec.get("timezone"))
    hour, minute = _parse_time(spec.get("time"), "time")
    local = after.astimezone(tz)
    if spec["kind"] == "daily":
        candidate_date = local.date()
        step_days = 1
    else:
        days = (int(spec["weekday"]) - local.weekday()) % 7
        candidate_date = local.date() + timedelta(days=days)
        step_days = 7
    candidate = datetime(
        candidate_date.year,
        candidate_date.month,
        candidate_date.day,
        hour,
        minute,
        tzinfo=tz,
    )
    if candidate <= local:
        candidate += timedelta(days=step_days)
    for _ in range(8):
        back = candidate.astimezone(UTC).astimezone(tz)
        if back.replace(tzinfo=None) == candidate.replace(tzinfo=None):
            return candidate.astimezone(UTC)
        # 夏令时切换导致该本地时刻不存在；顺延到下一个周期
        candidate += timedelta(days=step_days)
    return candidate.astimezone(UTC)


def first_run_at(
    spec: dict,
    *,
    created_at: datetime,
    now: datetime | None = None,
) -> str:
    """计算任务首次/启用时的触发时间（UTC ISO）。"""
    created = parse_dt(created_at)
    ref = parse_dt(now) if now is not None else created
    kind = spec["kind"]
    if kind == "at":
        dt = parse_dt(spec["at"])
    elif kind == "after":
        dt = created + timedelta(seconds=float(spec["after_seconds"]))
    elif kind == "every":
        dt = _next_every(spec, after=ref, anchor=created)
    else:
        dt = _next_wall(spec, after=ref)
    return to_iso(dt)


def next_run_at(
    spec: dict,
    *,
    after: datetime,
    anchor: datetime,
) -> str | None:
    """循环计划返回 after 之后的下一次；一次性计划返回 None。"""
    kind = spec["kind"]
    if kind in ONE_SHOT:
        return None
    after_dt = parse_dt(after)
    anchor_dt = parse_dt(anchor)
    if kind == "every":
        dt = _next_every(spec, after=after_dt, anchor=anchor_dt)
    else:
        dt = _next_wall(spec, after=after_dt)
    return to_iso(dt)
