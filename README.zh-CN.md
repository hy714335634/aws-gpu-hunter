<h1 align="center">aws-gpu-hunter · GPU 容量管理平台</h1>

<p align="center">在多个 AWS 区域并行申请紧缺的 Amazon EC2 GPU 容量，按需求数量开通，并可为每台实例创建按需容量预留。</p>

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
| 数量精确 | 启动前用 DynamoDB 事务占用数量，多个区域同时成功也不会超出需求 |
| 按需容量预留（ODCR） | 按实例创建定向预留，显示进度，支持重试、释放时取消和空置提醒 |
| GPU 闲置检测 | 实例上的探针把各卡利用率写到串口控制台，不需要实例角色、代理或网络出口 |
| 实例管理 | 复制 SSH 命令、分配使用人、释放、复制清单为 CSV 或 JSON |
| 启动模板 | 按区域或批量修改镜像、根卷、密钥对、启动脚本和安全组，保留版本 |
| 通知 | SNS 邮件和群机器人（飞书、企业微信、钉钉、Slack） |
| 配额 | 在控制台查看和申请 vCPU 配额 |
| 配置导入导出 | JSON 格式，导入前显示差异 |
| 默认私有 | 不分配公网 IP，不创建长期访问密钥，IAM 权限限定到平台资源 |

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
3. 实例申请函数先用事务占用数量，再在各可用区调用 `RunInstances`，记录结果。
4. 控制器发送通知、推进容量预留、读取 GPU 探针数据。

每个区域只运行一个轮询，全部任务排队共用探测结果，API 调用次数只与机型和可用区数量有关。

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
cp deploy/config.env.example deploy/config.env    # 填写 ACCOUNT_ID 和 PUBLIC_KEY
./prepare-regions.sh check --account <账号ID>       # 区域状态和 GPU 配额
./deploy/deploy.sh                                 # 演练，只列出将创建的资源
./deploy/deploy.sh --apply
```

部署后配置堡垒机 VPC 到各区域 VPC 的 peering，启动控制台，并在“设置 → 导入和导出配置”中导入
[`configs/g7e-g7-global.json`](configs/g7e-g7-global.json)。完整步骤见[部署指南](docs/deployment.zh-CN.md)。

### 用 AI 助手部署

在 Kiro、Claude Code、Codex 等 AI 编程工具中打开本仓库并要求部署。[`AGENTS.md`](AGENTS.md) 指向
[`SKILL.md`](SKILL.md)：助手会先确认账号、机型、区域、VPC 网段和堡垒机地址，未指定的项使用默认值，展示演练结果并经您批准后才做变更。

## 主要配置项

在 `deploy/config.env` 中设置（已在 `.gitignore` 中），只有 `ACCOUNT_ID` 和 `PUBLIC_KEY` 必填。

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `INSTANCE_TYPES` | `g7e.48xlarge g7.48xlarge` | 初始化时加入目录的机型 |
| `REGIONS` | 账号中已启用的全部支持区域 | 部署区域 |
| `VPC_CIDR` | `10.200.0.0/18` | 各区域 VPC 从这个 /18 中划分，不能与堡垒机 VPC 重叠 |
| `CONTROL_REGION` | `us-east-1` | 状态表、控制器和通知主题所在区域 |
| `BASTION_CIDR` | 空 | 允许 SSH 访问 GPU 实例的唯一来源 |
| `NOTIFY_EMAILS` | 空 | 订阅通知的邮箱 |

## 容量预留类型

使用**按需容量预留（ODCR）**，每台实例一个定向预留。不支持给运行中实例改定向的区域（实测 eu-north-1）使用开放匹配。
[EC2 Capacity Blocks for ML](https://aws.amazon.com/ec2/capacityblocks/) 是另一种产品，覆盖 P 系列和 Trn，不包括 G7e 和 G7（截至 2026 年 12 月）。

## 费用

- 平台本身：空闲时约每月 1 美元；在提供 G7e 或 G7 的 17 个区域同时申请时约每天 5 美元（估算，默认 30 秒间隔）。
- GPU 实例：按需价格，从启动到释放，例如 us-east-1 的 `g7e.48xlarge` 每小时 33.14 美元（2026 年 12 月）。
- 容量预留：取消或到期前按按需价格计费，与是否有实例占用无关。

## 当前状态与限制

2026 年 12 月在真实账号用 t3 机型验证：23 个区域部署和无残留拆除；一个任务在 8 个区域开通 8 台，用时 20 秒，数量未超出；
按实例创建容量预留；GPU 闲置检测（使用替代的 `nvidia-smi`）。

尚未验证真实的 G7e、G7 容量申请、GPU 读数和预留。平台不能创造容量，获取速度取决于 AWS 实际可用容量。

限制：多个区域同时有容量时按区域字母序先到先得，不比较价格和权重，可用单价上限控制；单账号部署；不自动终止实例；
不包含 me-central-1 和 me-south-1；界面和脚本输出为中文。

## 拆除

```bash
./deploy/destroy.sh            # 演练
./deploy/destroy.sh --apply
```

有实例在运行时拒绝执行（加 `--terminate-instances` 除外），保留仍有 peering 的 VPC，删除状态表前先备份。

## 开发和贡献

见 [CONTRIBUTING.md](CONTRIBUTING.md)。漏洞报告见 [SECURITY.md](SECURITY.md)。

## 许可证

[MIT](LICENSE)。本项目是社区项目，不是 AWS 官方服务或产品，不在 AWS Support 支持范围内。运行本项目会产生费用。
