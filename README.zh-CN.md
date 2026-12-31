<h1 align="center">aws-gpu-hunter · GPU 容量管理平台</h1>

<p align="center">在多个 AWS 区域并行申请紧缺的 Amazon EC2 GPU 容量，达到需求数量后停止，并可为每台实例创建按需容量预留。</p>

<p align="center"><a href="README.md">English</a> · 简体中文</p>

<p align="center"><img src="docs/images/console-demo.gif" alt="演示：提交申请任务，查看各区域进展，管理已开通的实例" width="900"></p>

> 演示和截图来自内置模拟器，数据均为虚构。

## 解决什么问题

G7e、G7 等新型 GPU 实例的按需容量，经常在所选区域申请失败（`InsufficientInstanceCapacity`）。人工逐个区域重试效率低，也容易出错。
本平台在您选定的全部区域持续申请，开通数量达到需求后立即停止，发送通知，并可将每台实例转为按需容量预留。

## 主要功能

| 功能 | 说明 |
|---|---|
| 跨区域并行申请 | 最多 33 个商业区域，每个区域一个轮询；支持优先级、单价上限和有效期 |
| 超额控制 | 各区域并行请求，需求满足即停。多个区域同时成功造成的超额实例，确认时间（默认 5 分钟）内未确认保留就自动释放 |
| 按需容量预留（ODCR） | 按实例创建定向预留，显示进度，支持重试、释放时取消和空置提醒 |
| GPU 闲置检测 | 实例上的探针把各卡利用率写到串口控制台，不需要实例角色、代理或网络出口 |
| 实例管理 | 复制 SSH 命令、分配使用人、释放、复制清单为 CSV 或 JSON |
| 启动模板 | 按区域或批量修改镜像、根卷、密钥对、启动脚本和安全组，保留版本 |
| 通知 | SNS 邮件和群机器人（飞书、企业微信、钉钉、Slack） |
| 配额 | 在控制台查看和申请 vCPU 配额 |
| 配置导入导出 | JSON 格式，导入前显示差异 |
| 默认私有 | 实例在私有子网、不分配公网 IP，可选 NAT 出网；IAM 按最小权限划分，不创建访问密钥 |

## 界面

<table>
  <tr>
    <td width="50%"><img src="docs/images/console-overview.png" alt="总览"><br><sub><b>总览</b></sub></td>
    <td width="50%"><img src="docs/images/console-new-task.png" alt="新建任务"><br><sub><b>新建任务</b></sub></td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/images/console-task-detail.png" alt="任务进度"><br><sub><b>任务进度</b></sub></td>
    <td width="50%"><img src="docs/images/console-nodes.png" alt="节点"><br><sub><b>节点</b></sub></td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/images/console-node-drawer.png" alt="节点详情"><br><sub><b>节点详情</b></sub></td>
    <td width="50%"><img src="docs/images/console-catalog.png" alt="机型与区域"><br><sub><b>机型与区域</b></sub></td>
  </tr>
</table>

## 架构

![架构图](docs/images/architecture.svg)

1. 控制台把任务写入控制面区域的一张 DynamoDB 表，之后可以随时关闭。
2. 控制器 Lambda（表变更流和每分钟定时）在每个可提供容量的区域启动一个 Step Functions 轮询。
3. 实例申请函数单次最长运行 10 分钟，在本区域各可用区持续调用 `RunInstances`（默认每个区域每秒最多 1 次）并记录结果；
   没有待办时提前结束，有需求时由 Step Functions 再次启动。
4. 控制器发送通知、推进容量预留、读取 GPU 探针数据。

每个区域只运行一个循环，全部任务排队共用探测结果，API 调用次数只与机型和可用区数量有关。区域之间互不等待：实例一开出就
计入任务，其他区域随即停止；只有同一时刻正在进行的请求可能超额，超额部分按区域权重从低到高释放，并发邮件提醒。

## 快速开始

### 无需 AWS 账号体验

```bash
git clone https://github.com/hy714335634/aws-gpu-hunter.git
cd aws-gpu-hunter
python3 -m venv .venv && . .venv/bin/activate
pip install -r tests/requirements.txt
python3 tests/local_sim.py      # 打开 http://127.0.0.1:8765/#key=demo
```

### 部署到 AWS

在资源账号的 CloudShell（或装有 AWS CLI v2 和 `jq` 的终端）中执行：

```bash
git clone https://github.com/hy714335634/aws-gpu-hunter.git
cd aws-gpu-hunter
cp deploy/config.env.example deploy/config.env    # 填写 ACCOUNT_ID、CONSOLE_OPERATOR_ARNS；CloudShell 中还需 PUBLIC_KEY
./prepare-regions.sh check --account <账号ID>       # 区域状态和 GPU 配额
./deploy/deploy.sh                                 # 演练，只列出将创建的资源
./deploy/deploy.sh --apply
```

部署后配置堡垒机 VPC 到各区域 VPC 的 peering，启动控制台（本机运行时，您的 IAM 角色要写在 `CONSOLE_OPERATOR_ARNS` 中，
管理员也一样），并在“设置 → 导入和导出配置”中导入
[`configs/g7e-g7-global.json`](configs/g7e-g7-global.json)。完整步骤见[部署指南](docs/deployment.zh-CN.md)。

### 用 AI 助手部署

在 Kiro、Claude Code、Codex 等 AI 编程工具中打开本仓库并要求部署。[`AGENTS.md`](AGENTS.md) 指向
[`SKILL.md`](SKILL.md)：助手会先确认账号、机型、区域、VPC 网段和堡垒机地址，未指定的项使用默认值，展示演练结果并经您批准后才做变更。

## 主要配置项

在 `deploy/config.env` 中设置（已在 `.gitignore` 中）。只有 `ACCOUNT_ID` 必填（CloudShell 没有 SSH 公钥，还需填
`PUBLIC_KEY`），其他参数在样例文件中都写有默认值和说明。

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `INSTANCE_TYPES` | `g7e.48xlarge g7.48xlarge` | 初始化时加入目录的机型；其他机型在控制台添加 |
| `DEPLOYMENT_ID` | `auto` | 所有资源名带的短 ID；`auto` 自动生成并写回。同一账号再部署一套时填新值 |
| `REGIONS` | `all` | 部署区域；`all` 为账号中已启用的全部支持区域 |
| `CONTROL_REGION` | `us-east-1` | 状态表、控制器和通知主题所在区域 |
| `VPC_CIDR` | `10.200.0.0/18` | 各区域 VPC 从这个 /18 中划分，不能与堡垒机 VPC 重叠 |
| `NAT_GATEWAY` | `no` | `yes` 时每个区域建公有子网和 NAT 网关，私有子网经它出网（按小时计费） |
| `BASTION_CIDR`、`BASTION_PORTS` | 空、`22` | 允许访问 GPU 实例的来源和端口 |
| `ROOT_VOLUME_GB`、`_TYPE`、`_IOPS`、`_THROUGHPUT` | `300`、`gp3` | 根盘 |
| `EBS_KMS_KEY_ALIAS` | 空 | 根盘加密使用您自己的 KMS 密钥 |
| `USER_DATA_FILE` | 空 | 每台实例启动时执行的脚本 |
| `INSTANCE_PROFILE_ROLE` | 空 | 挂到 GPU 实例上的 IAM 角色 |
| `ALLOWED_FAMILIES` | `all` | IAM 允许申请和预留的机型：`all` 为全部 GPU 和加速机型系列，`auto` 为 `INSTANCE_TYPES` 用到的系列，也可写通配清单 |
| `PERMISSIONS_BOUNDARY` | 空 | 所有角色的权限边界 |
| `EXTRA_TAGS` | 空 | 加到新建资源和实例上的标签，用于分账 |
| `LOG_RETENTION_DAYS` | `30` | CloudWatch Logs 保留天数 |
| `NOTIFY_EMAILS`、`NOTIFY_TOPIC_ARNS` | 空 | 订阅邮箱；平台还可以发布到的 SNS 主题 |
| `POLL_INTERVAL_SECONDS` | `1` | 同一机型在一个区域两次请求的最短间隔（秒） |
| `LAUNCH_CALLS_PER_MINUTE` | `60` | 每个区域每分钟最多发起的启动请求数（EC2 持续上限约每秒 2 次） |
| `WORKER_RUN_MINUTES` | `10` | 实例申请函数单次最长运行时间（1 到 14 分钟），没有待办时提前结束 |
| `OVERFLOW_CONFIRM_MINUTES` | `5` | 超额实例在控制台确认的时间，超时自动释放 |
| `MAX_COUNT_PER_TYPE`、`DEFAULT_EXPIRE_HOURS` | `8`、`0` | 任务默认值 |
| `IDLE_DETECTION`、`IDLE_THRESHOLD_PERCENT`、`IDLE_MINUTES` | `yes`、`5`、`60` | GPU 闲置提醒 |
| `CONSOLE_OPERATOR_ARNS` | 空 | 可以在本机运行控制台的 IAM 角色或用户 |

根盘、密钥、启动脚本和实例角色写进首次部署时创建的启动模板，之后在控制台修改。以后新增机型见
[新增机型](docs/deployment.zh-CN.md#新增机型)。全部配置项见
[`deploy/config.env.example`](deploy/config.env.example)。

## 安全

- 每个组件有独立的 IAM 角色，运行时不使用部署者的权限。
- 实例申请函数只能按 `ALLOWED_FAMILIES` 放行的机型（默认全部 GPU 和加速机型，可设 `auto` 收紧），使用本平台的私有子网、
  安全组和启动模板启动实例，镜像限 Amazon 的，或本账号
  打了 `app=gpu-hunter` 标签的，不能带公网 IP，不能使用 IMDSv1，也不能改平台的全局设置、机型目录和操作记录。
- EC2 权限分两个角色。控制器能建和取消容量预留（放行机型，每个 1 台），能终止本平台的实例（只用于释放未确认的超额实例），
  不能改启动模板；控制台能释放实例、改本平台的启动模板、申请 EC2 vCPU 配额，不能建预留。
- 通知只能发到 `gpu-hunter-*` 主题和 `NOTIFY_TOPIC_ARNS`。控制台的实例角色即使挂了 SSM 代理策略，也只能读自己的访问令牌参数。
- GPU 实例不分配公网 IP，只接受 `BASTION_CIDR` 和同组实例的流量，要求 IMDSv2，根盘加密。不开 NAT 时不建互联网网关；
  开 NAT 后实例可以访问任意公网地址。S3 网关端点没有访问策略，不开 NAT 时实例也能访问同区域的任意 S3 桶。
- 本机控制台扮演 `gpu-hunter-operator-role`，不直接使用您个人的权限。
- 能使用控制台的人可以在新实例上执行代码（启动脚本）、使用 `INSTANCE_PROFILE_ROLE` 的权限，并在配额范围内启动实例。
  操作记录里的操作人由使用者自己填写。
- 部署脚本要创建 IAM 角色和 VPC，需要管理员级别的凭证。

## 容量预留类型

使用**按需容量预留（ODCR）**，每台实例一个定向预留。不支持给运行中实例改定向的区域（实测 eu-north-1）使用开放匹配。
[EC2 Capacity Blocks for ML](https://aws.amazon.com/ec2/capacityblocks/) 是另一种产品，覆盖 P 系列和 Trn，不包括 G7e 和 G7（截至 2026 年 12 月）。

## 费用

- 平台本身：空闲时约每月 1 美元；按默认速率申请时每个区域约每天 0.45 美元（主要是持续运行的实例申请函数），
  提供 G7e 或 G7 的 17 个区域同时申请约每天 8 美元（估算）。
- GPU 实例：按需价格，从启动到释放，例如 us-east-1 的 `g7e.48xlarge` 每小时 33.14 美元（2026 年 12 月）。
- 容量预留：取消或到期前按按需价格计费，与是否有实例占用无关。
- NAT 网关（仅 `NAT_GATEWAY=yes`）：us-east-1 每小时 0.045 美元，公网 IPv4 另 0.005 美元，即每个区域每月约 37 美元，
  另按流量 0.045 美元/GB；东京每小时和每 GB 均为 0.062 美元。同区域访问 S3 仍走免费的网关端点。

## 当前状态与限制

2026 年 12 月在真实账号用 t3 机型验证：23 个区域部署和无残留拆除；一个任务在 8 个区域开通 8 台，用时 20 秒，数量未超出；
按实例创建容量预留；GPU 闲置检测（使用替代的 `nvidia-smi`）。

随后在真实账号的单个区域用 t3.micro 验证了 NAT 和收紧后的 IAM 角色：私有子网实例经 NAT 访问公网、容量预留、修改启动模板、
释放、新增机型系列、拆除无残留。`EBS_KMS_KEY_ALIAS`、`PERMISSIONS_BOUNDARY`、自定义 AMI 和装在 EC2 上的控制台尚未在真实账号验证。

长时间循环和超额处理用 t3.micro 在两个区域验证过：只要 1 台的任务两个区域同时各开出 1 台，未确认的一台到时自动终止，确认保留的
一台保留下来；需求满足后两个区域的循环在 15 秒内退出；无法满足的请求跨多次首尾相接的执行，每分钟约请求 57 次。

尚未验证真实的 G7e、G7 容量申请、GPU 读数和预留。平台不能创造容量，获取速度取决于 AWS 实际可用容量。

限制：多个区域同一时刻有容量时，开出的实例可能超过需求，超出部分在释放前按按需价格计费（至少 60 秒）；超额与否只看
区域权重，不比较价格，可用单价上限控制；单账号部署；除超额未确认的实例外不自动终止实例；不包含 me-central-1 和
me-south-1；界面和脚本输出为中文；开 NAT 时每个区域只有一个 NAT 网关，它所在可用区故障时整个区域的实例无法出网，其他
可用区经它出网的流量按跨可用区计费。

## 拆除

```bash
./deploy/destroy.sh            # 演练
./deploy/destroy.sh --apply    # 输入部署 ID 确认
```

只删这套部署的资源，状态表删除前先备份。配置文件和现有部署对不上、有实例在运行（加 `--terminate-instances` 除外）、或平台
VPC 里有别人的资源（加 `-f` 除外）时停下。保留仍有 peering 的 VPC（其中的 NAT 网关、弹性 IP 和互联网网关照样删除）。详见
[部署指南](docs/deployment.zh-CN.md#拆除)。

## 开发和贡献

见 [CONTRIBUTING.md](CONTRIBUTING.md)。漏洞报告见 [SECURITY.md](SECURITY.md)。

## 许可证

[MIT](LICENSE)。本项目是社区项目，不是 AWS 官方服务或产品，不在 AWS Support 支持范围内。运行本项目会产生费用。
