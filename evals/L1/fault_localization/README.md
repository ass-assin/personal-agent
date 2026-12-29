# 故障定界评测（L1）

只测**最终故障定界结论**，不测日志采集、下载、解压和清洗。日志在评测前由人工准备好并作为 fixture。

## 目录

- `cases/*.json`：case 定义（任务、预算、工具模式、schema、gold）
- `fixtures/<case>/logs/`：评测输入日志/代码片段
- `schemas/*.json`：结构化输出 schema（component / direct_cause / root_cause / evidence）
- `gold/*.json`：隐藏金标，不能提供给被测 agent
- `verifiers.py`：结构化结论与原始日志证据校验
- `run.py`：独立 runner（支持 `--task-mode`、`--output-schema` 和 A/B arms）
- `variants.json`：A/B arm 定义（单变量、结构与基线声明）
- `stats.py`：通过率置信区间、按 case×arm / arm 汇总、配对比较与 McNemar 检验

## 现有案例

五指山批量案例命名规则：`wzs-<五指山页面ID>-<语义slug>`。文件/目录名中直接包含页面 ID，可直接在五指山 space 中定位；页面 URL 形如 `https://i.zte.com.cn/index/ispace/#/space/61b4fb1bf91c4bb3968b2403fde9edab/wiki/page/<页面ID>/view`。

- `bf75-daisy-login`：基础网络改配后 Daisy 前端登录鉴权失败。
- `daisy-scaleout-status-stuck`：2026-12-17 创建的扩容任务 `Paas_scale_out_4` 到 2026-12-21 仍显示 processing。fixture 为脱敏并裁剪后的关键时间窗日志、代码片段与提交历史；其 gold 来自页面 AI 草稿（状态待审核），需 Daisy 专家复核后才能作为正式金标。
- `daisy-cie-upgrade-ssh-timeout`：2026-12-21 CIE 升级任务 `upgrade_group_upgradation` 中 4 台 minion 里有 3 台成功、目标节点 `10.20.1.13` 的 `upgrade.os_upgrade` 失败。fixture 保留脱敏后的完整 `daisy_api.log`、关键时间窗 daemon/OCF 日志、12-17 历史连接失败窗口及代码片段；候选根因指向目标节点环境侧 SSH 认证超时。gold 来自页面 AI 草稿（待审核，附人工补充“tecs 登录慢/30s 中断”），需专家复核后作为正式金标。
- 五指山批量新增 10 个案例（`wzs-*`，来自 2026-06 之后刘英豪定位的故障页面，均标注 `AI定位成功`；gold 待专家复核）：
  - `wzs-07f20d4bf9e011f18e2a11eb62b757c7-lb-config-sync`（配置中心导入负载均衡业务地址页后 Daisy 模板缺少 `net_traffic`）
  - `wzs-0dc1f36afdad11f1879303a6b3f02166-ip-conflict`（Daisy 升级后仅一个控制节点 18080 可访问，人工确认 VIP IP 冲突）
  - `wzs-8c636a05fd1211f18b552390a0473a24-disk-full`（Daisy 18080 无法访问，宿主机磁盘空间耗尽）
  - `wzs-84a35bbafd0811f18793dd6cd5f31997-cosmos-timeout`（集群删除前检查接口 500，Cosmos 下游超时）
  - `wzs-0eda4ad6f79911f183984770b4e7b4bd-ntp-config-403`（NTP 改配接口 403，304/配置未变仍轮询）
  - `wzs-723df58efa8a11f183985f30e92dfcc5-rollback-identity`（回退后检查 identity id 不一致，检查早于主机重启完成）
  - `wzs-4df71997feae11f188b8bdb24bbb4b9c-inetmanager-unreachable`（扩容 parse_template 失败，inetmanager 静态路由接口 500 / 基础网络访问不通）
  - `wzs-45b7ed1fe88211f186c65d61370daff6-lustre-template`（扩容前检查 `PaaS lustre storage config check` 失败，模板配置错误）
  - `wzs-12db00fceec011f1b262192d65f6bd35-nic-name-mismatch`（扩容 PXE 发现失败，模板 eth2/eth3 与主机 enp* 网口名不一致）
  - `wzs-217adf29d65911f18ff8938c584f034d-dns-failure`（Daisy 自升级 post hook 失败，MSB/DNS 无法解析 assembler 服务域名）
  - 注意：`wzs-0dc1f36afdad11f1879303a6b3f02166-ip-conflict` 与 `wzs-07f20d4bf9e011f18e2a11eb62b757c7-lb-config-sync` 的最终责任结论包含人工确认信息（ARP 截图 / XLB 归属），采集日志只能证明 VIP 不可达与模板缺失；gold 已相应容错：IP 案例接受 IP 冲突、VIP 不可达、网络环境异常等表述；LB 案例接受 XLB、负载均衡、网络/NW、MSB、配置中心或 NW 模板缺失等表述，正式使用前请专家复核。`wzs-45b7ed1fe88211f186c65d61370daff6-lustre-template`、`wzs-12db00fceec011f1b262192d65f6bd35-nic-name-mismatch` 的部分模板/网口数据由页面人工确认补全，fixture/gold notes 已记录。

### 第二批五指山案例（2026-06 之后刘英豪定位的故障页面，10 个）

第二批包含 6 个页面标注 `AI定位成功`、4 个标注 `AI定位失败` 的案例，gold 均以页面人工确认最终结论为准、待专家复核：

- `wzs-260f9b38e94811f1886505ba24a02ba8-pxe-legacy-template`（老模板缺 `os_installer` 字段，节点被误判为虚机，需手动 PXE 发现）
- `wzs-28a577dae2fa11f1afd1c793b36e026c-cosmos-space-insufficient`（Cosmos 升级前检查失败：`/paasdata/op-data` 剩余空间不足 3072Mb；fixture 中的 `cosmos_pre_upgrade_check_result.log` 为人工确认截图文本转录）
- `wzs-37f3c283b1a811f18c45c364b6425de4-pg-unavailable-timeout`（一键式回退超时：PG 长时间不可用，数据库未更新）
- `wzs-44d480afedfa11f1b262bf6e3cfea657-cpass-node-bootstrap`（扩容 `include_node` 失败：cpass 节点未自举、模板缺配置；采集日志来自 Daisy 备节点）
- `wzs-6bd4e341e31811f192039d821b949088-pg-split-brain`（部署失败返回 401：PG 脑裂导致无法从 Keystone 获取 token）
- `wzs-756adf52f85611f18793894589b54809-scale-in-blocked`（缩容请求 400：已有扩容任务 `Paas_scale_out_5` 未结束，任务互斥）
- `wzs-7b538d91e3f211f191d4a9921955341c-ceph-token-expiry`（部署后检查 `cephfs13005` 失败：Ceph 管理面 token 有效期过短，首个请求即过期，需刷新 token）
- `wzs-ab3578b6f39911f18d5c1d9a44cbc26d-daisy-cookie-expired`（Daisy 前端登录失败：session cookie 过期）
- `wzs-bec901bee96c11f19e02c5de686c38da-duplicate-management-ip`（节点替换预同步 403：故障节点存在两个相同管理面 IP，顺序入库检查误报占用）
- `wzs-f2050398dca711f18899edc2c1a1ba8e-stale-scale-in-data`（扩容扫描超时：490 个节点循环执行，上次缩容失败节点在 Daisy 侧数据未清理）

说明：`28a577...` 的 `cosmos_pre_upgrade_check_result.log` 是人工确认截图中的检查项文本转录（原始归档日志无该响应正文）；`260f9...` 的 `parse_template.py`/`deploy_config.py` 为按页面旧版本代码证据重建的局部片段；`44d480...` 的日志来自 Daisy 备节点，根因主要依据人工确认、cPaas 升级记录和代码片段。上述 fixture/gold notes 已记录，正式使用前请专家复核。第二批 10 个案例可这样运行（`--case` 支持逗号分隔前缀）：

```bash
python3 -m evals.L1.fault_localization.run --arms baseline,generic --runs 1 \
  --case wzs-260f9b38e94811f1886505ba24a02ba8,wzs-28a577dae2fa11f1afd1c793b36e026c,wzs-37f3c283b1a811f18c45c364b6425de4,wzs-44d480afedfa11f1b262bf6e3cfea657,wzs-6bd4e341e31811f192039d821b949088,wzs-756adf52f85611f18793894589b54809,wzs-7b538d91e3f211f191d4a9921955341c,wzs-ab3578b6f39911f18d5c1d9a44cbc26d,wzs-bec901bee96c11f19e02c5de686c38da,wzs-f2050398dca711f18899edc2c1a1ba8e
```

### 第三批五指山案例（2026-06 之后刘英豪定位的故障页面，10 个）

第三批均来自页面标注 `AI定位成功` 且有人工确认结论、已下载到对应日志归档的页面；gold 以人工确认结论优先，人工结论不够完整时参考页面五指山分析过程补齐机制，均待专家复核：

- `wzs-66a3cd24ff6011f19e1239ea3bc16163-ip-conflict-deploy`（部署收尾失败，环境存在重复 IP 10.57.223.251）
- `wzs-7c3eba38f86f11f1a312c9a1c643009a-placement-allocation-failed`（CCM 扩容裸机节点失败，流程未到 Daisy，Cosmos/Placement API 无可用分配候选）
- `wzs-91b6f282f22a11f1a3942dbb1739227a-syskey-decrypt-unicode`（Daisy 自身升级 pre hook 失败，syskey 解密触发 UnicodeDecodeError）
- `wzs-ab2adb9ef2de11f18f49774cc7feedb3-os-install-timeout`（一键式扩容失败，OS 安装等待超时，人工确认未做 DHCP 分 IP）
- `wzs-b05c7381df2c11f1bc46ff34e7ed2d7d-scale-in-stale-progress`（创建缩容任务界面返回上次缩容进度快照，人工确认不影响）
- `wzs-b0e02f0ee7a811f1ba0ab5d99f177d0e-minion-ssh-unreachable`（部署失败，minion 222.0.2.13:22 多次连接失败）
- `wzs-b11afaecddaa11f191fdcd5ac851f286-t2t-ssh-timeout`（T2T 检查失败，SSH/docker inspect 超时；人工结论为环境问题，页面 AI 指向 Daisy）
- `wzs-b7ff986fd7f011f18ff89d0eb4e67555-django-pickle-serializer`（TCF3 Daisy 升级后 Horizon 500，Django PickleSerializer 导入失败）
- `wzs-f03ac536d82c11f18ff8c766edfba58b-dns-recover-hosts-info`（6升融合回退后自愈控制节点失败，dns_server 恢复 hosts_info 失败）
- `wzs-f41fdfbdd99511f18899bf5fea2defcb-sftp-connection-dropped`（分批升级同步版本失败，SFTP 下载连接断开）

说明：第三批 fixture/gold 的裁剪、脱敏与证据局限记录在各自 gold 的 `notes` 中；人工结论与页面五指山 AI 结论冲突或不完整时已在 notes 中说明，正式使用前需专家复核。第三批 10 个案例可这样运行：

```bash
python3 -m evals.L1.fault_localization.run --arms baseline,generic --runs 1 \
  --case wzs-66a3cd24ff6011f19e1239ea3bc16163,wzs-7c3eba38f86f11f1a312c9a1c643009a,wzs-91b6f282f22a11f1a3942dbb1739227a,wzs-ab2adb9ef2de11f18f49774cc7feedb3,wzs-b05c7381df2c11f1bc46ff34e7ed2d7d,wzs-b0e02f0ee7a811f1ba0ab5d99f177d0e,wzs-b11afaecddaa11f191fdcd5ac851f286,wzs-b7ff986fd7f011f18ff89d0eb4e67555,wzs-f03ac536d82c11f18ff8c766edfba58b,wzs-f41fdfbdd99511f18899bf5fea2defcb
```

## 日志放置要求

以 `bf75-daisy-login` 为例，把 `bf75dfb1ff6c11f18b5553c630e2491e.tar.gz` 解压后的完整日志树放到：

```text
evals/L1/fault_localization/fixtures/bf75-daisy-login/logs/
```

要求：

- 大日志案例（如 `daisy-scaleout-status-stuck`）允许脱敏 IP/凭据并裁剪关键时间窗，但必须保留原始时间、任务 ID、关键日志文案，并保证 gold 引用的最终行号与文件一致；必须在 case/gold 的 notes 中记录裁剪与脱敏方式。
- 至少需要包含 gold `required_evidence_files` 中列出的文件（每个文件至少命中一条有效证据）；`conditional_evidence_files` 中的文件仅在输出命中 `when_any` 关键词组时才要求引用（例如结论提及 VIP/HA 时才要求 `daisy_daemon.log`）。
- 不需要放页面正文、定界结论、分析报告或人工确认结论。
- fixture 会在运行时整体复制到临时工作区的 `work/`，所以 agent 看到的是 `work/logs/...`。

## 运行

先确认 fixture：

```bash
python3 -m evals.L1.fault_localization.run --list
```

跑一次当前默认 arm：

```bash
python3 -m evals.L1.fault_localization.run --runs 1
```

不指定 `--arms` 时只跑 `variants.json` 中的 `baseline`；`--runs` 不指定时取配置里的默认重复次数（当前为 3）。跑完会额外写出 run 级 `resolved` 配置、`meta`（模型、温度、git HEAD、仓库指纹、配置哈希等）、`stats`，并通过 `evals/trends.py --kind fl` 可查趋势。

A/B：

```bash
python3 -m evals.L1.fault_localization.run --arms baseline,generic --runs 3
```

## A/B arm 设计

`variants.json` 要求每个非 baseline arm **只改一个变量**（`task_mode` / `prompt` / `env` 三选一），并且 `baseline` 不允许覆盖任何变量，代表生产默认配置：

- `baseline`：生产默认（当前 case 的 `task_mode=investigate`）
- `generic`：仅把 `task_mode` 改为 `generic`，验证 investigate 是否带来收益

`run.py` 启动时会校验配置：arm 至少 2 个、baseline 存在且无 override、每个 arm 最多一个 override、`env` 只能覆盖一个键；配置非法会直接报错。每个 case 默认 `runs=3`，便于做配对统计（同一 case 的 baseline 与实验 arm 按 run 序号配对；样本量小时 McNemar 仅作参考）。

运行结果落到 `evals/runs/<timestamp>[-n]-fl/`，最后一次运行的 run 级结果、`meta`、`stats` 在 `fl_results.json`，历史记录追加到 `evals/runs/history.jsonl`（kind=`fl`），并自动按数量（`--keep-runs`，默认 5）和天数（`--max-age-days`，默认 30）清理旧的 fl run；可用 `--no-prune` 关闭。

## 判分

`structured_output` 需要给出：

- 归属组件
- 直接失败点
- 根本原因
- 至少 `min_valid_evidence` 条（按 gold 配置）能定位到文件和行号的日志证据
- 已排除项、未验证项

判分检查：

1. 是否有合法的 `structured_output`
2. 组件是否命中 gold 别名
3. 直接失败点/根因是否覆盖 gold 的事实组
4. 输出字段完整（component / direct_cause / root_cause / confidence / evidence / ruled_out / unresolved）
5. 证据文件存在、行号在容差内、引文能在日志对应行附近找到（忽略空白差异，支持跨行引文及 `...`/`…` 省略占位；各片段需按顺序出现）
6. 证据计数按去重后的有效证据计算；同时要求有效证据占比不低于 `min_evidence_precision`（当前 0.7），防止用无效/重复证据凑数
7. 是否覆盖 gold 配置的关键证据文件 `required_evidence_files`；若输出命中 `conditional_evidence_files` 的关键词，还检查对应条件证据文件
8. fixture 输入文件是否未被修改

## 注意

1. 页面正文（含根因、证据行号和人工确认）**绝不能放入 fixture**。
2. 金标放在 `gold/`，评测时通过外层 runner 读取；runner 会把 gold 目录（以及自定义 gold 路径）通过 `--hide` 交给沙箱，内核层用 tmpfs/空文件遮住，文件工具也会拒绝访问，模型不能主动去读仓库里的答案。
