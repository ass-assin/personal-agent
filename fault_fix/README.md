# fault_fix

故障修改工作流扩展（与 `bwrap_agent` 核心解耦，仅依赖标准库与 `edw` CLI）。

## 门槛

1. RDC（TCF，`chgRequest`）状态 `实施中`/`待审核`，`BugConfirmer` 与
   `System_AssignedTo` 与 `@me` 取并集；待审核 + 变更大类“优化”跳过。
2. 代码查证：关联 `chgActivity` + `list_my_changes`（owner:self，近 30 天，最多 200 条），
   标题含本单/子单号；仅 `NEW`/`MERGED` 算已提交，`ABANDONED` 不算；
   查证异常重试 3 次仍失败 → 人工处理。
3. 五指山运营空间：不使用故障单号，也不使用页面 `createBy`（固定是机器人
   “五指山80046402”）做关联。优先用故障单的创建人、发现人（姓名+工号）匹配页面
   标题中的人员做粗筛；未命中目标时，回退到标题和故障描述中的技术词（模块名/路径/
   版本/错误码）与中文短语在空间内容范围检索。页面创建时间需在工单创建时间 5 天内
   （搜索结果的
   UTC 时间会转成 +08:00）。详情用页面标题+故障信息（兼容故障登记/问题描述）等
   基础描述做 token 匹配：故障标题 F1 占 0.7、标题+描述 F1 占 0.3，总分阈值 0.12
   （避免大段日志里的通用词误匹配）。人工结论、AI 结论/详情不参与页面关联匹配。
   必须有非空的「人工确认最终结论」；未匹配时展示粗匹配候选，人工用 `--page-id` 指定。
   只保留安全字段，不保存整页日志和凭据。
4. 人工结论明确时（含原因、影响、责任、版本或修复/规避措施），只根据故障单描述
   和人工结论定位/修改，不把五指山 AI 分析放进 case/context。人工结论为空或短且
   不明确（如“空间满了”），并且「五指山定界定位是否成功」为“AI定位成功”时，才
   在 context 中附「五指山定界结论」和「五指山定界定位详情」作为参考；AI 内容必须
   用代码/日志/测试验证，不能替代人工确认结论。
5. 修改在隔离 worktree/分支进行；`submit` 会复检门禁，提交到
   `refs/for/<branch>`，不自动合并、不改 RDC 状态。

## 自主修改与提交说明

- `prepare --repo --base-branch` 会先 `git fetch` 远端目标分支，强制以
  `origin/<branch>` 的最新提交创建隔离 worktree；拉取失败直接报错，不静默回退到
  本地分支，避免带上本地已有修复提交。`case.worktree.target_branch` 是
  Gerrit 目标分支。离线场景可显式加 `--no-fetch`。
- 目标 worktree 已存在且分支匹配 `fault/<单号>` 时，`prepare` 会自动重置到基线
  （`git reset --hard` + `git clean -fd`），并清理上一次运行的
  analysis/fix_notes/impact/static_check/state/attempts；也可用
  `fault_fix.cli reset <单号> [--clear-artifacts]` 手动触发。`reset` 默认同样先
  `git fetch` 远端基线并更新 case/state 的 base_commit；只有显式 `--base-commit`
  （固定提交）或 `--no-fetch` 时才使用本地基线。
- fix 模式的 agent 不应直接复用已有修复提交、补丁、cherry-pick 或 Gerrit 历史变更；
  须从干净基线自行分析代码、日志和复现路径，把定位过程写入 case 目录
  `analysis.md`（至少比较 2 个候选修复方案，写明选择理由、被排除方案及原因）。
- 把本轮实际修改思路写入 `fix_notes.md`（每行一条、每条不超过 50 字）。
  `submit` 生成 `BUG:<变更活动号> <活动标题>` + `- 修改思路...` 正文，再补
  `Change-Id`。
  无法修复或其他需要记录的问题写入 `known_issues.md`（每行一条），`submit` 会在
  提交信息末尾附上“发现的问题”段（位于 `Change-Id` 之前）。
  BUG 行使用故障单关联的 `chgActivity`，不使用 `chgRequest` 变更请求号；
  活动号自动从代码查证结果解析，多个时用 `--activity-id` 指定。
- `submit` 优先调用兼容 linked worktree 的 `~/git-review.sh --no-reviewers`
  提交 Gerrit；脚本不可用时回退 `git push <remote> HEAD:refs/for/<branch>`。
  可用 `--summary` / `--summary-file` 显式提供修改思路。
  可用 `--known-issues` / `--known-issues-file` 显式提供已发现问题；缺省读取 case
  目录的 `known_issues.md`。

## 任务状态、静态检查与影响面（P0/P1）

`prepare` 会在 `work/fault-fix/<单号>/` 下自动初始化：

- `repair_state.json`：当前 phase、attempt、worktree/基线 commit、最近一次测试、
  patch_step、next_action、blocked_reason、最近一次静态检查、最近一次影响面分析、阶段历史；
  自动 runner 运行后还记录 session_id、round、last_turn_reason、next_retry_at；
- `attempts.jsonl`：每次修复/测试尝试的追加式记录。

阶段机：

```text
prepared → analyzing → impact → patching(functional → cleanup) → testing → review
                                                                         ├─ passed → submitting → submitted
                                                                         └─ repairing → patching → testing
任意阶段异常 → blocked（处理后恢复到原阶段）
```

`patching` 内部用 `patch_step` 区分两个子步骤：

- `functional`：修复根因、完成功能自测；
- `cleanup`：只清理本次 diff 新增的静态检查问题，不顺手修基线已有问题。

`impact` 阶段用于影响面证据门禁：

- `state transition <ticket> impact` 后先运行 `impact <ticket> --mode plan`，记录改名/
  移动/删除、签名、日志字段、公共配置变化的影响计划和查找证据；
- `--mode review`（或 `check` 内置）启用阻断门禁：Python 业务代码必须包含测试变更
  （优先 functional test）；无法补充时用 `--test-waiver` 记录自检说明，不要求人工
  复核；Shell 变更自动对变更文件执行 `bash -n`/`sh -n` 语法检查，语法失败阻断，
  同时只检查本次新增/修改行的 source/eval/bash -c/xargs 等动态调用线索，
  打包/配置按类型检查；
- Python 对比基线与当前函数/类名，发现被移除或显式映射的旧符号并扫描残留引用（优先
  CodeGraph 辅助理解，git grep 保证全仓可查）；代码/测试/配置残留引用阻断，文档引用
  降级为 warning；Shell 无法静态确认的引用先自行尝试修复，无法修复时写入
  `known_issues.md`；
- 结果写入 case 目录的 `impact.json` 和 `impact.md`，更新 state 的 `last_impact`；
  `submit` 要求最近一次影响面 review 通过且 `patch_hash` 与当前代码一致。

状态更新使用同目录锁和原子替换；进程中断不会留下半截 JSON。

`fault_fix.cli check` 运行增量静态检查和影响面 review，只检查本次 diff 命中的 Python 文件和函数：
语法、函数参数数量（≤5，含 self）、类型注解、flake8（默认 88 列）、mypy；按
`(path, code, message)` 多重集扣减基线已有问题，未跟踪 Python 文件也会纳入，但测试
文件默认排除（`--include-tests` 可包含）；mypy 优先使用仓库根目录的 `mypy.cfg`。
结果写入 `static_check.json`、`impact.json`、`impact.md`，同时记录一次 attempt 并更新
state 的 `last_static_check`、`last_impact` 与 `patch_hash`。`submit` 要求存在通过且
`patch_hash` 与当前代码一致的静态检查和影响面 review；代码再变化后旧结果失效。
可附加 `--test-cmd` 一起执行测试；`--symbol OLD=NEW` 用于显式声明改名映射。
Python/Shell checker 失败时由 agent 自行修复，不进入人工复核；无法修复或另外发现的
问题写入 `known_issues.md`，提交时自动附在提交信息末尾。

```bash
python3.11 -m fault_fix.cli state show TCF-6658637 --pretty
python3.11 -m fault_fix.cli state transition TCF-6658637 analyzing
python3.11 -m fault_fix.cli state transition TCF-6658637 impact
python3.11 -m fault_fix.cli impact TCF-6658637 --mode plan --pretty
python3.11 -m fault_fix.cli state transition TCF-6658637 patching
python3.11 -m fault_fix.cli state step TCF-6658637 cleanup
python3.11 -m fault_fix.cli state transition TCF-6658637 blocked --reason "缺少运行日志"
python3.11 -m fault_fix.cli state attempt TCF-6658637 --outcome failed \
  --test-cmd "pytest -q" --exit-code 1 --failure-signature "AssertionError"
python3.11 -m fault_fix.cli check TCF-6658637 --test-cmd "pytest -q" --pretty
python3.11 -m fault_fix.cli state transition TCF-6658637 review
python3.11 -m fault_fix.cli state transition TCF-6658637 passed
```

## 运行

```bash
python3.11 -m fault_fix.cli scan --pretty
python3.11 -m fault_fix.cli scan --ticket TCF-6658637 --pretty
python3.11 -m fault_fix.cli prepare TCF-6658637 --pretty
python3.11 -m fault_fix.cli prepare TCF-6658637 --page-id <id> --repo <repo> --base-branch <branch> --pretty
python3.11 -m fault_fix.cli reset TCF-6658637 --clear-artifacts --pretty
python3.11 -m fault_fix.cli check TCF-6658637 --pretty
python3.11 -m fault_fix.cli submit TCF-6658637 --confirm --pretty
python3.11 -m fault_fix.cli submit TCF-6658637 --summary "调整连接池回收条件" --confirm --pretty

# 第一阶段自动 runner：发现/指定工单 -> 调用 bwrap agent fix -> 最多续跑 3 轮
python3.11 -m fault_fix.cli run --once --pretty
python3.11 -m fault_fix.cli run --ticket TCF-6658637 \
  --repo ../daisy-base --base-branch master --max-resume-rounds 3 --pretty
```

输出统一为 JSON；`prepare` 成功退出码 0、门禁未过 1、执行异常 2。

`run` 使用 `work/fault-fix/<单号>/.locks/` 下的按工单锁，默认本轮自动发现只处理 1 个
工单；同一工单的 session 日志为 `work/fault-fix/<单号>/agent_session.jsonl`，
runner 状态为 `runner_state.json`。`passed`/`blocked`/`waiting_human`/`failed`
为最终状态，默认跳过，除非显式传 `--force`。第一阶段只做本地修复与验证，不提交
Gerrit；续跑轮数默认首轮后最多 3 轮。

## 第二阶段：scheduler 接入

scheduler task 新增 `runner`（默认 `fault_fix`）、`task_mode`（默认 `fix`）、
`max_steps`、`max_rounds`（默认 3，含首次）。`target=new/new_once` 的
`runner=fault_fix` 任务不再直接执行单 turn，而是调用 `fault_fix.runner.run_once`；
task 的 prompt 中带 `TCF-<数字>` 时只处理这些工单，否则自动发现候选。
需要保留旧单 turn 行为时显式设置 `runner=agent`。
`runner=agent` 的新会话任务同样按 `max_rounds` 续跑：单轮以
`step_budget_exhausted`、`turn_timeout` 或 `max-tokens` 结束时，会在同一个
session 中继续下一轮；达到 `max_rounds` 仍未完成则记录为失败。

scheduler 历史记录每次执行关联的 `ticket_results`（每个工单的状态、原因、轮次、
session 等）、`notification_status`（`sent`/`failed`/`not_required`）和
`notification`（收件人、消息文本、错误、发送时间）。

每次 scheduler 执行 `fault_fix` runner 后，对非 busy/skipped 且有结果的工单
（`passed`/`failed`/`waiting_human`/`blocked`），通过 `fault_fix.notify` 调用
`edw send_message` 发送参考每日进展风格的 iCenter 消息；消息包含成功说明和失败原因，
发送状态同时回写到每个 `ticket_result.notification_status`。收件人优先读取
`FAULT_FIX_NOTIFY_RECEIVERS` / `FAULT_FIX_NOTIFY_RECEIVER` / `ICENTER_EMP_NO`，
否则读取当前登录 iCenter 账号（`csNormal_UserID`）。没有可通知工单时不发送消息。

## 重试调度

`repair_state.next_retry_at` 目前只是预留字段，尚未接入自动重试调度。约定只对临时性
技术失败自动重试：agent 启动失败、超时、模型/网络异常、runner 异常；通知发送失败
只单独重试通知，不重跑修复。业务阻塞、门禁未过、测试失败、`turn_stuck`/
`turn_same_error`、`waiting_human`/`blocked`/`passed` 以及并发锁忙不自动重试。
