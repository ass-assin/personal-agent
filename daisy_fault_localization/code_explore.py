"""code-explore 的结构化交接格式校验。"""

from __future__ import annotations

from typing import Any


CODE_EXPLORE_ARTIFACT = "code_explore.json"
CODE_ANALYSIS_ARTIFACT = "code_analysis.md"
CODE_EXPLORE_SCHEMA_VERSION = "1.0"
CHAIN_STATUSES = ("executed", "reference", "unconfirmed")
CONFIDENCE_VALUES = ("high", "medium", "low")
FINDING_KINDS = ("fact", "inference")
UNRESOLVED_STATUSES = ("not_found", "ambiguous", "external", "needs_git")
REQUIRED_KEYS = (
    "schema_version",
    "summary",
    "coverage",
    "files",
    "call_chains",
    "findings",
    "unresolved",
)


def _choices(values: tuple[str, ...]) -> str:
    return "/".join(values)


# 这是 code_explore.json 的唯一文案来源：worker prompt、恢复消息和文档都应引用，
# 避免不同位置各自维护枚举后出现 `status=open` 之类的冲突。
SCHEMA_GUIDANCE = (
    f"`code_explore.json` 顶层必须是 JSON 对象，必须包含 {', '.join(REQUIRED_KEYS)}；"
    f"`schema_version` 固定为 \"{CODE_EXPLORE_SCHEMA_VERSION}\"；"
    "`summary` 必须是非空字符串；"
    "`coverage` 必须是对象，包含 `searched_roots`（非空字符串数组）和 "
    "`limits`（字符串数组）；"
    "`files` 每项是对象，至少包含非空 `path` 和可选 `symbols` 数组；"
    "提供 `symbols` 时必须是核心符号/函数名的非空字符串数组，"
    "确定性脚本 build_code_files 会按这些符号与 call_chains 的行号抽取源码到 code_files.md；"
    "`call_chains` 每项必须有非空 `id`/`title`，"
    f"`status` 只能是 {_choices(CHAIN_STATUSES)}，"
    f"`confidence` 只能是 {_choices(CONFIDENCE_VALUES)}，"
    "`entry` 必须是含非空相对路径 `file`、正整数 `line` 和可选 `symbol` 的对象，"
    "`steps` 必须是对象数组且每步 file/line 同上、可选 `symbol`；"
    "因此链路步骤能确定符号时必须提供 `symbol`，"
    "否则脚本只能按 files/symbols 或行号附近上下文抽取；"
    "entry/step 的 `file` 相对 daisy_root，`line` 为代码行号，"
    "`observed` 标记是否有日志证据，`evidence` 使用绝对路径或相对 "
    "logs_dir/daisy_root 的明确路径；"
    "`call_chains[].status` 语义：`executed` 表示窗口内日志已观察到执行，"
    "`reference` 表示仓库存在但窗口未触发，`unconfirmed` 表示证据不足；"
    f"`findings` 每项必须是对象，必须包含非空字符串 `claim` 和 `kind`"
    f"（只能是 {_choices(FINDING_KINDS)}；`fact` 为有直接证据的事实，"
    "`inference` 为推断），不能只写 `text` 字段；"
    "`unresolved` 每项必须是对象，必须包含非空字符串 `topic`；"
    "`status` 可省略；提供时只能是 "
    f"{_choices(UNRESOLVED_STATUSES)}，不能写成字符串数组或其它值。"
    "写入 `code_explore.json` 时必须用 write_file 整文件覆盖，"
    "不要把 JSON 用 append 或局部 edit 追加，确保任意时刻落盘内容都是完整可解析 JSON。"
)


def validate_code_explore(data: Any) -> list[str]:
    """校验 code_explore.json 的最低结构要求，返回错误列表。"""
    if not isinstance(data, dict):
        return ["顶层必须是 JSON 对象"]
    errors: list[str] = []
    for key in REQUIRED_KEYS:
        if key not in data:
            errors.append(f"缺少顶层字段：{key}")
    if "schema_version" in data and data["schema_version"] != CODE_EXPLORE_SCHEMA_VERSION:
        errors.append(f"schema_version 必须为 {CODE_EXPLORE_SCHEMA_VERSION!r}")
    if "summary" in data and (
        not isinstance(data["summary"], str) or not data["summary"].strip()
    ):
        errors.append("summary 必须是非空字符串")
    if "coverage" in data:
        coverage = data["coverage"]
        if not isinstance(coverage, dict):
            errors.append("coverage 必须是对象")
        else:
            searched_roots = coverage.get("searched_roots")
            if (
                not isinstance(searched_roots, list)
                or not searched_roots
                or not all(
                    isinstance(item, str) and item.strip()
                    for item in searched_roots
                )
            ):
                errors.append("coverage.searched_roots 必须是非空字符串数组")
            limits = coverage.get("limits")
            if not isinstance(limits, list) or not all(
                isinstance(item, str) for item in limits
            ):
                errors.append("coverage.limits 必须是字符串数组")
    for key in ("files", "call_chains", "findings", "unresolved"):
        if key in data and not isinstance(data[key], list):
            errors.append(f"{key} 必须是数组")
    files = data.get("files")
    if isinstance(files, list):
        for index, item in enumerate(files):
            if not isinstance(item, dict):
                errors.append(f"files[{index}] 必须是对象")
                continue
            if not isinstance(item.get("path"), str) or not item["path"].strip():
                errors.append(f"files[{index}].path 必须是非空字符串")
            if "symbols" in item and not isinstance(item["symbols"], list):
                errors.append(f"files[{index}].symbols 必须是数组")
            elif "symbols" in item and not all(
                isinstance(symbol, str) and symbol.strip()
                for symbol in item["symbols"]
            ):
                errors.append(
                    f"files[{index}].symbols 必须是非空字符串数组"
                )
    chains = data.get("call_chains")
    if isinstance(chains, list):
        for index, chain in enumerate(chains):
            label = f"call_chains[{index}]"
            if not isinstance(chain, dict):
                errors.append(f"{label} 必须是对象")
                continue
            if not isinstance(chain.get("id"), str) or not chain["id"].strip():
                errors.append(f"{label}.id 必须是非空字符串")
            if not isinstance(chain.get("title"), str) or not chain["title"].strip():
                errors.append(f"{label}.title 必须是非空字符串")
            if chain.get("status") not in CHAIN_STATUSES:
                errors.append(
                    f"{label}.status 必须是 executed/reference/unconfirmed 之一"
                )
            if chain.get("confidence") not in CONFIDENCE_VALUES:
                errors.append(f"{label}.confidence 必须是 high/medium/low 之一")
            entry = chain.get("entry")
            if not isinstance(entry, dict):
                errors.append(f"{label}.entry 必须是对象")
            elif not isinstance(entry.get("file"), str) or not entry["file"].strip():
                errors.append(f"{label}.entry.file 必须是非空字符串")
            elif not isinstance(entry.get("line"), int) or entry["line"] < 1:
                errors.append(f"{label}.entry.line 必须是正整数")
            if "symbol" in entry and (
                not isinstance(entry["symbol"], str) or not entry["symbol"].strip()
            ):
                errors.append(f"{label}.entry.symbol 必须是非空字符串")
            steps = chain.get("steps")
            if not isinstance(steps, list):
                errors.append(f"{label}.steps 必须是数组")
            else:
                for step_index, step in enumerate(steps):
                    if not isinstance(step, dict):
                        errors.append(f"{label}.steps[{step_index}] 必须是对象")
                        continue
                    if not isinstance(step.get("file"), str) or not step["file"].strip():
                        errors.append(
                            f"{label}.steps[{step_index}].file 必须是非空字符串"
                        )
                    if not isinstance(step.get("line"), int) or step["line"] < 1:
                        errors.append(
                            f"{label}.steps[{step_index}].line 必须是正整数"
                        )
                    if "symbol" in step and (
                        not isinstance(step["symbol"], str)
                        or not step["symbol"].strip()
                    ):
                        errors.append(
                            f"{label}.steps[{step_index}].symbol 必须是非空字符串"
                        )
    for index, item in enumerate(data.get("findings", []) if isinstance(data.get("findings"), list) else []):
        if not isinstance(item, dict):
            errors.append(f"findings[{index}] 必须是对象")
        elif not isinstance(item.get("claim"), str) or not item["claim"].strip():
            errors.append(f"findings[{index}].claim 必须是非空字符串")
        elif item.get("kind") not in FINDING_KINDS:
            errors.append(f"findings[{index}].kind 必须是 fact/inference 之一")
    for index, item in enumerate(data.get("unresolved", []) if isinstance(data.get("unresolved"), list) else []):
        if not isinstance(item, dict):
            errors.append(f"unresolved[{index}] 必须是对象")
        elif not isinstance(item.get("topic"), str) or not item["topic"].strip():
            errors.append(f"unresolved[{index}].topic 必须是非空字符串")
        elif item.get("status") is not None and item.get("status") not in UNRESOLVED_STATUSES:
            errors.append(
                f"unresolved[{index}].status 必须是 "
                "not_found/ambiguous/external/needs_git 之一"
            )
    return errors


def render_code_analysis_markdown(data: dict[str, Any]) -> str:
    """把 code_explore.json 渲染为人读的 code_analysis.md。

    code_explore.json 是唯一权威产物；该 Markdown 只供 root 阅读，
    不承载额外事实，避免两个文件内容漂移。
    """

    def lines(value: Any) -> list[str]:
        return [item for item in value if isinstance(item, str) and item.strip()] if isinstance(value, list) else []

    out: list[str] = [
        "# Code analysis (derived from code_explore.json)\n\n",
        f"- schema_version: {data.get('schema_version', '')}\n",
        f"- summary: {data.get('summary', '')}\n",
    ]
    coverage = data.get("coverage") if isinstance(data.get("coverage"), dict) else {}
    roots = lines(coverage.get("searched_roots"))
    limits = lines(coverage.get("limits"))
    out.append("\n## Coverage\n\n")
    out.append("- searched_roots: " + (", ".join(roots) if roots else "（无）") + "\n")
    if limits:
        out.append("- limits:\n")
        out.extend(f"  - {item}\n" for item in limits)

    out.append("\n## Files\n\n")
    files = data.get("files") if isinstance(data.get("files"), list) else []
    if not files:
        out.append("- （无）\n")
    for item in files:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path", "")).strip()
        symbols = lines(item.get("symbols"))
        out.append(f"- `{path}`")
        if symbols:
            out.append(" — symbols: " + ", ".join(f"`{s}`" for s in symbols))
        out.append("\n")

    out.append("\n## Call chains\n\n")
    chains = data.get("call_chains") if isinstance(data.get("call_chains"), list) else []
    if not chains:
        out.append("- （无）\n")
    for chain in chains:
        if not isinstance(chain, dict):
            continue
        out.append(
            f"### {chain.get('id', '')}: {chain.get('title', '')}\n\n"
            f"- status: {chain.get('status', '')}; confidence: {chain.get('confidence', '')}\n"
        )
        entry = chain.get("entry") if isinstance(chain.get("entry"), dict) else {}
        out.append(f"- entry: `{entry.get('file', '')}:{entry.get('line', '')}`")
        if entry.get("symbol"):
            out.append(f" ({entry.get('symbol')})")
        out.append("\n")
        steps = chain.get("steps") if isinstance(chain.get("steps"), list) else []
        if steps:
            out.append("- steps:\n")
            for index, step in enumerate(steps, 1):
                if not isinstance(step, dict):
                    continue
                out.append(
                    f"  {index}. `{step.get('file', '')}:{step.get('line', '')}`"
                )
                if step.get("symbol"):
                    out.append(f" ({step.get('symbol')})")
                if step.get("observed") is not None:
                    out.append(f" observed={step.get('observed')}")
                out.append("\n")
                evidence = lines(step.get("evidence")) if isinstance(step.get("evidence"), list) else (
                    [step.get("evidence")] if isinstance(step.get("evidence"), str) else []
                )
                if evidence:
                    out.append("     evidence: " + "; ".join(evidence) + "\n")
        out.append("\n")

    out.append("\n## Findings\n\n")
    findings = data.get("findings") if isinstance(data.get("findings"), list) else []
    if not findings:
        out.append("- （无）\n")
    for finding in findings:
        if isinstance(finding, dict):
            out.append(
                f"- [{finding.get('kind', '')}] {finding.get('claim', '')}\n"
            )

    out.append("\n## Unresolved\n\n")
    unresolved = data.get("unresolved") if isinstance(data.get("unresolved"), list) else []
    if not unresolved:
        out.append("- （无）\n")
    for item in unresolved:
        if isinstance(item, dict):
            status = item.get("status")
            suffix = f" (status: {status})" if status else ""
            out.append(f"- {item.get('topic', '')}{suffix}\n")
    return "".join(out)
