"""确定性复核报告中的“首条/最早/首次出现”类主张。

仅处理可以在引用文件里直接回查的确定性主张：从句子中提取反引号关键词，
在引用文件中查找关键词真实最早出现行；若早于报告引用行则报 issue。
无法提取关键词或无法解析引用的主张不做猜测，交给 reviewer。
"""

from __future__ import annotations

import re
from typing import Any

from .citation_resolver import CITATION_RE, CitationIndex
from .tasks import AnalysisTask


FIRST_CLAIM_RE = re.compile(
    r"首条|首现|最早|首次出现|首次命中|首次(?:在|于|成功|上报|记录)|"
    r"first\s+(?:occurrence|appearance|hit|seen)|earliest",
    re.IGNORECASE,
)
_SENTENCE_BREAKS = "\n。；;！？"


def _sentence_at(text: str, pos: int) -> str:
    start = 0
    for index in range(pos - 1, -1, -1):
        if text[index] in _SENTENCE_BREAKS:
            start = index + 1
            break
    end = len(text)
    for index in range(pos, len(text)):
        if text[index] in _SENTENCE_BREAKS:
            end = index
            break
    return text[start:end]


def _claim_keywords(sentence: str) -> list[str]:
    keywords: list[str] = []
    for span in re.findall(r"`([^`]+)`", sentence):
        clean = span.strip()
        if not clean or CITATION_RE.fullmatch(clean):
            continue
        if clean.startswith(("/", "./", "../", "--")):
            continue
        if clean.startswith("python") or clean.startswith("daisy_fault_localization"):
            continue
        # 路径/键值样式（含冒号或既有扩展名又像路径）不作为关键词。
        if ":" in clean and ("/" in clean or "." in clean.split(":")[0]):
            continue
        clean = re.split(r"\.\.\.|…", clean)[0].strip()
        if len(clean) >= 4 and clean not in keywords:
            keywords.append(clean)
    return keywords


def find_claim_issues(
    task: AnalysisTask,
    text: str,
    *,
    resolver: CitationIndex | None = None,
) -> list[dict[str, Any]]:
    """回查“首条/最早”主张的引用行是否确实是最早出现行。"""
    index = resolver or CitationIndex(task)
    issues: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str]] = set()
    for match in CITATION_RE.finditer(text):
        reference = match.group(1)
        cited_line = int(match.group(2))
        sentence = _sentence_at(text, match.start(1))
        if not FIRST_CLAIM_RE.search(sentence):
            continue
        keywords = _claim_keywords(sentence)
        if not keywords:
            continue
        resolution = index.resolve(reference)
        if not resolution.ok or resolution.path is None:
            continue
        try:
            lines = resolution.path.read_text(
                encoding="utf-8", errors="replace"
            ).splitlines()
        except OSError:
            continue
        for keyword in keywords:
            earliest: int | None = None
            for number, content in enumerate(lines, 1):
                if keyword in content:
                    earliest = number
                    break
            if earliest is None:
                continue
            # 引用行自身或更早行命中都接受范围引用（引用多行且覆盖最早行）。
            if earliest < cited_line:
                key = (str(resolution.path), cited_line, keyword)
                if key in seen:
                    continue
                seen.add(key)
                issues.append(
                    {
                        "reference": f"{reference}:{cited_line}",
                        "status": "not_first_occurrence",
                        "keyword": keyword,
                        "earliest_line": earliest,
                        "cited_line": cited_line,
                        "path": str(resolution.path),
                        "note": (
                            f"主张“首条/最早”的关键词 `{keyword}` 在该文件最早出现在"
                            f"第 {earliest} 行，早于引用行 {cited_line}；"
                            "请改为引用最早命中行或调整措辞"
                        ),
                        "candidates": [],
                    }
                )
            break
    return issues
