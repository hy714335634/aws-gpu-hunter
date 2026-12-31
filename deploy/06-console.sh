#!/usr/bin/env bash
# 第 6 步：把控制台装到一台 EC2 上（Amazon Linux 2023），注册 systemd 服务，可重复执行。
# 这台实例要能访问公网 AWS 接口（NAT 或公网 IP）：它要调用各区域的 EC2、配额和定价接口。
# 两种装法：
#   本账号的实例（CloudShell 里用这个，走 SSM，不需要 SSH）：./06-console.sh --instance-id i-xxx --apply
#   能 SSH 到的实例：./06-console.sh --host ec2-user@<IP> [--jump ec2-user@<堡垒机>] [--instance-id i-xxx] --apply
. "$(dirname "$0")/lib.sh"
usage() {
  echo "用法: ./06-console.sh (--instance-id i-xxx | --host ec2-user@<IP>) [--console-region 区域]"
  echo "                     [--jump ec2-user@<堡垒机>] [--identity 私钥] [--ssh-config 文件] [--config 文件] [--apply]"
}
HOST=""; JUMP=""; IDENTITY=""; SSH_CONFIG=""; INSTANCE_ID=""; CREGION=""; rest=()
while [ $# -gt 0 ]; do
  case "$1" in
    --host|--jump|--identity|--ssh-config|--instance-id|--console-region)
      [ $# -ge 2 ] || die "$1 缺少值"
      case "$1" in
        --host) HOST="$2" ;; --jump) JUMP="$2" ;; --identity) IDENTITY="$2" ;;
        --ssh-config) SSH_CONFIG="$2" ;; --instance-id) INSTANCE_ID="$2" ;; --console-region) CREGION="$2" ;;
      esac
      shift 2 ;;
    *) rest+=("$1"); shift ;;
  esac
done
parse_args ${rest[@]+"${rest[@]}"}; load_config; check_account; resolve_deployment deploy
INSTANCE_ID="${INSTANCE_ID:-${CONSOLE_INSTANCE_ID:-}}"
CREGION="${CREGION:-${CONSOLE_REGION:-$CONTROL_REGION}}"
[ -n "$HOST" ] || [ -n "$INSTANCE_ID" ] || die "给 --instance-id（走 SSM）或 --host（走 SSH）"

R=$CONTROL_REGION
A=$ACCOUNT_ID

bind_profile() { # 给控制台实例挂本部署的实例配置文件
  local current
  current=$(first aws ec2 describe-iam-instance-profile-associations --region "$CREGION" \
    --filters "Name=instance-id,Values=$INSTANCE_ID" "Name=state,Values=associating,associated" \
    --query 'IamInstanceProfileAssociations[0].IamInstanceProfile.Arn' --output text)
  case "$current" in
    */"$PREFIX-console") skip "实例 $INSTANCE_ID 已绑定 $PREFIX-console" ;;
    "")
      if [ "$APPLY" -eq 1 ]; then
        retry aws ec2 associate-iam-instance-profile --region "$CREGION" --instance-id "$INSTANCE_ID" \
          --iam-instance-profile Name="$PREFIX-console" >/dev/null
        did "绑定实例配置文件到 ${INSTANCE_ID}"
        sleep 10
      else plan "给 ${INSTANCE_ID} 绑定实例配置文件 $PREFIX-console"; fi ;;
    # 实例已经有别的角色时不替换，避免影响上面的其他程序
    *) die "${INSTANCE_ID} 已绑定 ${current}。控制台要用本平台的实例角色，先解除原角色，或换一台实例" ;;
  esac
}

stage_files() { # 目标目录
  mkdir -p "$1/web"
  cp "$ROOT_DIR"/src/console/*.py "$ROOT_DIR"/src/common/*.py "$ROOT_DIR"/src/common/gpu_probe.sh "$DEPLOY_DIR/console-install.sh" "$1/"
  cp "$ROOT_DIR"/web/index.html "$ROOT_DIR"/web/app.js "$ROOT_DIR"/web/app.css "$1/web/"
  cat >"$1/gpu-hunter.env" <<EOF
GPU_HUNTER_MODE=cloud
TABLE_NAME=$TABLE_NAME
TABLE_REGION=$CONTROL_REGION
AWS_DEFAULT_REGION=$CONTROL_REGION
DEPLOYMENT_ID=$DEPLOYMENT_ID
CONTROL_ROLE_ARN=arn:aws:iam::$A:role/$PREFIX-console-control
TOKEN_PARAM=/$PREFIX/api-token
GPU_HUNTER_BIND=${CONSOLE_BIND:-127.0.0.1}
GPU_HUNTER_PORT=${CONSOLE_PORT:-8080}
EOF
}

install_over_ssm() {
  local i ping bucket key url cmd status out policy="arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
  if [ "$APPLY" -ne 1 ]; then
    plan "给控制台角色挂 AmazonSSMManagedInstanceCore，经 S3 把代码送到 ${INSTANCE_ID}，用 SSM 安装并启动（监听 ${CONSOLE_BIND:-127.0.0.1}:${CONSOLE_PORT:-8080}）"
    return 0
  fi
  aws iam attach-role-policy --role-name "$PREFIX-console-role" --policy-arn "$policy"
  log "  等 SSM 代理上线"
  for i in $(seq 1 18); do
    ping=$(first aws ssm describe-instance-information --region "$CREGION" --filters "Key=InstanceIds,Values=$INSTANCE_ID" --query 'InstanceInformationList[0].PingStatus' --output text)
    [ "$ping" = "Online" ] && break
    sleep 10
  done
  # 实例角色是启动以后才挂上的话，代理要很久才会重试（实测超过 10 分钟），重启一次马上上线
  [ "${ping:-}" = "Online" ] || die "SSM 里还看不到 ${INSTANCE_ID}。重启一次实例再重跑本脚本:
  aws ec2 reboot-instances --region $CREGION --instance-ids $INSTANCE_ID
仍然看不到，检查它能否访问公网、是否装了 SSM 代理（Amazon Linux 2023 自带）"

  bucket="$PREFIX-artifacts-$A-$CREGION"
  if quiet_exists aws s3api head-bucket --bucket "$bucket" --region "$CREGION"; then
    owned aws s3api get-bucket-tagging --bucket "$bucket" --region "$CREGION" || not_ours "S3 桶 $bucket"
  else
    if [ "$CREGION" = "us-east-1" ]; then aws s3api create-bucket --bucket "$bucket" --region "$CREGION" >/dev/null
    else aws s3api create-bucket --bucket "$bucket" --region "$CREGION" --create-bucket-configuration "LocationConstraint=$CREGION" >/dev/null; fi
    # 先打标签：后面任何一步失败，重跑和拆除都认得这个桶
    aws s3api put-bucket-tagging --bucket "$bucket" --region "$CREGION" --tagging "$(tag_list | jq -c '{TagSet:.}')"
    aws s3api put-public-access-block --bucket "$bucket" --region "$CREGION" \
      --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
    did "存放安装包的桶 $bucket"
  fi
  aws s3api put-bucket-policy --bucket "$bucket" --region "$CREGION" --policy "$(jq -nc --arg b "arn:aws:s3:::$bucket" \
    '{Version:"2012-10-17",Statement:[{Sid:"TlsOnly",Effect:"Deny",Principal:"*",Action:"s3:*",Resource:[$b,($b+"/*")],Condition:{Bool:{"aws:SecureTransport":"false"}}}]}')"
  stage_files "$STAGE/bundle"
  COPYFILE_DISABLE=1 tar --no-xattrs -czf "$STAGE/console.tar.gz" -C "$STAGE/bundle" .
  key="console/$(date +%Y%m%d%H%M%S).tar.gz"
  aws s3 cp "$STAGE/console.tar.gz" "s3://$bucket/$key" --region "$CREGION" --only-show-errors
  url=$(aws s3 presign "s3://$bucket/$key" --region "$CREGION" --expires-in 900)
  cmd=$(jq -nc --arg u "$url" '{commands:["set -e","d=$(mktemp -d)","curl -fsSL \"\($u)\" | tar xzf - -C \"$d\"","bash \"$d/console-install.sh\" \"$d/gpu-hunter.env\"","rm -rf \"$d\""]}')
  out=$(aws ssm send-command --region "$CREGION" --instance-ids "$INSTANCE_ID" --document-name AWS-RunShellScript \
    --comment "gpu-hunter console install" --parameters "$cmd" --query Command.CommandId --output text)
  status=Pending
  for _ in $(seq 1 60); do
    sleep 5
    status=$(aws ssm get-command-invocation --region "$CREGION" --command-id "$out" --instance-id "$INSTANCE_ID" --query Status --output text 2>/dev/null || echo Pending)
    case "$status" in Success|Failed|Cancelled|TimedOut) break ;; esac
  done
  aws s3 rm "s3://$bucket/$key" --region "$CREGION" --only-show-errors
  aws ssm get-command-invocation --region "$CREGION" --command-id "$out" --instance-id "$INSTANCE_ID" \
    --query '[StandardOutputContent,StandardErrorContent]' --output text >&2 || true
  [ "$status" = "Success" ] || die "安装没有成功（SSM 状态 ${status}）"
  did "控制台已装到 ${INSTANCE_ID}"
}

STAGE=$(mktemp -d); trap 'rm -rf "$STAGE"' EXIT
[ -z "$INSTANCE_ID" ] || bind_profile
if [ -z "$HOST" ]; then
  install_over_ssm
else
  ssh_args=()
  [ -z "$SSH_CONFIG" ] || ssh_args+=(-F "$SSH_CONFIG")
  [ -z "$JUMP" ] || ssh_args+=(-J "$JUMP")
  [ -z "$IDENTITY" ] || ssh_args+=(-i "$IDENTITY")
  if [ "$APPLY" -ne 1 ]; then plan "把控制台代码复制到 ${HOST} 并启动服务（监听 ${CONSOLE_BIND:-127.0.0.1}:${CONSOLE_PORT:-8080}）"; exit 0; fi
  stage_files "$STAGE"
  did "复制到 ${HOST} 并安装"
  COPYFILE_DISABLE=1 tar --no-xattrs -czf - -C "$STAGE" . | ssh ${ssh_args[@]+"${ssh_args[@]}"} "$HOST" \
    'set -e; d=$(mktemp -d); tar xzf - -C "$d"; sudo bash "$d/console-install.sh" "$d/gpu-hunter.env"; rm -rf "$d"'
fi
[ "$APPLY" -eq 1 ] || exit 0

log ""
PORT="${CONSOLE_PORT:-8080}"
if [ "${CONSOLE_BIND:-127.0.0.1}" = "127.0.0.1" ]; then
  if [ -z "$HOST" ]; then
    log "访问方式（本机装了 AWS CLI 和 Session Manager 插件）:"
    log "  aws ssm start-session --region $CREGION --target $INSTANCE_ID --document-name AWS-StartPortForwardingSession --parameters '{\"portNumber\":[\"$PORT\"],\"localPortNumber\":[\"$PORT\"]}'"
    log "  然后打开 http://127.0.0.1:$PORT/"
  else
    log "访问方式: ssh ${JUMP:+-J $JUMP }-L $PORT:127.0.0.1:$PORT $HOST ，然后打开 http://127.0.0.1:$PORT/"
  fi
else
  log "访问方式: http://<这台实例的私网 IP>:$PORT/（安全组只放行内网来源）"
fi
log "访问令牌:"
log "  aws ssm get-parameter --region $R --name /$PREFIX/api-token --with-decryption --query Parameter.Value --output text"
