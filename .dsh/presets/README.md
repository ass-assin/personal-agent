# daisy 专用 preset

这些 preset 放在项目级 `.dsh/presets/`，由运行时的 `bwrap_agent.core.runtime.presets`
按项目根目录（最近 `.git`）加载；不写入 `bwrap_agent` 包，也不改变 `standard`。

放置原则：

- preset 只固定**子 agent 工具范围、模型输出预算**等运行参数，不重复角色规则；
- 角色规则、动态路径、issue_info、产物路径由 `daisy_fault_localization.prompts`
  渲染到 `output_dir/prompts/*.md`，再通过 `spawn_agent(prompt_path=...)` 传入，
  不在 preset 里写死或拼接；
- 四个 preset 对应四个 worker：`daisy-kb-worker`、`daisy-log-worker`、
  `daisy-code-explore`、`daisy-git-history`（`daisy-code-read` 已移除：
  `code_files.md` 由 `next` 调用 `code_files.py` 从 `code_explore.json`
  确定性抽取，不再启动第二个读码 agent）；
- preset 的 `permission_mode` 为 `workspace-write`，`allowed_tools` 已收窄；
  `daisy-code-explore` 额外允许 `mcp_load_tools` 与
  `mcp__codegraph__codegraph_explore`，优先用 CodeGraph 做结构探索，
  仍需用 `read_file` 核对最终证据；该 preset 不提供 `edit_file`，只允许
  `write_file` 写自己的 `code_explore.json` 产物，不修改源码/配置/日志；
  其 `findings`/`call_chains`/`files[].symbols` 是确定性的
  `code_files.md` 抽取清单；该 preset 预算 120 步/1500s，并通过
  `spawn_agent(checkpoint_fraction=0.7, checkpoint_artifact=...)` 由 harness
  到点强制提醒写产物；
  其他 worker 不开放任何 MCP/CodeGraph 工具；
  `git-history` 不提供 shell，Git 证据必须先由 `daisy_fault_localization git-scan` 生成；
- `spawn_agent` 支持 `checkpoint_fraction`/`checkpoint_artifact` 参数：到步数
  比例时由 harness 向子 agent 注入写产物提醒并记录 `checkpoint_warning` 事件；
- 当前 bwrap-agent 的 preset 只作用于子 agent，root 仍由 skill/任务 prompt 组织；
  若以后需要 root preset 入口，应向框架新增通用能力，而不是在 daisy 包里改。
