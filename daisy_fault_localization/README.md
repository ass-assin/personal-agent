# daisy 故障定界外部工作流工具

fault-localization 的 daisy 外部扩展。它复用 `bwrap_agent` 的通用 agent/工具能力，
但 daisy 流程、校验和报告逻辑保持独立（不导入 `bwrap_agent` 业务模块）。

规则维护边界：

- 角色规则：`roles.py`、`prompts.py`；
- 产物 schema 与校验：`code_explore.py`、`report_validation.py`、`evidence_check.py`；
- root 操作方式：本 README 与 `.dsh/skills/daisy-code-analysis/SKILL.md`。
  不要在文档、prompt、上游规则中重复维护同一批硬规则。

## 准备与主流程

从仓库根目录执行：

```bash
python3 -m daisy_fault_localization prepare \
  --issue-root "work/DEMO-001" \
  --issue-info-json '{"tcf_scene":"一键式升级","issue_involved_function":"改配"}'
```

`prepare` 生成 `task.json`、`spawn_plan.json`、worker prompts 和确定性辅助产物
（长行证据、日志概览等）。默认日志在 `work/<issue_id>/faults`，输出在
`work/<issue_id>/analysis`；`--logs-dir`、`--output-dir`、`--daisy-root` 可覆盖。
`daisy_root` 默认取 `$DAISY_ROOT`，否则为 `~/code-for-dev/daisy`。

大日志/多节点补查统一使用流式检索，不依赖通用 grep 的文件大小上限：

```bash
python3 -m daisy_fault_localization log-search --task "<output_dir>/task.json" \
  --pattern 'ERROR|timeout' --start-time "2026-12-23 10:00:00" \
  --end-time "2026-12-23 10:10:00" --scope all --max-matches 100
```

该命令返回相对 `logs_dir` 的路径、行号、时间戳和原文，并写
`artifacts/log_search.json`；`log-overview` 同时输出 manifest 中的
`master_node` 等主控信息，用于先确认故障窗口的实际主控节点。

随后由 root 循环执行：

```bash
python3 -m daisy_fault_localization next --task "work/DEMO-001/analysis/task.json"
```

根据返回的 `status`（`ready`/`done`/`blocked`）、`phase`、`actions`、
`attention`、`blocking` 行动：`spawn` 启动 action 指定的 worker preset（必须显式
使用其中的 `prompt_path`、`agent_name`、`max_steps`、`max_seconds`，预算和工具范围
以 action/preset 为上限）；一次返回多个相互独立的 `spawn` 时必须并行启动；
写完草案或 reviewer 完成后必须先再次调用 `next` 消费 review，不得在 review 未收口时
连续改草案或直接手改状态。`command` 执行命令；
`decide_component` 由 root 决定组件后调用 `next --component <组件>`；
`write_draft` 写 `report_draft.json` 后继续。`next` 还会在门禁处返回受控动态分支
动作（`phase=retry/review/review_rework/branch_hypothesis`）。

`workflow_state.json` 是唯一状态文件（worker 事件、校验历史、component、
allow_partial、finalize、branches、policies）。worker 产物非空落盘后，`next`/`validate` 会自动记录
`completed`；失败/超时等异常状态或重跑说明才需要显式记录：

```bash
python3 -m daisy_fault_localization validate --task "work/DEMO-001/analysis/task.json" \
  --worker-status log=timeout --worker-note log="超时后保留已落盘产物"
```

`validate` 是统一校验入口，返回 `ok`/`attention`/`blocking` 并写入校验历史。
需要合并校验与推进时：

```bash
python3 -m daisy_fault_localization advance --task "work/DEMO-001/analysis/task.json"
```

`advance` 先执行校验，通过后直接返回 `next` 结果；`blocking` 或后续 `blocked`
时返回非零退出码。`--allow-partial` 持久化降级决定，历史 timeout/failed/error
不会被后续重跑清除。

## 受控动态分支（固定主干 + 局部动态）

主干顺序保持确定；动态只发生在预定义门禁，所有分支记录在
`workflow_state.json.branches`，产物在 `branches/<branch_id>/`，并受
`policies` 预算约束：

- `retry`：worker 超时/失败、产物缺失或结构化产物无效时，`next` 返回带
  `branch_id/attempt/max_attempts/previous_artifact` 的 spawn 动作；旧产物会先快照。
  默认最多重试 1 次；预算耗尽后，`allow_partial=true` 则记录 attention 继续，
  否则 `blocked`。
- `review`：`report_draft.json` 生成后，`next` 启动只读 reviewer 写
  `artifacts/review_findings.json`。存在 `severity=blocking` 的 finding 时返回
  `phase=review_rework` 和 `write_draft` 动作；修改草案后需要重新审核。`finalize`
  也会校验当前草案是否已有通过的 review 分支。review 以草案 **sha256 内容** 绑定，
  mtime 仅作诊断，不因同内容重写使已通过审核失效。首次 review 为全量；同一组件/
  置信度下的后续 review 只复核上一轮修改涉及的段落、引用和 findings（增量 review），
  每个 review 分支有独立 prompt、草案/上一轮 findings 快照；若草案在 review 结果
  未消费前被修改，该分支会标记为 `superseded`，重新 `next` 会按新草案建分支。
  整个 review 阶段共享 420 秒墙钟预算（从首个 review 分支创建起算），每次返回的
  reviewer action 的 `max_seconds` 取该阶段剩余预算（同时受 60 步/420 秒单轮上限
  约束）；阶段预算耗尽时 `next` 返回 `blocked`，不再返回 reviewer 动作。轮次预算
  仍保持 `max_reviews=4`、自动最多追加 2 次，不通过减少轮次来满足时限。
  review 范围已收窄：首次全量审核只审 `component`/`confidence`/
  `conclusion_summary`、`basis`、`core_log_evidence`、`root_cause_inference` 及
  Daisy 关键定界字段；`log_analysis`/`code_analysis`/`git_analysis`/
  `contradiction_analysis` 仅在是否与结论明显矛盾或隐瞒降级时检查。全量轮只提供
  草案与 `citation_evidence.json`，不再要求通读 worker 全套产物；reviewer preset
  仅保留 `read_file`/`write_file`，不做全仓 `glob`/`grep`。
  初始预算 `max_reviews=4`；若 reviewer 通过后草案再次被修改（例如修正 finalize
  引用错误），`next` 最多自动追加 2 次审核（即最多 6 次，`auto_extend_after_pass=true`、
  `max_auto_extensions=2`），并在 `workflow_state.json.review_extensions` 记录
  扩容来源、原因和草案哈希。自动追加次数用完后，经人工确认可在当前草案上原地续审，
  无需重建状态：

  ```bash
  python3 -m daisy_fault_localization review-extend --task "<output_dir>/task.json" --confirm
  ```

  该命令只增加一次 `max_reviews` 预算并立即返回下一次 reviewer spawn 动作，不删除
  历史分支或产物；未传 `--confirm` 不会修改状态。
- `hypothesis`：在 `code_explore.json` 验证通过、component 尚未确定时，root 先写
  `branch_plan.json`，再执行：

  ```bash
  python3 -m daisy_fault_localization branch propose --task "<output_dir>/task.json" \
    --input "<branch_plan.json>"
  ```

  `next` 会先返回 2–3 个假设取证 worker，全部完成后返回独立 verifier；
  两者都完成后由控制器确定性 join，写 `branches/<id>/branch_result.json`，
  并在 `phase=component` 的 `decide_component` 动作中给出建议。
  `branch list --task <task.json>` 可查看分支状态。

分支策略默认值：`retry.max_retries=1`、`review.enabled=true`、
`review.max_reviews=4`、`review.auto_extend_after_pass=true`、
`review.max_auto_extensions=2`、`hypothesis.max_hypotheses=3`、
`hypothesis.max_agents=8`、`hypothesis.max_branches=2`。不要绕过 `blocked`；
分支产物的失败历史不会被自动覆盖。

## 阶段与关键点

1. **阶段1（KB + 日志）**：KB 与日志互不依赖，`next` 在同一轮返回两者的
   `spawn/retry` action，root 应并行启动；需要 `knowledge_summary.md` 和
   `log_analysis_report.md` 均就绪后运行覆盖 `kb`、`log` 的阶段1 `validate`
   建立 gate。KB/log 产物带 `CHECKPOINT: INCOMPLETE|COMPLETE` 断点标记
   （以最后一条为准），未完成 checkpoint 视为未完成并触发带快照与续跑说明的
   retry（`branches/<id>/resume_prompt.md`）。log worker 先写里程碑
   `log_key_facts.md`（窗口、失败环节、错误签名、关键证据、候选代码关键词）；
   key-facts 通过校验后，`next` 允许先运行 `validate --role kb --role log-key-facts`
   并提前启动 code-explore；完整 log 仍在生成时 `next` 返回
   `phase=log_pending, status=waiting`（root 结束本轮等完成通知，不轮询），
   完整 log 落盘后需再运行覆盖 `kb`、`log`、`log-key-facts`、`code-explore` 的
   一致性 `validate` 才进入组件判定。gate 必须早于 `code_explore.json` 生成，
   否则 `next` 返回 `blocked`。spawn 后 root 结束本轮等待子 agent 完成通知，
   不要用相同参数反复短超时轮询 `wait_agent`。
2. **trace-scan**：日志产物生成后由 `next` 自动运行，生成 `trace_scan.md/json`；
   只作为候选提示，不阻塞后续流程，root 无需手动执行。
3. **code-explore**：唯一权威产物是 `code_explore.json`，`code_analysis.md` 由
   校验工具从 JSON 自动派生，不要手写。
4. **组件判定与条件阶段**：root 在 code-explore 校验通过后决定组件。仅
   `component == Daisy组件` 时进入 `code_files.md` 抽取和 Git 历史阶段
   （`git-scan` + `daisy-git-history`）；其他组件跳过并在报告中说明原因。
5. **code-explore → code_files.md**：不再有 `code-read` worker。
   `next` 在 `code_files.md` 缺失/为空或早于 `code_explore.json` 时，调用
   `code_files.py` 按 `files[].path`/`files[].symbols` 与
   `call_chains[].entry/steps` 的 `file`/`line`/`symbol` 确定性抽取源码并生成
   `code_files.md`，供 Git 历史和报告证据校验使用。
6. **报告**：`next` 返回 `write_draft` 时若 `artifacts/report_draft_template.json`
   不存在会按现状产物（log_key_facts/log_analysis_report/code_analysis）
   自动生成骨架和预填引用（也可手动
   `draft-template --task <task.json> --component <组件>`），root 以模板为基础
   填写 `report_draft.json`，再执行
   `python3 -m daisy_fault_localization finalize --task <task.json>`。`finalize`
   统一完成 artifact 校验、构建报告和证据复核，返回 `ok`/`attention`/`blocking`。
    `blocking` 必须修复；`partial` 继续需显式 `--allow-partial` 且报告说明降级。
    报告字段与引用规则以 `report_validation.py`/`evidence_check.py` 为准。
    `next` 在 `report_draft.json` 非空后、送 reviewer 前会自动执行确定性
    preflight（JSON 结构、必填字段、引用路径存在性/唯一性、行范围/空行检查并规范化）
    并生成 `artifacts/citation_evidence.json`（引用原文行、主张上下文、标识符/数字
    重合提示）；同时自动回查“首条/最早/首次出现”类主张的引用行是否确为引用文件
    中关键词的最早命中行（`claim_check.py`），不早于引用行才通过。
    重合提示）；需要人工核对的语义提示通过 `attention` 返回，失败时
    `next` 返回 `status=attention`、`phase=draft_preflight` 和 `write_draft`
    动作。也可单独执行：

    ```bash
    python3 -m daisy_fault_localization preflight-draft --task "<task.json>"
    ```

    默认会把规范化后的引用路径写回草案；加 `--check` 只检查不写入。root 提交 review
    前必须逐条核对 `citation_evidence.json` 的原文、`claim_contexts` 与主张语义，
    `semantic_check.needs_attention=true` 时必须人工确认或在草案补充更直接的引用；
    路径存在不足以证明语义一致。reviewer 不再机械复核路径格式，只判断证据内容是否
    一致、是否过度推断或遗漏分支；其 `attention` 级别 finding 会随通过结果进入报告
    notice。`review_rework` 必须修改草案并重新审核，通过后才能 `finalize`；reviewer
    通过后如仍需修改草案，会自动追加有限次数审核，避免 finalize 修复后引用失效。

## root 编排与预算建议

- root 只负责编排、组件判定、写草案、触发 reviewer/finalize；禁止阅读工具链实现来
  猜状态机，禁止重跑全量 `read_file`/`grep` 扫描日志或源码替代 worker 产物。遇到
  `attention`/`blocked` 先看 `next`/`finalize` 返回的结构化字段；只读取结构化产物、
  `report_draft.json` 与 `citation_evidence.json`。日志和源码定点补查用
  `log-search`/`log-slice`，不要把原始日志搬进 root 上下文。
- 复杂故障建议 root `--max-steps 120–150`、`--max-seconds 2400–3600`；日志
  worker 默认 100 步/720s，reviewer 默认 60 步/420s（7 分钟墙钟上限），其他 worker
  维持 `roles.py` 定义。整个 review 阶段共享 420s 总墙钟预算（从首个 review
  分支创建起算），action 的 `max_seconds` 为阶段剩余时间；子 agent 的步数/墙钟同时
  受 action、preset 和父会话剩余时间约束；预设预算是硬上限，spawn 时显式传入的预算
  只能更小，不能更大。应在故障开始阶段并行启动 KB 与日志 worker，为后续审核和
  finalize 预留时间。
- 文件检索：`log-search`/`log-slice` 处理大日志和精确时间窗；通用 `grep` 对
  任意大小文本文件流式扫描，仅跳过二进制/不可读文件，并在输出中报告跳过数。

## preset 与边界

项目级 worker preset 位于 `.dsh/presets/`，固定工具范围与模型预算；预算会作为
spawn 的硬上限生效（允许调用方收紧，不允许放大）。只有
`daisy-code-explore` 开放 `mcp_load_tools`/`mcp__codegraph__codegraph_explore`，
并要求关键结论用 `read_file` 核对；预算 120 步/1500s，并通过 spawn 的
`checkpoint_fraction`/`checkpoint_artifact` 由 harness 到点强制提醒写产物。
其他 worker 不开放 MCP/CodeGraph 或 shell。动态分支使用 `daisy-reviewer`/
`daisy-hypothesis`/`daisy-verifier` preset，均为只读输入、只写本 worker 产物，
不开放 shell。`code_files.md` 由 `next` 调用 `code_files.py` 确定性生成，不再有
`code-read` worker/preset。
preset 只作用于子 agent，root 由 skill/任务 prompt 组织。

本目录和仓库根 `log_collection/` 都是外部扩展，`bwrap_agent/app/cli.py` 不注册
它们；需要时用 Python 模块方式调用。通用修复才属于 `bwrap_agent`。

## 单元测试

`tests/test_fault_localization.py` 覆盖 next/validate/advance/finalize 控制流、
条件阶段、报告/引用/证据校验、结构化 code_explore、自动 worker 状态、自动
trace-scan、code_files 确定性抽取、log-key-facts 里程碑 gate、harness
checkpoint 硬提醒，以及 retry/review/多假设分支的预算、回退与确定性 join。
