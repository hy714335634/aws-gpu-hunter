---
name: aws-gpu-hunter
description: Deploy and operate aws-gpu-hunter, which acquires scarce Amazon EC2 GPU capacity across AWS Regions. Use when the user wants to deploy, configure, update or tear down aws-gpu-hunter, or request GPU quota for it. Before changing anything, confirm the target account, instance types, Regions, VPC address range and bastion access with the user, and use the documented defaults for anything they leave open.
license: MIT
compatibility: Needs bash, AWS CLI v2, jq and credentials for the target account. AWS CloudShell has all of them.
---

# Deploy aws-gpu-hunter

Talk to the user in their language. Run commands from the repository root.

## Rules

- Change nothing in AWS before the user has confirmed the account ID and the dry-run plan.
- Never submit a capacity request, launch an instance, create a Capacity Reservation, request a quota, enable a Region or run
  `destroy.sh` without explicit approval. When asking to approve anything that costs money, state the hourly price. A NAT
  gateway (`NAT_GATEWAY=yes`) costs about US$0.05 per hour per Region in us-east-1, plus US$0.045 per GB.
- Never commit `deploy/config.env`, `deploy/out/` or credentials. Never print secrets.
- Values in examples (account `222222222222`, the sample IP addresses) are placeholders. Do not use them as the user's values.

## 1. Check the environment

```bash
aws sts get-caller-identity
aws --version && jq --version
```

If you cannot run commands with credentials for the target account, give the user the commands to paste into
AWS CloudShell, and wait for their output.

## 2. Ask for the settings

Ask for all of them in one message, show the defaults, and accept "use the defaults".

| Setting | `config.env` key | Default |
|---|---|---|
| AWS account ID | `ACCOUNT_ID` | none: show the caller identity and ask the user to confirm |
| SSH public key for the GPU instances | `PUBLIC_KEY` | the key in `~/.ssh`; required in CloudShell |
| Instance types pre-loaded into the catalog | `INSTANCE_TYPES` | `g7e.48xlarge g7.48xlarge` |
| Instance families IAM allows | `ALLOWED_FAMILIES` | `all` GPU and accelerator families |
| Regions to acquire capacity in | `REGIONS` | `all`: every supported Region enabled in the account |
| VPC address range (a /18) | `VPC_CIDR` | `10.200.0.0/18` |
| Deployment ID (in every resource name) | `DEPLOYMENT_ID` | `auto`: reuse the one in the control Region, or generate and save one |
| Control-plane Region | `CONTROL_REGION` | `us-east-1` |
| Bastion source IPs or CIDRs for SSH | `BASTION_CIDR` | empty: no SSH rule yet |
| Internet egress through a NAT gateway per Region | `NAT_GATEWAY` | `no` (billed when `yes`) |
| Notification email addresses | `NOTIFY_EMAILS` | none |
| Minutes to confirm surplus instances before they are terminated | `OVERFLOW_CONFIRM_MINUTES` | `5` |
| Where the console runs | `CONSOLE_INSTANCE_ID` | empty: locally with `run-local.sh` |
| Root volume size (GiB) | `ROOT_VOLUME_GB` | `300` |
| IAM role or user that will run the console locally | `CONSOLE_OPERATOR_ARNS` | the caller's role ARN, if they use the local console |
| Cost allocation tags | `EXTRA_TAGS` | none |
| Permissions boundary required for IAM roles | `PERMISSIONS_BOUNDARY` | none |

Also ask how many instances per Region they need (default 4). It is used for the quota request. Other settings in
`deploy/config.env.example` (volume type, KMS key, startup script, instance role, idle detection and request defaults) have
defaults; raise them only if the user needs them.

Check before writing the file:

- `VPC_CIDR` must not overlap the bastion VPC or any network the user will peer with. If unsure, ask for the bastion
  VPC's CIDR. Changing it after deployment requires removing the Regions first. It cannot be in 10.0.0.0/16 or
  172.31.0.0/16.
- `ALLOWED_FAMILIES` is `all` by default: IAM allows every GPU and accelerator family, and any of their sizes can be added
  in the console. `INSTANCE_TYPES` only pre-loads the catalog. If the user wants least privilege, set it to `auto` (the
  families of `INSTANCE_TYPES`); allowing another family then means editing it and rerunning `01-iam.sh` and `05-seed.sh`
  with `--apply` (after approval).
- Find the caller's IAM role ARN for `CONSOLE_OPERATOR_ARNS` with `aws iam get-role --role-name <name>` (SSO roles have a
  path). The local console does not work without it.
- A custom AMI and its snapshots need the tag `app=gpu-hunter`, or launches are denied.
- A second deployment in the same account needs its own `DEPLOYMENT_ID` and a non-overlapping `VPC_CIDR`.
- The quota helper covers the "Running On-Demand G and VT instances" quota only (192 vCPUs per g7e/g7 48xlarge).
  Other families need their own quota.

## 3. Write `deploy/config.env`

```bash
cp deploy/config.env.example deploy/config.env
```

Change only the values that differ from the defaults. Show the result to the user and get confirmation.

## 4. Quotas and opt-in Regions

```bash
./prepare-regions.sh check --account <ID> --instances <N> [--region <r> ...]
./prepare-regions.sh enable-regions --account <ID> [--region <r> ...] --apply
./prepare-regions.sh request-quota --account <ID> --instances <N> [--region <r> ...] --apply
```

Without `--apply` they only report. With `--apply` they ask for `yes` on stdin: pipe it only after the user approved
that exact action. Quota approval can take days; deployment does not have to wait for it.

## 5. Dry run, then apply

```bash
./deploy/deploy.sh          # lists what would be created
```

Summarize the plan: account, Regions, VPC range, control Region, what gets created (IAM roles; per Region a VPC, Lambda,
Step Functions state machine and launch template, plus a public subnet and NAT gateway if enabled; a DynamoDB table and SNS
topic) and the cost. After approval:

```bash
./deploy/deploy.sh --apply
```

All Regions take about 8 to 16 minutes. The script writes the new deployment ID into `deploy/config.env`; keep that file, and
tell the user the ID. The script is safe to rerun. Regions that fail (for example
`VpcLimitExceeded`) are listed at the end and do not block the others.

## 6. After deployment

- Give the user `deploy/out/network-<account>-<ID>.tsv` for VPC peering and routes. The scripts never create peering.
- Start the console: `./deploy/run-local.sh` (add `--profile` if needed), or
  `./deploy/06-console.sh --instance-id <id> --apply` to install it on an instance.
- If `INSTANCE_TYPES` is the default, have the user import `configs/g7e-g7-global.json` under
  Settings > Import and export configuration.
- Notification email addresses must confirm the SNS subscription.

No capacity is requested until someone submits a task in the console. A task launches real instances at On-Demand prices.
Regions request in parallel, so a task can briefly get more instances than it asked for; unconfirmed surplus is terminated
automatically after `OVERFLOW_CONFIRM_MINUTES`. Tell the user this before they submit tasks.

## Update

Pull the latest code and rerun `./deploy/deploy.sh --apply`. Keep `VPC_CIDR` and `CONTROL_REGION` unchanged. When upgrading
from a version without `NAT_GATEWAY`, check the upgrade notes in [docs/deployment.md](docs/deployment.md#update) first.

## Tear down

```bash
./deploy/destroy.sh            # dry run
./deploy/destroy.sh --apply    # after approval; asks for the deployment ID on stdin
```

Use the config file of that deployment. Show the dry run first: it names the deployment, its control Region, the instances
and anything else found in the platform VPCs. `--apply` asks to type the deployment ID (and the instance count if instances
will be terminated); pipe the answers only after the user approved that exact action.

- It refuses while platform instances are running. Use `--terminate-instances` only if the user explicitly wants them
  terminated.
- It refuses when someone else's resources are in a platform VPC. Show the list to the user; add `-f` only if they confirm
  every item can be deleted. `-f` never deletes other services' resources such as databases.
- A "no deployment" or `VPC_CIDR` mismatch message means the wrong config file. Do not edit values to make it pass; ask the
  user which file they deployed with.
- VPCs with peering connections are kept unless `--delete-peering` (or `-f`) is given. The state table is backed up to
  `deploy/out/` first.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Credentials belong to another account | Switch profile or fix `ACCOUNT_ID` |
| `多套部署` or `没有部署` | Set `DEPLOYMENT_ID` / `CONTROL_REGION` to match the deployment listed in the message |
| `VpcLimitExceeded` | Delete an unused VPC or raise the quota, then rerun |
| `VcpuLimitExceeded` during acquisition | Request the G/VT quota (step 4) |
| Region skipped as not enabled | `enable-regions`, then rerun the deploy |
| Console check 操作员角色 fails | Add the user's role to `CONSOLE_OPERATOR_ARNS`, then `./deploy/01-iam.sh --apply` |
| CloudShell session ended mid-deploy | Run the same command again |
| Default EBS encryption uses a customer managed key | Set `EBS_KMS_KEY_ALIAS` to its alias and redeploy |
