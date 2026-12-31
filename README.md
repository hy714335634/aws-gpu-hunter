<h1 align="center">aws-gpu-hunter</h1>

<p align="center">
  Acquire scarce Amazon EC2 GPU capacity across AWS Regions, stop at the number you asked for,<br>
  and secure each instance with a Capacity Reservation.
</p>

<p align="center">
  <a href="https://github.com/hy714335634/aws-gpu-hunter/actions/workflows/ci.yml"><img src="https://github.com/hy714335634/aws-gpu-hunter/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-yellow.svg" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/python-3.9%2B-blue" alt="Python 3.9+">
  <img src="https://img.shields.io/badge/serverless-Lambda%20%C2%B7%20Step%20Functions%20%C2%B7%20DynamoDB-orange" alt="Serverless: Lambda, Step Functions, DynamoDB">
</p>

<p align="center">
  English · <a href="README.zh-CN.md">简体中文</a>
</p>

<p align="center">
  <img src="docs/images/console-demo.gif" alt="Demo: submit a request for GPU instances, watch Regions being tried, then manage the instances" width="900">
</p>

> [!NOTE]
> The web console, notifications and script output are currently in Chinese. An English UI is on the [roadmap](#roadmap).
> The demo and screenshots come from the built-in simulator with made-up data.

## Why

On-Demand capacity for new GPU instances such as G7e and G7 is often unavailable in the Region you try
(`InsufficientInstanceCapacity`). Retrying by hand, one Region at a time, is slow and easy to get wrong.

aws-gpu-hunter keeps requesting instances in every Region you choose, stops as soon as it has the number you asked for,
notifies you, and lets you lock each instance with an On-Demand Capacity Reservation.

## Features

| Feature | What it does |
|---|---|
| **Cross-Region acquisition** | Up to 33 commercial Regions in parallel, one loop per Region, with priorities, an hourly price ceiling and expiry |
| **Surplus control** | Regions request in parallel and stop once the need is met. Extra instances from simultaneous successes are terminated after a confirmation window (5 minutes) unless you keep them |
| **Capacity Reservations** | A targeted On-Demand Capacity Reservation per instance, with progress, retries, cancel on release and alerts for unused reservations |
| **GPU idle detection** | A probe writes per-GPU utilization to the serial console. No instance role, agent or network egress needed |
| **Instance management** | Copy the SSH command, assign an owner, release, copy the list as CSV or JSON |
| **Launch templates** | Versioned and editable per Region or in bulk: AMI, root volume, key pair, user data, security groups |
| **Notifications** | Amazon SNS email and chat webhooks (Feishu/Lark, WeCom, DingTalk, Slack) |
| **Quotas** | View and request vCPU quotas from the console |
| **Configuration as JSON** | Export, edit, review the diff, import |
| **Private by default** | Instances in private subnets without public IPs, optional NAT egress, least-privilege IAM roles, no access keys |

## Screenshots

<table>
  <tr>
    <td width="50%"><img src="docs/images/console-overview.png" alt="Overview"><br><sub><b>Overview.</b> Alerts, cost, idle GPUs and a Region × instance type matrix.</sub></td>
    <td width="50%"><img src="docs/images/console-new-task.png" alt="New request"><br><sub><b>New request.</b> Pre-flight check of Regions, hourly prices and quotas before you submit.</sub></td>
  </tr>
  <tr>
    <td><img src="docs/images/console-task-detail.png" alt="Request progress"><br><sub><b>Request progress.</b> Per-Region state, next attempt and results.</sub></td>
    <td><img src="docs/images/console-nodes.png" alt="Instances"><br><sub><b>Instances.</b> GPU activity, reservation status, cost and owner; bulk actions.</sub></td>
  </tr>
  <tr>
    <td><img src="docs/images/console-node-drawer.png" alt="Instance details"><br><sub><b>Instance details.</b> Per-GPU utilization and memory, and the four reservation steps.</sub></td>
    <td><img src="docs/images/console-catalog.png" alt="Instance types and Regions"><br><sub><b>Instance types and Regions.</b> Offerings, prices and per-Region weights.</sub></td>
  </tr>
</table>

## Architecture

![Architecture](docs/images/architecture.svg)

1. The console writes a request to a single DynamoDB table in the control-plane Region. It can be closed at any time.
2. A controller Lambda, triggered by the table stream and once a minute, starts one Step Functions loop in every Region
   that can serve open requests.
3. The launcher Lambda runs for up to 10 minutes per invocation. It keeps calling `RunInstances` across the Region's
   Availability Zones (at most 1 call per second per Region by default), records results, and exits early when nothing is
   left to do. Step Functions starts it again while there is demand.
4. The controller notifies you, progresses Capacity Reservations and reads the GPU probe output.

Design points:

- **One loop per Region, not per request.** EC2 throttles `RunInstances` per account and Region
  ([API throttling](https://docs.aws.amazon.com/ec2/latest/devguide/ec2-api-throttling.html)). All requests share one
  queue and probe results, so the call rate depends on instance types and Availability Zones, not on the number of requests.
- **Parallel Regions, bounded surplus.** Regions do not wait for each other. A launched instance immediately counts toward
  the request, so other Regions stop. Only calls in flight at the same moment can overshoot; the surplus is chosen by Region
  weight (lowest released first) and reported by email.
- **No blind retries.** When a launch call times out, the instance is looked up by its claim tag before anything else is
  launched.
- **Self-healing.** A lease per Region lets the minute schedule restart a loop that stopped.

## Quick start

### Try it without an AWS account

The simulator runs the real console, launcher and controller code against in-memory fakes, with made-up capacity.

```bash
git clone https://github.com/hy714335634/aws-gpu-hunter.git
cd aws-gpu-hunter
python3 -m venv .venv && . .venv/bin/activate
pip install -r tests/requirements.txt
python3 tests/local_sim.py
```

Open <http://127.0.0.1:8765/#key=demo>.

### Deploy to AWS

Run in [AWS CloudShell](https://aws.amazon.com/cloudshell/) of the account that should own the GPU instances
(or any shell with AWS CLI v2 and `jq`):

```bash
git clone https://github.com/hy714335634/aws-gpu-hunter.git
cd aws-gpu-hunter
cp deploy/config.env.example deploy/config.env   # set ACCOUNT_ID, CONSOLE_OPERATOR_ARNS; PUBLIC_KEY in CloudShell
./prepare-regions.sh check --account <ACCOUNT_ID>          # Region status and GPU quotas
./deploy/deploy.sh                                # dry run: shows what will be created
./deploy/deploy.sh --apply
```

GPU quotas for G and VT instances default to 0 vCPUs in many accounts, and each 48xlarge needs 192. Request increases
early with `./prepare-regions.sh request-quota --account <ACCOUNT_ID> --apply` or from the console.

Then:

1. Set up VPC peering and routes from your bastion VPC to the VPCs listed in `deploy/out/network-<ACCOUNT_ID>-<ID>.tsv`.
   The scripts never create or delete peering connections.
2. Start the console on your machine with `./deploy/run-local.sh` (your IAM role must be listed in
   `CONSOLE_OPERATOR_ARNS`, administrators included), or install it on an EC2 instance with
   `./deploy/06-console.sh --instance-id <id> --apply` and reach it through SSM port forwarding.
3. Under **设置 → 导入和导出配置** (Settings, Import and export), import
   [`configs/g7e-g7-global.json`](configs/g7e-g7-global.json) if you want the G7e/G7 worldwide profile.
4. Create a request (**新建任务**), choose instance types, counts and Regions, and submit.

Full guide: [docs/deployment.md](docs/deployment.md).

### Deploy with an AI agent

Open the repository in an AI coding agent (Kiro, Claude Code, Codex and others) and ask it to deploy.
[`AGENTS.md`](AGENTS.md) points the agent to [`SKILL.md`](SKILL.md), which makes it confirm the account, instance types,
Regions, VPC address range and bastion access with you, use defaults for anything you leave open, show the dry run and
wait for approval before changing anything.

## Configuration

Set in `deploy/config.env` (git-ignored). Only `ACCOUNT_ID` is required (and `PUBLIC_KEY` in CloudShell, which has no SSH
key of its own). Every other key is written out with its default and explained in the example file.

| Key | Default | Meaning |
|---|---|---|
| `INSTANCE_TYPES` | `g7e.48xlarge g7.48xlarge` | Instance types pre-loaded into the catalog; add any other type in the console |
| `DEPLOYMENT_ID` | `auto` | Short ID in every resource name; `auto` generates one and writes it back. Set another value for a second deployment in the same account |
| `REGIONS` | `all` | Regions to deploy to; `all` is every supported Region enabled in the account |
| `CONTROL_REGION` | `us-east-1` | Region of the DynamoDB table, controller and SNS topic |
| `VPC_CIDR` | `10.200.0.0/18` | Address range the per-Region VPCs are cut from. Must not overlap your bastion VPC |
| `NAT_GATEWAY` | `no` | `yes`: a public subnet and NAT gateway per Region; private subnets route out through it (billed) |
| `BASTION_CIDR`, `BASTION_PORTS` | empty, `22` | Sources allowed to reach the GPU instances, and on which ports |
| `ROOT_VOLUME_GB`, `_TYPE`, `_IOPS`, `_THROUGHPUT` | `300`, `gp3` | Root volume |
| `EBS_KMS_KEY_ALIAS` | empty | Your KMS key for root volumes |
| `USER_DATA_FILE` | empty | Startup script run on every instance |
| `INSTANCE_PROFILE_ROLE` | empty | IAM role attached to GPU instances |
| `ALLOWED_FAMILIES` | `all` | What IAM allows to launch and reserve: `all` GPU and accelerator families, `auto` (families of `INSTANCE_TYPES`) or patterns |
| `PERMISSIONS_BOUNDARY` | empty | Permissions boundary on every role |
| `EXTRA_TAGS` | empty | Tags on created resources and instances, for cost allocation |
| `LOG_RETENTION_DAYS` | `30` | CloudWatch Logs retention |
| `NOTIFY_EMAILS`, `NOTIFY_TOPIC_ARNS` | empty | Email subscribers, and extra SNS topics the platform may publish to |
| `POLL_INTERVAL_SECONDS` | `1` | Minimum seconds between attempts for the same instance type in a Region |
| `LAUNCH_CALLS_PER_MINUTE` | `60` | Launch requests per minute per Region (EC2 sustains about 2 per second) |
| `WORKER_RUN_MINUTES` | `10` | Longest single launcher run, 1-14; it stops early when nothing is left to do |
| `OVERFLOW_CONFIRM_MINUTES` | `5` | Time to confirm surplus instances in the console before they are terminated |
| `MAX_COUNT_PER_TYPE`, `DEFAULT_EXPIRE_HOURS` | `8`, `0` | Request defaults |
| `IDLE_DETECTION`, `IDLE_THRESHOLD_PERCENT`, `IDLE_MINUTES` | `yes`, `5`, `60` | GPU idle alerts |
| `CONSOLE_OPERATOR_ARNS` | empty | IAM roles or users allowed to run the console locally |

Root volume, key, startup script and instance role are written into the launch template when it is first created in a
Region; change them later in the console. To add instance types later, see
[Adding instance types](docs/deployment.md#adding-instance-types). All keys are documented in
[`deploy/config.env.example`](deploy/config.env.example).

## Which kind of Capacity Reservation?

**On-Demand Capacity Reservations (ODCR)**, one per instance, targeted so only that instance uses it. In Regions where EC2
does not allow retargeting a running instance (observed in eu-north-1), the reservation uses open matching.

[EC2 Capacity Blocks for ML](https://aws.amazon.com/ec2/capacityblocks/) is a different product: it covers P and Trn
instances, not G7e or G7 (as of December 2026). If it offers the instance type you need, consider it first.

## Costs

- **Platform:** about US$1 per month when idle, and about US$0.45 per Region per day while requesting at the default
  rate (mostly the launcher function running continuously), about US$8 per day for all 17 Regions that offer G7e or G7
  (estimate).
- **GPU instances:** On-Demand price from launch until you release them, for example `g7e.48xlarge` at US$33.14 per hour in
  us-east-1 (December 2026).
- **Capacity Reservations:** billed at the On-Demand price until cancelled or expired, whether or not an instance uses them.
- **NAT gateways** (only with `NAT_GATEWAY=yes`): in us-east-1, US$0.045 per hour plus US$0.005 for the public IPv4
  address, about US$37 per Region per month, plus US$0.045 per GB. Tokyo charges US$0.062 per hour and per GB. S3 traffic
  in the same Region keeps using the free gateway endpoint.

## Security

- Every component has its own IAM role. Nothing runs with the permissions of whoever deployed it.
- The launcher can only start the allowed instance types (`ALLOWED_FAMILIES`; by default every GPU and accelerator
  family, narrow it with `auto`), into this project's private subnets,
  security groups and launch templates, from Amazon AMIs or your AMIs tagged `app=gpu-hunter`, without a public IP and
  without IMDSv1. It cannot change the platform's settings, instance catalog or audit log.
- EC2 rights are split in two. The controller can create and cancel Capacity Reservations (allowed types, one instance
  each) and terminate this project's instances (used only for unconfirmed surplus) but cannot edit launch templates. The
  console can release instances, edit this project's launch templates and request EC2 vCPU quotas but cannot create
  reservations.
- Notifications can only be published to `gpu-hunter-*` topics and the ARNs in `NOTIFY_TOPIC_ARNS`. The console's instance
  role can read no SSM parameter but its own token, even with the SSM agent policy attached.
- GPU instances get no public IP, accept traffic only from `BASTION_CIDR` and from each other, require IMDSv2 and use
  encrypted root volumes. Without NAT no internet gateway is created; with NAT they can reach any internet address.
  The S3 gateway endpoint has no policy, so even without NAT they can reach any S3 bucket in their Region.
- The local console listens on 127.0.0.1, needs a random key, checks the `Host` header and acts through
  `gpu-hunter-operator-role`, not your own permissions. On EC2 it requires a token stored in SSM Parameter Store and is
  reached through SSM port forwarding by default. It speaks plain HTTP; do not expose it to the internet.
- Anyone with console access can run code on new instances (launch template user data), use the permissions of
  `INSTANCE_PROFILE_ROLE` and start instances up to your quota. The operator name in the audit log is self-declared.
- The deploy scripts need administrator-level credentials, because they create IAM roles and VPCs.

To report a vulnerability, see [SECURITY.md](SECURITY.md).

## Project status

Verified on a real AWS account in December 2026, using t3 instances:

- Deployment to 23 Regions and complete removal with no resources left behind.
- One request spread over 8 Regions: 8 instances in 20 seconds, exactly the number requested.
- Per-instance Capacity Reservations, including open matching in eu-north-1.
- GPU idle detection (with a stand-in `nvidia-smi`) and release from the console.

`NAT_GATEWAY` and the narrower IAM roles were then verified on a real account in one Region with a t3.micro: a private
instance reaching the internet through the NAT gateway, a Capacity Reservation, launch template editing, release, adding
an instance family, and removal with nothing left behind. Not yet verified on a real account: `EBS_KMS_KEY_ALIAS`,
`PERMISSIONS_BOUNDARY`, custom AMIs and the console installed on EC2 with the new roles.

The long-running launcher and surplus handling were verified with t3.micro in two Regions: a one-instance request started
one instance in each Region at the same moment; the unconfirmed one was terminated after the window and a confirmed one was
kept; each loop exited within 15 seconds once the need was met; an unfulfillable request was retried about 57 times a
minute across back-to-back runs.

Not yet verified: acquiring real G7e or G7 capacity, their GPU readings and reservations. This tool cannot create capacity;
how quickly you get GPUs depends on what AWS has available.

Known limitations:

- The UI, notifications and script output are in Chinese.
- If several Regions have capacity at the same moment, more instances than requested can start. The surplus is billed until
  it is terminated (at least 60 seconds each). Region weight decides which instances are surplus; price is not considered.
  Use the hourly price ceiling to exclude expensive Regions.
- One AWS account per deployment. me-central-1 and me-south-1 are excluded.
- Only unconfirmed surplus instances are terminated automatically; release everything else in the console.
- With `NAT_GATEWAY=yes` there is one NAT gateway per Region. If its Availability Zone fails, instances in every zone of
  that Region lose internet access, and traffic from other zones pays cross-AZ transfer.

## Removing it

```bash
./deploy/destroy.sh            # dry run
./deploy/destroy.sh --apply    # type the deployment ID to confirm
```

It deletes only this deployment's resources and backs up the state table first. It stops if the config file does not match a
deployment, while instances are running (unless `--terminate-instances`), or while someone else's resources sit in a
platform VPC (unless `-f`). VPCs that still have peering connections are kept; NAT gateways, Elastic IPs and internet
gateways are removed anyway. Details: [docs/deployment.md](docs/deployment.md#remove).

## Development

```bash
pip install -r tests/requirements.txt
python3 -m unittest discover -s tests
shellcheck -S warning -x -e SC1090,SC1091,SC2034 deploy/*.sh prepare-regions.sh
python3 tests/local_sim.py
```

```
deploy/       AWS CLI scripts (CloudShell and macOS), idempotent
src/          worker (launcher), controller, console API and shared modules
web/          console, plain JavaScript without external resources
configs/      importable configuration profiles
tests/        unit tests, fakes and the local simulator
```

## Roadmap

- English UI and messages
- Prefer cheaper or higher-weighted Regions when several have capacity
- Multiple AWS accounts, for more quota and request rate
- Per-user sign-in (Amazon Cognito) and approval above a spending threshold
- Post-launch bootstrap (Amazon FSx, joining Amazon EKS or SageMaker HyperPod)

Contributions are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). If this project saves you time, a star helps others
find it.

## License

[MIT](LICENSE)

---

This is a community project, not an official AWS service or product, and is not covered by AWS Support. Running it creates
billable resources; you are responsible for the costs.
