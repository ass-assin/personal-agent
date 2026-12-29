"""五指山运营空间（iSpace）页面检索、字段解析与故障单关联。"""
from __future__ import annotations

import ast
import datetime
import html
import re

from . import edw

DEFAULT_SPACE_ID = "61b4fb1bf91c4bb3968b2403fde9edab"
DEFAULT_WINDOW_DAYS = 5
MATCH_THRESHOLD = 0.12
HUMAN_CONCLUSION_FIELD = "人工确认最终结论"
AI_CONCLUSION_FIELD = "五指山定界结论"
AI_DETAIL_FIELD = "五指山定界定位详情"
AI_FIELDS = (AI_CONCLUSION_FIELD, AI_DETAIL_FIELD)
AI_SUCCESS_FIELD = "五指山定界定位是否成功"
AI_DETAIL_MAX_CHARS = 20000
PLACEHOLDERS = {"", "无", "不涉及", "暂无", "待确认", "-", "—", "--"}
CLEAR_REASON_MARKERS = (
    "导致", "因为", "由于", "原因", "根因", "影响", "需要", "不用", "无需", "不必",
    "改为", "修改", "修复", "合入", "版本", "负责", "删除", "调整", "关闭",
    "已解决", "已知问题", "排查", "定位",
)
TZ8 = datetime.timezone(datetime.timedelta(hours=8))
SEARCH_STOPWORDS = {
    "the", "and", "for", "with", "from", "this", "that", "error", "failed",
    "failure", "exception", "null", "none", "true", "false", "http", "https",
    "www", "com", "cn", "bug", "fix",
}
FAULT_DESC_FIELDS = ("故障信息", "故障登记", "问题描述", "故障描述", "故障现象")

SAFE_FIELDS = (
    "故障状态",
    "故障定界",
    "问题涉及功能",
    "人工确认最终结论",
    "五指山定界定位是否成功",
    "五指山分析失败的原因",
    AI_CONCLUSION_FIELD,
    AI_DETAIL_FIELD,
    "对应故障单",
    "解决措施或规避方法",
)


def strip_highlight(text: str) -> str:
    s = re.sub(r"(?is)</?em\b[^>]*>", "", text or "")
    s = re.sub(r"(?is)</?mark\b[^>]*>", "", s)
    return html.unescape(s)


def clean_text(text: str) -> str:
    s = text or ""
    s = re.sub(r"(?is)<br\s*/?>", "\n", s)
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?is)<img\b[^>]*>", "", s)
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n", s)
    return s.strip()


def public_text(text: str) -> str:
    """脱敏：去掉页面里的账号密码等敏感片段。"""
    s = clean_text(text)
    s = re.sub(
        r"(?i)(password|passwd|pwd|token|secret|密码|口令|账号密码)\s*[:=：]\s*\S+",
        r"\1: ***",
        s,
    )
    return s


def human_conclusion_is_clear(text: str) -> bool:
    """人工结论是否明确到可以直接指导定位；短占位词/短口语不算明确。"""
    s = clean_text(text or "").strip()
    if s in PLACEHOLDERS:
        return False
    if len(s) <= 12 and not any(marker in s for marker in CLEAR_REASON_MARKERS):
        return False
    return True


def ai_localization_succeeded(page: dict) -> bool:
    fields = page.get("fields") if isinstance(page.get("fields"), dict) else page
    value = str((fields or {}).get(AI_SUCCESS_FIELD) or "").strip()
    return "定位成功" in value and "失败" not in value


def ai_reference_allowed(page: dict) -> bool:
    """只有人工结论不明确且 AI 定界定位成功时，才允许参考 AI 分析。"""
    return bool(
        page.get("has_human_conclusion")
        and not human_conclusion_is_clear(page.get("human_conclusion", ""))
        and ai_localization_succeeded(page)
    )


def _problem_text(value: str, limit: int = 800) -> str:
    """只取故障基础描述，避免把后面的环境信息和大段日志带进匹配文本。"""
    text = public_text(value)
    m = re.search(
        r"【(?:问题描述|故障描述|故障现象)】\s*[：:]\s*"
        r"(.*?)(?=\n\s*【|\n\s*日志|\n\s*\d{4}-\d{2}-\d{2}|$)",
        text,
        re.S,
    )
    if m:
        text = m.group(1)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()[:limit]


def parse_page_fields(markdown: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    lines = (markdown or "").splitlines()
    i = 0
    while i < len(lines):
        raw = lines[i].strip()
        i += 1
        if not raw.startswith("|"):
            continue
        cells = [c.strip() for c in raw.strip("|").split("|")]
        if len(cells) < 2:
            continue
        label_cell = cells[0]
        if not re.search(r"\*+", label_cell):
            continue
        label = re.sub(r"\*+", "", label_cell).strip()
        if not label or set(label) <= {"-", ":"}:
            continue
        values = ["|".join(cells[1:]).strip()]
        # 五指山详情字段的值是多行表格单元格：第一行没有闭合 `|`，
        # 后续是详细分析正文，最后以单独一行 `|` 结束。
        if not raw.endswith("|"):
            while i < len(lines):
                nxt = lines[i]
                stripped = nxt.strip()
                if stripped == "|":
                    i += 1
                    break
                if stripped.startswith("|") and re.match(
                    r"^\|\s*\*\*[^*]+\*\*", stripped
                ):
                    break
                values.append(nxt)
                i += 1
                if stripped.endswith("|"):
                    values[-1] = values[-1].rstrip()
                    if values[-1].endswith("|"):
                        values[-1] = values[-1][:-1].rstrip()
                    break
        value = "\n".join(values).strip()
        fields[label] = value
        short = re.sub(r"[（(].*?[）)]", "", label).strip()
        if short and short != label:
            fields[short] = value
        if short.startswith("对应故障单"):
            fields.setdefault("对应故障单", value)
        if short.startswith("解决措施"):
            fields.setdefault("解决措施或规避方法", value)
        if short.startswith("五指山分析失败的原因"):
            fields.setdefault("五指山分析失败的原因", value)
    return fields


def _get_repr_string(text: str, key: str) -> str:
    pat = re.compile(r"(?<![\w])%s=(['\"])" % re.escape(key))
    m = pat.search(text)
    if not m:
        return ""
    quote = m.group(1)
    i = m.end()
    buf = []
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            buf.append(text[i:i + 2])
            i += 2
            continue
        if ch == quote:
            break
        buf.append(ch)
        i += 1
    # edw 输出的 Python repr 会按终端宽度把长字符串折行，折行是真实换行符；
    # 而内容里的换行已转义成 "\\n"。解析前必须去掉这些折行符。
    raw = quote + "".join(buf).replace("\r", "").replace("\n", "") + quote
    try:
        val = ast.literal_eval(raw)
        return val if isinstance(val, str) else str(val)
    except Exception:
        return (raw[1:-1].replace("\\n", "\n").replace("\\'", "'")
                .replace('\\"', '"').replace("\\\\", "\\"))


def _parse_page_detail(text: str) -> dict:
    text = text or ""
    try:
        data = edw.json_from(text)
        if isinstance(data, dict) and ("contentBody" in data or "title" in data):
            return {
                "id": str(data.get("id") or ""),
                "space_id": str(data.get("spaceId") or ""),
                "title": str(data.get("title") or ""),
                "contentBody": str(data.get("contentBody") or ""),
                "create_date": str(data.get("createDate") or ""),
                "update_by": str(data.get("updateBy") or ""),
                "update_date": str(data.get("updateDate") or ""),
            }
    except Exception:
        pass
    keys = {
        "id": "id",
        "space_id": "spaceId",
        "title": "title",
        "contentBody": "contentBody",
        "create_date": "createDate",
        "update_by": "updateBy",
        "update_date": "updateDate",
    }
    return {out: _get_repr_string(text, key) for out, key in keys.items()}


def parse_page_detail(text: str) -> dict:
    raw = _parse_page_detail(text)
    markdown = raw.pop("contentBody", "")
    fields_all = parse_page_fields(markdown)
    fields = {}
    for name in SAFE_FIELDS:
        if name in fields_all:
            value = public_text(fields_all[name])
            if name == AI_DETAIL_FIELD and len(value) > AI_DETAIL_MAX_CHARS:
                value = value[:AI_DETAIL_MAX_CHARS].rstrip() + "\n...(已截断)"
            fields[name] = value
    conclusion = fields.get(HUMAN_CONCLUSION_FIELD, "")
    clear = human_conclusion_is_clear(conclusion)
    page_id = raw.get("id") or ""
    space_id = raw.get("space_id") or ""
    url = ""
    if page_id:
        url = (
            f"https://i.zte.com.cn/index/ispace/#/space/{space_id}/wiki/page/{page_id}/view"
        )
    desc_parts = []
    for name in FAULT_DESC_FIELDS:
        value = _problem_text(fields_all.get(name, ""))
        if value and value not in desc_parts:
            desc_parts.append(value)
    match_parts = [
        raw.get("title", ""),
        *desc_parts,
        public_text(fields_all.get("问题涉及功能", "")),
        public_text(fields_all.get("人工确认最终结论", "")),
        public_text(fields_all.get("故障定界", "")),
    ]
    return {
        **raw,
        "fields": fields,
        "human_conclusion": conclusion,
        "has_human_conclusion": conclusion not in PLACEHOLDERS,
        "human_conclusion_clear": clear,
        "ai_localization_success": ai_localization_succeeded({"fields": fields}),
        "ai_reference_allowed": bool(
            conclusion not in PLACEHOLDERS
            and not clear
            and ai_localization_succeeded({"fields": fields})
        ),
        "url": url,
        "_match_text": clean_text(" ".join(match_parts)),
        "_raw_fields": fields_all,
    }


def _parse_dt(value: str):
    s = (value or "").strip()
    if not s:
        return None
    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                dt = datetime.datetime.strptime(s, fmt)
                break
            except Exception:
                dt = None
        if dt is None:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ8)
    return dt


def _alnum_keywords(text: str, limit: int = 2) -> list[str]:
    """从故障标题提取可用于内容检索的技术词（版本号、模块名、路径等）。"""
    tokens: list[str] = []
    for m in re.finditer(r"[A-Za-z0-9][A-Za-z0-9._-]{2,}", text or ""):
        token = m.group(0).strip("._-").lower()
        if len(token) < 3 or token in SEARCH_STOPWORDS:
            continue
        if token.isdigit() and len(token) < 4:
            continue
        if token not in tokens:
            tokens.append(token)
    tokens.sort(key=len, reverse=True)
    return tokens[:limit]


def _cjk_keywords(text: str, limit: int = 2) -> list[str]:
    """从故障标题提取中文短语；去掉常见连接词，优先较长的短语。"""
    phrases: list[str] = []
    for run in re.findall(r"[\u4e00-\u9fff]{4,}", text or ""):
        run = re.sub(
            r"^(但是|因为|所以|如果|并且|然后|以及|而且|由于|同时)",
            "", run,
        )
        if len(run) >= 4 and run not in phrases:
            phrases.append(run)
    phrases.sort(key=len, reverse=True)
    return phrases[:limit]


def _person_keywords(work_item: dict) -> list[dict]:
    """从故障单创建人、发现人提取用于页面标题粗筛的人员信息。"""
    persons: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for field in ("creator", "discoverer"):
        raw = str(work_item.get(field) or "").strip()
        if not raw:
            continue
        for part in re.split(r"[,，;；/]", raw):
            part = part.strip()
            if not part:
                continue
            m = re.search(r"\d{5,}", part)
            employee_id = m.group(0) if m else ""
            name = re.sub(r"\d+", "", part)
            name = re.sub(r"[()（）\s]", "", name).strip("-_")
            if not name and not employee_id:
                continue
            key = (name, employee_id)
            if key in seen:
                continue
            seen.add(key)
            persons.append({
                "name": name,
                "employee_id": employee_id,
                "keyword": name or part,
                "label": part,
            })
    return persons


def _title_matches_person(title: str, person: dict) -> bool:
    """页面标题中的人员姓名/工号是否匹配故障单创建人或发现人。"""
    title = title or ""
    name = person.get("name") or ""
    employee_id = person.get("employee_id") or ""
    if name and name not in title:
        return False
    if employee_id and employee_id not in title:
        return False
    return bool(name or employee_id)


def _extract_results(data) -> list[dict]:
    if isinstance(data, dict):
        if isinstance(data.get("results"), list):
            data = data["results"]
        elif isinstance(data.get("data"), dict) and isinstance(data["data"].get("results"), list):
            data = data["data"]["results"]
        elif isinstance(data.get("data"), list):
            data = data["data"]
        else:
            return []
    if not isinstance(data, list):
        return []
    out = []
    for r in data:
        if not isinstance(r, dict):
            continue
        out.append({
            "id": str(r.get("id") or ""),
            "title": strip_highlight(str(r.get("title") or "")),
            "create_date": _normalize_search_time(str(r.get("createDate") or "")),
            "update_by": str(r.get("updateBy") or ""),
            "update_date": _normalize_search_time(str(r.get("updateDate") or "")),
            "source_url": str(r.get("sourceUrl") or ""),
        })
    return out


def _normalize_search_time(value: str) -> str:
    """edw 搜索结果的时间是 UTC，转换为本地时间以匹配详情页时间窗。"""
    s = (value or "").strip()
    if not s:
        return ""
    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return s
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(TZ8).strftime("%Y-%m-%d %H:%M:%S")


def search_pages(keyword: str, space_id: str = DEFAULT_SPACE_ID,
                 size: int = 20, match_scope: str = "title") -> list[dict]:
    data = edw.run_json(
        "search_documents",
        "--keyword", keyword,
        "--space_id", space_id,
        "--matchScope", match_scope,
        "--page", "1",
        "--size", str(max(1, min(int(size), 100))),
        timeout=180,
    )
    return [r for r in _extract_results(data) if r["id"]]


def search_pages_for_ticket(work_item: dict, space_id: str = DEFAULT_SPACE_ID,
                            size: int = 20, window_days: int = DEFAULT_WINDOW_DAYS) -> list[dict]:
    """优先用创建人/发现人匹配页面标题人员粗筛，再用内容关键词补足候选。

    不使用故障单号或五指山页面 createBy；人员标题匹配优先，未命中目标时
    仍保留标题/描述内容检索结果作为个例回退。两类结果均按创建时间窗口过滤。
    """
    title = work_item.get("title") or ""
    description = work_item.get("description") or ""
    description_text = _problem_text(description, limit=1200)
    ticket_dt = _parse_dt(work_item.get("created") or "")
    window = window_days * 86400

    def filter_window(rows) -> list[dict]:
        kept = []
        for page in rows:
            page_dt = _parse_dt(page.get("create_date") or "")
            delta = abs((page_dt - ticket_dt).total_seconds()) if (ticket_dt and page_dt) else None
            if delta is not None and delta > window:
                continue
            page = dict(page)
            page["_time_delta"] = delta if delta is not None else 10**18
            kept.append(page)
        return kept

    person_found: dict[str, dict] = {}
    for person in _person_keywords(work_item):
        kw = person["keyword"]
        for rank, page in enumerate(
            search_pages(kw, space_id=space_id, size=size, match_scope="title")
        ):
            if not _title_matches_person(page.get("title", ""), person):
                continue
            pid = page["id"]
            if pid not in person_found:
                page = dict(page)
                page["matched_keywords"] = []
                page["best_rank"] = rank
                page["match_source"] = "person"
                page["matched_person"] = person["label"]
                person_found[pid] = page
            entry = person_found[pid]
            if kw not in entry["matched_keywords"]:
                entry["matched_keywords"].append(kw)
            entry["best_rank"] = min(entry.get("best_rank", rank), rank)

    content_found: dict[str, dict] = {}
    keyword_specs: list[tuple[str, str]] = []
    tech_keywords = _alnum_keywords(title, limit=2)
    desc_tech = [
        kw for kw in _alnum_keywords(description_text, limit=2)
        if kw not in tech_keywords
    ]
    for kw in tech_keywords + desc_tech:
        keyword_specs.append((kw, "all"))
    cjk = _cjk_keywords(title, limit=2 if not tech_keywords else 1)
    if not cjk:
        cjk = _cjk_keywords(description_text, limit=2)
    for kw in cjk:
        if kw not in [k for k, _ in keyword_specs]:
            keyword_specs.append((kw, "all"))
    for kw, scope in keyword_specs:
        for rank, page in enumerate(
            search_pages(kw, space_id=space_id, size=size, match_scope=scope)
        ):
            pid = page["id"]
            if pid not in content_found:
                page = dict(page)
                page["matched_keywords"] = []
                page["best_rank"] = rank
                page["match_source"] = "content"
                content_found[pid] = page
            entry = content_found[pid]
            if kw not in entry["matched_keywords"]:
                entry["matched_keywords"].append(kw)
            entry["best_rank"] = min(entry.get("best_rank", rank), rank)

    person_kept = filter_window(sorted(
        person_found.values(),
        key=lambda p: (p.get("best_rank", 999), p.get("id", "")),
    ))
    person_kept.sort(key=lambda p: (
        p.get("best_rank", 999),
        p.get("_time_delta", 10**18),
        p.get("id", ""),
    ))
    content_kept = filter_window(content_found.values())
    content_kept.sort(key=lambda p: (
        -len(p.get("matched_keywords", [])),
        p.get("best_rank", 999),
        p.get("_time_delta", 10**18),
        p.get("id", ""),
    ))
    person_ids = {p["id"] for p in person_kept}
    combined = person_kept + [p for p in content_kept if p["id"] not in person_ids]
    for page in combined:
        page["matched_keyword"] = (page.get("matched_keywords") or [""])[0]
    return combined


def fetch_page(page_ref: str, space_id: str = DEFAULT_SPACE_ID) -> dict:
    args = ["get_document_details", "--param_str", page_ref, "--type", "markdown"]
    if space_id:
        args += ["--space_id", space_id]
    text = edw.run_text(*args, timeout=240)
    page = parse_page_detail(text)
    if not page.get("space_id"):
        page["space_id"] = space_id
        if page.get("id"):
            page["url"] = (
                f"https://i.zte.com.cn/index/ispace/#/space/{space_id}"
                f"/wiki/page/{page['id']}/view"
            )
    return page


def _tokens(text: str) -> set[str]:
    s = (text or "").lower()
    toks = set(re.findall(r"[a-z0-9]{2,}", s))
    for run in re.findall(r"[\u4e00-\u9fff]+", s):
        if len(run) == 1:
            toks.add(run)
        else:
            toks.update(run[i:i + 2] for i in range(len(run) - 1))
    return toks


def match_page(page: dict, work_item: dict, threshold: float = MATCH_THRESHOLD) -> dict:
    title = page.get("title", "")
    ticket_text = " ".join([
        work_item.get("title") or "",
        (work_item.get("description") or "")[:1500],
    ])
    ticket_title = work_item.get("title") or ""
    a = _tokens(ticket_text)
    a_title = _tokens(ticket_title)
    b = _tokens(" ".join([title, page.get("_match_text", "")]))

    def f1(left: set[str], right: set[str]) -> tuple[float, float, float]:
        inter = left & right
        recall = len(inter) / len(left) if left else 0.0
        precision = len(inter) / len(right) if right else 0.0
        value = (
            2 * recall * precision / (recall + precision)
            if (recall + precision) else 0.0
        )
        return value, recall, precision

    title_f1, _tr, _tp = f1(a_title, b)
    body_f1, recall, precision = f1(a, b)
    # 标题是最稳定的故障指纹；描述/日志只作辅助，避免大日志里通用词造成误匹配。
    score = 0.7 * title_f1 + 0.3 * body_f1
    inter = a & b
    return {
        "score": round(score, 4),
        "threshold": threshold,
        "title_score": round(title_f1, 4),
        "body_score": round(body_f1, 4),
        "recall": round(recall, 4),
        "precision": round(precision, 4),
        "is_match": bool(score >= threshold),
        "matched_tokens": sorted(inter)[:15],
    }


def page_summary(page: dict) -> dict:
    return {
        "id": page.get("id"),
        "title": page.get("title"),
        "url": page.get("url"),
        "create_date": page.get("create_date"),
        "match_source": page.get("match_source"),
        "matched_person": page.get("matched_person"),
        "update_by": page.get("update_by"),
        "update_date": page.get("update_date"),
        "has_human_conclusion": bool(page.get("has_human_conclusion")),
        "human_conclusion_clear": human_conclusion_is_clear(
            page.get("human_conclusion", "")
        ),
        "ai_reference_allowed": ai_reference_allowed(page),
    }
