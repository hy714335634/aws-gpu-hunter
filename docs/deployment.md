# Deployment guide

[简体中文](deployment.zh-CN.md)

All resources are created in one AWS account, the one whose credentials run the scripts. Your bastion host, its VPC
peering and routes are yours; the scripts never create or delete them.

| Where | What |
|---|---|
| Every Region | A VPC, one private subnet per Availability Zone, route table, security group, S3 gateway endpoint, key pair, launch template, launcher Lambda and Step Functions loop (runs only while there is work) |
| Every Region, with `NAT_GATEWAY=yes` | A public subnet, internet gateway, Elastic IP, NAT gateway and public route table |
| Control Region | DynamoDB table, controller Lambda, EventBridge Scheduler rule, SNS topic, console access token |
| Console | One Python process on your machine or on an EC2 instance in the account. Closing it does not affect requests or notifications |

Every deployment has a deployment ID. Table, function, state machine, IAM role, SNS topic and S3 bucket names are
`gpu-hunter-<ID>-…`, and EC2 resources also carry the tag `gpu-hunter:deployment=<ID>`. Each deployment only touches its
own resources, so one account can hold several. Deployments made before IDs existed (names `gpu-hunter-…`) are recognized
on update and removal.

## Prerequisites

- AWS CLI v2, `jq` and bash (AWS CloudShell has them; macOS bash 3.2 works).
- Credentials allowed to create IAM roles, EC2, Lambda, Step Functions, DynamoDB, SNS, SSM and Scheduler resources.
- Room for one VPC in every Region you deploy to (default quota: 5 VPCs per Region). With `NAT_GATEWAY=yes`, also one
  internet gateway and one Elastic IP (default quota: 5 each).

## Configure

```bash
git clone https://github.com/hy714335634/aws-gpu-hunter.git
cd aws-gpu-hunter
cp deploy/config.env.example deploy/config.env
```

Set `ACCOUNT_ID` (the scripts stop if the credentials are for another account). Every other key is written out with its
default and a comment, grouped into network, instance, permission, notification and console settings. Without
`PUBLIC_KEY`, the deploy uses `~/.ssh/id_ed25519.pub` or `id_rsa.pub` and keeps a key pair it has already imported;
CloudShell has no key, so set `PUBLIC_KEY` there. Invalid values stop the scripts
before anything changes. Choose `VPC_CIDR` and `CONTROL_REGION` before the first deployment: changing them later requires
removing the deployment. `VPC_CIDR` cannot be in 10.0.0.0/16 or 172.31.0.0/16, because AWS does not let a VPC add
addresses from those ranges.

`DEPLOYMENT_ID=auto` (default) reuses the deployment in the control Region of this account; if there is none, the first
deploy generates a 6-character ID and writes it into the config file. For a second deployment in the same account, set a new
value (4 to 8 lowercase letters and digits, at least one digit) and a `VPC_CIDR` that does not overlap. Keep the config file:
updates, removal and the local console use it to find the deployment.

If CloudShell cannot reach GitHub, run `./deploy/bundle.sh` on your machine and upload `gpu-hunter.tar.gz` with
**Actions → Upload file**.

## Regions and quotas

```bash
./prepare-regions.sh check --account <ID>                        # status, G/VT quota, VPC headroom
./prepare-regions.sh enable-regions --account <ID> --apply       # opt-in Regions, up to 6 at a time
./prepare-regions.sh request-quota --account <ID> --apply        # G/VT quota for 4 instances per Region
```

`--instances N` changes the number of 48xlarge instances per Region to request; `--region` (repeatable) limits the Regions.
Quota increases can take days.

## Deploy

```bash
./deploy/deploy.sh             # dry run
./deploy/deploy.sh --apply
```

- Safe to rerun: existing resources are skipped and code is updated. CloudShell sessions end after inactivity; run the same
  command again.
- About 8 to 16 minutes for 23 Regions. A Region that fails (for example `VpcLimitExceeded`) does not block the others.
- Add `--region us-east-1` to try a single Region first.
- Steps can also be run one by one: `01-iam.sh`, `02-control.sh`, `03-network.sh`, `04-compute.sh`, `05-seed.sh`,
  `06-console.sh`.

## Network and bastion

Region *n* gets the first /26 of the *n*-th /24 in `VPC_CIDR` (a second /26 when it has more than four Availability
Zones). Every Availability Zone gets one private /28 subnet, which holds 11 instances. The launch template names no subnet:
on each launch the launcher tries the subnets of the zones that offer the instance type, one after another.

`deploy/out/network-<account>-<ID>.tsv` lists each Region's VPC ID, CIDR, route table, security group and NAT public IP. For each
Region you use:

1. Create a peering connection between the bastion VPC and the Region's VPC and accept it.
2. Add a route to the other side's CIDR in both route tables.
3. Set `BASTION_CIDR` to the bastion's private IP and run the deploy again (or `03-network.sh`). Rules are synchronized
   with `BASTION_CIDR` and `BASTION_PORTS`.

Limits to keep in mind ([VPC peering quotas](https://docs.aws.amazon.com/vpc/latest/peering/vpc-peering-connection-quotas.html)):
50 active peering connections per VPC by default (up to 125), 25 outstanding requests by default, unaccepted requests expire
after a week, and peering is not transitive. Cross-Region peering cannot reference security groups on the other side.

### NAT gateway

By default the GPU instances have no internet access; S3 in the same Region goes through the gateway endpoint. With
`NAT_GATEWAY=yes` each Region also gets:

- a public subnet using `.128/28` of the Region's /24, in a zone that offers your instance types;
- an internet gateway, an Elastic IP and one NAT gateway in that subnet;
- a default route from the private subnets to the NAT gateway.

The launcher cannot start instances in the public subnet. A NAT gateway is billed by the hour and per GB
([pricing](https://aws.amazon.com/vpc/pricing/)). You can turn it on for an existing deployment by running the deploy
again. Setting it back to `no` leaves existing NAT gateways in place; `destroy.sh` removes them. If your account has
[VPC Block Public Access](https://docs.aws.amazon.com/vpc/latest/userguide/security-vpc-bpa.html) in bidirectional mode,
NAT traffic is blocked; the script warns but does not change account settings.

## IAM roles

Role names start with the deployment prefix, written `…-` below (`gpu-hunter-<ID>-`). Permissions cover only this deployment's
table, functions and tagged resources.

| Role | Used by | Allows |
|---|---|---|
| `…-worker-role` | Launcher Lambda | Start the allowed instance types in this project's private subnets, security groups and launch templates, from Amazon AMIs or yours tagged `app=gpu-hunter`; no public IP, no IMDSv1; no writes to settings, catalog or audit log |
| `…-controller-role` | Controller Lambda | The state table and its stream, assume `…-control`, publish to allowed topics, read the webhook URL |
| `…-control` | Controller, for EC2 work | Describe calls, create, bind and cancel reservations, read probe output, start the Region loops, terminate this project's instances (unconfirmed surplus) |
| `…-console-role` | Console on EC2 (instance role) | The state table, assume `…-console-control`, list topics, read the console token |
| `…-operator-role` | People in `CONSOLE_OPERATOR_ARNS`, running the console locally | As above, without the token |
| `…-console-control` | Console, for EC2 work | Describe calls, launch template versions, release this project's instances, EC2 vCPU quota requests |
| `…-sfn-role` | Step Functions | Invoke the launcher, start the next loop execution |
| `…-scheduler-role` | EventBridge Scheduler | Invoke the controller |

Audit log entries can only be added, never changed or deleted. `PERMISSIONS_BOUNDARY` sets a permissions boundary on all of them. The boundary must allow what the table lists, or the
platform stops working. With `EBS_KMS_KEY_ALIAS`, the launcher role also gets use of the key with that alias.

### Adding instance types

By default (`ALLOWED_FAMILIES=all`) IAM allows every GPU and accelerator family (`g*`, `p*`, `trn*`, `inf*`, `dl*`), so
add any of their sizes on the console's instance types page. `INSTANCE_TYPES` only sets what the catalog contains after
deployment. A new family may need its own vCPU quota.

To narrow what the launcher can start, set `ALLOWED_FAMILIES=auto` (only the families of `INSTANCE_TYPES`) or list
patterns. No part of the platform can change IAM: to allow another family later, edit `ALLOWED_FAMILIES` and run
`./deploy/01-iam.sh --apply` and `./deploy/05-seed.sh --apply` with administrator credentials (add `--config` if the
deployment used it).

## Console

**Local:** put your IAM role or user ARN in `CONSOLE_OPERATOR_ARNS` before deploying (administrators too), then run
`./deploy/run-local.sh --profile <profile>` and open the printed URL. The console assumes `gpu-hunter-<ID>-operator-role`
with your credentials and does everything with that role. It reads the deployment ID, `CONTROL_REGION` and `ACCOUNT_ID` from
`deploy/config.env` (or the file given with `--config`).
If you change `CONSOLE_OPERATOR_ARNS` later, run `./deploy/01-iam.sh --apply`.

**On EC2** (from CloudShell, over SSM, no SSH needed): an Amazon Linux 2023 instance in this account that can reach AWS
public endpoints (the VPCs created here cannot).

```bash
./deploy/06-console.sh --instance-id i-xxxx --apply
```

The script prints the SSM port forwarding command. To expose it inside your network instead, set `CONSOLE_BIND=0.0.0.0` and
restrict the source in a security group. The console serves plain HTTP; never expose it to the internet.

## Notifications

Set `NOTIFY_EMAILS` or choose a topic in the console, then confirm the subscription email. The platform can publish only
to topics named `gpu-hunter-*` in the control Region and to the ARNs in `NOTIFY_TOPIC_ARNS`. For a chat webhook:

```bash
aws ssm put-parameter --region <CONTROL_REGION> --name /gpu-hunter-<ID>/webhook-url --type SecureString --value '<webhook URL>'
```

## Operating notes

- Regions request in parallel. When more than one succeeds at the same moment, a request can get more instances than it
  asked for. The surplus (lowest Region weight first) is marked in the console and reported by email; click 确认保留 (keep)
  within `OVERFLOW_CONFIRM_MINUTES` (5) or it is terminated, including its data.
- Apart from unconfirmed surplus, instances are never terminated automatically. Release them on the console's instances
  page. Avoid stopping them: they may not start again when capacity is scarce.
- Capacity Reservations are billed until cancelled or expired. Creating one needs quota for one more instance while the
  running instance is not yet counted in it. Releasing an instance cancels its reservation by default.
- In Regions listed in `OPEN_RESERVATION_REGIONS` (eu-north-1), reservations use open matching: other instances of the same
  type in the same zone can use them.
- GPU idle detection needs `nvidia-smi` on the instance; the default Deep Learning AMI includes the driver. For instances
  started without the probe, copy the install command from the instance details.

## Update

Pull the latest code and run `./deploy/deploy.sh --apply` again (restart `run-local.sh` if you use it). Launch templates are
created once; manage later versions in the console. Console defaults such as `IDLE_MINUTES` and the bastion address are
written at the first deploy; a later deploy overwrites a setting changed in the console only if its value in `config.env`
changed.

The controller archives terminated nodes: polling reads only running and recently terminated records, and the nodes page
still shows archived ones under 已终止 and 全部. The first run after upgrading archives the history; restart the local console
too, because an older console does not see archived nodes. Launch template lists are kept in the state table: the console
reads them directly, refreshes entries older than 10 minutes in the background, and 刷新 queries EC2 right away.

From a version without deployment IDs: just run the deploy again. It recognizes the old deployment and keeps its names. If
the same control Region also holds a deployment with an ID, set `DEPLOYMENT_ID=legacy` for the old one.

From a version that requested every 30 seconds: the launcher now runs continuously while there is demand (worker timeout
15 minutes). `POLL_INTERVAL_SECONDS` defaults to 1; a console interval still at the old default moves to 1. The controller
role gains permission to terminate unconfirmed surplus instances.

When upgrading a deployment made before the narrower IAM policies:

- `ALLOWED_FAMILIES` defaults to `all`. A `config.env` written while the default was `auto` still says `auto`; change it to
  `all` if you want to add any GPU type from the console.
- A notification topic chosen in the console that is not named `gpu-hunter-*` must be added to `NOTIFY_TOPIC_ARNS`.
- Add your IAM role to `CONSOLE_OPERATOR_ARNS` before running the local console.
- Tag custom AMIs and their snapshots `app=gpu-hunter`.
- A console installed on EC2 is reinstalled by the deploy when `CONSOLE_INSTANCE_ID` is set; otherwise run
  `06-console.sh` again, because it now uses `gpu-hunter-console-control`.

## Remove

```bash
./deploy/destroy.sh                 # dry run: lists what would be deleted
./deploy/destroy.sh --apply         # asks you to type the deployment ID
```

Use the config file you deployed with (add `--config` if you used one).

- Deletes only this deployment's resources, checking their tags first: each Region's VPC and network resources, key pair,
  launch template, Lambda, state machine, log group and Capacity Reservations, then the control Region's DynamoDB table,
  controller, schedule, SNS topic, access token, artifact bucket and IAM roles. The table is backed up to `deploy/out/`
  first; `--keep-data` keeps it.
- Stops without deleting anything when the config file does not match a deployment: wrong account, no such deployment in the
  control Region, a `DEPLOYMENT_ID` that belongs to another control Region, or VPCs whose ranges do not match `VPC_CIDR`. The
  message lists the deployments in the account.
- Refuses while platform instances are running; `--terminate-instances` terminates them (asks for the count).
- If someone else's resources sit in a platform VPC (instances, network interfaces, endpoints, load balancers, gateways,
  subnets, security groups, route tables and so on), it lists them and stops without deleting anything. Add `-f` once you have
  checked that they can go; peering connections go too. Network interfaces of other services (such as RDS or ElastiCache) are
  never forced: delete their resources in that service first. `-f` only detaches other people's internet and VPN gateways,
  and keeps the Elastic IPs of their NAT gateways and EFS file systems.
- Regions whose VPC has peering connections keep their network unless `--delete-peering` is given; NAT gateways, Elastic IPs,
  public subnets and internet gateways are removed either way.
- Data volumes left behind because a launch template no longer deletes them with the instance are listed, not deleted.
- `--region` (repeatable) removes only those Regions and keeps the control plane.

## Troubleshooting

| Symptom | Action |
|---|---|
| Removal says there is no deployment, or `VPC_CIDR` does not match | Check that `--config` points at the file used to deploy; the message lists the deployments in the account |
| Removal lists other resources in a platform VPC | Handle them, or add `-f` once you know they can go |
| `VpcLimitExceeded` | Delete an unused VPC or raise the quota, then rerun |
| `VcpuLimitExceeded` when requesting instances | Request the G/VT quota |
| Default EBS encryption uses a customer managed KMS key | Set `EBS_KMS_KEY_ALIAS` to that key's alias and rerun the deploy |
| The console check **操作员角色** fails | Add your IAM role to `CONSOLE_OPERATOR_ARNS`, then `./deploy/01-iam.sh --apply` |
| Launch fails with `UnauthorizedOperation` | The template version sets IMDSv1 or a public IP, uses a subnet or security group outside this project, or the instance type is not in `ALLOWED_FAMILIES` |
| NAT deployed but instances cannot reach the internet | Check VPC Block Public Access and that the private route table's default route points at the NAT gateway |
| Custom AMI is rejected | Only Amazon-owned AMIs, and your own with the tag `app=gpu-hunter` on the image and its snapshots |
