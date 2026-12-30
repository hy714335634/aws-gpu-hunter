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

`deploy/out/network-<ID>.tsv` lists each Region's VPC ID, CIDR, route table, security group and NAT public IP. For each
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

| Role | Used by | Allows |
|---|---|---|
| `gpu-hunter-worker-role` | Launcher Lambda | Start the allowed instance types in this project's private subnets, security groups and launch templates, from Amazon AMIs or yours tagged `app=gpu-hunter`; no public IP, no IMDSv1; no writes to settings, catalog or audit log |
| `gpu-hunter-controller-role` | Controller Lambda | The state table and its stream, assume `gpu-hunter-control`, publish to allowed topics, read the webhook URL |
| `gpu-hunter-control` | Controller, for EC2 work | Describe calls, create, bind and cancel reservations, read probe output, start the Region loops, terminate this project's instances (unconfirmed surplus) |
| `gpu-hunter-console-role` | Console on EC2 (instance role) | The state table, assume `gpu-hunter-console-control`, list topics, read the console token |
| `gpu-hunter-operator-role` | People in `CONSOLE_OPERATOR_ARNS`, running the console locally | As above, without the token |
| `gpu-hunter-console-control` | Console, for EC2 work | Describe calls, launch template versions, release this project's instances, EC2 vCPU quota requests |
| `gpu-hunter-sfn-role` | Step Functions | Invoke the launcher, start the next loop execution |
| `gpu-hunter-scheduler-role` | EventBridge Scheduler | Invoke the controller |

Audit log entries can only be added, never changed or deleted. `PERMISSIONS_BOUNDARY` sets a permissions boundary on all of them. The boundary must allow what the table lists, or the
platform stops working. With `EBS_KMS_KEY_ALIAS`, the launcher role also gets use of the key with that alias.

### Adding instance types

IAM allows only the instance families in `ALLOWED_FAMILIES`, by default those of `INSTANCE_TYPES`. No part of the platform
can change IAM, so the console cannot widen this itself:

- Another size of an allowed family (for example `g7e.24xlarge` next to `g7e.48xlarge`): add it on the console's
  instance types page.
- A new family: add the type to `INSTANCE_TYPES`, then run `./deploy/01-iam.sh --apply` and `./deploy/05-seed.sh --apply`
  with administrator credentials. The rest of the deployment stays as it is. The new family may need its own vCPU quota.

To add any GPU type from the console without touching IAM later, list the families up front, for example
`ALLOWED_FAMILIES="g*.* p*.*"`. The launcher can then start any of them.

## Console

**Local:** put your IAM role or user ARN in `CONSOLE_OPERATOR_ARNS` before deploying (administrators too), then run
`./deploy/run-local.sh --profile <profile>` and open the printed URL. The console assumes `gpu-hunter-operator-role` with
your credentials and does everything with that role. It reads `CONTROL_REGION` and `ACCOUNT_ID` from `deploy/config.env`.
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
aws ssm put-parameter --region <CONTROL_REGION> --name /gpu-hunter/webhook-url --type SecureString --value '<webhook URL>'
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

From a version that requested every 30 seconds: the launcher now runs continuously while there is demand (worker timeout
15 minutes). `POLL_INTERVAL_SECONDS` defaults to 1; a console interval still at the old default moves to 1. The controller
role gains permission to terminate unconfirmed surplus instances.

When upgrading a deployment made before the narrower IAM policies:

- `ALLOWED_FAMILIES` now defaults to the families of `INSTANCE_TYPES`. If your `config.env` was copied from the old example,
  it still lists every GPU family; empty it, or list the families you want.
- A notification topic chosen in the console that is not named `gpu-hunter-*` must be added to `NOTIFY_TOPIC_ARNS`.
- Add your IAM role to `CONSOLE_OPERATOR_ARNS` before running the local console.
- Tag custom AMIs and their snapshots `app=gpu-hunter`.
- A console installed on EC2 is reinstalled by the deploy when `CONSOLE_INSTANCE_ID` is set; otherwise run
  `06-console.sh` again, because it now uses `gpu-hunter-console-control`.

## Remove

```bash
./deploy/destroy.sh                 # dry run
./deploy/destroy.sh --apply
```

Refuses while platform instances are running (`--terminate-instances` asks for the count). Deletes only resources created by
this project. Regions whose VPC has peering connections keep their network unless `--delete-peering` is given; NAT
gateways, Elastic IPs, public subnets and internet gateways are removed either way. The state
table is backed up to `deploy/out/` before deletion; `--keep-data` keeps it. `--region` removes only those Regions.

## Troubleshooting

| Symptom | Action |
|---|---|
| `VpcLimitExceeded` | Delete an unused VPC or raise the quota, then rerun |
| `VcpuLimitExceeded` when requesting instances | Request the G/VT quota |
| Default EBS encryption uses a customer managed KMS key | Set `EBS_KMS_KEY_ALIAS` to that key's alias and rerun the deploy |
| The console check **操作员角色** fails | Add your IAM role to `CONSOLE_OPERATOR_ARNS`, then `./deploy/01-iam.sh --apply` |
| Launch fails with `UnauthorizedOperation` | The template version sets IMDSv1 or a public IP, uses a subnet or security group outside this project, or the instance type is not in `ALLOWED_FAMILIES` |
| NAT deployed but instances cannot reach the internet | Check VPC Block Public Access and that the private route table's default route points at the NAT gateway |
| Custom AMI is rejected | Only Amazon-owned AMIs, and your own with the tag `app=gpu-hunter` on the image and its snapshots |
