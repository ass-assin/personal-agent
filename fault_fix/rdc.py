"""RDC 故障单（chgRequest）查询与字段解析。"""
from __future__ import annotations

import html
import re

from . import edw

WORKSPACE = "TCF"
TASK_TYPE = "chgRequest"
STATES = ("实施中", "待审核")


def display_value(value) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):
        for k in ("nameZh", "nameDisplayLongZh", "nameDisplayLong", "name", "employeeNo",
                  "employeeId", "jobNumber", "email"):
            if value.get(k):
                return str(value[k])
        return ""
    if isinstance(value, list):
        return ", ".join(x for x in (display_value(v) for v in value) if x)
    return str(value)


def strip_html(value) -> str:
    if not value:
        return ""
    s = str(value)
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"[ \t\r\f\v]+", " ", s).strip()


def build_candidates_sql(states=STATES, role: str = "all") -> str:
    state_list = ",".join("'%s'" % s.replace("'", "''") for s in states)
    if role == "locator":
        me = "BugConfirmer = @me"
    elif role == "owner":
        me = "System_AssignedTo = @me"
    else:
        me = "(BugConfirmer = @me or System_AssignedTo = @me)"
    return (
        "select System_Id,System_Title,System_State from chgRequest "
        f"where System_State in ({state_list}) and {me} "
        "order by System_ChangedDate desc"
    )


def _unwrap(data):
    if isinstance(data, dict):
        for key in ("workItem", "item", "data"):
            inner = data.get(key)
            if isinstance(inner, dict) and inner.get("fields"):
                return inner
    return data


def parse_work_item(data: dict) -> dict:
    data = _unwrap(data)
    fields = {}
    for f in data.get("fields", []) or []:
        if not isinstance(f, dict):
            continue
        key = f.get("key") or f.get("fieldKey") or f.get("name")
        if key:
            fields[key] = f.get("value")

    def val(*names):
        for n in names:
            if n in fields:
                return display_value(fields[n])
        return ""

    return {
        "id": val("System_Id") or str(data.get("id") or ""),
        "type": val("System_WorkItemType", "WorkItemType") or TASK_TYPE,
        "title": val("System_Title", "Title"),
        "state": val("System_State"),
        "major_type": val("ChangeMajorType"),
        "creator": val("System_CreatedBy"),
        "discoverer": val("Discoverer"),
        "created": val("System_CreatedDate"),
        "description": strip_html(fields.get("System_Description_html")),
        "bug_confirmer": val("BugConfirmer", "System_BugConfirmer"),
        "assigned_to": val("System_AssignedTo"),
        "day_progress_html": fields.get("TCF_DayProgress_html") or "",
    }


def query_my_candidates(states=STATES, role: str = "all") -> list[dict]:
    sql = build_candidates_sql(states=states, role=role)
    data = edw.run_json("query_work_items_by_sql", "--workspace", WORKSPACE, "--sql", sql, timeout=180)
    if isinstance(data, dict):
        found = False
        for key in ("workItems", "items", "records", "results", "data"):
            if isinstance(data.get(key), list):
                data = data[key]
                found = True
                break
        if not found:
            # query_work_items_by_sql 返回 {"TCF": {"items": [...], ...}}
            for key in (WORKSPACE, "workspace", "result"):
                inner = data.get(key)
                if isinstance(inner, dict) and isinstance(inner.get("items"), list):
                    data = inner["items"]
                    found = True
                    break
            if not found:
                for inner in data.values():
                    if isinstance(inner, dict) and isinstance(inner.get("items"), list):
                        data = inner["items"]
                        break
    if not isinstance(data, list):
        raise RuntimeError("RDC 查询结果不是列表")
    out = []
    for row in data:
        if not isinstance(row, dict):
            continue
        item = parse_work_item(row) if row.get("fields") else {
            "id": display_value(row.get("System_Id") or row.get("id")),
            "title": display_value(row.get("System_Title") or row.get("title")),
            "state": display_value(row.get("System_State") or row.get("state")),
        }
        if item["id"]:
            out.append(item)
    return out


def get_work_item(ticket: str) -> dict:
    data = edw.run_json("get_work_item", "--work_item_id", ticket, timeout=180)
    item = parse_work_item(data)
    if not item["id"]:
        item["id"] = ticket
    return item


def is_skipped_state(item: dict, states=STATES) -> bool:
    return item.get("state") not in states


def is_skipped_category(item: dict) -> bool:
    return item.get("state") == "待审核" and "优化" in (item.get("major_type") or "")
