---
name: daisy-fault-eval
description: 当用户要把一个 Daisy 故障页面（iSpace/Wiki 页面及日志附件）加入 L1 故障定界测评，或询问如何从页面内容构造 fault_localization 案例时使用。覆盖页面与附件获取、日志核验/脱敏/裁剪、case/schema/gold 设计、隐藏金标校验、测试与 A/B 验证。
version: 2026.12.26.1
compatibility: python3,google-chrome
---

# 从故障页面加入 L1 故障定界测评

目标：把一个真实故障页面转成 `evals/L1/fault_localization` 下可重复评测的 case，并保留可审计的金标与证据链。全程不把页面正文、结论、凭据或原始未脱敏 IP 放入被测 fixture。

## 1. 先确认输入与边界

- 向用户索取或从消息中提取：页面 URL、故障标题、涉及组件/版本、期望纳入的 case id 或范围。
- 页面中的“五指山定界结论/AI 分析”通常只是候选结论，状态可能是“待审核”；记录人工确认片段（如有），在 gold 的 `notes` 中明确“待专家复核”。
- 页面正文可能含账号密码、内网 IP、生产主机信息；**只把必要内容转成脱敏后的 fixture 与本地工作笔记**，不要把页面全文、凭据、人工结论写进 fixture、case prompt 或提交。

## 2. 获取页面内容与附件

1. 用已登录的 Chrome profile 通过 CDP/页面 API 获取页面正文；本环境常用方式是在临时目录写一次性脚本启动 headless Chrome（`--remote-debugging-port`），复用 `Default` profile 的登录态访问页面。
2. 页面正文通常可从 iSpace 内容接口取得，保存为 `.tmp_ispace/<page>_content.json`，再提取 `contentBody` 到独立文本用于分析；该文件属于分析材料，不要放进 fixture。
3. 若页面带 `.tar.gz` 附件，优先从页面/接口的附件元数据（`fileId`、`groupKey`、`fileName` 等）走文档下载接口：
   - 先获取文档鉴权上下文（`docAuth`/应用配置等）；
   - 调用下载地址接口，再用返回的 `downloadUrl` 下载附件；
   - 记录 `fileId`、`groupKey`、下载文件大小和 SHA256。
4. 附件解压后先列目录和大小，确认日志树、关键日志文件、代码片段或提交记录是否齐全。

## 3. 从证据还原故障，标出可验证事实

1. 按时间线梳理：任务创建/触发、关键动作开始、失败点、重试、最终状态；同时找出同任务的成功对照节点/正常路径。
2. 对候选根因找直接证据：错误文案、异常栈、返回码、状态变更、配置/版本差异、相关代码执行路径。
3. 区分“页面结论”与“日志证明”：页面给出的行号、文件、IP 必须在附件中复核；找不到就降低置信度并在 `unresolved`/`notes` 说明。
4. 把最终需要 verifier 检查的事实压缩成少量互不依赖的“事实组”，避免把整段结论当成单一关键词。

## 4. 构造 fixture（只放日志与必要代码）

目录：`evals/L1/fault_localization/fixtures/<case-id>/logs/`

- 保留原始任务 ID、时间、关键错误文案、关键日志上下文；大日志可按关键时间窗裁剪，但 **gold 引用的最终行号必须与裁剪后的文件一致**。
- 固定映射脱敏 IP/主机名/账号/凭据：正文、文件名、日志路径里都要检查；用脚本扫描确认无原始 IP/凭据残留（注意 `/tmp/<ip>_authorized_keys` 这类文件名）。
- 可将页面/仓库中的关键代码片段放入 `logs/code/...`，但要标注是片段、去掉与结论相关的注释，保证代码路径可读。
- 至少覆盖 gold 的 `required_evidence_files`；每个文件至少有一条可定位有效证据。
- 不放入：页面正文、AI 结论、人工确认全文、gold、分析报告、原始凭据。
- 在 fixture 生成/修改后运行一次脱敏扫描与行号核对。

## 5. 定义 case / schema / gold

在 `evals/L1/fault_localization/` 下新增：

1. `cases/<case-id>.json`
   - `id`、`title`、`fixture`、`mode: read-only`、`max_steps`/`max_seconds`/`timeout_s`、`task_mode: investigate`；
   - `prompt`：描述故障场景与已知任务信息，**不泄露根因、证据行号或成功对照结论**；
   - 指向 `output_schema`、`gold`，配置 `verify: [{"type": "diagnosis"}]`。
2. `schemas/<case-id>.json`
   - 复用现有诊断 schema 的字段：`component`、`direct_cause`、`root_cause`、`confidence`、`evidence`（file/line/quote/supports）、`ruled_out`、`unresolved`。
3. `gold/<case-id>.json`
   - `expected_component_aliases`：覆盖中英文别名与合理同义词；
   - `direct_cause_groups`、`root_cause_groups`：每组是“同一事实的不同表达”，要求每组命中至少一个；不要把结论写成一句长句才匹配；
   - `required_evidence_files`、`min_valid_evidence`、`min_evidence_precision`、`line_tolerance`；
   - `notes`：记录来源页面、页面结论状态（待审核/已确认）、人工补充、脱敏映射、裁剪范围、fixture 限制与待复核事项。

gold 关键词要能被不同合理表述命中，但也要能拒绝错误组件/错误根因；新增后按第 6 步用正反例测试校准。

## 6. 添加 verifier 测试并验证

在 `tests/test_fault_localization_eval.py` 新增针对该 case 的测试类，至少覆盖：

- 资产与 fixture ready（文件、required_evidence_files 存在）；
- 一份“标准参考结论”能通过全部 verifier 检查（引用真实日志行号与原文）；
- 错误组件、错误直接原因、非环境类根因会被拒绝；
- 证据不足、重复证据、伪造行号/引文会被拒绝（与已有对抗测试互补）；
- 如改动了 gold/verifier，更新对应单元测试并运行：

```bash
python3 -m unittest tests.test_fault_localization_eval -v
```

确认 fixture 目录名、case id、gold id 一致；gold 中的行号必须能由 `sed`/`nl` 或测试实际验证。

## 7. 隐藏金标与 runner 校验

- runner 通过 `--hide` 把 `gold/` 隐藏进沙箱；新增 case 不需要把 gold 放进 fixture。
- 先跑列表/小样本，不要无意覆盖已有结果：

```bash
python3 -m evals.L1.fault_localization.run --list
python3 -m evals.L1.fault_localization.run --case <case-id> --arms baseline,generic --runs 1
```

- 只有用户明确要求时才跑模型 A/B；若未新增 prompt 变量，继续使用 `variants.json` 中的 `baseline`/`generic`/`no-auto-continue` 单变量 arm。
- 更新 `evals/L1/fault_localization/README.md` 的案例列表与 `variants.json` 的 description/case 列表，保持文档与实际案例一致。

## 8. 汇报

向用户说明：

- 新增的 case、fixture 文件与裁剪/脱敏策略；
- 当前 gold 的证据与置信度，页面 AI 结论是否待专家复核；
- 已运行的测试与结果；
- 如需正式成为权威金标，请 Daisy/环境专家确认的具体点（例如目标节点 SSH/网络日志）。
