"""代码提交查证：复用每日进展的 chgActivity + list_my_changes 口径。

只有 NEW/MERGED 算有效提交；ABANDONED 不算。查证异常（含 0 行疑似限流）
整轮最多尝试 3 次，仍失败则交人工处理，绝不当作“未提交”。
"""
from __future__ import annotations

import datetime
import re
import time
from urllib.parse import unquote

from . import edw

RETRY_ATTEMPTS = 3
RETRY_DELAYS = (5, 12)
CH_ROW_RE = re.compile(
    r"^(\S+)\s+(https://\S+)\s+(.*?)\s\s+(\S+)\s+(\d+)\s+(\d+)\s+(\S+)\s+(\S+)\s*$"
)
TAIL_RE = re.compile(
    r"(?s)^\s*(.*?)\s+(\S+)\s+(\d+)\s+(\d+)\s+(\S+@\S+)\s+([A-Z_]+)\s*$"
)
NUM_RE = re.compile(r"#/c/(\d+)")
STATUS_END_RE = re.compile(r"\s+([A-Z][A-Z_]*)\s*$")
STATUS_CODES = ("NEW", "MERGED", "ABANDONED", "DRAFT", "CLOSED", "SUBMITTED")
TZ8 = datetime.timezone(datetime.timedelta(hours=8))
STATE_TEXT = {
    "submitted_pending_merge": "代码已提交，待评审",
    "partially_merged": "部分代码已合入，其余待评审",
    "all_merged": "代码已全部合入，待验证",
    "no_commit": "故障分析中",
}


def _parse_record(text: str):
    """解析一条（可能跨多行的）变更记录。"""
    murl = re.search(r"https://\S+", text or "")
    if not murl:
        return None
    project = re.sub(r"\s+", "", text[:murl.start()])
    tail = text[murl.end():]
    mt = TAIL_RE.match(tail)
    if not mt:
        m = CH_ROW_RE.match(" ".join(x.strip() for x in text.splitlines()))
        if not m:
            return None
        project, url, subject, author, emp_no, e2, email, status = m.groups()
        return {
            "project": project, "url": url, "subject": subject.strip(),
            "author": author, "emp_no": emp_no, "e2": e2,
            "email": email, "status": status,
        }
    subject, author, emp_no, e2, email, status = mt.groups()
    return {
        "project": project,
        "url": murl.group(0),
        "subject": subject.strip(),
        "author": author,
        "emp_no": emp_no,
        "e2": e2,
        "email": email,
        "status": status,
    }


def parse_change_rows(text: str) -> list[dict]:
    """解析 list_my_changes 输出。

    edw 的 tsv 输出会按列宽折行（项目名/提交标题跨多行），因此先把一条记录的各行
    拼回一行，再套用 CH_ROW_RE。单行 tsv 也兼容。
    """
    rows: list[dict] = []
    buf = []

    def flush():
        rec = _parse_record("\n".join(buf))
        if rec:
            rows.append(rec)

    for ln in (text or "").splitlines():
        if not ln.strip():
            continue
        if not buf:
            if "https://" in ln and "@" in ln and STATUS_END_RE.search(ln):
                rec = _parse_record(ln)
                if rec:
                    rows.append(rec)
                    continue
            if "https://" in ln or "%2F" in ln or "~" in ln:
                buf = [ln]
            continue
        buf.append(ln)
        st = STATUS_END_RE.search(ln)
        if "@" in ln and st and st.group(1) in STATUS_CODES:
            flush()
            buf = []
    return rows


def collect_evidence(wi: str, days: int = 30, limit: int = 200) -> dict:
    ev = {
        "enabled": True,
        "scope": None,
        "related_ids": [],
        "related_links": [],
        "matched": [],
        "by_status": {},
        "state": None,
        "suggest_text": None,
    }
    try:
        ev["related_links"] = fetch_related_links(wi)
        ev["related_ids"] = [x["id"] for x in ev["related_links"] if x.get("id")]
    except Exception as e:
        ev["related_error"] = str(e)[:200]

    keys = [wi] + ev["related_ids"]
    date_from = (
        datetime.datetime.now(TZ8) - datetime.timedelta(days=days)
    ).strftime("%Y-%m-%d")
    ev["scope"] = f"gerrit owner:self（本人工号提交），{date_from} 起，最多 {limit} 条"
    lines = []
    try:
        proc = edw.edw_retry(
            "list_my_changes",
            "--limit", str(limit),
            "--start-date", date_from,
            "--format", "tsv",
        )
        if proc.returncode != 0:
            raise RuntimeError("rc=%s %s" % (proc.returncode, (proc.stderr or "")[:150]))
        lines = [ln for ln in (proc.stdout or "").splitlines() if ln.strip()]
    except Exception as e:
        ev["gerrit_error"] = str(e)[:200]

    rows = parse_change_rows("\n".join(lines))
    parsed = len(rows)
    for row in rows:
        project = row["project"]
        url = row["url"]
        subject = row["subject"]
        status = row["status"]
        if not any(k in subject for k in keys):
            continue
        parts = unquote(project).split("~")
        repo = parts[0] if parts else ""
        branch = parts[1] if len(parts) > 1 else ""
        num = NUM_RE.search(url)
        ev["matched"].append({
            "number": int(num.group(1)) if num else None,
            "repo": repo,
            "branch": branch,
            "subject": subject.strip(),
            "status": status,
            "url": url,
            "matched_by": [k for k in keys if k in subject],
        })
    ev["scanned_rows"] = parsed

    if ev.get("related_error") or ev.get("gerrit_error") or parsed == 0:
        reasons = []
        if ev.get("related_error"):
            reasons.append("关联子单查询失败")
        if ev.get("gerrit_error"):
            reasons.append("gerrit 变更列表查询失败")
        elif parsed == 0:
            reasons.append("gerrit 变更列表无有效数据（疑似限流）")
        ev["anomaly"] = "；".join(reasons)
        ev["state"] = None
        ev["suggest_text"] = None
        return ev

    for c in ev["matched"]:
        ev["by_status"][c["status"]] = ev["by_status"].get(c["status"], 0) + 1
    valid = [c for c in ev["matched"] if c.get("status") in ("NEW", "MERGED")]
    ev["ignored"] = [
        {"number": c.get("number"), "repo": c.get("repo"),
         "status": c.get("status"), "subject": c.get("subject")}
        for c in ev["matched"] if c.get("status") not in ("NEW", "MERGED")
    ]
    new_n = ev["by_status"].get("NEW", 0)
    merged_n = ev["by_status"].get("MERGED", 0)
    if not valid:
        st = "no_commit"
    elif new_n and not merged_n:
        st = "submitted_pending_merge"
    elif merged_n and new_n:
        st = "partially_merged"
    else:
        st = "all_merged"
    ev["state"] = st
    ev["suggest_text"] = STATE_TEXT[st]
    return ev


def fetch_related_links(wi: str) -> list[dict]:
    """查询故障单关联的变更活动（chgActivity），返回 id/relation/type 列表。"""
    proc = edw.edw_retry(
        "query_related_work_items",
        "--work_item_ids", wi,
        "--related_work_item_type_keys", "chgActivity",
    )
    data = edw.json_from(proc.stdout)
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(str(data["error"])[:200])
    if not isinstance(data, list):
        raise RuntimeError(f"关联工作项返回格式异常: {type(data).__name__}")
    return [
        {"id": x.get("relatedWorkItemId"), "relation": x.get("linkRelationName"),
         "type": x.get("relatedWorkItemTypeKey")}
        for x in data if isinstance(x, dict)
    ]


def activity_ids(ev: dict) -> list[str]:
    """从代码查证结果中提取关联的变更活动号（chgActivity），去重保序。"""
    out: list[str] = []
    for link in (ev or {}).get("related_links") or []:
        if not isinstance(link, dict):
            continue
        if str(link.get("type") or link.get("relatedWorkItemTypeKey") or "").strip() != "chgActivity":
            continue
        ident = str(link.get("id") or link.get("relatedWorkItemId") or "").strip()
        if ident and ident not in out:
            out.append(ident)
    return out


def collect_evidence_with_retry(wi: str, days: int = 30, limit: int = 200,
                                attempts: int = RETRY_ATTEMPTS,
                                delays=RETRY_DELAYS) -> dict:
    attempts = max(1, int(attempts))
    last = None
    for i in range(attempts):
        try:
            ev = collect_evidence(wi, days=days, limit=limit)
        except Exception as e:
            ev = {
                "enabled": True, "scope": None, "related_ids": [], "related_links": [], "matched": [],
                "by_status": {}, "state": None, "suggest_text": None,
                "anomaly": "查证执行异常: %s: %s" % (type(e).__name__, str(e)[:160]),
            }
        ev["attempts"] = i + 1
        ev["retry_limit"] = attempts
        if not ev.get("anomaly"):
            return ev
        last = ev
        if i < attempts - 1:
            time.sleep(delays[i] if i < len(delays) else delays[-1])
    last["retry_exhausted"] = True
    return last
