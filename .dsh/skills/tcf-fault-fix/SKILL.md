---
name: tcf-fault-fix
description: 故障修改工作流：RDC 故障单筛选 → 代码查证（并集口径）→ 五指山人工确认结论门禁 → 隔离 worktree 修改 → Gerrit refs/for 提交。
---

# 故障修改（tcf-fault-fix）

把“我名下待审核/实施中、尚未提交代码、五指山已有人工确认最终结论”的 TCF 故障单，
按人工结论修复并提交 Gerrit 评审。**没通过门禁就不改代码**；不自动合并、不改故障单状态。

## 命令（仓库根目录执行）

```bash
# 1) 扫描并评估我名下故障单（默认 BugConfirmer 与 System_AssignedTo 并集）
python3.11 -m fault_fix.cli scan --pretty
python3.11 -m fault_fix.cli scan --ticket TCF-6658637 --pretty

# 2) 门禁通过后生成 case/context，可选创建隔离 worktree
python3.11 -m fault_fix.cli prepare TCF-xxxx --pretty
# 自动匹配到多个页面/粗匹配时，由人工选页面：
python3.11 -m fault_fix.cli prepare TCF-xxxx --page-id <页面ID> --pretty
# 需要代码库 worktree 时：
python3.11 -m fault_fix.cli prepare TCF-xxxx --repo <本地代码库> --base-branch <分支> --pretty
# 已有 worktree 可单独拉取远端基线、重置并清理未跟踪文件：
python3.11 -m fault_fix.cli reset TCF-xxxx --pretty
# 需要同时清空上次运行产物并重置任务状态时：
python3.11 -m fault_fix.cli reset TCF-xxxx --clear-artifacts --pretty

# 3) 在 worktree 内完成修改并运行测试/构建后提交 Gerrit（必须 --confirm）
python3.11 -m fault_fix.cli submit TCF-xxxx --confirm --pretty
# 提交说明缺省读取 work/fault-fix/<单号>/fix_notes.md，也可显式提供：
python3.11 -m fault_fix.cli submit TCF-xxxx --summary "调整连接池回收条件" --confirm --pretty

# 让 bwrap_agent 在 fix 模式下自主定位和修改（先 prepare 生成 context）：
cd <bwrap-agent 仓库根目录>
python3.11 agent.py --task-mode fix --rw <worktree 若不是默认路径> \
  "阅读 work/fault-fix/<单号>/context.md，在 case.json 的 worktree 中独立定位并修复，\
写 analysis.md 和 fix_notes.md，运行测试后使用 fault_fix.cli submit 提交"
```

## 任务状态与静态检查（P0/P1）

`prepare` 会在 case 目录初始化 `repair_state.json` 和 `attempts.jsonl`。开始修复前先看
当前 phase/patch_step/next_action；重入任务时从状态和 `analysis.md` 继续，不重复已完成步骤。

```bash
python3.11 -m fault_fix.cli state show TCF-xxxx --pretty
python3.11 -m fault_fix.cli state transition TCF-xxxx analyzing
python3.11 -m fault_fix.cli state transition TCF-xxxx impact
python3.11 -m fault_fix.cli impact TCF-xxxx --mode plan --pretty
python3.11 -m fault_fix.cli state transition TCF-xxxx patching
python3.11 -m fault_fix.cli state step TCF-xxxx cleanup
python3.11 -m fault_fix.cli check TCF-xxxx --test-cmd "pytest -q" --pretty
python3.11 -m fault_fix.cli state transition TCF-xxxx testing
python3.11 -m fault_fix.cli state transition TCF-xxxx review
python3.11 -m fault_fix.cli state transition TCF-xxxx passed
python3.11 -m fault_fix.cli state attempt TCF-xxxx --outcome failed \
  --test-cmd "pytest -q" --exit-code 1 --failure-signature "AssertionError"
python3.11 -m fault_fix.cli state transition TCF-xxxx repairing
```

阶段：`prepared → analyzing → impact → patching → testing → review`；`patching` 内部有两个子步骤：
`functional`（修故障）→ `cleanup`（只修本次 diff 新增静态问题）。功能修复和本地
测试通过后切到 `cleanup` 并运行 `check`；`check` 同时做静态检查和影响面 review，
都通过后进入 `review → passed`，再走 `submitting → submitted`；
checker/测试/影响面失败进入 `repairing → patching → testing`，异常进入 `blocked` 并写明原因。

影响面规则：

- 修改前先 `impact <ticket> --mode plan`，记录函数/类改名、移动、删除、签名、日志字段、
  公共配置变化的影响计划和旧符号引用；Python 优先 CodeGraph 辅助理解并用 git grep
  查全仓引用；Shell 用 bash -n、可用的 shellcheck、git grep 并检查入口/打包扫描，
  `source/eval/bash -c/xargs` 等动态引用先自行确认/消除，无法确认时写入
  `known_issues.md`，不要求人工复核；
- `--mode review` 或 `check` 启用阻断：Python 业务代码变更必须包含测试变更（优先 FT），
  无法补充时用 `--test-waiver` 记录自检说明；Shell 变更自动执行 `bash -n`/`sh -n`
  语法检查，语法失败阻断；打包/配置按类型检查；Shell 动态调用只扫描本次新增/修改行；
  旧符号代码/测试/配置引用阻断，仅文档引用 warning；结果写入 `impact.json`/`impact.md`，
  更新 `last_impact`；
- `submit` 要求静态检查和影响面 review 均通过且 `patch_hash` 与当前代码一致；代码变化后
  旧结果失效。Python/Shell checker 失败由 agent 自行修复，不进入人工复核；无法修复或
  另外发现的问题写入 `known_issues.md`，提交时附在提交信息末尾。

`check` 只检查本次 diff 命中的文件和函数：语法、参数数量（≤5，含 self）、类型注解、
flake8（88 列）、mypy，并扣减基线已有问题；结果写入 `static_check.json`，同时更新
`patch_hash`。测试文件默认排除（`--include-tests` 可包含），mypy 优先使用仓库根目录的
`mypy.cfg`。`--symbol OLD=NEW` 可显式声明改名映射。

## 门禁与 decision

| decision | 含义 | 是否修改 |
|---|---|---|
| `ready` | 状态/类别合规、查证 `no_commit`、有内容强匹配五指山页面且「人工确认最终结论」非空 | 可以修改，先 `prepare` |
| `manual_evidence_review` | 代码查证异常（含接口限流/0 行），最多重试 3 次仍失败 | 不修改，转人工 |
| `already_submitted` / `already_merged` | 已有 NEW/MERGED 有效变更 | 不修改 |
| `no_ispace_page` | 未找到创建人/发现人标题匹配或标题/描述内容关键词且创建时间窗口内的五指山页面 | 不修改 |
| `no_human_conclusion` | 匹配到页面但「人工确认最终结论」为空或占位值（如“不涉及”） | 不修改 |
| `needs_page_selection` | 多个强匹配页都有结论，或只有粗匹配候选 | 不修改，展示候选/页面链接供人工选择后再 `--page-id` |
| `manual_ispace_review` | 页面详情读取异常（重试后仍失败） | 不修改，转人工 |
| `skipped_state` / `skipped_category` | 状态不在实施中/待审核，或待审核+优化 | 不修改 |

补充规则：

- 只把「人工确认最终结论」作为最终依据；AI 分析不是人工确认结论。人工结论明确时，
  不使用「五指山定界结论」「五指山定界定位详情」，只根据故障单描述和人工结论定位。
- 人工结论明确度判断：空/占位值或 12 字内且不含“导致/因为/由于/需要/无需/改为/
  修复/合入/版本/负责/删除/调整”等原因、措施、责任、版本信号的短句视为不明确
  （如“空间满了”“创建缩容任务”）。人工结论不明确但「五指山定界定位是否成功」
  为“AI定位成功”时，可参考「五指山定界结论」和「五指山定界定位详情」，仍需代码/
  日志/测试验证；其他情况不引用 AI 分析。
- 页面关联不使用故障单号，也不使用页面 `createBy`（它固定是机器人“五指山80046402”）。
  优先用故障单创建人、发现人的姓名/工号匹配页面标题中的人员做粗筛；未命中目标时，
  回退到标题和故障描述中的技术词（模块名、路径、版本、错误码）和中文短语搜空间
  内容；页面创建时间需在工单创建时间 5 天内。再结合页面标题、故障信息（兼容故障
  登记/问题描述）/问题涉及功能做基础描述 token 匹配：故障标题 F1 占 0.7、标题+
  描述 F1 占 0.3，总分阈值 0.12；人工结论、AI 结论/详情不作为页面关联依据。
- 查证口径：关联 `chgActivity` 子单 + `list_my_changes`（owner:self，近 30 天，最多 200 条），
  提交标题含本单/子单号才计入；只有 `NEW`/`MERGED` 算已提交，`ABANDONED` 不算。
- 页面可能包含账号密码和大量日志，工具只保存选中的字段，并对敏感片段脱敏；不要整体转录页面。

## 代码修改与交付

1. `prepare` 成功后会生成 `work/fault-fix/<单号>/case.json` 和 `context.md`（含人工确认结论与页面链接）；带 `--repo --base-branch` 时会先 fetch 远端目标分支，强制从 `origin/<branch>` 最新提交创建隔离 worktree 并设置 upstream，拉取失败直接报错、不回退本地分支；本地已有修复提交不会带进 worktree。
2. **独立修改**：agent 不得直接复用已有修复提交、补丁、cherry-pick 或 Gerrit 历史变更；须阅读代码、调用链、日志和复现步骤，先写 `analysis.md`（根因证据、假设、候选方案对比、选择理由、被排除方案及原因、最小修复方案），再在隔离 worktree/分支内按人工结论做最小修改并运行测试/构建。
3. **提交思路**：把本轮实际修改思路写入 `work/fault-fix/<单号>/fix_notes.md`，每行一条、每条不超过 50 字；不要写“使用本地已有补丁/流程测试”之类占位话。`submit` 会读取它生成本次 commit body。
   无法修复或另外发现的问题写入 `work/fault-fix/<单号>/known_issues.md`，每行一条；`submit` 会附在提交信息末尾的“发现的问题”段（`Change-Id` 之前）。
4. `submit` 会先复检门禁（状态/查证/人工结论是否变化），通过后：
   - commit message 第一行为 `BUG:<变更活动号> <活动标题>`（使用关联的 `chgActivity`，不能用 `chgRequest` 变更请求号；无活动号或多个活动号未指定时拒绝提交），正文按修改思路生成条目，并由系统补 `Change-Id`（缺省生成）；
   - 关联活动号由 `prepare`/复检的代码查证结果自动解析，也可用 `--activity-id` 显式指定；
   - 优先调用兼容 linked worktree 的 `~/git-review.sh --no-reviewers --remote <remote>` 提交评审（worktree 的 upstream 必须与目标分支一致）；脚本不可用时回退 `git push <remote> HEAD:refs/for/<branch>`；
   - 可用 `--summary`/`--summary-file` 显式提供修改思路，否则读取 `fix_notes.md`；缺少修改思路会拒绝提交；
   - 只走 Gerrit `refs/for/<branch>` 评审，不直接推主干、不自动合并、不改 RDC 故障单状态；
   - 提交结果写入 `case.json` 与 `work/fault-fix/audit.jsonl`。
5. push 失败时保留本地 commit 并输出错误；排查后可从 worktree 重试。

## 代码位置

- `fault_fix/rdc.py`：RDC 查询与故障单解析
- `fault_fix/evidence.py`：代码查证与重试
- `fault_fix/ispace.py`：五指山搜索、页面解析、匹配
- `fault_fix/workflow.py`：门禁、case/context、提交前复检
- `fault_fix/git_ops.py`：worktree 与 Gerrit `refs/for` 提交
- `fault_fix/repair_state.py`：任务阶段、尝试记录与原子落盘
- `fault_fix/static_check.py`：增量静态检查
- `fault_fix/impact.py`：影响面分析、测试策略与 Shell 动态调用线索
- `fault_fix/cli.py`：命令入口
