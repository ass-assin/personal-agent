"""网页搜索与抓取工具。"""

from __future__ import annotations

from ..runtime import web
from ..isolation.policy import Policy

def web_search(policy: Policy, queries: list[str] | str, max_results: int = 8) -> str:
    try:
        sources, errors = web.search_many(queries, limit=int(max_results))
    except web.WebError as exc:
        return f"错误：网页搜索失败（{exc.code}）：{exc.message}"
    lines = [web.EXTERNAL_NOTICE, ""]
    if not sources:
        lines.append("[web_search: 没有结果]")
    else:
        lines.append(f"[web_search: {len(sources)} 条结果]")
        for i, src in enumerate(sources, 1):
            lines.append(f"{i}. {src.title}")
            lines.append(f"   {src.url}")
            if src.snippet:
                lines.append(f"   {src.snippet}")
        lines.append("")
        lines.append("引用时请用 markdown 链接，例如 [标题](URL)。")
    if errors:
        lines.append("部分查询失败：" + "；".join(errors))
    return "\n".join(lines)


def web_fetch(policy: Policy, url: str, offset: int = 0, max_chars: int = web.MAX_TEXT_CHARS) -> str:
    try:
        page = web.fetch_page(url, offset=int(offset), max_chars=int(max_chars))
    except web.WebError as exc:
        return f"错误：抓取失败（{exc.code}）：{exc.message}"
    head = f"[web_fetch: {page.url} HTTP {page.status}"
    if page.title:
        head += f" 标题「{page.title}」"
    head += f" 本次 {len(page.text)} 字符{'（已截断）' if page.truncated else ''}]"
    notes = "".join(f"\n[{note}]" for note in page.notes)
    return f"{web.EXTERNAL_NOTICE}\n{head}{notes}\n\n{page.text}"
