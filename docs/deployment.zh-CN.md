# 部署指南

[English](deployment.md)

所有资源建在执行脚本的 AWS 账号（资源账号）中。堡垒机、它的 VPC peering 和路由由您自行配置，脚本不创建也不删除。

| 位置 | 资源 |
|---|---|
| 各区域 | VPC、每个可用区一个私有子网、路由表、安全组、S3 网关端点、密钥对、启动模板、实例申请 Lambda 和 Step Functions 轮询（仅在有任务时运行） |
| 各区域（`NAT_GATEWAY=yes` 时） | 公有子网、互联网网关、弹性 IP、NAT 网关和公有路由表 |
| 控制面区域 | DynamoDB 表、控制器 Lambda、EventBridge Scheduler 规则、SNS 主题、控制台访问令牌 |
| 控制台 | 一个 Python 进程，运行在本机或账号内的 EC2 上。关闭后不影响申请和通知 |

每套部署有一个部署 ID。表、函数、状态机、IAM 角色、SNS 主题、S3 桶等资源名都是 `gpu-hunter-<ID>-…`，EC2 资源另打标签
`gpu-hunter:deployment=<ID>`。各套部署只处理自己的资源，同一账号可以并存多套。旧版本部署没有 ID（资源名 `gpu-hunter-…`），
更新和拆除时自动识别。

## 前提条件

- AWS CLI v2、`jq` 和 bash（AWS CloudShell 已具备；macOS 自带的 bash 3.2 可用）。
- 凭证有权创建 IAM 角色以及 EC2、Lambda、Step Functions、DynamoDB、SNS、SSM、Scheduler 资源。
- 每个部署区域还能再建一个 VPC（默认每区域 5 个）。开 NAT 时还要各有一个互联网网关和弹性 IP 的余量（默认各 5 个）。

## 配置

```bash
git clone https://github.com/hy714335634/aws-gpu-hunter.git
cd aws-gpu-hunter
cp deploy/config.env.example deploy/config.env
```

填写 `ACCOUNT_ID`（当前凭证不属于该账号时脚本直接退出）。其他配置项在文件中都写有默认值和注释，按网络、实例、权限、通知和
控制台分组。不填 `PUBLIC_KEY` 时使用 `~/.ssh/id_ed25519.pub` 或 `id_rsa.pub`，已导入的密钥对保持不变；CloudShell 中没有公钥，
需要填写 `PUBLIC_KEY`。值不合法时脚本在做任何变更前退出。`VPC_CIDR` 和 `CONTROL_REGION` 请在首次部署前确定，之后修改需要先拆除。
`VPC_CIDR` 不能在 10.0.0.0/16 或 172.31.0.0/16 内，AWS 不允许从这两段给 VPC 追加网段。

`DEPLOYMENT_ID=auto`（默认）：账号的控制面区域里已有一套部署时沿用它，没有则首次部署时生成 6 位 ID 并写回配置文件。
要在同一账号再部署一套，填一个新值（4 到 8 位小写字母和数字，至少一个数字），并给它不重叠的 `VPC_CIDR`。请保留配置文件：
更新、拆除和本机控制台都靠它认部署。

CloudShell 无法访问 GitHub 时，在本机执行 `./deploy/bundle.sh`，再通过 **Actions → Upload file** 上传 `gpu-hunter.tar.gz`。

## 区域和配额

```bash
./prepare-regions.sh check --account <账号ID>                        # 区域状态、G/VT 配额、VPC 余量
./prepare-regions.sh enable-regions --account <账号ID> --apply       # 启用默认关闭的区域，一次最多 6 个
./prepare-regions.sh request-quota --account <账号ID> --apply        # 按每区域 4 台申请 G/VT 配额
```

`--instances N` 调整每区域的 48xlarge 数量；`--region`（可重复）限定区域。配额审批可能需要数天。

## 部署

```bash
./deploy/deploy.sh             # 演练
./deploy/deploy.sh --apply
```

- 可重复执行：已有资源跳过，代码更新为当前版本。CloudShell 空闲后会断开，重新执行同一命令即可。
- 23 个区域约 8 到 16 分钟。个别区域失败（如 `VpcLimitExceeded`）不影响其他区域。
- 可先用 `--region us-east-1` 部署单个区域验证。
- 也可分步执行：`01-iam.sh`、`02-control.sh`、`03-network.sh`、`04-compute.sh`、`05-seed.sh`、`06-console.sh`。

## 网络和堡垒机

第 n 个区域使用 `VPC_CIDR` 中第 n 个 /24 的第一个 /26（超过 4 个可用区时追加第二个 /26）。每个可用区都建一个 /28 私有子网，
可容纳 11 台实例。启动模板不指定子网：每次启动实例时，实例申请函数在提供该机型的可用区子网中依次尝试。

`deploy/out/network-<账号>-<ID>.tsv` 列出各区域的 VPC ID、网段、路由表、安全组和 NAT 公网 IP。对每个需要访问的区域：

1. 在堡垒机 VPC 与该区域 VPC 之间创建 peering 并接受。
2. 两端路由表各添加一条到对端网段的路由。
3. 在 `BASTION_CIDR` 填写堡垒机私网 IP，重新执行部署（或 `03-network.sh`）。入站规则与 `BASTION_CIDR`、`BASTION_PORTS` 保持一致。

注意 [VPC peering 配额](https://docs.aws.amazon.com/vpc/latest/peering/vpc-peering-connection-quotas.html)：每个 VPC 默认最多
50 条活动连接（可提至 125）；待接受请求默认最多 25 条，一周未接受即过期；peering 不传递。跨区域 peering 不能引用对端安全组。

### NAT 网关

默认情况下 GPU 实例不能访问公网，同区域 S3 经网关端点访问。设置 `NAT_GATEWAY=yes` 后，每个区域另外创建：

- 公有子网，使用该区域 /24 的 `.128/28`，位于提供目标机型的可用区；
- 互联网网关、弹性 IP，以及公有子网中的一个 NAT 网关；
- 私有子网指向 NAT 网关的默认路由。

实例申请函数不能在公有子网启动实例。NAT 网关按小时和流量计费（[定价](https://aws.amazon.com/cn/vpc/pricing/)）。已部署的环境
重新执行部署即可开启。改回 `no` 不会删除已建的 NAT 网关，`destroy.sh` 会删。账号开启双向的
[VPC Block Public Access](https://docs.aws.amazon.com/zh_cn/vpc/latest/userguide/security-vpc-bpa.html) 时 NAT 流量会被阻止，
脚本只提示，不修改账号设置。

## IAM 角色

角色名前面都有部署前缀（表中写作 `…-`，即 `gpu-hunter-<ID>-`）。权限只覆盖本部署的表、函数和打了本部署标签的资源。

| 角色 | 使用者 | 权限 |
|---|---|---|
| `…-worker-role` | 实例申请 Lambda | 在本平台的私有子网、安全组和启动模板上开放行机型的实例，镜像限 Amazon 的或本账号打了 `app=gpu-hunter` 标签的；不能带公网 IP，不能用 IMDSv1；不能改全局设置、机型目录和操作记录 |
| `…-controller-role` | 控制器 Lambda | 状态表及其变更流、扮演 `…-control`、发布到放行的主题、读群机器人地址 |
| `…-control` | 控制器的 EC2 操作 | 查询、建立、绑定和取消容量预留、读探针输出、启动区域轮询、终止本平台实例（未确认的超额实例） |
| `…-console-role` | EC2 上的控制台（实例角色） | 状态表、扮演 `…-console-control`、列出主题、读控制台令牌 |
| `…-operator-role` | `CONSOLE_OPERATOR_ARNS` 中在本机运行控制台的人 | 同上，但不能读令牌 |
| `…-console-control` | 控制台的 EC2 操作 | 查询、启动模板版本、释放本平台实例、EC2 vCPU 配额申请 |
| `…-sfn-role` | Step Functions | 调用实例申请函数、接续下一次执行 |
| `…-scheduler-role` | EventBridge Scheduler | 调用控制器 |

操作记录只能追加，不能修改或删除。`PERMISSIONS_BOUNDARY` 会设为以上所有角色的权限边界，边界需包含表中权限，否则平台无法工作。设置 `EBS_KMS_KEY_ALIAS` 后，
实例申请角色另有该别名密钥的使用权限。

### 新增机型

默认（`ALLOWED_FAMILIES=all`）放行全部 GPU 和加速机型系列（`g*`、`p*`、`trn*`、`inf*`、`dl*`），这些系列的任意规格都可以在
控制台“机型与区域”页直接添加。`INSTANCE_TYPES` 只决定部署后目录里预先放哪些机型。新系列可能需要单独的 vCPU 配额。

如需收紧实例申请函数的启动范围，设为 `ALLOWED_FAMILIES=auto`（只放行 `INSTANCE_TYPES` 用到的系列）或写通配清单。平台任何
组件都不能修改 IAM：之后要放行新系列时，修改 `ALLOWED_FAMILIES`，用管理员凭证执行 `./deploy/01-iam.sh --apply` 和
`./deploy/05-seed.sh --apply`（部署时带了 `--config` 的，这里也要带上）。

## 控制台

**本机：** 部署前把您的 IAM 角色或用户 ARN 写进 `CONSOLE_OPERATOR_ARNS`（管理员也一样），再执行
`./deploy/run-local.sh --profile <profile>`，打开输出的地址。控制台用您的凭证扮演 `gpu-hunter-<ID>-operator-role`，之后全部操作都用
该角色。部署 ID、控制面区域和账号从 `deploy/config.env` 读取（`--config` 可指定别的文件）。之后修改 `CONSOLE_OPERATOR_ARNS` 要执行 `./deploy/01-iam.sh --apply`。

**EC2**（在 CloudShell 中经 SSM 安装，无需 SSH）：账号内一台能访问 AWS 公共端点的 Amazon Linux 2023 实例（本平台创建的 VPC 不行）。

```bash
./deploy/06-console.sh --instance-id i-xxxx --apply
```

脚本会输出 SSM 端口转发命令。如需内网直接访问，设置 `CONSOLE_BIND=0.0.0.0` 并用安全组限制来源。控制台使用明文 HTTP，不要暴露到公网。

## 通知

设置 `NOTIFY_EMAILS` 或在控制台选择主题，并在邮件中确认订阅。平台只能发布到控制面区域名称以 `gpu-hunter-` 开头的主题，以及
`NOTIFY_TOPIC_ARNS` 中列出的主题。群机器人地址：

```bash
aws ssm put-parameter --region <控制面区域> --name /gpu-hunter-<ID>/webhook-url --type SecureString --value '<机器人地址>'
```

## 使用说明

- 各区域并行请求。多个区域同一时刻成功时，任务开出的实例可能超过需求。超出部分（区域权重低的优先）在控制台标出并发邮件，
  在 `OVERFLOW_CONFIRM_MINUTES`（默认 5 分钟）内点“确认保留”，否则自动终止，数据一并删除。
- 除未确认的超额实例外，平台不会自动终止实例，请在控制台“节点”页释放。避免“停止”实例：容量紧张时可能无法再次启动。
- 容量预留在取消或到期前持续计费。创建时配额需能多容纳一台（运行中的实例此时尚未计入预留）。释放实例时默认同时取消预留。
- `OPEN_RESERVATION_REGIONS`（默认 eu-north-1）中的预留使用开放匹配，同可用区同机型的其他实例可能占用。
- GPU 闲置检测依赖实例上的 `nvidia-smi`，默认的 Deep Learning AMI 已包含驱动。未安装探针的实例，可在节点详情中复制安装命令。

## 更新

拉取最新代码后再次执行 `./deploy/deploy.sh --apply`（本机控制台需重启）。启动模板只在首次部署时创建，之后在控制台维护版本。
`IDLE_MINUTES` 等控制台默认值和堡垒机地址在首次部署时写入；之后只有 `config.env` 中的值改变时，重新部署才覆盖控制台里的设置。

已终止的节点由控制器归档：轮询只读运行中和最近终止的记录，节点页的“已终止”“全部”筛选照常能看到归档节点。升级后第一次
运行会归档历史记录；请同时重启本机控制台，旧版本控制台看不到归档节点。启动模板清单记在状态表里，控制台打开时直接读取，
超过 10 分钟的在后台更新，“刷新”按钮立即查询。

从没有部署 ID 的版本升级：直接重新执行部署，脚本识别出旧版本部署，资源名不变。同一控制面区域另有带 ID 的部署时，
设 `DEPLOYMENT_ID=legacy` 指定旧版本这套。

从每 30 秒请求一次的版本升级：有需求时实例申请函数持续运行（超时改为 15 分钟）；`POLL_INTERVAL_SECONDS` 默认改为 1，
控制台里仍是旧默认值 30 的间隔会改为 1；控制器角色增加终止未确认超额实例的权限。

从收紧 IAM 权限之前部署的版本升级时：

- `ALLOWED_FAMILIES` 默认为 `all`。默认值还是 `auto` 时写的 `config.env` 里仍是 `auto`，要在控制台添加任意 GPU 机型请改为 `all`。
- 控制台里选过名称不以 `gpu-hunter-` 开头的通知主题时，把它加进 `NOTIFY_TOPIC_ARNS`。
- 运行本机控制台前，把您的 IAM 角色写进 `CONSOLE_OPERATOR_ARNS`。
- 自定义 AMI 和它的快照打上 `app=gpu-hunter` 标签。
- 装在 EC2 上的控制台改用 `gpu-hunter-console-control`：配置了 `CONSOLE_INSTANCE_ID` 时部署会重装，否则重跑一次 `06-console.sh`。

## 拆除

```bash
./deploy/destroy.sh                 # 演练：列出要删什么
./deploy/destroy.sh --apply         # 输入部署 ID 确认后执行
```

用部署时的配置文件（带过 `--config` 的，这里也要带上）。

- 只删这套部署的资源，删之前核对标签：各区域的 VPC 及其中的网络资源、密钥对、启动模板、Lambda、状态机、日志组、容量预留，
  控制面区域的 DynamoDB 表、控制器、定时任务、SNS 主题、访问令牌、安装包桶和 IAM 角色。状态表删除前备份到 `deploy/out/`，
  `--keep-data` 可保留。
- 配置文件和现有部署对不上时停下，什么都不删：账号不对、控制面区域里没有这套部署、`DEPLOYMENT_ID` 属于别的控制面区域，
  或现有 VPC 的网段和 `VPC_CIDR` 不一致。报错里列出账号现有的部署。
- 有平台实例运行时拒绝执行；`--terminate-instances` 一起终止（输入台数确认）。
- 平台 VPC 里有别人放进去的资源（实例、网卡、端点、负载均衡、网关、子网、安全组、路由表等）时，列出清单后停下，什么都不删。
  确认可以删再加 `-f`，这些资源和 peering 一起删。其他 AWS 服务（如 RDS、ElastiCache）的网卡 `-f` 也不删，先在对应服务里
  删掉所属资源。`-f` 只卸下外来的互联网网关和 VPN 网关（不删网关），外来 NAT 的弹性 IP 和 EFS 文件系统保留。
- VPC 上有 peering 时默认保留那个区域的网络（`--delete-peering` 一起删）；NAT 网关、弹性 IP、公有子网和互联网网关照删。
- 启动模板被改成数据卷不随实例删除时，留下的卷只列出来，不删。
- `--region`（可重复）只拆指定区域，控制面保留。

## 常见问题

| 现象 | 处理 |
|---|---|
| 拆除报“没有部署”或“VPC_CIDR 对不上” | 检查 `--config` 指向的是不是部署时用的文件；报错里列出账号现有的部署 |
| 拆除报平台 VPC 里有别人的资源 | 按清单处理，或确认可以删后加 `-f` |
| `VpcLimitExceeded` | 删除不用的 VPC 或申请提高配额后重新执行 |
| 申请实例时 `VcpuLimitExceeded` | 申请 G/VT 配额 |
| 默认 EBS 加密使用客户管理密钥 | 把该密钥的别名填进 `EBS_KMS_KEY_ALIAS` 后重新部署 |
| 控制台的“操作员角色”检查失败 | 把您的 IAM 角色写进 `CONSOLE_OPERATOR_ARNS`，执行 `./deploy/01-iam.sh --apply` |
| 启动实例报 `UnauthorizedOperation` | 模板版本设了 IMDSv1 或公网 IP、用了本平台以外的子网或安全组，或机型不在 `ALLOWED_FAMILIES` 内 |
| 已启用 NAT，实例仍无法访问公网 | 检查 VPC Block Public Access，以及私有路由表的默认路由是否指向 NAT 网关 |
| 自定义 AMI 被拒绝 | 只允许 Amazon 的镜像，以及本账号中镜像和快照都打了 `app=gpu-hunter` 标签的 |
