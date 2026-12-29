---
name: daisy-code-analysis
description: 基于清洗后的 daisy 故障日志、故障信息和只读 daisy 源码完成归属组件定界；当归属为 Daisy组件 时继续完成代码级根因分析并生成五指山兼容的 JSON 报告。适用于 daisy 故障定界、组件归属、调用链/代码入口定位、近期提交关联和生成故障分析报告；不负责日志下载/清洗、工单或防火墙操作。
version: 2026.12.29.1
compatibility: bwrap-agent; local cleaned logs; read-only daisy source
---

# daisy 故障代码分析

本 skill 只写 **root 操作说明**。角色规则单一来源是
`daisy_fault_localization/roles.py` 与 `daisy_fault_localization/prompts.py`；
产物 schema、报告和证据校验分别以 `code_explore.py`、`report_validation.py`、
`evidence_check.py` 为准。不要在本 skill、prompt、README 中复制同一批硬规则。

## 适用边界与输入

- 适用：基于已清洗日志做故障定界/根因分析、检查近期提交并生成五指山兼容报告。
- 不适用：日志下载/清洗、SSH 搬运、工单和防火墙操作。
- 常用输入：`issue_id`、`issue_info`、清洗日志（默认 `<issue_root>/faults`）、
  只读 `daisy_root`（默认 `$DAISY_ROOT` 或 `~/code-for-dev/daisy`）、
  输出目录（默认 `<issue_root>/analysis`）。
- 输出目录下的 `artifacts/workflow_state.json` 是唯一流程状态文件。
- 开始前确认日志 `manifest.json` 可用；分析限制写入报告，不得伪造日志或结论。

## 操作流程

在仓库根目录执行。先准备一次：

```bash
python3 -m daisy_fault_localization prepare \
  --issue-root "work/<issue_id>" \
  --issue-info-json '<issue_info JSON对象>'
```

`--issue-id` 可自动推导 `work/<issue_id>`；`--logs-dir`、`--output-dir`、
`--daisy-root` 可覆盖默认值。`prepare` 生成 `task.json`、`spawn_plan.json`、
worker prompts 和确定性辅助产物；这些产物缺失时再重跑对应命令。

之后不要手写阶段顺序，反复执行：

```bash
python3 -m daisy_fault_localization next --task "<output_dir>/task.json"
```

按返回 JSON 的 `status`、`phase`、`actions`、`attention`、`blocking` 行动：

- `kind=spawn`：严格使用 action/`spawn_plan.json` 中的 `preset`、`agent_name`、
  `prompt_path`、`max_steps`、`max_seconds` 启动 worker（retry 时以 action 的
  `prompt_path` 为准，它指向含续跑说明的 branch prompt），不复制或改写 prompt；
  必须显式传入 action 的步数/墙钟预算，不能省略预算依赖 preset 兜底。
  若 action 带 `checkpoint_fraction`/`checkpoint_artifact`，必须原样传给
  `spawn_agent` 的同名参数（harness 会在预算到达该比例时硬提醒 worker 落盘）。
  若一次 `next` 返回多个相互独立的 spawn action（例如阶段1的 KB 与 log），
  在同一轮立即为每个 action 各启动一次，不要等一个完成再启动另一个，也不要重复 spawn。
  **spawn 后必须保持本轮存活，等待全部 worker 结束**：在 `agent.py` 一次性运行中，
  根 turn 结束后仍在运行的子 agent 会被中断（子 agent 完成通知只有在根 turn 仍存活
  时才会被消费）。同一轮 spawn 完成后，对每个刚启动的 worker 调用
  `wait_agent(target=<agent_name>, timeout_seconds=<该 action 的 max_seconds>)`
  做一次长等待；单个 worker 完成即返回，全部返回后再调用 `next`。不要用 60~180s
  短超时反复轮询，也不要在 worker 仍运行时直接结束本轮。只有宿主明确支持后台
  通知续 turn（如交互式 GUI 会话）时才可直接结束本轮等待通知。
- `kind=command`：直接执行命令。
- `kind=decide_component`：依据日志和代码证据确定组件后执行：
  ```bash
  python3 -m daisy_fault_localization next --task "<output_dir>/task.json" \
    --component "<组件>"
  ```
- `kind=write_draft`：优先以 `artifacts/report_draft_template.json`（action 的
  `template_path`）为骨架写 `report_draft.json`：替换所有 TODO、核对预填引用、
  补齐结论/组件/置信度与降级说明，再 `next` 或 `finalize`。模板也可手动重建：
  `python3 -m daisy_fault_localization draft-template --task <task.json> [--component <组件>]`。
- `next` 是唯一状态机入口：写完草案或 reviewer 完成后必须立刻再次调用 `next`，
  让 controller 先消费 review/创建分支；不要在 reviewer 结果尚未被 `next` 消费时
  连续改草案或自行 `review-extend`，否则旧 review 会成为 stale/superseded。
  不得绕过 `next`/`finalize` 直接改 `workflow_state.json` 或 branch 状态。
  - `phase=retry`：收到带 `branch_id/attempt/max_attempts` 的 spawn 时，按原
  preset 与 action 的 `prompt_path`（含续跑说明与 previous_artifact 路径）做一次
  受控重试；旧产物已快照到 `branches/<id>/`，不要手动覆盖历史。retry 只允许补齐
  快照基础上未完成的部分（kb/log 需 `CHECKPOINT: COMPLETE` 收尾）。
- `phase=review`：启动 `daisy-reviewer`，它只写 `artifacts/review_findings.json`。
  有 `severity=blocking` 的 finding 时 `next` 返回 `review_rework` 和
  `write_draft` 动作；按 findings 修改草案后重新 `next` 触发复审。
  review 按 `report_draft.json` 的 sha256 内容绑定，mtime 变化不会使已通过审核失效。
  首次审核为全量；同一组件/置信度下的后续轮次只复核上一轮修改的段落、引用和
  findings（增量 review，prompt 为每个 reviewer 分支独立生成）。reviewer 必须在
  findings 中写回 `branch_id` 与 `scope_mode`。整个 review 阶段总时长硬上限
  420 秒（从首个 review 分支创建起算）；action 的 `max_seconds` 是阶段剩余预算，
  必须按该值启动 reviewer；预算耗尽时 `next` 返回 `blocked`。首次审核范围只覆盖
  component/confidence/conclusion_summary、basis、core_log_evidence、
  root_cause_inference（Daisy 组件另含 daisy 关键字段），过程性章节仅在矛盾或
  隐瞒降级时检查；reviewer 只读取草案与 citation_evidence.json，不做全仓
  glob/grep 或通读 worker 全套产物。reviewer 通过后草案再次修改时，
  `next` 初始审核预算默认 4 次，最多自动追加 2 次（即最多 6 次，记录在
  `workflow_state.json.review_extensions`）。自动追加次数用完后，需经人工确认后在
  当前草案上原地续审：
  `python3 -m daisy_fault_localization review-extend --task <task.json> --confirm`。
- 多假设分支：在 `code_explore.json` 校验通过且 component 尚未确定时，可写
  `branch_plan.json`（2–3 个 hypothesis、问题、预算、成功标准），执行
  `python3 -m daisy_fault_localization branch propose --task <task.json> --input <plan>`；
  之后 `next` 依次返回 hypothesis worker、verifier，最后给出确定性
  `branch_result`。`branch list --task <task.json>` 可查看状态。

### root 编排、日志检索与草案预检

- root 只做编排、组件判定、写草案、触发 review/finalize；worker 产物缺失或
  互相矛盾时才补查，不要重复全量扫日志/源码。遇到 `attention`/`blocked` 优先
  读结构化返回，不要为了排障翻工具链源码。
- root 禁止阅读 `daisy_fault_localization/`、`bwrap_agent/` 等工具链实现来猜状态机；
  禁止重跑 `read_file`/`grep` 全量扫日志或源码替代 worker 产物；只读取
  `next` 返回的 action/attention/blocking、worker 产物、`report_draft.json` 与
  `artifacts/citation_evidence.json`。根因定位交给 worker，root 负责汇总与收口。
- 大日志、多节点和时间窗定位用 `log-search`（流式、不限文本文件大小、返回
  相对路径+行号+原文）；`log-overview` 会给出 manifest 中的 `master_node`，
  先确认故障窗口实际主控再分析。需要扩到原始日志时加 `--scope raw`。
- `next` 在草案送 reviewer 前自动执行确定性 preflight（JSON 结构、必填字段、
  引用路径存在性/唯一性、行范围/空行检查并规范化），并生成
  `artifacts/citation_evidence.json`（每条引用的原行文本、所在主张上下文、
  标识符/数字重合提示）；同时对“首条/最早/首次出现”类主张自动回查引用文件的
  最早命中行（不早于引用行才通过）；返回 `status=attention`、
  `phase=draft_preflight` 时按返回的 `write_draft` 修复草案后再 `next`。
  也可手动执行：
  `python3 -m daisy_fault_localization preflight-draft --task <task.json>`
  （加 `--check` 只检查不写回）。
- 提交 review 前 root 必须做一次语义自检：逐条打开 `citation_evidence.json`，
  对照 `claim_contexts` 与 `lines` 原文，确认引用的动作/状态/节点/数字/因果确实
  支持主张；仅路径存在或标识符有交集不够。`semantic_check.needs_attention=true`
  表示机械提示需要人工核对（不是自动 blocking），必须亲自读原文确认或在草案中
  补充更直接的引用；reviewer 也会重点检查引用与主张是否语义一致，而不只查路径。
- 复杂故障建议 root 使用 `--max-steps 120–150 --max-seconds 2400–3600`；早启动
  worker，给审核和 finalize 预留步数/墙钟；不要等到父预算快耗尽才启动 reviewer。

### worker 状态与校验

worker 产物非空落盘后，`next`/`validate` 会自动记录 `completed`。只有在 worker
失败、超时、重跑或需要显式说明时，才需要手动记录实际状态；历史失败不会被自动
完成覆盖：

```bash
python3 -m daisy_fault_localization validate --task "<output_dir>/task.json" \
  --worker-status log=timeout --worker-note log="超时后保留已落盘产物"
```

需要“校验通过就继续”时使用合并入口：

```bash
python3 -m daisy_fault_localization advance --task "<output_dir>/task.json"
```

`advance` 等价于 `validate` 后直接返回 `next` 结果；`blocking` 或后续 `next`
为 `blocked` 时返回非零退出码。也可以继续分别调用 `validate` 与 `next`。

`--allow-partial` 会持久化降级决定；`status=blocked` 时查看 `blocking`，不要绕过 gate。

### 关键节点

1. **阶段1**：`next` 要求 KB 与日志 worker 产物；二者就绪后返回阶段1 gate 的
   `validate` 动作。KB 与 log 互不依赖，`next` 会同时返回两者的 spawn/retry
   action，root 必须并行启动。gate 必须在 `code_explore.json` 生成之前通过。
   log worker 会先写里程碑产物 `artifacts/log_key_facts.md`（窗口、失败环节、
   错误签名、关键证据与候选关键词）；在 KB 就绪且 key-facts 有效时，`next`
   可先运行 `validate --role kb --role log-key-facts` 并提前启动 code-explore，
   不必等完整 log 报告。此后 `phase=log_pending` / `status=waiting` 表示完整
   log 仍在生成：保持本轮用 `wait_agent`（长超时）等待 log worker 返回，再 `next`
   做最终一致性校验（`validate --role kb --role log --role log-key-facts --role code-explore`），
   校验通过后才会进入组件判定。不要为等待而反复短超时轮询。
2. **trace-scan**：日志 worker 产物生成后由 `next` 自动运行，产出
   `trace_scan.md/json`。它只提供候选提示，不阻断流程；无需 root 手动执行。
3. **代码探索**：`next` 启动 `daisy-code-explore`，唯一权威产物是
   `code_explore.json`，`code_analysis.md` 由校验工具自动派生，不要手写。
4. **组件判定**：校验通过后由 root 决定组件；仅 `component == Daisy组件` 时
   进入 `code_files.md` 自动生成与 Git 历史阶段，其他组件跳过并在报告中说明。
5. **code-explore → code_files.md 交接**：不再有 code-read worker。
   `next` 用确定性脚本 `daisy_fault_localization.code_files` 按 `code_explore.json`
   的 `files[].path`/`files[].symbols` 与 `call_chains[].entry/steps` 抽取源码到
   `code_files.md`（最多 5 个文件，末尾带 `ANALYZED_FILES:` 行），供 Git 历史与
   报告证据校验使用；不要手写该文件，也不要再 spawn code-read。
6. **报告收口**：`next` 返回 `write_draft` 后写 `report_draft.json`，再执行
   `finalize --task <task.json>`。`finalize` 统一完成校验、构建报告和证据复核，
   返回 `ok` / `attention` / `blocking`；`blocking` 必须修复，`attention` 需说明影响。
   报告草稿字段、组件列表和证据规则以校验模块为准。草案写完后必须经过
   reviewer；`review_rework` 必须修改后重新审核，通过前 `finalize` 会阻塞。

## 异常速查

| 情况 | 处理 |
|---|---|
| 日志 manifest 为 failed/empty | 停止定界，说明缺失原因 |
| `phase=stage1` 且 `status=waiting` / `phase=log_pending` | worker 仍在运行（里程碑已生成），用 `wait_agent` 长超时等待其返回后再 `next`；不要结束本轮，不要重复 spawn；log 在后台运行时只等 `wait_for` 列出的 kb/log-key-facts 里程碑 |
| kb/log 产物含 `CHECKPOINT: INCOMPLETE` | 视为未完成，`next` 会返回 retry（prompt 带续跑说明与快照路径）；续写完成后以 `CHECKPOINT: COMPLETE` 收尾 |
| worker 超时/失败但产物可用 | 记录实际状态；`next` 会先尝试受控 retry（默认 1 次，旧产物快照保留），失败历史保留，按 partial 处理；重试预算耗尽后继续需显式 `--allow-partial` 且报告说明降级 |
| `phase=retry` | 使用 action 中同一 preset/prompt 重跑，不要修改 branch/attempt 字段；预算耗尽时看 `attention/blocking` |
| `phase=review_rework` | 读 `review_findings.json` 修改 `report_draft.json`，再 `next` 复审；不要绕过 reviewer 直接 finalize |
| `phase=review` 且 `blocking` 提示审核预算耗尽 | 人工确认后执行 `review-extend --task <task.json> --confirm` 原地续审；不要直接改状态绕过 |
| `phase=branch_hypothesis` | 按 action 的 `branch_id/hypothesis_id` 启 hypothesis 或 verifier worker；等全部产物结构有效后由 controller join，不要自行合并 |
| `validate` 返回 attention | 看 `attention`/`blocking`/`structured_errors`；把结构化错误交给同一 worker 定点修复 |
| `status=blocked` | 查看 `blocking`；不要绕过阶段 gate |
| 需要了解角色约束/schema | 查 `roles.py`/`prompts.py`、`code_explore.py`、`report_validation.py`、`evidence_check.py` |

## 最终回复

至少说明 `report.json` 路径、归属组件、置信度和最关键依据；若有降级或未完成项，
说明限制和需要补充的信息。最终文件由 `finalize` 生成，不要在回复中手写不一致的报告。
