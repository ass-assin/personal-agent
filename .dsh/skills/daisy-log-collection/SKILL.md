---
name: daisy-log-collection
description: 当用户需要采集、下载或清洗 daisy 节点故障日志，或在故障定界前准备本地日志时使用。通过 run_shell 调用仓库根目录独立的 `python3 -m log_collection` CLI（支持 `init-case` 根据用户提供的信息直接生成每问题目录下的 case，并用 `--run` 一次完成采集）完成 SSH 日志下载与清洗，不新增工具、不用 SSH MCP 搬运原始日志。
version: 2026.12.24.5
compatibility: python3,paramiko
---

# daisy 日志采集与清洗

本技能只调用仓库根目录 `log_collection/` 中的日志采集 CLI；它不是 `bwrap_agent` 原包的一部分。不要手写 SSH、tar、scp 或 base64 下载脚本，也不要通过 SSH MCP 搬运原始日志。默认只处理 `ssh`；`ftp`/`http` 输入先向用户确认后再使用 HTTP 分支。

## 默认行为（最小执行路径）

用户已经提供 `issue_info`、SSH 入口/认证信息和默认提权所需的 `root_password` 时，直接执行一次下面命令，不要先读源码、拆分生成 case 和采集、反复写 todo：

```bash
python3 -m log_collection init-case \
  --tcf-scene "..." \
  --issue-involved-function "..." \
  --issue-description "..." \
  --ip 10.0.0.10 \
  --username ubuntu \
  --password '...' \
  --root-password '...' \
  --run
```

执行步骤：

1. 运行上面的 `init-case ... --run`。它会生成 `work/<issue_id>/faults/case.json`，然后立即下载、清洗并打印结果摘要。
2. 如果命令超过 `run_shell` 超时转为后台 job，只轮询同一个 job，不要重新执行 `init-case`。
3. `status=success` 且没有 warning/error 时，直接根据命令输出汇报，不再额外读取 manifest、执行 `ls`/`wc` 或再次启动采集。只有 `partial`/`failed`、需要节点明细或用户要求核对文件时，才读取一次 `manifest.json`。

不要预先读取 `log_collection/README.md`、`feature_logs.py` 或源码确认场景映射：`init-case` 会自动匹配故障特征，未命中时输出 warning；实际命中结果看命令摘要或 manifest 的 `matched_names` / `features`。

### 执行前提

- 在 `bwrap-agent` 仓库根目录执行。
- 使用 `workspace-write` 或等价写权限策略，CLI 需要在 `work/` 下写入结果。
- 不需要预先执行 `import paramiko` 检查；依赖缺失时 CLI 会直接报错。
- 正常路径不需要指定 `--output-dir`，默认就是 `work/<issue_id>/faults`。

## 字段与默认值

- `issue_info` 至少提供 `tcf_scene`、`issue_involved_function`、`issue_description` 之一；缺少必要信息时向用户询问，不要猜测。
- SSH 模式至少提供 `ip` 或 `controller_ips`，以及认证信息；`--port`、`--private-key-path`、`--controller-ips`、`--log-directories` 等字段可直接传。
- `--ip` 是入口/发现节点，可能位于大网，不要求它自身有业务日志；`--controller-ips` 才是需要采集日志的控制节点（小网）。
- `issue_id` 可省略，`init-case` 会自动生成 `DEMO-00N`；用户已给单号时传 `--issue-id`。
- `output_dir` 可省略，默认是 `work/<issue_id>/faults`；case 默认写到该目录下的 `case.json`，每个问题独立目录，不覆盖旧问题。
- `use_sudo` 默认 `true`，不要要求用户填写；非 root 用户默认提权时需要 `root_password`（`su -` 的 root 密码，不是 SSH 登录 `password`）。`username=root` 或用户明确不使用提权时才不需要 root 密码。
- 未提供 `--jump-ip` 且提供了 `--ip` 时，脚本默认把 `--ip` 写入 `jump_ip` 作为跳板；`jump_username` / `jump_password` 未提供时沿用 SSH 用户名/密码。
- 其它字段用可重复的 `--field KEY=VALUE`，例如 `--field use_sudo=false`；`--input -` 仍可用于从标准输入读取，但不要创建固定输入文件。
- 排除示例占位值，不要把 `10.0.0.10`、`ubuntu`、`change-me` 当成真实环境值。

## 结果汇报格式

正常成功示例：

```text
采集完成
- issue_id：DEMO-001
- status：success
- 输出目录：work/DEMO-001/faults
- 节点数：6，delivered：18，cleaned：3
- cleaned 文件：cleaned/daisy_api.log（... bytes，... lines）
- manifest：work/DEMO-001/faults/manifest.json
```

异常示例：

```text
采集未完整完成
- status：partial
- 失败节点：<IP>，stage=<stage>，message=<message>
- 缺失日志：...
- 已清洗日志：...
- manifest：...
```

汇报时：

- 明确写出 `status`；`partial` 不能写成全部成功，`failed`/`empty` 不能声称有可用结果。
- 如果有 warning/error，摘要其内容；有失败节点时逐个列出节点 IP、阶段、原因。
- 如果直接根据 CLI 摘要汇报，使用摘要中的 `issue_id`、`output_dir`、`nodes`、`delivered`、`cleaned`、`cleaned:` 文件和 `manifest` 路径。

## 异常处理

### 1. 登录密码和 root 提权密码不清楚

- `password` 是 SSH 登录密码（入口节点通常是 pict 登录密码）。
- `root_password` 是 `su -` 的 root 提权密码，两者可能不同，不能互相替代，也不能把 `root_password` 填到 `password`。
- 用户给了两个密码但没有说明哪个是登录密码、哪个是 root 密码时，先向用户确认，不要猜。
- 缺少 `password`：可以静默查看 `work/*/faults/case.json`，只复用相同入口 IP、端口、用户名且环境匹配的 `password` 或 `private_key_path`；找不到就向用户询问。不要尝试候选密码，也不要用 `root_password` 代替。
- 缺少 `root_password` 且默认需要提权时，直接向用户询问；不要用登录密码代替，也不要为了跳过询问而设置 `use_sudo=false`。
- 认证失败后不要换候选密码重试。CLI 会在并发采集前预检并停止后续 SSH 尝试，manifest 记录 `stage=auth`；应把失败阶段、目标 IP 和错误反馈给用户，等待正确凭据后重新采集。

### 2. 确认是否使用跳板机

- 用户提供了 `--ip` 且未提供 `--jump-ip` 时，默认使用 `--ip` 作为跳板，这是正常行为，不要再向用户追问跳板。
- 用户明确提供了其他跳板时，使用 `--jump-ip`、`--jump-port`、`--jump-username`、`--jump-password`；不要从 `meta_data.json` 或日志节点自行猜测。
- 只有以下情况才向用户确认跳板：用户只给了 `controller_ips` 而没有入口 `--ip`，直连失败；或者已有默认跳板但连接入口/节点仍报 `Connect failed`、超时、`No route to host`，且无法判断是入口网络还是跳板问题。
- 需要确认时，明确询问“使用哪个 IP 作为跳板机”，以及是否使用不同的跳板端口/用户名/密码；得到答复后再用 `--jump-*` 重新执行一次采集。
- 大网入口 IP 自身没有业务日志不算异常，不要求补采；实际日志完整性按 `controller_ips` 判断。

### 3. 节点不可达、partial 或 failed

- 网络不可达、超时等节点级失败不会阻止其他节点采集，CLI 会把错误写入 `manifest.json` 的 `errors`（`stage`、`target`、`message`），日志目录不存在以 warning 记录并跳过该节点。
- `status=partial`：已有清洗结果但存在节点/清洗失败，必须说明缺失了哪些节点和日志，后续分析不能声称覆盖全部节点。
- `status=failed`/`empty`：没有可用清洗结果，直接把错误告诉用户，不要伪造成功。
- 出现 `SSH 登录 ... 认证失败` 或 `su 提权认证失败`：停止重试，按上面的凭据处理方式询问用户。
- 出现 `Connect failed`、超时、`No route to host`：先确认默认入口跳板是否生效；仍失败再询问是否需要其他跳板，不要改用 SSH MCP 逐条搬运日志。
- 不顺利时只读取一次 manifest 获取错误明细，再决定是否需要补采或重跑。

### 4. 场景特征未命中

- `init-case` 或 manifest 提示未匹配到故障特征时，会使用默认策略只采集 `daisylog/daisy/api.log*` 并给出 warning。
- 不需要为此预先读取 `feature_logs.py`；先按 CLI 结果采集，并在汇报中说明这是默认策略。
- 如果用户明确要求更准确的日志筛选，再请用户补充 `tcf_scene` / `issue_involved_function` / `issue_description` 中的业务关键词。

### 5. 后台任务和超时

- `run_shell` 默认约 20 秒超时，采集可能转为后台 job。
- 出现 `[job <id> 已在后台继续]` 时，只使用 `job_poll` 轮询同一个 job，不要并发启动第二个采集命令，也不要重复执行 `init-case`（否则会生成新的 `issue_id`）。
- 预计日志很大或节点很多时，直接用后台 job 启动这一次 `init-case ... --run`。

### 6. 重跑和覆盖

- 首次采集且输出目录不存在时不要传 `--overwrite`。
- 只有用户明确要求覆盖旧结果时才使用 `--overwrite`；它会删除输出目录下的 `raw/`、`delivery/`、`cleaned/` 和 `manifest.json`，保留该问题目录下的 `case.json`。
- 需要覆盖已有结果时，可以直接使用已有 case：

```bash
python3 -m log_collection --case "$PWD/work/<issue_id>/faults/case.json" \
  --output-dir "$PWD/work/<issue_id>/faults" \
  --overwrite
```

不要为了重跑而自动生成新的 `issue_id`。

### 7. HTTP/FTP 输入

如果用户提供的是 HTTP/FTP 文件服务器，而不是 SSH 节点，先向用户确认使用 HTTP 分支；确认后再用 `--url`、`--username`、`--password` 等字段，不要静默切换 `env_type`。

## 边界

- 不写 SSH/tar/scp/base64 下载脚本；采集逻辑由现有 CLI 负责。
- 不使用 SSH MCP 的 `ssh_execute` 输出下载原始日志或压缩包。
- 不修改输出目录之外的已有数据；不覆盖未经确认的旧结果。
- 本技能不负责根因分析；分析阶段应基于 `cleaned/` 日志单独进行。
