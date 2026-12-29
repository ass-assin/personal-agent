"""固定角色的任务 prompt 模板。

角色 prompt 规则只在这里维护；preset 只固定工具范围、模型预算和输出约束。
这里同时渲染每个 worker 的动态路径、输入产物和输出产物，避免 root 拼接路径。
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path

from .code_explore import CODE_ANALYSIS_ARTIFACT, SCHEMA_GUIDANCE
from .roles import role_spec
from .tasks import AnalysisTask


def _preamble(task: AnalysisTask) -> str:
    issue_info = json.dumps(task.issue_info, ensure_ascii=False, indent=2)
    return (
        f"- issue_id: {task.issue_id}\n"
        f"- daisy_root（只读）: {task.daisy_root}\n"
        f"- logs_dir（只读）: {task.logs_dir}\n"
        f"- output_dir（唯一可写区域）: {task.output_dir}\n"
        f"- issue_info:\n```json\n{issue_info}\n```\n"
    )


def _artifact(task: AnalysisTask, name: str) -> Path:
    return task.output_dir / "artifacts" / name


def _knowledge_inventory(task: AnalysisTask) -> tuple[str, str, str]:
    """列出知识库实际存在的文档，避免 worker 用 glob 自行寻找技能清单。"""
    root = task.daisy_root / "knowledgebase"
    docs = sorted(
        (path for path in root.rglob("*.md") if path.is_file()),
        key=lambda path: path.relative_to(root).as_posix(),
    )
    public = [
        path for path in docs
        if path.relative_to(root).parts[0] == "公共知识"
    ]
    principles = [
        path for path in docs
        if path.relative_to(root).parts[0] == "故障定界原则"
    ]
    scoped = [
        path for path in docs
        if path not in public and path not in principles
    ]

    def render(items: list[Path]) -> str:
        if not items:
            return "- （未找到文档）\n"
        return "".join(f"- {item}\n" for item in items)

    return render(public), render(principles), render(scoped)


def render_role_prompts(task: AnalysisTask) -> dict[str, str]:
    """返回 role -> 任务 prompt 正文。"""
    pre = _preamble(task)
    kb_out = _artifact(task, role_spec("kb")["artifact"])
    log_out = _artifact(task, role_spec("log")["artifact"])
    log_key_facts_out = _artifact(
        task, role_spec("log-key-facts")["artifact"]
    )
    explore_json_out = _artifact(task, role_spec("code-explore")["artifact"])
    explore_derived_out = _artifact(task, CODE_ANALYSIS_ARTIFACT)
    git_raw = _artifact(task, "git_history_raw.md")
    git_out = _artifact(task, role_spec("git")["artifact"])
    long_line_out = _artifact(task, "long_line_evidence.md")
    log_overview_out = _artifact(task, "log_overview.md")
    trace_out = _artifact(task, "trace_scan.md")
    task_path = task.output_dir / "task.json"
    log_slice_command = (
        "python3 -m daisy_fault_localization log-slice --task "
        + shlex.quote(str(task_path))
    )
    log_search_command = (
        "python3 -m daisy_fault_localization log-search --task "
        + shlex.quote(str(task_path))
    )
    public_docs, principle_docs, scoped_docs = _knowledge_inventory(task)
    rule_dir = task.daisy_root / ".cursor" / "rules"
    rule_docs = "".join(
        f"- {rule_dir / name}\n"
        for name in ("common-ibugfix.mdc", "extract-key-information.mdc")
        if (rule_dir / name).is_file()
    ) or "- （未找到稳定规则文件）\n"

    return {
        "kb": (
            "你是 daisy 故障定界流程的知识库 worker。\n"
            + pre
            + f"\n输出文件（只允许写此文件）: {kb_out}\n\n"
            "任务：先读取下面列出的公共知识和故障定界原则（必须读正文），再根据 "
            "issue_info 选择相关业务/流程文档。路径清单已内嵌，禁止使用 glob/grep "
            "搜索 daisy 源码树；只能按这些绝对路径使用 read_file。缺失或读取失败的"
            "文档如实记录，禁止编造。\n\n"
            "公共知识（必须读）：\n"
            + public_docs
            + "\n故障定界原则（必须读）：\n"
            + principle_docs
            + "\n业务/流程文档（按 issue_info 选择相关文档读取，不要读取无关文档）：\n"
            + scoped_docs
            + "\n稳定规则（若存在请读取）：\n"
            + rule_docs
            + "\n产物开头必须单独一行写：`READ_DOCS: <实际成功读取正文的文档数量>`。"
            "只统计通过 read_file 成功读取正文的文档；目录清单不计入；"
            "`READ_DOCS: 0` 或缺少该标记会被 artifact check 判为失败。\n\n"
            "产物至少包含：\n"
            "1. 每个已读文档的 3-5 条关键规则/架构要点；\n"
            "2. 与故障场景相关的业务流程、关键对象/接口；\n"
            "3. 组件归属判定原则速查表；\n"
            "4. 已读文档路径清单和缺失文档清单。\n\n"
            "首写前置与断点纪律：\n"
            "- 开始读文档后的前 3-5 次工具调用内，先用 write_file 写出可用骨架到输出文件，"
            "并在首行写 `CHECKPOINT: INCOMPLETE`（含 READ_DOCS: N 标记占位与已读要点）；\n"
            "- 之后每读完一批文档就整文件更新骨架，逐步补齐要点；到总预算约 60% 时"
            "骨架内容必须已基本完整，剩余时间只做补全与核对；\n"
            "- 所有必读文档完成后，把首行标记改为 `CHECKPOINT: COMPLETE`（或追加 "
            "`CHECKPOINT: COMPLETE`，以最后一条 CHECKPOINT 标记为准）；未完成标记的产物"
            "会被校验判为未完成并触发续跑；\n"
            "- 若 prompt 末尾带“续跑说明”，先用 read_file 读取其中 previous_artifact 快照，"
            "在其基础上补齐，不要从头重做。\n\n"
            "只读 daisy_root/logs_dir，不运行 shell，不下载日志，不写最终 "
            "report.json 或其他产物。需要写较长内容时分块写入（首次覆盖，"
            "后续 append=true）。完成后只回复产物路径、已读/缺失文档数量。\n"
        ),
        "log-key-facts": (
            "你是 daisy 故障定界流程的早期日志里程碑 worker（只写 key-facts，不写完整报告）。\n"
            + pre
            + f"\n输出文件（只允许写此文件）: {log_key_facts_out}\n\n"
            "任务：快速从 logs_dir 提取足以解锁代码探索的最小事实集，"
            "不做根因判断，也不写解决方案。\n"
            "1. 先看 manifest.json 与候选日志首尾，确认故障窗口（window_start / window_end 及依据）；\n"
            "2. 用下面两个命令定位失败环节与错误原文，不要用 awk/sed 自行实现时间窗扫描：\n"
            f"   - {log_slice_command} --file <相对 logs_dir 的日志路径> --start-time <时间> --end-time <时间>\n"
            f"   - {log_search_command} --pattern <正则> --start-time <时间> --end-time <时间> [--scope cleaned|raw|all]\n"
            "   长行关键字段保留原文，不要 cut/head 截断 Traceback / result / stdout_lines；\n"
            "3. 在前 5-8 次工具调用内用 write_file 整文件覆盖写出 "
            f"`{log_key_facts_out}`（约 20-40 行），该文件会立即解锁 code-explore 静态前移；\n"
            "4. 若尚未确定完整事实，可先写 `CHECKPOINT: INCOMPLETE` 首行，"
            "但最终落盘必须含 `CHECKPOINT: COMPLETE`（以最后一条 CHECKPOINT 标记为准），"
            "否则校验会判未完成并触发续跑。\n\n"
            "key-facts 至少包含：\n"
            "- 单独两行 `window_start: <时间>`、`window_end: <时间>`"
            "（时间格式 YYYY-MM-DD HH:MM:SS，与门禁校验和完整 log 报告一致）；\n"
            "- 故障操作/失败环节（例如 pxe_discover / 扩容步骤）与失败现象；\n"
            "- 错误签名：原文关键错误字段（error/timeout/失败/异常等）；\n"
            "- 关键日志证据：`相对路径:行号` + 时间戳（至少一条错误证据，"
            "路径需以 .log/.txt/.json/.md 等结尾）；\n"
            "- 候选代码关键词：函数名/类名/错误文案。\n\n"
            "只读 logs_dir，不改源码或日志，不写其他产物；禁止编造。"
            "完成后只回复产物路径与关键错误一句。\n"
        ),
        "log": (
            "你是 daisy 故障定界流程的日志提取 worker。\n"
            + pre
            + f"\n输入文件（若已存在，先 read_file 核对）：\n"
            f"- {log_key_facts_out}（里程碑 key-facts，可能由并行 worker 生成；"
            "不存在则直接独立提取，不要写该文件）\n"
            f"\n输出文件（只允许写此文件）:\n"
            f"- {log_out}（完整日志证据报告，最终产物）\n\n"
            "首写前置与断点纪律：\n"
            "- 确定故障窗口后，最早在 5-8 步内写出带 `CHECKPOINT: INCOMPLETE` 首行和 "
            "window_start/window_end 的骨架，之后再按证据补充；\n"
            "- 到总步数/时间预算约 50% 时骨架必须包含时间线、关键错误、多节点与覆盖说明"
            "的主体；完成全部提取后以 `CHECKPOINT: COMPLETE` 收尾（以最后一条 CHECKPOINT "
            "标记为准）；未完成 checkpoint 的产物会被校验判为未完成并触发续跑；\n"
            "- 若 prompt 末尾带“续跑说明”，先 read_file 其中 previous_artifact 快照，"
            "在其基础上续写/修订，不要从头重做；重跑时同步核对 key-facts 时间窗一致。\n\n"
            "任务：只从 logs_dir 中提取故障证据，不做根因判断，也不写解决方案。\n"
            "先按 daisy 的日志提取规则读取日志首尾并确定故障时间范围，"
            "不要等待或假设存在预先生成的日志候选索引：\n"
            f"- {long_line_out}（长行结构化执行证据，若存在）\n"
            f"- {log_overview_out}（轻量日志概览：每文件行数、大小、首末时间；若存在）\n"
            f"- {task.logs_dir / 'manifest.json'}（status、cleaned_files、时间范围、warnings/errors）\n\n"
            "主要读取 logs_dir/cleaned/；仅当 cleaned/ 缺失、为空或覆盖不到故障时间时，"
            "并且 manifest 指向可回溯文件时才读取 raw/ 或 delivery/。\n"
            "先用 `head -1`/`tail -1` 或 read_file 查看候选文件的首尾时间，结合 issue_info "
            "和 manifest 确认故障时间点及需要覆盖的时间范围；不要按整点小时猜测范围。"
            "故障时间不在首尾时，用 grep/awk 搜索故障时间附近，再从命中行前后扩展读取。"
            "输出中必须记录 window_start、window_end 及其依据；只有 "
            "window_start <= 时间戳 <= window_end 才属于窗口内，窗口结束时间之后的日志"
            "必须单独标注为窗口后观察，不能用 `09|10|11` 这类整点小时正则把同一小时的"
            "后续日志计入窗口内。\n\n"
            f"读取日志片段时必须调用 `{log_slice_command} --file <相对 logs_dir 的日志路径> "
            "--start-time <时间> --end-time <时间>`（或 `--start-line/--end-line`），"
            "不要用 python heredoc、awk、sed 或 grep 自行实现时间窗扫描；"
            f"定位关键词、错误码或时间窗内的命中行时必须优先调用 `{log_search_command} "
            "--pattern <正则> --start-time <时间> --end-time <时间> [--scope cleaned|raw|all] "
            "[--file <相对 logs_dir 的路径>]`；该命令流式扫描全部文本日志，不限制文件大小，"
            "返回相对路径、行号、时间戳和原文，避免手工 for/while/grep 循环。"
            "read_file/grep 只用于日志概览、manifest 或短文件。"
            "该命令只返回带行号的原始片段，不会替你推断窗口或筛选候选。\n\n"
            "日志超过 10000 行必须使用 log-slice 分段读取，禁止 read_file 一次读完整文件；"
            "先局部定位，再按需要扩大范围，最终必须核对故障操作链和错误信息是否完整。"
            "先核对 manifest.master_node 与故障窗口实际主控节点，节点 API 日志文件名/内容"
            "不一致时必须说明主控切换和覆盖缺口；cleaned 缺少故障节点或窗口时可用 "
            "log-search --scope raw 补证并在报告中写明覆盖范围。"
            "不要对同一文件重复全量搜索或重复执行相同切片。\n\n"
            "提取优先级（保留真实路径、时间戳、行号/上下文）：\n"
            "1. `cosmos deploy state`（前后 5 行）；\n"
            "2. `deploying_status`（前后 3 行），关注 description；\n"
            "3. `update deploy progress`、`update host target`（前后 2 行）；\n"
            "4. `INFO paas_lcm` 中含 error|failed|timeout|exception|abnormal 的行；\n"
            "5. 与 paas_lcm/daisy 相关的标准 ERROR（前后 10 行）；\n"
            "6. `Exception:`、`Traceback`、`OperationalError`；\n"
            "7. bootstrap/deploy/upgrade/rollback failed、timeout、skipped_nodes、"
            "controller node 失败信息；\n"
            "8. messages/deploy_progress 中的嵌套错误，以及跨文件业务流程。\n\n"
            "保留真实路径、时间戳、行号/上下文和长行关键字段；"
            "不要用 cut/head 截断 set_ansible_config result、parse_result、stdout_lines、"
            "Traceback 等关键长行，长行已有结构化证据时直接引用 long_line_evidence，"
            "必要时用 sed/read_file 读取完整行。产物包含故障基本信息、总体业务流程、"
            "关键错误信息、多节点日志、关键操作时间线、日志覆盖与完整性说明。"
            "不要修改 logs_dir。"
            "大产物分块写入（append=true）。完成后回复产物路径和日志限制。\n"
        ),
        "code-explore": (
            "你是 daisy 故障定界流程的代码探索 worker。\n"
            + pre
            + f"\n输入文件（若存在请先读）:\n"
            f"- {_artifact(task, 'knowledge_summary.md')}\n"
            f"- {_artifact(task, 'log_analysis_report.md')}\n"
            f"- {log_key_facts_out}（里程碑 key-facts；完整 log 报告未就绪时先读它）\n"
            f"- {long_line_out}（若存在，长行结构化证据）\n"
            f"- {log_overview_out}（若存在，轻量日志概览）\n"
            f"- {trace_out}（流程自动生成；若存在，外部文件候选，只按相关性选用）\n"
            f"\n输出文件（只允许写此文件）:\n"
            f"- {explore_json_out}（结构化交接；root 默认读此文件）\n"
            f"- {explore_derived_out} 与 code_files.md 由校验/生成工具从 "
            "code_explore.json 自动派生（code_files.md 抽取核心符号源码供 Git 分析），"
            "不要手写或覆盖这两个文件。\n\n"
            "工具约束：只使用 read_file、glob、grep、write_file（仅用于写本任务的 "
            "code_explore.json 产物），以及通过 mcp_load_tools 加载后的 codegraph_explore"
            "（完整工具名 mcp__codegraph__codegraph_explore）；"
            "本 worker 只做分析，不修改 daisy_root 下任何源码/配置，也不修改日志或"
            "最终 report.json；不运行 shell。\n"
            "代码结构探索优先使用 codegraph_explore 定位入口、符号、调用方/被调用方"
            "和影响范围；索引不可用、结果不完整或问题较小时，回退到 glob/grep/read_file。"
            "关键结论仍必须用 read_file 核对具体文件、行号和上下文，"
            "不能把图查询结果直接当作最终证据。\n\n"
            "完成纪律（避免超时导致 JSON 截断）：\n"
            "- 在总时间/步数预算约 70% 时，harness 会直接注入一条 checkpoint_reminder "
            "硬提醒（含当前 step/剩余时间）；收到后必须立即停止扩大检索，用 write_file "
            "整文件覆盖写出一个结构完整、可被 json.loads 解析的 code_explore.json "
            "checkpoint；剩余时间只做补全、修正和必要验证，不得开启新的全仓库检索。\n"
            "- checkpoint 必须包含 schema_version、summary、coverage、files、call_chains、"
            "findings、unresolved 全部顶层字段；不确定内容用 inference/unresolved 表达。\n"
            "- 若收到 root 转来的 validate 错误，只修复结构化字段/枚举并保留已有"
            "证据，不要无上限重做整轮探索；无法确定的内容放入 unresolved。\n\n"
            "任务：从日志报告、故障描述和知识摘要提炼搜索关键词，在 daisy_root 中"
            "搜索相关 API、请求入口、组件名、错误文案/错误码/日志字段、核心类与函数、"
            "后续处理链和失败分支。输出相关文件相对路径、核心符号及职责、从入口到"
            "失败点的调用链、故障相关性评估、搜索关键词和尚未确认的问题。"
            "trace_scan.md 只是候选，不是必读清单；只追踪与当前故障操作链相关的"
            "外部脚本/配置/playbook，无关候选无需读取，也不必逐条展开。没有相关外部链时"
            "明确写“不适用”。\n\n"
            "里程碑输入说明：若完整 log_analysis_report.md 尚未就绪，先基于 "
            "log_key_facts.md（错误签名、失败环节、候选代码关键词）做静态定位，"
            "不要等待完整日志报告；待完整 log 报告落盘后控制器会用完整产物做一致性"
            "校验，如有新增关键证据需补充探索或修正 call_chains。可先根据错误文案/"
            "函数名/类名静态定位入口与相关文件，再逐条核对证据行号。\n\n"
            "搜索范围要逐步扩大：先根据日志报告、trace_scan.md 和知识摘要定位相关目录/文件"
            "（如 daisy_root/code/calla 及其 API、ansible、playbook 子目录），"
            "优先使用具体文件名、函数名或合并正则做局部搜索，并尽量加 include 限制扩展名；"
            "不要默认并行运行多个全仓库 grep；只有局部搜索未命中时才扩大范围，"
            "且同一目录树不要重复全量扫描。\n\n"
            f"{SCHEMA_GUIDANCE}\n"
            "确定关键链时不要只凭文件出现就下结论：必须满足与 issue_info/时间窗口匹配、"
            "入口与关键步骤有代码 file:line、至少一个步骤有日志证据，并覆盖正常路径和"
            "可能失败分支；未命中的平行路径放 reference 或 unresolved。优先保留从入口到"
            "观察结果的最小充分链，不要把多条链的无证据推测混成一条。\n\n"
            "只读 daisy_root 和输入产物，不改源码/日志，不写最终 report.json。"
            "输入产物缺失时记录限制并继续搜索。"
            "完成后回复产物路径和主要待确认问题。\n"
        ),
        "git": (
            "你是 daisy 故障定界流程的 Git 历史分析 worker。\n"
            + pre
            + f"\n输入文件（先读）:\n"
            f"- {git_raw}（固定脚本生成的历史证据）\n"
            f"- {_artifact(task, 'code_files.md')}\n"
            f"\n输出文件（只允许写此文件）: {git_out}\n\n"
            "任务：基于 git_history_raw.md 中的提交记录、numstat 和实际 diff，"
            "写入 git_history_analysis.md：\n"
            "- 提交记录表：完整 commit ID、日期、作者、说明、关联单号（如 TCF-XXXXXX）、"
            "相关性；\n"
            "- 逐个提交结合实际 diff 的变更影响分析，不能只看提交说明；\n"
            "- 至少 1 次重要提交的 diff 证据；\n"
            "- 30 天内的代码修改标注“需要重点验证”；\n"
            "- 变更结论、重点验证项和仍不确定的地方。\n\n"
            "只读输入产物，不运行 git 或 shell，不修改源码/日志。若 raw 显示不是 "
            "Git 仓库、无历史或输出被截断，如实记录限制，禁止编造提交或 diff。"
            "大产物分块写入（append=true）。完成后回复产物路径和证据限制。\n"
        ),
    }


def render_reviewer_prompt(
    task: AnalysisTask,
    *,
    branch_id: str | None = None,
    scope: dict[str, object] | None = None,
    draft_path: Path | None = None,
) -> str:
    """渲染报告 reviewer prompt；增量轮只复核改动范围。"""
    draft = draft_path or (task.output_dir / "report_draft.json")
    report = task.output_dir / "report.json"
    output = _artifact(task, "review_findings.json")
    artifacts = task.output_dir / "artifacts"
    scope = scope if isinstance(scope, dict) else {"mode": "full"}
    mode = str(scope.get("mode", "full"))
    scope_lines: list[str] = []
    if mode == "incremental":
        scope_lines = [
            "\n本次为增量复核（incremental review），不要重新做全量审核：\n",
            f"- 基准分支: {scope.get('base_branch_id')}\n",
            f"- 上一轮草案快照: {scope.get('base_draft_snapshot')}\n",
            f"- 上一轮 findings 快照: {scope.get('previous_findings_snapshot')}\n",
            f"- 变更字段: {scope.get('changed_fields')}\n",
            f"- 变更章节: {scope.get('changed_sections')}\n",
            f"- 变更引用: {scope.get('changed_citations')}\n",
            "\n仅复核：\n",
            "1. 上一轮 findings 中要求修改的问题是否已经解决；\n",
            "2. 上列变更章节/字段/引用修改后的语义、证据和结论一致性；\n",
            "3. 改动是否引入新的 blocking 问题。\n",
            "不要重新全量扫日志、全量读源码或重复检查未改动章节；"
            "未改动且上一轮已通过的部分视为仍有效，除非改动直接影响其结论。\n",
            "优先读取 controller 生成的 artifacts/citation_evidence.json 与下面的 diff，"
            "只对变动引用做必要的定向核对。\n",
        ]
        diff = str(scope.get("diff_excerpt") or "")
        if diff:
            scope_lines.append("\n草案 diff（仅供定位，最终以当前草案快照为准）:\n```diff\n")
            scope_lines.append(diff)
            scope_lines.append("\n```\n")
    elif mode == "full":
        scope_lines = [
            "\n本次为全量审核（first review 或归属组件/置信度范围变化）："
            "只检查决定定界结论的部分，不逐段重审过程性叙述：\n",
            "- 必审：component、confidence、conclusion_summary、"
            "sections.basis、sections.core_log_evidence、"
            "sections.root_cause_inference；component=Daisy组件时还包括 daisy 的关键定界字段；\n",
            "- 过程性章节（log_analysis、code_analysis、git_analysis、"
            "contradiction_analysis）仅检查是否与结论/核心证据明显矛盾，"
            "或是否隐瞒 partial/timeout/unresolved；不逐段复核过程细节；\n",
            "- 审核引用时只核对上述必审范围中的关键主张，"
            "不要扩展到与结论无关的细节。\n",
        ]
    deadline_line = (
        "\n注意：整个 review 阶段共享 controller 的 420 秒总墙钟预算，"
        "你必须在本次分配的 max_seconds 内完成；先读 citation_evidence.json 和变更范围，"
        "优先形成 findings 并写入输出文件，不要把预算耗尽在重复查日志/源码上。\n"
    )
    branch_field = f'"{branch_id}"' if branch_id else '"review-1"'
    if mode == "incremental":
        inputs = (
            f"\n输入文件（先读）:\n"
            f"- {draft}（待审核草案快照）\n"
            f"- {artifacts / 'citation_evidence.json'}（controller 预检生成的引用内容；优先读取）\n"
            f"- {scope.get('base_draft_snapshot')}（上一轮草案快照）\n"
            f"- {scope.get('previous_findings_snapshot')}（上一轮 findings）\n"
        )
        if scope.get("diff_excerpt"):
            inputs += "- 下方 diff 片段（用于定位改动）\n"
        inputs += (
            "- 需要核对证据时，再按需读取相关 worker 产物或源码；"
            "不要重新全量读取 knowledge_summary/log_analysis/code_explore。\n"
        )
    else:
        inputs = (
            f"\n输入文件（先读）:\n"
            f"- {draft}（待审核草案）\n"
            f"- {artifacts / 'citation_evidence.json'}（controller 预检生成的引用内容；优先读取）\n"
            "- 不要先通读 worker 全套产物；仅当 citation_evidence.json 缺少核对所需的"
            "直接上下文时，按具体引用路径读取必要片段。\n"
        )
    return (
        "你是 daisy 故障定界流程的报告 reviewer。\n"
        + _preamble(task)
        + inputs
        + "".join(scope_lines)
        + deadline_line
        + "\n"
        f"输出文件（只允许写此文件）: {output}\n\n"
        "任务：只读审核 report_draft.json 是否可以进入最终报告。不要修改 "
        "report_draft.json、report.json、源码或日志；只写 review_findings.json。\n"
        "说明：控制器在送审前已执行确定性 preflight（report_draft 的 JSON 结构、必填字段、"
        "引用路径存在性/唯一性、行范围和空行检查及规范化）；不要把这些机械项作为 blocking，也无需逐条重查"
        "引用路径是否存在。若发现引用内容与证据不一致、日志/代码事实矛盾、遗漏关键失败"
        "分支或过度推断，仍必须如实标为 blocking。\n"
        "语义自检（仅限上述审核范围；增量轮仅限本次变更范围）：\n"
        "- 引用行存在并不等于语义匹配：必须对照 citation_evidence.json 中该行原文，"
        "判断它是否真的支持报告写出的动作、状态、错误和因果关系；\n"
        "- 只有接口名/模块名命中、但该行描述的是另一分支、成功日志、汇总行或"
        "仅间接相关时，标为 blocking 或要求补充直接证据；\n"
        "- 数字、阶段名、节点名、成功/失败状态必须与证据原文一致，不能把"
        "另一节点/另一轮次的结果迁移过来；\n"
        "- 无直接证据时只能写已证实事实或明确标注推断，不得编造因果。\n\n"
        "必须检查（只针对审核范围内的结论和关键主张）：\n"
        "1. 归属组件、置信度与结论摘要是否有证据支撑；\n"
        "2. 关键主张的引用原文是否语义支持，而不是只有文件名/接口名命中；\n"
        "3. 审核范围内是否隐瞒 partial 降级、worker 失败/超时或 unresolved；\n"
        "4. 是否存在过度推断、证据与结论矛盾、遗漏关键失败分支；\n"
        "5. 增量轮只检查 changed_sections/changed_citations 与上一轮 findings，"
        "除非发现改动直接影响其他章节。\n"
        "不要检查 JSON 结构、字段完整性、引用路径存在性/唯一性、行范围或空行，"
        "这些由 controller preflight 负责；不要通读审核范围外的过程性章节。\n\n"
        "输出必须是合法 JSON，结构如下（不要输出 Markdown 代码围栏）：\n"
        "{\n"
        '  "schema_version": "1.0",\n'
        f'  "branch_id": {branch_field},\n'
        f'  "scope_mode": "{mode}",\n'
        '  "summary": "审核摘要",\n'
        '  "findings": [\n'
        "    {\n"
        '      "id": "R1",\n'
        '      "severity": "blocking|attention|info",\n'
        '      "location": "report_draft.json 字段或产物位置",\n'
        '      "issue": "具体问题",\n'
        '      "evidence": "支持该问题的证据或缺失项",\n'
        '      "required_action": "要求 root 如何修改"\n'
        "    }\n"
        "  ]\n"
        "}\n"
        "没有发现问题时 findings 写 []，不要编造问题。结论无证据、引用错误或"
        "引用与主张语义不匹配、隐瞒降级、矛盾未解释必须标为 blocking；"
        "措辞或补充建议可用 attention/info。增量轮中上一轮已关闭的问题不要重复提出，"
        "除非仍可在当前草案中复现。\n"
    )


def render_hypothesis_prompt(
    task: AnalysisTask,
    *,
    branch_id: str,
    hypothesis: dict[str, object],
    plan_path: Path,
    output_path: Path,
) -> str:
    """渲染单个假设的取证 prompt。"""
    artifacts = task.output_dir / "artifacts"
    hypothesis_id = str(hypothesis.get("id", ""))
    claim = str(hypothesis.get("claim", ""))
    focus = str(hypothesis.get("focus", ""))
    return (
        f"你是 daisy 故障定界流程的假设取证 worker（分支 {branch_id}，"
        f"假设 {hypothesis_id}）。\n"
        + _preamble(task)
        + f"\n本地假设:\n- id: {hypothesis_id}\n- claim: {claim}\n- focus: {focus}\n"
        f"\n输入文件（先读）:\n"
        f"- {plan_path}\n"
        f"- {artifacts / 'knowledge_summary.md'}\n"
        f"- {artifacts / 'log_analysis_report.md'}\n"
        f"- {artifacts / 'code_explore.json'}\n"
        f"- {artifacts / 'code_analysis.md'}\n"
        f"- {artifacts / 'trace_scan.md'}（若存在）\n\n"
        f"输出文件（只允许写此文件）: {output_path}\n\n"
        "任务：只围绕当前假设独立取证，不要替其他假设下结论，也不要写最终报告。"
        "优先用 read_file/grep/glob 核对已有产物和源码；只读 daisy_root 与输入产物，"
        "不运行 shell，不修改源码/日志/其他产物。\n"
        "必须判断本假设是 supported、refuted 还是 inconclusive，并给出可核对的证据。"
        "如果证据不足，如实写 inconclusive，不要为了支持假设而编造。\n\n"
        "输出必须是合法 JSON（不要输出 Markdown 代码围栏）：\n"
        "{\n"
        '  "schema_version": "1.0",\n'
        f'  "hypothesis_id": "{hypothesis_id}",\n'
        '  "claim": "当前假设陈述",\n'
        '  "status": "supported|refuted|inconclusive",\n'
        '  "confidence": "high|medium|low",\n'
        '  "evidence": [\n'
        '    {"artifact": "产物或源码路径", "location": "行号/章节", "finding": "证据说明"}\n'
        "  ],\n"
        '  "checks": [{"name": "检查项", "result": "结果"}],\n'
        '  "unresolved": ["尚未确认的问题"]\n'
        "}\n"
        "status=supported 或 refuted 时，evidence 至少有一条且必须指向实际可读位置；"
        "没有证据只能写 inconclusive。完成后只回复产物路径和结论摘要。\n"
    )


def render_verifier_prompt(
    task: AnalysisTask,
    *,
    branch_id: str,
    hypothesis: dict[str, object],
    hypothesis_path: Path,
    output_path: Path,
) -> str:
    """渲染单个假设的独立验证 prompt。"""
    artifacts = task.output_dir / "artifacts"
    hypothesis_id = str(hypothesis.get("id", ""))
    claim = str(hypothesis.get("claim", ""))
    return (
        f"你是 daisy 故障定界流程的假设验证 worker（分支 {branch_id}，"
        f"假设 {hypothesis_id}）。\n"
        + _preamble(task)
        + f"\n待验证假设:\n- id: {hypothesis_id}\n- claim: {claim}\n"
        f"\n输入文件（先读）:\n"
        f"- {hypothesis_path}（待验证的 hypothesis.json）\n"
        f"- {artifacts / 'knowledge_summary.md'}\n"
        f"- {artifacts / 'log_analysis_report.md'}\n"
        f"- {artifacts / 'code_explore.json'}\n"
        f"- {artifacts / 'code_analysis.md'}\n"
        f"- {artifacts / 'code_files.md'}、{artifacts / 'git_history_analysis.md'}（若存在）\n\n"
        f"输出文件（只允许写此文件）: {output_path}\n\n"
        "任务：独立复核该假设及其证据，判断 supported、refuted 或 inconclusive。"
        "不要直接相信 hypothesis.json 的结论：检查证据是否真实、是否与当前故障时间窗/"
        "日志/代码一致，是否存在反证。只读输入和 daisy_root，不运行 shell，"
        "不修改源码、日志或其他产物。\n"
        "如果无法取得足够证据，写 inconclusive；不要编造。\n\n"
        "输出必须是合法 JSON（不要输出 Markdown 代码围栏）：\n"
        "{\n"
        '  "schema_version": "1.0",\n'
        f'  "hypothesis_id": "{hypothesis_id}",\n'
        '  "verdict": "supported|refuted|inconclusive",\n'
        '  "confidence": "high|medium|low",\n'
        '  "evidence": [\n'
        '    {"artifact": "产物或源码路径", "location": "行号/章节", "finding": "验证依据"}\n'
        "  ],\n"
        '  "reason": "验证结论说明",\n'
        '  "unresolved": ["尚未确认的问题"]\n'
        "}\n"
        "verdict=supported 或 refuted 时 evidence 至少有一条且必须指向实际可读位置。"
        "完成后只回复产物路径和验证结论。\n"
    )
