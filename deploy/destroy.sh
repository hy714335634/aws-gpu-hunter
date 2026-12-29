#!/usr/bin/env bash
# 拆除平台。默认只列出要删什么，加 --apply 才删。可重复执行，删过的跳过。
# 只删本平台建的资源（带 app=gpu-hunter 标签或固定名称）。
# 默认不碰：堡垒机、VPC peering、您自己建的 SNS 主题和密钥对。有平台实例在运行时拒绝拆除。
# NAT 网关、弹性 IP、公有子网和互联网网关按小时计费或对外暴露，即使因为 peering 保留网络也会删。
. "$(dirname "$0")/lib.sh"
usage() {
  cat <<'EOF'
用法: ./destroy.sh [--apply] [--region 区域]... [选项]
  不带 --region 拆整个平台；带 --region 只拆这几个区域（控制面保留）
  --terminate-instances  连同平台实例一起终止（执行前要输入台数确认）
  --delete-peering       平台 VPC 上的 peering 一起删掉（默认保留那个区域的网络）
  --keep-data            保留状态表（任务、节点、操作记录）
EOF
}
TERMINATE=0; DROP_PEERING=0; KEEP_DATA=0; rest=()
while [ $# -gt 0 ]; do
  case "$1" in
    --terminate-instances) TERMINATE=1 ;;
    --delete-peering) DROP_PEERING=1 ;;
    --keep-data) KEEP_DATA=1 ;;
    *) rest+=("$1") ;;
  esac
  shift
done
parse_args ${rest[@]+"${rest[@]}"}; load_config; check_account
REGIONS=""   # 拆除按现有资源清点，不受配置里 REGIONS 的限制

R=$CONTROL_REGION
A=$ACCOUNT_ID
FULL=1; [ -z "$ONLY_REGIONS" ] || FULL=0
WORK=$(mktemp -d); trap 'rm -rf "$WORK"' EXIT

run() { # run 说明 命令...
  local what="$1"; shift
  if [ "$APPLY" -ne 1 ]; then plan "$what"; return 0; fi
  "$@" >/dev/null
  did "$what"
}
ids() { # 查询结果按行给出，去掉空行和 None。查询失败要让脚本停下，不能当成“没有”
  local out
  out=$("$@" --output text) || return 1
  printf '%s\n' "$out" | tr '\t' '\n' | grep -v -e '^$' -e '^None$' || true
}

inventory() {
  local r="$1"
  aws ec2 describe-instances --region "$r" --filters "Name=tag:app,Values=$APP" "Name=instance-state-name,Values=pending,running,stopping,stopped" \
    --query 'Reservations[].Instances[].[InstanceId,InstanceType,State.Name]' --output text >"$WORK/$r.instances"
  ids aws ec2 describe-capacity-reservations --region "$r" --filters "Name=tag:app,Values=$APP" "Name=state,Values=active,pending" \
    --query 'CapacityReservations[].CapacityReservationId' >"$WORK/$r.reservations"
}

delete_lambda() { # 区域 函数名
  quiet_exists aws lambda get-function --region "$1" --function-name "$2" || return 0
  [ "$(first aws lambda get-function --region "$1" --function-name "$2" --query Tags.app --output text)" = "$APP" ] \
    || { log "  Lambda $2 没有 app=$APP 标签，保留"; return 0; }
  run "删 Lambda $2" aws lambda delete-function --region "$1" --function-name "$2"
}
delete_log_group() { # 区域 名称
  local found
  found=$(first aws logs describe-log-groups --region "$1" --log-group-name-prefix "$2" --query "logGroups[?logGroupName=='$2'].logGroupName | [0]" --output text)
  [ -z "$found" ] || run "删日志组 $2" aws logs delete-log-group --region "$1" --log-group-name "$2"
}

delete_rtb() { # 区域 路由表 说明：先解除子网关联再删
  local r="$1" rtb="$2" x
  for x in $(ids aws ec2 describe-route-tables --region "$r" --route-table-ids "$rtb" --query 'RouteTables[0].Associations[?!Main].RouteTableAssociationId'); do
    run "解除路由表关联 $x" aws ec2 disassociate-route-table --region "$r" --association-id "$x"
  done
  run "删$3 $rtb" retry aws ec2 delete-route-table --region "$r" --route-table-id "$rtb"
}

destroy_nat() { # 区域 VPC
  local r="$1" vpc="$2" x nats left rtb dest block assoc
  rtb=$(first aws ec2 describe-route-tables --region "$r" --filters "Name=vpc-id,Values=$vpc" "Name=tag:Name,Values=gpu-hunter" --query 'RouteTables[0].RouteTableId' --output text)
  nats=$(ids aws ec2 describe-nat-gateways --region "$r" --filter "Name=vpc-id,Values=$vpc" "Name=tag:app,Values=$APP" \
    --query "NatGateways[?State!='deleted' && State!='deleting'].NatGatewayId")
  for x in $nats; do
    if [ -n "$rtb" ]; then # 网络保留时，指向已删 NAT 的默认路由会变成黑洞
      dest=$(first aws ec2 describe-route-tables --region "$r" --route-table-ids "$rtb" --query "RouteTables[0].Routes[?NatGatewayId=='$x'].DestinationCidrBlock | [0]" --output text)
      [ -z "$dest" ] || run "删指向 $x 的路由" aws ec2 delete-route --region "$r" --route-table-id "$rtb" --destination-cidr-block "$dest"
    fi
    run "删 NAT 网关 $x" aws ec2 delete-nat-gateway --region "$r" --nat-gateway-id "$x"
  done
  if [ "$APPLY" -eq 1 ]; then
    left=$(ids aws ec2 describe-nat-gateways --region "$r" --filter "Name=vpc-id,Values=$vpc" "Name=tag:app,Values=$APP" --query "NatGateways[?State!='deleted'].NatGatewayId")
    # shellcheck disable=SC2086
    [ -z "$left" ] || aws ec2 wait nat-gateway-deleted --region "$r" --nat-gateway-ids $left
  fi
  for x in $(ids aws ec2 describe-subnets --region "$r" --filters "Name=vpc-id,Values=$vpc" "Name=tag:gpu-hunter:tier,Values=public" --query 'Subnets[].SubnetId'); do
    block=$(first aws ec2 describe-subnets --region "$r" --subnet-ids "$x" --query 'Subnets[0].CidrBlock' --output text)
    run "删公有子网 $x" retry aws ec2 delete-subnet --region "$r" --subnet-id "$x"
    assoc=$(first aws ec2 describe-vpcs --region "$r" --vpc-ids "$vpc" --query "Vpcs[0].CidrBlockAssociationSet[?CidrBlock=='$block' && CidrBlockState.State=='associated'].AssociationId | [0]" --output text)
    [ -z "$assoc" ] || run "从 VPC 移除网段 $block" aws ec2 disassociate-vpc-cidr-block --region "$r" --association-id "$assoc"
  done
  for x in $(ids aws ec2 describe-route-tables --region "$r" --filters "Name=vpc-id,Values=$vpc" "Name=tag:Name,Values=gpu-hunter-public" --query 'RouteTables[].RouteTableId'); do
    delete_rtb "$r" "$x" 公有路由表
  done
  for x in $(ids aws ec2 describe-internet-gateways --region "$r" --filters "Name=attachment.vpc-id,Values=$vpc" "Name=tag:app,Values=$APP" --query 'InternetGateways[].InternetGatewayId'); do
    run "卸下互联网网关 $x" retry aws ec2 detach-internet-gateway --region "$r" --internet-gateway-id "$x" --vpc-id "$vpc"
    run "删互联网网关 $x" aws ec2 delete-internet-gateway --region "$r" --internet-gateway-id "$x"
  done
}

destroy_network() { # 区域
  local r="$1" vpc vpcs peerings x list
  vpcs=$(ids aws ec2 describe-vpcs --region "$r" --filters "Name=tag:app,Values=$APP" --query 'Vpcs[].VpcId')
  for vpc in $vpcs; do
    destroy_nat "$r" "$vpc"
    peerings=$(ids aws ec2 describe-vpc-peering-connections --region "$r" \
      --filters "Name=status-code,Values=initiating-request,pending-acceptance,provisioning,active" \
      --query "VpcPeeringConnections[?RequesterVpcInfo.VpcId=='$vpc' || AccepterVpcInfo.VpcId=='$vpc'].VpcPeeringConnectionId" | tr '\n' ' ')
    if [ -n "${peerings// /}" ] && [ "$DROP_PEERING" != 1 ]; then
      log "  保留网络 ${vpc}：上面有 peering ${peerings}（删掉后重跑，或加 --delete-peering）"
      echo "$r: VPC $vpc 和它的子网、安全组（peering ${peerings}）" >>"$WORK/kept"
      continue
    fi
    for x in $peerings; do run "删 peering $x" aws ec2 delete-vpc-peering-connection --region "$r" --vpc-peering-connection-id "$x"; done
    list=$(ids aws ec2 describe-vpc-endpoints --region "$r" --filters "Name=vpc-id,Values=$vpc" "Name=tag:app,Values=$APP" --query "VpcEndpoints[?State!='deleted'].VpcEndpointId")
    for x in $list; do
      run "删端点 $x" aws ec2 delete-vpc-endpoints --region "$r" --vpc-endpoint-ids "$x"
    done
    list=$(ids aws ec2 describe-security-groups --region "$r" --filters "Name=vpc-id,Values=$vpc" "Name=tag:app,Values=$APP" --query 'SecurityGroups[].GroupId')
    for x in $list; do
      # 实例刚终止时网卡还没释放，多试几次
      run "删安全组 $x" retry aws ec2 delete-security-group --region "$r" --group-id "$x"
    done
    list=$(ids aws ec2 describe-subnets --region "$r" --filters "Name=vpc-id,Values=$vpc" "Name=tag:app,Values=$APP" --query 'Subnets[].SubnetId')
    for x in $list; do
      run "删子网 $x" retry aws ec2 delete-subnet --region "$r" --subnet-id "$x"
    done
    list=$(ids aws ec2 describe-route-tables --region "$r" --filters "Name=vpc-id,Values=$vpc" "Name=tag:app,Values=$APP" --query 'RouteTables[].RouteTableId')
    for x in $list; do
      delete_rtb "$r" "$x" 路由表
    done
    run "删 VPC $vpc" aws ec2 delete-vpc --region "$r" --vpc-id "$vpc"
  done
  # 弹性 IP 不挂在 VPC 上，按区域释放；刚删完 NAT 时解绑要等一下
  for x in $(ids aws ec2 describe-addresses --region "$r" --filters "Name=tag:app,Values=$APP" --query 'Addresses[].AllocationId'); do
    run "释放弹性 IP $x" retry aws ec2 release-address --region "$r" --allocation-id "$x"
  done
}

destroy_region() {
  local r="$1" machine x list
  machine="arn:aws:states:$r:$A:stateMachine:gpu-hunter-loop"
  if quiet_exists aws stepfunctions describe-state-machine --region "$r" --state-machine-arn "$machine"; then
    list=$(ids aws stepfunctions list-executions --region "$r" --state-machine-arn "$machine" --status-filter RUNNING --query 'executions[].executionArn')
    for x in $list; do
      run "停止执行 ${x##*:}" aws stepfunctions stop-execution --region "$r" --execution-arn "$x"
    done
    run "删状态机 gpu-hunter-loop" aws stepfunctions delete-state-machine --region "$r" --state-machine-arn "$machine"
  fi
  delete_lambda "$r" gpu-hunter-worker
  delete_log_group "$r" /aws/lambda/gpu-hunter-worker

  x=$(awk '{print $1}' "$WORK/$r.instances" | tr '\n' ' ')
  if [ -n "${x// /}" ] && [ "$TERMINATE" = 1 ]; then
    # shellcheck disable=SC2086
    run "终止实例 $x" aws ec2 terminate-instances --region "$r" --instance-ids $x
    # shellcheck disable=SC2086
    [ "$APPLY" -ne 1 ] || aws ec2 wait instance-terminated --region "$r" --instance-ids $x
  fi
  for x in $(cat "$WORK/$r.reservations"); do
    run "取消容量预留 $x" aws ec2 cancel-capacity-reservation --region "$r" --capacity-reservation-id "$x"
  done
  list=$(ids aws ec2 describe-launch-templates --region "$r" --filters "Name=tag:app,Values=$APP" --query 'LaunchTemplates[].LaunchTemplateId')
  for x in $list; do
    run "删启动模板 $x" aws ec2 delete-launch-template --region "$r" --launch-template-id "$x"
  done
  list=$(ids aws ec2 describe-key-pairs --region "$r" --filters "Name=tag:app,Values=$APP" --query 'KeyPairs[].KeyName')
  for x in $list; do
    run "删密钥对 $x" aws ec2 delete-key-pair --region "$r" --key-name "$x"
  done
  destroy_network "$r"
  if [ "$FULL" = 0 ] && quiet_exists aws dynamodb describe-table --region $R --table-name $TABLE_NAME; then
    for x in "REGION#$r CONFIG" "LIVE#$r STATUS"; do
      run "从状态表移除 ${x% *}" aws dynamodb delete-item --region $R --table-name $TABLE_NAME \
        --key "$(jq -nc --arg p "${x% *}" --arg s "${x#* }" '{pk:{S:$p},sk:{S:$s}}')"
    done
  fi
}

stop_control() { # 先停止会启动区域轮询和预留的入口
  local x list
  if quiet_exists aws scheduler get-schedule --region $R --name gpu-hunter-watchdog; then
    run "删定时任务 gpu-hunter-watchdog" aws scheduler delete-schedule --region $R --name gpu-hunter-watchdog
  fi
  list=$(ids aws lambda list-event-source-mappings --region $R --function-name gpu-hunter-controller --query 'EventSourceMappings[].UUID' 2>/dev/null)
  for x in $list; do
    run "删流触发器 $x" aws lambda delete-event-source-mapping --region $R --uuid "$x"
  done
}

delete_role() {
  local name="$1" p list
  quiet_exists aws iam get-role --role-name "$name" || return 0
  [ "$(first aws iam list-role-tags --role-name "$name" --query "Tags[?Key=='app'].Value | [0]" --output text)" = "$APP" ] \
    || { log "  角色 $name 没有 app=$APP 标签，保留"; return 0; }
  if [ "$APPLY" -ne 1 ]; then plan "删角色 $name"; return 0; fi
  list=$(ids aws iam list-role-policies --role-name "$name" --query 'PolicyNames[]')
  for p in $list; do aws iam delete-role-policy --role-name "$name" --policy-name "$p"; done
  list=$(ids aws iam list-attached-role-policies --role-name "$name" --query 'AttachedPolicies[].PolicyArn')
  for p in $list; do aws iam detach-role-policy --role-name "$name" --policy-arn "$p"; done
  aws iam delete-role --role-name "$name"
  did "角色 $name"
}

uninstall_console() { # 配置里写了控制台实例时：停服务、摘掉实例配置文件
  local i="${CONSOLE_INSTANCE_ID:-}" region="${CONSOLE_REGION:-$CONTROL_REGION}" assoc
  [ -n "$i" ] || return 0
  assoc=$(first aws ec2 describe-iam-instance-profile-associations --region "$region" --filters "Name=instance-id,Values=$i" \
    --query "IamInstanceProfileAssociations[?ends_with(IamInstanceProfile.Arn, '/gpu-hunter-console')].AssociationId | [0]" --output text)
  [ -n "$assoc" ] || return 0
  if [ "$(first aws ssm describe-instance-information --region "$region" --filters "Key=InstanceIds,Values=$i" --query 'InstanceInformationList[0].PingStatus' --output text)" = Online ]; then
    run "经 SSM 停止 $i 上的控制台服务" aws ssm send-command --region "$region" --instance-ids "$i" --document-name AWS-RunShellScript \
      --parameters '{"commands":["systemctl disable --now gpu-hunter-console || true","rm -rf /opt/gpu-hunter /etc/gpu-hunter.env /etc/systemd/system/gpu-hunter-console.service","systemctl daemon-reload"]}'
  else
    log "  $i 不在 SSM 里，控制台服务要手工停：sudo systemctl disable --now gpu-hunter-console"
  fi
  [ "$APPLY" -ne 1 ] || sleep 5
  run "从 $i 摘掉实例配置文件 gpu-hunter-console" aws ec2 disassociate-iam-instance-profile --region "$region" --association-id "$assoc"
}

destroy_control() {
  local x bucket region backup list
  delete_lambda $R gpu-hunter-controller
  delete_log_group $R /aws/lambda/gpu-hunter-controller
  if quiet_exists aws sns get-topic-attributes --region $R --topic-arn "arn:aws:sns:$R:$A:gpu-hunter-notify"; then
    if [ "$(first aws sns list-tags-for-resource --region $R --resource-arn "arn:aws:sns:$R:$A:gpu-hunter-notify" --query "Tags[?Key=='app'].Value | [0]" --output text)" = "$APP" ]; then
      run "删 SNS 主题 gpu-hunter-notify" aws sns delete-topic --region $R --topic-arn "arn:aws:sns:$R:$A:gpu-hunter-notify"
    else log "  主题 gpu-hunter-notify 没有 app 标签，保留"; fi
  fi
  uninstall_console
  for x in /gpu-hunter/api-token /gpu-hunter/webhook-url; do
    quiet_exists aws ssm get-parameter --region $R --name "$x" && run "删参数 $x" aws ssm delete-parameter --region $R --name "$x"
  done
  list=$(ids aws s3api list-buckets --query "Buckets[?starts_with(Name, 'gpu-hunter-artifacts-$A-')].Name")
  for bucket in $list; do
    region=${bucket#gpu-hunter-artifacts-$A-}
    run "删安装包桶 $bucket" aws s3 rb "s3://$bucket" --force --region "$region"
  done
  if quiet_exists aws iam get-instance-profile --instance-profile-name gpu-hunter-console; then
    if [ "$APPLY" -eq 1 ]; then
      aws iam remove-role-from-instance-profile --instance-profile-name gpu-hunter-console --role-name gpu-hunter-console-role 2>/dev/null || true
    fi
    run "删实例配置文件 gpu-hunter-console" aws iam delete-instance-profile --instance-profile-name gpu-hunter-console
  fi
  for x in gpu-hunter-console-role gpu-hunter-operator-role gpu-hunter-controller-role gpu-hunter-scheduler-role \
    gpu-hunter-worker-role gpu-hunter-sfn-role gpu-hunter-control gpu-hunter-console-control; do
    delete_role "$x"
  done
  if quiet_exists aws dynamodb describe-table --region $R --table-name $TABLE_NAME; then
    if [ "$KEEP_DATA" = 1 ]; then
      echo "状态表 ${TABLE_NAME}（--keep-data）" >>"$WORK/kept"
    else
      backup="$DEPLOY_DIR/out/backup-$(date +%Y%m%d-%H%M%S).json"
      if [ "$APPLY" -ne 1 ]; then plan "备份状态表到 deploy/out/ 后删除"; return 0; fi
      mkdir -p "$DEPLOY_DIR/out"
      aws dynamodb scan --region $R --table-name $TABLE_NAME --output json >"$backup"
      did "状态表备份 $backup"
      aws dynamodb update-table --region $R --table-name $TABLE_NAME --no-deletion-protection-enabled >/dev/null
      retry aws dynamodb delete-table --region $R --table-name $TABLE_NAME >/dev/null
      aws dynamodb wait table-not-exists --region $R --table-name $TABLE_NAME
      did "删状态表 $TABLE_NAME"
    fi
  fi
}

resolve_regions
log "盘点各区域的平台实例和容量预留…"
for_each_region inventory
INSTANCES=$(for r in $TARGET_REGIONS; do awk -v r="$r" 'NF{print "  " r "  " $0}' "$WORK/$r.instances"; done)
RESERVED=$(for r in $TARGET_REGIONS; do awk -v r="$r" 'NF{print "  " r "  " $1}' "$WORK/$r.reservations"; done)
[ -z "$RESERVED" ] || { log "会取消的容量预留:"; log "$RESERVED"; }
if [ -n "$INSTANCES" ]; then
  COUNT=$(printf '%s\n' "$INSTANCES" | grep -c .)
  log "平台实例 $COUNT 台:"; log "$INSTANCES"
  if [ "$TERMINATE" != 1 ]; then
    [ "$APPLY" -ne 1 ] || die "还有 $COUNT 台实例，什么都没动。先在控制台释放，或确认不要了再加 --terminate-instances"
    log "  加 --apply 时会拒绝执行：先释放实例，或加 --terminate-instances"
  elif [ "$APPLY" -eq 1 ]; then
    printf '输入 %s 确认终止这 %s 台实例（数据不可恢复）: ' "$COUNT" "$COUNT" >&2
    answer=""; read -r answer || true
    [ "$answer" = "$COUNT" ] || die "没有确认，什么都没动"
  fi
fi

if [ "$FULL" = 1 ]; then log "== 停止调度入口"; stop_control; fi
for_each_region destroy_region
if [ "$FULL" = 1 ]; then log "== 控制面（${R}）和 IAM"; destroy_control; fi

if [ -s "$WORK/kept" ]; then
  log ""; log "保留未删:"; sed 's/^/  /' "$WORK/kept" >&2
fi
if [ "$APPLY" -eq 1 ]; then log "拆除完成。"; else log "演练结束。确认后加 --apply。"; fi
