#!/usr/bin/env bash
# 一次做完全部部署（在资源账号的 CloudShell 里用这个）。默认演练，加 --apply 才修改。
# 可重复执行：建过的跳过，Lambda 和状态机更新成当前代码。中途断了直接重跑。
. "$(dirname "$0")/lib.sh"
usage() { echo "用法: ./deploy.sh [--apply] [--region 区域]... [--config 文件]"; }
ARGS=("$@")
parse_args "$@"; load_config; check_files; check_account
resolve_deployment deploy
# 各步骤沿用这里定下的部署 ID（演练时新部署用占位 ID）
GPU_HUNTER_DEPLOYMENT=$(deployment_label); export GPU_HUNTER_DEPLOYMENT
command -v zip >/dev/null || die "需要 zip"
command -v openssl >/dev/null || die "需要 openssl"
# 个别区域失败（例如 VPC 配额满了）不挡住其他区域
FAILED_FILE=$(mktemp); export FAILED_FILE; trap 'rm -f "$FAILED_FILE"' EXIT

for step in 01-iam 02-control 03-network 04-compute 05-seed; do
  log ""; log "===== $step ====="
  bash "$DEPLOY_DIR/$step.sh" ${ARGS[@]+"${ARGS[@]}"}
done
if [ -n "${CONSOLE_INSTANCE_ID:-}" ]; then
  log ""; log "===== 06-console ====="
  console=(--config "$CONFIG_FILE")
  [ "$APPLY" -ne 1 ] || console+=(--apply)
  bash "$DEPLOY_DIR/06-console.sh" "${console[@]}"
fi

log ""
if [ -s "$FAILED_FILE" ]; then
  log "这些区域没有部署成功，原因见上面对应区域的输出；处理后重跑 ./deploy.sh 即可:"
  log "  $(tr '\n' ' ' <"$FAILED_FILE")"
  log "  VpcLimitExceeded 表示该区域 VPC 数量到上限（默认 5），删掉不用的 VPC 或申请提高配额。"
  [ "$APPLY" -ne 1 ] || log ""
fi
if [ "$APPLY" -ne 1 ]; then
  log "演练结束。确认后加 --apply。"
  exit 0
fi
if [ -s "$FAILED_FILE" ]; then log "其余区域部署完成。接下来："; else log "部署完成。接下来："; fi
log "  部署 ID: $(deployment_label)（配置文件里的 DEPLOYMENT_ID；拆除和本机控制台都用它）"
log "  1. 配堡垒机到各区域 VPC 的 peering 和双向路由（网络表见 deploy/out/network-$ACCOUNT_ID${DEPLOYMENT_ID:+-$DEPLOYMENT_ID}.tsv）"
[ -n "$(bastion_cidrs)" ] || log "  2. 在 config.env 填 BASTION_CIDR，重跑 ./deploy.sh --apply 放行 SSH"
[ "$NAT_GATEWAY" != yes ] || log "  · NAT 的出口 IP 在网络表的 nat_public_ip 列；NAT 网关按小时计费"
[ -n "${CONSOLE_OPERATOR_ARNS:-}" ] || log "  · 本机运行控制台前，把您的 IAM 角色写进 CONSOLE_OPERATOR_ARNS 后重跑 ./01-iam.sh --apply"
log "  · 配额: ../prepare-regions.sh request-quota --account $ACCOUNT_ID --apply"
[ -n "${CONSOLE_INSTANCE_ID:-}" ] || log "  · 控制台: ./06-console.sh --instance-id <本账号 EC2> --apply，或在本机 ./run-local.sh --profile <本账号>"
if [ -s "$FAILED_FILE" ]; then log "上面列出的区域还要处理。"; exit 1; fi
