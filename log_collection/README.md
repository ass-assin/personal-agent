# 日志采集与清洗

`log_collection` 是放在仓库根目录的 daisy 专用日志工具，把节点的原始日志下载到本地，并按故障场景生成清洗后的日志目录。该模块只负责“下载 + 清洗”，不调用模型，也不依赖 `bwrap_agent`。

## 快速生成 case（init-case）

用户只需提供信息，不需要手写 case JSON，也不需要创建固定输入文件。`init-case` 会由脚本生成 case，并写入该问题自己的目录：`<output_dir>/case.json`（权限 `600`）。默认 `output_dir` 是 `work/<issue_id>/faults`，每个问题各用各的目录，新问题不会覆盖旧问题；后续故障定界默认从同一问题目录下的 `faults/` 读取并写入 `analysis/`。

```bash
cd bwrap-agent
python3 -m log_collection init-case \
  --tcf-scene "一键式升级" \
  --issue-involved-function "升级" \
  --issue-description "升级过程中 daisy 接口返回失败" \
  --ip 10.0.0.10 \
  --username ubuntu \
  --password 'change-me' \
  --root-password 'change-me-root'
```

在命令末尾追加 `--run`，会生成 case 后立即执行采集，并打印统一摘要（issue_id、status、output_dir、节点数、delivered/cleaned 数量、cleaned 文件大小和行数、warnings/errors、manifest 路径）。
正常 `status=success` 时可以直接根据摘要汇报，不需要再单独读取 manifest 或执行 `ls`/`wc`；manifest 的 `cleaned_files` 同样包含 `line_count`。

`init-case` 的规则：

- `issue_id` 可以省略，默认自动生成 `DEMO-001`、`DEMO-002`……（会避开 `work/` 下已有问题目录）。
- `use_sudo` 默认 `true`，通常不需要填写；SSH 非 root 用户按默认提权时需要提供 `root_password`（`su -` 的 root 密码，不是 sudo 密码）。只有明确不提权时才传 `--field use_sudo=false`。
- 未显式提供跳板机时，脚本默认把 `--ip` 写入 `ssh_env_info.jump_ip` 作为跳板机，生成后在 `case.json` 中可见；`jump_username` / `jump_password` 未单独提供时沿用 SSH 用户名/密码。只有用户指定其他跳板时才需要传 `--jump-ip` 等参数覆盖。
- `output_dir` 可省略，默认是仓库根目录的 `work/<issue_id>/faults`；也可以用 `--output-dir` 指定。
- case 默认写入 `<output_dir>/case.json`；也可以用 `--case-file` 指定路径。脚本不会覆盖已有 case；自动生成 `issue_id` 时会自动换一个新目录。
- 上面的命名参数覆盖常用字段；其它字段可用可重复的 `--field KEY=VALUE` 传入，例如 `--field use_sudo=false`、`--field controller_ips=10.0.0.10,10.0.0.11`。`--input PATH` 仍可选地支持 `key: value` / `key=value` 文本或 JSON（`--input -` 从标准输入读），但不需要先写固定输入文件。`controller_ips`、`log_directories` 可用逗号分隔。
- 未写 `env_type` 时，出现 `url` / `ftp_address` / `address` 会推断为 `http`，否则默认 `ssh`；HTTP 模式的账号密码直接写 `username` / `password`。
- 直接使用字段参数时，密码可能出现在 shell 历史或进程列表中；如果不希望这样，可以执行 `python3 -m log_collection init-case --input -`，在终端粘贴 `key: value` 内容后按 Ctrl-D，脚本同样只写每问题目录下的 `case.json`，不会创建输入文件。
- 生成后会打印 `case` 路径、`issue_id`、`env_type`、`output_dir`；传 `--run` 时还会输出 `manifest.json` 摘要。

## 用法

在 bwrap-agent 仓库根目录执行：

```bash
python3 -m log_collection \
  --case log_collection/case.example.json \
  --output-dir "$PWD/work/DEMO-001/faults"
```

在 bwrap agent 中也可以通过技能 `daisy-log-collection` 让模型用 `run_shell` 调用上述 CLI，详见 `.dsh/skills/daisy-log-collection/SKILL.md`。

常用参数：

- `--case PATH`：输入 case JSON，必填。
- `--output-dir PATH`：覆盖 JSON 中的 `output_dir`。
- `--overwrite`：覆盖输出目录中已有的 `raw/`、`delivery/`、`cleaned/` 和 `manifest.json`。

## 输入

最小字段示例见同目录的 `case.example.json`。

- `issue_id`：问题单号，非空；默认输出到 `work/<issue_id>/faults`。
- `issue_info`：至少提供 `tcf_scene`、`issue_involved_function`、`issue_description` 之一。
- `env_type`：`ssh` 或 `ftp` / `http` / `https`；`ftp` 等别名统一按 HTTP 文件服务器处理。
- `ssh_env_info`：SSH 模式下的日志节点、认证信息和可选 `controller_ips`、`log_directories`。
- `ftp_env_info` 或 `http_env_info`：HTTP/FTP 文件服务器地址及认证信息，地址键支持 `ftp_address`、`url`、`address`。
- `output_dir`：可选；相对路径按 case 文件所在目录解析。
- `overwrite`：可选，默认 `false`。
- `max_workers`：SSH 节点并发数，默认 `4`。

SSH 相关字段：

- `ip`：入口/发现节点地址，可能位于大网，用于读取 `meta_data.json` 发现 `controller_ips`；其自身不要求有日志，也不作为 API 文件缺失的判据；
- `port`、`username`；`password` 是 SSH 登录密码（入口节点通常是 pict 登录密码），`root_password` 是默认提权时 `su -` 的 root 密码，两者必须分别提供、不能互相替代；
- `private_key_path`、`private_key_password`；
- `jump_ip`、`jump_port`、`jump_username`、`jump_password`：跳板机配置；未提供 `jump_ip` 且提供了 `ip` 时，脚本默认把 `ip` 作为跳板机，`jump_username` / `jump_password` 未提供时沿用 SSH 用户名/密码。可显式提供其他跳板覆盖默认值；
- `controller_ips`：需要采集日志的控制节点列表（小网）；日志完整性和 API 文件检查以这些节点为准；
- `log_directories`、`timeout`。

`use_sudo` 默认 `true`，通常不需要填写；只有明确不使用提权时才设置为 `false`。

提权说明：默认需要 root 权限；非 root 登录且 `use_sudo=true` 时，CLI 通过交互式 `su -` 切到 root，`root_password` 是 root 账户密码（用于回答 `su` 的密码提示），不是 `sudo` 密码，也不是 SSH 登录 `password`。两者混淆或连续尝试候选密码可能触发账号锁定。

当前版本会记录 `daisyseed_ip` 但不单独采集 daisyseed，产生 warning。

## SSH 认证与重试

- SSH 连接只使用 case 中显式提供的登录密码 `password` 或 `private_key_path`；不会把 `root_password` 当作登录密码，也不会自动尝试本机密钥、SSH agent 或在两种密码之间回退。
- 采集前会先对首个日志控制节点做一次登录与默认提权预检；预检认证失败会把错误写入 `manifest.json`（`stage=auth`）并停止后续 SSH 连接，不会换候选密码重试。
- 网络不可达、超时等连接失败仍按节点级失败处理，其他节点可以继续采集；认证失败是全局凭据错误，需要用户提供正确的登录密码或 `root_password` 后再重新运行。
- 登录密码缺失时，调用方可以从相同入口 IP、端口和用户名的历史 case 复用；`root_password` 缺失时应向用户询问，不要使用登录密码代替，也不要为跳过询问而关闭默认提权。

## 输出

```text
<output_dir>/
├── case.json            # 该问题生成的 case 配置（权限 600）
├── raw/                 # 原始下载/解压文件
├── delivery/            # 按规则筛选出的日志（节点 token + 日志类型）
├── cleaned/
│   ├── daisy_api.log    # 选中的主/次主节点 API 日志合并去重
│   └── <log_type>.log   # 其他日志类型跨节点合并去重
└── manifest.json        # 状态、节点、文件清单、warning/error
```

清洗规则：

- 根据 `issue_info` 匹配故障特征；命中后按对应日志类型采集。
- 未命中特征时只保留默认的 `daisylog/daisy/api.log*`，并记录 warning。
- API 日志优先选择 eventlet 最新时间对应的主节点；若节点列表记录了 `is_master` 和 `leave_master_timestamp`，同时保留最近一次主节点切换前的 API 日志。
- 问题描述中出现的节点 IP 对应日志会被额外纳入。
- 合并时按完整日志行去重；原始 `raw/` 目录不修改。

`manifest.json` 中的 `status`：

- `success`：有清洗结果且无错误；
- `partial`：有清洗结果但也有采集/清洗错误（例如部分节点不可达），说明日志不完整；
- `failed`：有错误且无清洗结果；
- `empty`：未完成但无明确错误（通常为源端未提供日志）。

网络不可达、超时等节点级失败不会阻止其他节点采集，会记录在 `manifest.json` 的 `errors` 中（含 `stage`、`target`、`message`）；日志目录不存在会以 warning 记录并跳过该节点。SSH 登录或 `su` 提权认证失败属于全局凭据错误，会在并发采集前预检并停止后续 SSH 尝试，记录 `stage=auth`，不能用 `partial` 掩盖，也不要换密码重试。`partial` 时不能当作全部节点采集成功；分析时需要明确列出缺失的 `controller_ips` 日志节点及其日志类型。大网/入口 IP 不参与日志完整性判定，缺少其 API 日志不会产生“未找到对应 API 文件”的警告。

## 依赖与安全

SSH 采集运行期需要 `paramiko`，HTTP 采集运行期需要 `requests`；未安装时对应命令会明确报错。归档解压会拒绝路径穿越和符号链接。`raw/` 保持不变，重复运行需显式传 `--overwrite`。
