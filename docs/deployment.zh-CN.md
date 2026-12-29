# 部署指南

[English](deployment.md)

所有资源建在执行脚本的 AWS 账号（资源账号）中。堡垒机、它的 VPC peering 和路由由您自行配置，脚本不创建也不删除。

| 位置 | 资源 |
|---|---|
| 各区域 | VPC、子网、路由表、安全组、S3 网关端点、密钥对、启动模板、实例申请 Lambda 和 Step Functions 轮询（仅在有任务时运行） |
| 控制面区域 | DynamoDB 表、控制器 Lambda、EventBridge Scheduler 规则、SNS 主题、控制台访问令牌 |
| 控制台 | 一个 Python 进程，运行在本机或账号内的 EC2 上。关闭后不影响申请和通知 |

## 前提条件

- AWS CLI v2、`jq` 和 bash（AWS CloudShell 已具备；macOS 自带的 bash 3.2 可用）。
- 凭证有权创建 IAM 角色以及 EC2、Lambda、Step Functions、DynamoDB、SNS、SSM、Scheduler 资源。
- 每个部署区域还能再建一个 VPC（默认每区域 5 个）。

## 配置

```bash
git clone https://github.com/hy714335634/aws-gpu-hunter.git
cd aws-gpu-hunter
cp deploy/config.env.example deploy/config.env
```

填写 `ACCOUNT_ID`（当前凭证不属于该账号时脚本直接退出）和 `PUBLIC_KEY`。其他配置项都有默认值，见文件内说明。
`VPC_CIDR` 和 `CONTROL_REGION` 请在首次部署前确定，之后修改需要先拆除。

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

第 n 个区域使用 `VPC_CIDR` 中第 n 个 /24 的第一个 /26（超过 4 个可用区时追加第二个 /26）。每个可用区一个 /28 子网，可容纳 11 台实例。

`deploy/out/network-<账号>.tsv` 列出各区域的 VPC ID、网段、路由表和安全组。对每个需要访问的区域：

1. 在堡垒机 VPC 与该区域 VPC 之间创建 peering 并接受。
2. 两端路由表各添加一条到对端网段的路由。
3. 在 `BASTION_CIDR` 填写堡垒机私网 IP，重新执行部署（或 `03-network.sh`），旧规则会被替换。

注意 [VPC peering 配额](https://docs.aws.amazon.com/vpc/latest/peering/vpc-peering-connection-quotas.html)：每个 VPC 默认最多
50 条活动连接（可提至 125）；待接受请求默认最多 25 条，一周未接受即过期；peering 不传递。跨区域 peering 不能引用对端安全组。

GPU 实例不能访问公网。同区域 S3 经网关端点访问；需要其他出口时自行添加 NAT 网关。

## 控制台

**本机：** `./deploy/run-local.sh --profile <profile>`，打开输出的地址。控制面区域从 `deploy/config.env` 读取。

**EC2**（在 CloudShell 中经 SSM 安装，无需 SSH）：账号内一台能访问 AWS 公共端点的 Amazon Linux 2023 实例（本平台创建的 VPC 不行）。

```bash
./deploy/06-console.sh --instance-id i-xxxx --apply
```

脚本会输出 SSM 端口转发命令。如需内网直接访问，设置 `CONSOLE_BIND=0.0.0.0` 并用安全组限制来源。控制台使用明文 HTTP，不要暴露到公网。

## 通知

设置 `NOTIFY_EMAILS` 或在控制台选择主题，并在邮件中确认订阅。群机器人地址：

```bash
aws ssm put-parameter --region <控制面区域> --name /gpu-hunter/webhook-url --type SecureString --value '<机器人地址>'
```

## 使用说明

- 平台不会自动终止实例，请在控制台“节点”页释放。避免“停止”实例：容量紧张时可能无法再次启动。
- 容量预留在取消或到期前持续计费。创建时配额需能多容纳一台（运行中的实例此时尚未计入预留）。释放实例时默认同时取消预留。
- `OPEN_RESERVATION_REGIONS`（默认 eu-north-1）中的预留使用开放匹配，同可用区同机型的其他实例可能占用。
- GPU 闲置检测依赖实例上的 `nvidia-smi`，默认的 Deep Learning AMI 已包含驱动。未安装探针的实例，可在节点详情中复制安装命令。

## 更新

拉取最新代码后再次执行 `./deploy/deploy.sh --apply`（本机控制台需重启）。启动模板只在首次部署时创建，之后在控制台维护版本。

## 拆除

```bash
./deploy/destroy.sh                 # 演练
./deploy/destroy.sh --apply
```

有平台实例运行时拒绝执行（`--terminate-instances` 需输入数量确认）。只删除本平台创建的资源；VPC 上仍有 peering 的区域保留网络（除非指定
`--delete-peering`）。状态表删除前备份到 `deploy/out/`，`--keep-data` 可保留。`--region` 只拆除指定区域。

## 常见问题

| 现象 | 处理 |
|---|---|
| `VpcLimitExceeded` | 删除不用的 VPC 或申请提高配额后重新执行 |
| 申请实例时 `VcpuLimitExceeded` | 申请 G/VT 配额 |
| 默认 EBS 加密使用客户管理密钥 | 授予 `gpu-hunter-worker-role` 使用该密钥的权限 |
| 自定义 AMI 被拒绝 | 只允许 Amazon 和本账号的镜像 |
