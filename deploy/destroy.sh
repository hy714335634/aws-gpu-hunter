#!/usr/bin/env bash
# 拆除平台。默认只列出要删什么，加 --apply 才删。可重复执行，删过的跳过。
# 只删本部署建的资源：名字带部署 ID，删之前核对 app 和 gpu-hunter:deployment 标签，对不上的保留。
# 配置文件和现有部署对不上（账号、控制面区域、部署 ID、网段）时停下来。
# 平台 VPC 里有别人放进去的资源时什么都不动，列出来；加 -f 才一起删。
# 默认不碰：堡垒机、VPC peering、您自己建的 SNS 主题和密钥对。有平台实例在运行时拒绝拆除。
# NAT 网关、弹性 IP、公有子网和互联网网关按小时计费或对外暴露，即使因为 peering 保留网络也会删。
. "$(dirname "$0")/lib.sh"
usage() {
  cat <<'EOF'
用法: ./destroy.sh [--apply] [--config 文件] [--region 区域]... [选项]
  不带 --region 拆整套部署；带 --region 只拆这几个区域（控制面保留）
  --terminate-instances  连同平台实例一起终止
  -f, --force            平台 VPC 里阻止删除的其他资源（别人开的实例、网卡、端点、负载均衡、网关、子网、
                         安全组等）一起删，peering 也删。数据库、缓存这类服务的资源不删，要先在对应服务里处理
  --delete-peering       平台 VPC 上的 peering 一起删掉（默认保留那个区域的网络）
  --keep-data            保留状态表（任务、节点、操作记录）
--apply 时要输入部署 ID 确认；要终止实例时再输入台数确认。
EOF
}
TERMINATE=0; DROP_PEERING=0; KEEP_DATA=0; FORCE=0; rest=()
while [ $# -gt 0 ]; do
  case "$1" in
    --terminate-instances) TERMINATE=1 ;;
    -f|--force) FORCE=1; DROP_PEERING=1 ;;
    --delete-peering) DROP_PEERING=1 ;;
    --keep-data) KEEP_DATA=1 ;;
    *) rest+=("$1") ;;
  esac
  shift
done
TEARDOWN=1
parse_args ${rest[@]+"${rest[@]}"}; load_config; check_account
log "配置文件: ${CONFIG_FILE}"
resolve_deployment destroy
REGIONS=""   # 拆除按现有资源清点，不受配置里 REGIONS 的限制

R=$CONTROL_REGION
A=$ACCOUNT_ID
FULL=1; [ -z "$ONLY_REGIONS" ] || FULL=0
WORK=$(mktemp -d); trap 'rm -rf "$WORK"' EXIT
log "账号 ${A}，部署 $(deployment_label)（资源名前缀 ${PREFIX}），控制面区域 ${R}"

run() { # run 说明 命令...
  local what="$1"; shift
  if [ "$APPLY" -ne 1 ]; then plan "$what"; return 0; fi
  "$@" >/dev/null || return 1
  did "$what"
}
ids() { # 查询结果按行给出，去掉空行和 None。查询失败要让脚本停下，不能当成“没有”
  local out
  out=$("$@" --output text) || return 1
  lines <<<"$out"
}
confirm() { # confirm 要输入的内容 提示
  local answer=""
  printf '%s' "$2" >&2; read -r answer || true
  [ "$answer" = "$1" ] || die "没有确认，什么都没动"
}

# ---------- 清点 ----------
# 平台 VPC 里不属于本部署的资源，每行: 类别 ID VPC 说明（制表符分隔）
foreign_in_vpc() { # 区域 VPC
  local r="$1" vpc="$2" prelude
  prelude='def tagmap: (.Tags // []) | map({(.Key): .Value}) | add // {};
    def mine: tagmap as $t | $t.app == $app and ($t[$key] // "") == $id;
    def rname: tagmap.Name // "";
    def line($kind; $item; $note): [$kind, $item, $vpc, ($note | gsub("[\t\n]"; " "))] | @tsv;'
  q() { aws "$@" --region "$r" --output json; }
  pick() { jq -r --arg app "$APP" --arg key "$DEPLOY_TAG" --arg id "$DEPLOYMENT_ID" --arg vpc "$vpc" "$prelude $1"; }
  q ec2 describe-instances --filters "Name=vpc-id,Values=$vpc" "Name=instance-state-name,Values=pending,running,stopping,stopped" |
    pick '.Reservations[].Instances[] | select(mine | not) | line("instance"; .InstanceId; "\(.InstanceType) \(.State.Name) \(rname)")'
  # 实例、NAT、端点、负载均衡、Transit Gateway 的网卡由各自那一类处理
  q ec2 describe-network-interfaces --filters "Name=vpc-id,Values=$vpc" | pick '.NetworkInterfaces[]
    | select((.InterfaceType // "interface") | IN("nat_gateway", "vpc_endpoint", "gateway_load_balancer_endpoint", "transit_gateway",
        "load_balancer", "network_load_balancer", "gateway_load_balancer") | not)
    | (.Description // "") as $d | select($d | startswith("ELB ") | not)
    | if $d | startswith("EFS mount target") then line("efs"; ($d | capture("(?<m>fsmt-[0-9a-f]+)").m); $d)
      elif .Attachment.InstanceId then select(.Attachment.DeleteOnTermination == false)
        | line("eni"; .NetworkInterfaceId; "实例 \(.Attachment.InstanceId) 终止后会留下的网卡")
      elif .Status == "available" and .RequesterManaged != true then line("eni"; .NetworkInterfaceId; "未挂载的网卡 \($d)")
      else line("managed"; .NetworkInterfaceId; "\(.InterfaceType // "") \($d)") end'
  q ec2 describe-nat-gateways --filter "Name=vpc-id,Values=$vpc" |
    pick '.NatGateways[] | select(.State | IN("deleted", "failed") | not) | select(mine | not) | line("nat"; .NatGatewayId; rname)'
  q ec2 describe-vpc-endpoints --filters "Name=vpc-id,Values=$vpc" | pick '.VpcEndpoints[]
    | select((.State // "") | ascii_downcase | IN("deleted", "deleting") | not) | select(mine | not)
    | line("endpoint"; .VpcEndpointId; "\(.VpcEndpointType // "") \(.ServiceName // "")")'
  q elbv2 describe-load-balancers | pick '.LoadBalancers[] | select(.VpcId == $vpc) | line("elbv2"; .LoadBalancerArn; .LoadBalancerName)'
  # 有的新区域不支持经典负载均衡接口；查不到时删 VPC 仍会失败并列出网卡，不会误删
  { q elb describe-load-balancers 2>/dev/null || echo '{"LoadBalancerDescriptions":[]}'; } |
    pick '.LoadBalancerDescriptions[] | select(.VPCId == $vpc) | line("elb"; .LoadBalancerName; "经典负载均衡")'
  q ec2 describe-security-groups --filters "Name=vpc-id,Values=$vpc" |
    pick '.SecurityGroups[] | select(.GroupName != "default" and (mine | not)) | line("sg"; .GroupId; .GroupName)'
  q ec2 describe-subnets --filters "Name=vpc-id,Values=$vpc" |
    pick '.Subnets[] | select(mine | not) | line("subnet"; .SubnetId; "\(.CidrBlock) \(rname)")'
  q ec2 describe-route-tables --filters "Name=vpc-id,Values=$vpc" |
    pick '.RouteTables[] | select(any(.Associations[]?; .Main == true) | not) | select(mine | not) | line("route-table"; .RouteTableId; rname)'
  q ec2 describe-network-acls --filters "Name=vpc-id,Values=$vpc" |
    pick '.NetworkAcls[] | select(.IsDefault != true) | line("nacl"; .NetworkAclId; rname)'
  q ec2 describe-internet-gateways --filters "Name=attachment.vpc-id,Values=$vpc" |
    pick '.InternetGateways[] | select(mine | not) | line("igw"; .InternetGatewayId; rname)'
  q ec2 describe-egress-only-internet-gateways |
    pick '.EgressOnlyInternetGateways[] | select(any(.Attachments[]?; .VpcId == $vpc)) | line("egress-igw"; .EgressOnlyInternetGatewayId; rname)'
  q ec2 describe-vpn-gateways --filters "Name=attachment.vpc-id,Values=$vpc" | pick '.VpnGateways[]
    | select(any(.VpcAttachments[]?; .VpcId == $vpc and (.State | IN("attached", "attaching")))) | line("vpn-gateway"; .VpnGatewayId; rname)'
  q ec2 describe-transit-gateway-vpc-attachments --filters "Name=vpc-id,Values=$vpc" | pick '.TransitGatewayVpcAttachments[]
    | select(.State | IN("deleted", "deleting", "rejected", "failed") | not) | line("tgw"; .TransitGatewayAttachmentId; "\(.TransitGatewayId)")'
}
kind_name() {
  case "$1" in
    instance) echo 实例 ;; eni) echo 网卡 ;; managed) echo 其他服务的网卡 ;; nat) echo "NAT 网关" ;; endpoint) echo "VPC 端点" ;;
    elbv2|elb) echo 负载均衡 ;; efs) echo "EFS 挂载点" ;; sg) echo 安全组 ;; subnet) echo 子网 ;; route-table) echo 路由表 ;;
    nacl) echo "网络 ACL" ;; igw) echo 互联网网关 ;; egress-igw) echo 仅出站互联网网关 ;; vpn-gateway) echo "VPN 网关" ;;
    tgw) echo "Transit Gateway 挂载" ;; *) echo "$1" ;;
  esac
}
platform_instances() { # 区域 → 本部署的实例: ID 机型 状态
  aws ec2 describe-instances --region "$1" --filters "${OURS[@]}" "Name=instance-state-name,Values=pending,running,stopping,stopped" \
    --query "Reservations[].Instances[]$MINE.[InstanceId,InstanceType,State.Name]" --output text
}
our_reservations() { # 区域 → 本部署生效中的容量预留
  ids aws ec2 describe-capacity-reservations --region "$1" --filters "${OURS[@]}" "Name=state,Values=active,pending" \
    --query "CapacityReservations$MINE.CapacityReservationId"
}
inventory() {
  local r="$1" vpc
  platform_instances "$r" >"$WORK/$r.instances"
  our_reservations "$r" >"$WORK/$r.reservations"
  aws ec2 describe-vpcs --region "$r" --filters "${OURS[@]}" --query "Vpcs$MINE.[VpcId,CidrBlock]" --output text >"$WORK/$r.vpcs"
  : >"$WORK/$r.peering"; : >"$WORK/$r.foreign"
  for vpc in $(awk 'NF{print $1}' "$WORK/$r.vpcs"); do
    aws ec2 describe-vpc-peering-connections --region "$r" \
      --filters "Name=status-code,Values=initiating-request,pending-acceptance,provisioning,active" \
      --query "VpcPeeringConnections[?RequesterVpcInfo.VpcId=='$vpc' || AccepterVpcInfo.VpcId=='$vpc'].[VpcPeeringConnectionId,Status.Code,AccepterVpcInfo.VpcId]" \
      --output text | awk -v v="$vpc" '$1 ~ /^pcx-/ {print v, $1, $2, $3}' >>"$WORK/$r.peering"
    foreign_in_vpc "$r" "$vpc" >>"$WORK/$r.foreign"
  done
  if [ "$FULL" = 1 ]; then  # 挂着本部署实例配置文件的实例上装过控制台
    aws ec2 describe-iam-instance-profile-associations --region "$r" --output text \
      --query "IamInstanceProfileAssociations[?ends_with(IamInstanceProfile.Arn, '/$PREFIX-console')].[InstanceId,AssociationId]" >"$WORK/$r.console"
  fi
  if [ "$CONTROL_FOUND" = 0 ]; then  # 控制面不在时，靠区域里还有没有东西判断配置对不对
    { ids aws ec2 describe-launch-templates --region "$r" --filters "${OURS[@]}" --query "LaunchTemplates$MINE.LaunchTemplateId"
      ids aws ec2 describe-key-pairs --region "$r" --filters "${OURS[@]}" --query "KeyPairs$MINE.KeyName"
      if exists aws lambda get-function --region "$r" --function-name "$PREFIX-worker"; then echo "$PREFIX-worker"; fi
    } >"$WORK/$r.other"
  fi
}
kept_vpc() { [ "$DROP_PEERING" != 1 ] && grep -q "^$2 " "$WORK/$1.peering"; } # 区域 VPC：有 peering 而且不删，网络保留
foreign_ids() { awk -F'\t' -v k="$3" -v v="$2" '$1 == k && $3 == v {print $2}' "$WORK/$1.foreign"; } # 区域 VPC 类别
doomed_foreign() { # 要删的 VPC 里的非本部署资源: 区域 类别 ID VPC 说明
  local r kind item vpc note
  for r in $TARGET_REGIONS; do
    while IFS=$'\t' read -r kind item vpc note; do
      [ -n "$kind" ] || continue
      if kept_vpc "$r" "$vpc"; then continue; fi
      printf '%s\t%s\t%s\t%s\t%s\n' "$r" "$kind" "$item" "$vpc" "$note"
    done <"$WORK/$r.foreign"
  done
}
print_foreign() {
  local r kind item vpc note
  [ -n "$1" ] || return 0
  while IFS=$'\t' read -r r kind item vpc note; do log "    $r  $(kind_name "$kind")  $item  ${note}（${vpc}）"; done <<<"$1"
}

# ---------- 删除 ----------
# 经 || 调用的函数里 set -e 不起作用，所以查询和删除都显式 return。查单个资源用 exists：限流、没权限时停下，不当成没有
remove_function() { # 区域 函数名：删函数和它的日志组。同名但不是本部署的函数，两样都留着
  local found
  if exists aws lambda get-function --region "$1" --function-name "$2"; then
    owned aws lambda get-function --region "$1" --function-name "$2" || { log "  Lambda $2 没有本部署的标签，它和它的日志组保留"; return 0; }
    run "删 Lambda $2" aws lambda delete-function --region "$1" --function-name "$2" || return 1
  fi
  found=$(first aws logs describe-log-groups --region "$1" --log-group-name-prefix "/aws/lambda/$2" \
    --query "logGroups[?logGroupName=='/aws/lambda/$2'].logGroupName | [0]" --output text) || return 1
  [ -z "$found" ] || run "删日志组 $found" aws logs delete-log-group --region "$1" --log-group-name "$found"
}
delete_rtb() { # 区域 路由表 说明：先解除子网关联再删
  local r="$1" rtb="$2" x list
  list=$(ids aws ec2 describe-route-tables --region "$r" --route-table-ids "$rtb" --query 'RouteTables[0].Associations[?!Main].RouteTableAssociationId') || return 1
  for x in $list; do run "解除路由表关联 $x" aws ec2 disassociate-route-table --region "$r" --association-id "$x" || return 1; done
  run "删$3 $rtb" retry aws ec2 delete-route-table --region "$r" --route-table-id "$rtb"
}
delete_nacl() { # 区域 VPC 网络ACL：还关联着子网时删不掉，先换回默认的
  local r="$1" default x list
  default=$(first aws ec2 describe-network-acls --region "$r" --filters "Name=vpc-id,Values=$2" "Name=default,Values=true" \
    --query 'NetworkAcls[0].NetworkAclId' --output text) || return 1
  list=$(ids aws ec2 describe-network-acls --region "$r" --network-acl-ids "$3" --query 'NetworkAcls[0].Associations[].NetworkAclAssociationId') || return 1
  for x in $list; do run "子网换回默认网络 ACL" aws ec2 replace-network-acl-association --region "$r" --association-id "$x" --network-acl-id "$default" || return 1; done
  run "删网络 ACL $3" retry aws ec2 delete-network-acl --region "$r" --network-acl-id "$3"
}
wait_for_enis() { # 区域 VPC：删掉负载均衡、端点等以后网卡要过一会儿才释放
  local r="$1" vpc="$2" i left=""
  for i in $(seq 1 60); do
    left=$(ids aws ec2 describe-network-interfaces --region "$r" --filters "Name=vpc-id,Values=$vpc" \
      --query "NetworkInterfaces[?Status!='available' && InterfaceType!='nat_gateway'].NetworkInterfaceId") || return 1
    [ -n "$left" ] || return 0
    sleep 10
  done
  log "  这些网卡还没释放: $(echo $left)"
}
revoke_cross_refs() { # 区域 VPC：安全组互相引用时删不掉，撤掉引用别的组的规则。只用在整个 VPC 要删的时候
  local r="$1" sg rules egress rule list
  list=$(ids aws ec2 describe-security-groups --region "$r" --filters "Name=vpc-id,Values=$2" --query 'SecurityGroups[].GroupId') || return 1
  for sg in $list; do
    rules=$(aws ec2 describe-security-group-rules --region "$r" --filters "Name=group-id,Values=$sg" --output json |
      jq -r '.SecurityGroupRules[] | select(.ReferencedGroupInfo.GroupId != null and .ReferencedGroupInfo.GroupId != .GroupId)
        | "\(if .IsEgress then "egress" else "ingress" end) \(.SecurityGroupRuleId)"') || return 1
    while read -r egress rule; do
      [ -n "$rule" ] || continue
      run "撤掉安全组 $sg 引用其他组的规则 $rule" aws ec2 "revoke-security-group-$egress" --region "$r" --group-id "$sg" --security-group-rule-ids "$rule" || return 1
    done <<<"$rules"
  done
}
force_clear() { # 区域 VPC：删掉阻止删除的非本部署资源（演练时只列出）。只动清点时列出的
  local r="$1" vpc="$2" x list
  list=$(foreign_ids "$r" "$vpc" instance | tr '\n' ' ')
  if [ -n "${list// /}" ]; then
    run "终止实例 ${list}（非本部署）" aws ec2 terminate-instances --region "$r" --instance-ids $list || return 1
    [ "$APPLY" -ne 1 ] || aws ec2 wait instance-terminated --region "$r" --instance-ids $list || return 1
  fi
  for x in $(foreign_ids "$r" "$vpc" elbv2); do
    run "删负载均衡 ${x##*:loadbalancer/}" aws elbv2 delete-load-balancer --region "$r" --load-balancer-arn "$x" || return 1
  done
  for x in $(foreign_ids "$r" "$vpc" elb); do run "删负载均衡 $x" aws elb delete-load-balancer --region "$r" --load-balancer-name "$x" || return 1; done
  for x in $(foreign_ids "$r" "$vpc" efs); do run "删 EFS 挂载点 ${x}（文件系统和数据保留）" aws efs delete-mount-target --region "$r" --mount-target-id "$x" || return 1; done
  list=$(foreign_ids "$r" "$vpc" endpoint | tr '\n' ' ')
  [ -z "${list// /}" ] || run "删 VPC 端点 $list" aws ec2 delete-vpc-endpoints --region "$r" --vpc-endpoint-ids $list || return 1
  list=$(foreign_ids "$r" "$vpc" nat | tr '\n' ' ')
  for x in $list; do run "删 NAT 网关 ${x}（它的弹性 IP 保留）" aws ec2 delete-nat-gateway --region "$r" --nat-gateway-id "$x" || return 1; done
  [ -z "${list// /}" ] || [ "$APPLY" -ne 1 ] || aws ec2 wait nat-gateway-deleted --region "$r" --nat-gateway-ids $list || return 1
  for x in $(foreign_ids "$r" "$vpc" tgw); do
    run "删 Transit Gateway 挂载 $x" aws ec2 delete-transit-gateway-vpc-attachment --region "$r" --transit-gateway-attachment-id "$x" || return 1
  done
  for x in $(foreign_ids "$r" "$vpc" vpn-gateway); do
    run "卸下 VPN 网关 ${x}（网关保留）" aws ec2 detach-vpn-gateway --region "$r" --vpn-gateway-id "$x" --vpc-id "$vpc" || return 1
  done
  for x in $(foreign_ids "$r" "$vpc" egress-igw); do
    run "删仅出站互联网网关 $x" aws ec2 delete-egress-only-internet-gateway --region "$r" --egress-only-internet-gateway-id "$x" || return 1
  done
  for x in $(foreign_ids "$r" "$vpc" igw); do
    run "卸下互联网网关 ${x}（网关保留）" retry aws ec2 detach-internet-gateway --region "$r" --internet-gateway-id "$x" --vpc-id "$vpc" || return 1
  done
  [ "$APPLY" -ne 1 ] || wait_for_enis "$r" "$vpc" || return 1
  for x in $(foreign_ids "$r" "$vpc" eni); do
    if [ "$APPLY" -eq 1 ]; then exists aws ec2 describe-network-interfaces --region "$r" --network-interface-ids "$x" || continue; fi
    run "删网卡 $x" retry aws ec2 delete-network-interface --region "$r" --network-interface-id "$x" || return 1
  done
  for x in $(foreign_ids "$r" "$vpc" sg); do run "删安全组 $x" retry aws ec2 delete-security-group --region "$r" --group-id "$x" || return 1; done
  for x in $(foreign_ids "$r" "$vpc" subnet); do run "删子网 $x" retry aws ec2 delete-subnet --region "$r" --subnet-id "$x" || return 1; done
  for x in $(foreign_ids "$r" "$vpc" route-table); do delete_rtb "$r" "$x" "路由表（非本部署）" || return 1; done
  for x in $(foreign_ids "$r" "$vpc" nacl); do delete_nacl "$r" "$vpc" "$x" || return 1; done
}

destroy_nat() { # 区域 VPC：本部署的 NAT 网关和指向它的路由。先删它，别的网关和子网才卸得掉
  local r="$1" vpc="$2" x nats left rtb dest
  rtb=$(first aws ec2 describe-route-tables --region "$r" --filters "Name=vpc-id,Values=$vpc" "Name=tag:Name,Values=$PREFIX" --query 'RouteTables[0].RouteTableId' --output text) || return 1
  nats=$(ids aws ec2 describe-nat-gateways --region "$r" --filter "Name=vpc-id,Values=$vpc" "${OURS[@]}" \
    --query "NatGateways$MINE | [?State!='deleted' && State!='deleting'].NatGatewayId") || return 1
  for x in $nats; do
    if [ -n "$rtb" ]; then # 网络保留时，指向已删 NAT 的默认路由会变成黑洞
      dest=$(first aws ec2 describe-route-tables --region "$r" --route-table-ids "$rtb" --query "RouteTables[0].Routes[?NatGatewayId=='$x'].DestinationCidrBlock | [0]" --output text) || return 1
      [ -z "$dest" ] || run "删指向 $x 的路由" aws ec2 delete-route --region "$r" --route-table-id "$rtb" --destination-cidr-block "$dest" || return 1
    fi
    run "删 NAT 网关 $x" aws ec2 delete-nat-gateway --region "$r" --nat-gateway-id "$x" || return 1
  done
  [ "$APPLY" -eq 1 ] || return 0
  left=$(ids aws ec2 describe-nat-gateways --region "$r" --filter "Name=vpc-id,Values=$vpc" "${OURS[@]}" --query "NatGateways$MINE | [?State!='deleted'].NatGatewayId") || return 1
  # shellcheck disable=SC2086
  [ -z "$left" ] || aws ec2 wait nat-gateway-deleted --region "$r" --nat-gateway-ids $left
}
destroy_public() { # 区域 VPC：公有子网、公有路由表、互联网网关。网络保留时也删
  local r="$1" vpc="$2" x block assoc list
  list=$(ids aws ec2 describe-subnets --region "$r" --filters "Name=vpc-id,Values=$vpc" "Name=tag:gpu-hunter:tier,Values=public" "${OURS[@]}" --query "Subnets$MINE.SubnetId") || return 1
  for x in $list; do
    block=$(first aws ec2 describe-subnets --region "$r" --subnet-ids "$x" --query 'Subnets[0].CidrBlock' --output text) || return 1
    run "删公有子网 $x" retry aws ec2 delete-subnet --region "$r" --subnet-id "$x" || return 1
    assoc=$(first aws ec2 describe-vpcs --region "$r" --vpc-ids "$vpc" --query "Vpcs[0].CidrBlockAssociationSet[?CidrBlock=='$block' && CidrBlockState.State=='associated'].AssociationId | [0]" --output text) || return 1
    [ -z "$assoc" ] || run "从 VPC 移除网段 $block" aws ec2 disassociate-vpc-cidr-block --region "$r" --association-id "$assoc" || return 1
  done
  list=$(ids aws ec2 describe-route-tables --region "$r" --filters "Name=vpc-id,Values=$vpc" "Name=tag:Name,Values=$PREFIX-public" "${OURS[@]}" --query "RouteTables$MINE.RouteTableId") || return 1
  for x in $list; do delete_rtb "$r" "$x" 公有路由表 || return 1; done
  list=$(ids aws ec2 describe-internet-gateways --region "$r" --filters "Name=attachment.vpc-id,Values=$vpc" "${OURS[@]}" --query "InternetGateways$MINE.InternetGatewayId") || return 1
  for x in $list; do
    run "卸下互联网网关 $x" retry aws ec2 detach-internet-gateway --region "$r" --internet-gateway-id "$x" --vpc-id "$vpc" || return 1
    run "删互联网网关 $x" aws ec2 delete-internet-gateway --region "$r" --internet-gateway-id "$x" || return 1
  done
}
destroy_vpc() { # 区域 VPC：本部署建的端点、安全组、子网、路由表和 VPC
  local r="$1" vpc="$2" x status accepter list
  while read -r x status accepter; do
    [ -n "$x" ] || continue
    if [ "$status" = pending-acceptance ] && [ "$accepter" = "$vpc" ]; then  # 对方发来还没接受的请求只能拒绝
      run "拒绝 peering 请求 $x" aws ec2 reject-vpc-peering-connection --region "$r" --vpc-peering-connection-id "$x" || return 1
    else
      run "删 peering $x" aws ec2 delete-vpc-peering-connection --region "$r" --vpc-peering-connection-id "$x" || return 1
    fi
  done <<<"$(awk -v v="$vpc" '$1 == v {print $2, $3, $4}' "$WORK/$r.peering")"
  list=$(ids aws ec2 describe-vpc-endpoints --region "$r" --filters "Name=vpc-id,Values=$vpc" "${OURS[@]}" --query "VpcEndpoints$MINE | [?State!='deleted'].VpcEndpointId") || return 1
  for x in $list; do run "删端点 $x" aws ec2 delete-vpc-endpoints --region "$r" --vpc-endpoint-ids "$x" || return 1; done
  list=$(ids aws ec2 describe-security-groups --region "$r" --filters "Name=vpc-id,Values=$vpc" "${OURS[@]}" --query "SecurityGroups$MINE.GroupId") || return 1
  for x in $list; do  # 实例刚终止时网卡还没释放，多试几次
    run "删安全组 $x" retry aws ec2 delete-security-group --region "$r" --group-id "$x" || return 1
  done
  list=$(ids aws ec2 describe-subnets --region "$r" --filters "Name=vpc-id,Values=$vpc" "${OURS[@]}" --query "Subnets$MINE.SubnetId") || return 1
  for x in $list; do run "删子网 $x" retry aws ec2 delete-subnet --region "$r" --subnet-id "$x" || return 1; done
  list=$(ids aws ec2 describe-route-tables --region "$r" --filters "Name=vpc-id,Values=$vpc" "${OURS[@]}" --query "RouteTables$MINE.RouteTableId") || return 1
  for x in $list; do delete_rtb "$r" "$x" 路由表 || return 1; done
  run "删 VPC $vpc" retry aws ec2 delete-vpc --region "$r" --vpc-id "$vpc"
}
explain_vpc() { # 区域 VPC：删除失败时说清里面还剩什么
  local r="$1" vpc="$2" left
  log "  ${r} 的 ${vpc} 没删完。里面不是本部署建的资源:"
  left=$(foreign_in_vpc "$r" "$vpc" | awk -F'\t' -v r="$r" '{print r "\t" $0}') || true
  if [ -n "$left" ]; then print_foreign "$left"; else log "    没有查到，可能有网卡还在释放"; fi
  left=$(awk -v v="$vpc" '$1 == v {print $2 "(" $3 ")"}' "$WORK/$r.peering" | tr '\n' ' ')
  [ -z "$left" ] || log "    peering: $left"
  log "  处理后重跑本脚本（可重复执行）；确认可以删的话加 -f"
}
destroy_network() { # 区域
  local r="$1" vpc x list
  for vpc in $(awk 'NF{print $1}' "$WORK/$r.vpcs"); do
    destroy_nat "$r" "$vpc" || { explain_vpc "$r" "$vpc"; return 1; }
    if kept_vpc "$r" "$vpc"; then
      destroy_public "$r" "$vpc" || { explain_vpc "$r" "$vpc"; return 1; }
      x=$(awk -v v="$vpc" '$1 == v {print $2}' "$WORK/$r.peering" | tr '\n' ' ')
      log "  保留网络 ${vpc}：上面有 peering ${x}（删掉后重跑，或加 --delete-peering）"
      echo "$r: VPC $vpc 和它的子网、安全组（peering ${x}）" >>"$WORK/kept"
      continue
    fi
    revoke_cross_refs "$r" "$vpc" || { explain_vpc "$r" "$vpc"; return 1; }
    if [ "$FORCE" = 1 ]; then force_clear "$r" "$vpc" || { explain_vpc "$r" "$vpc"; return 1; }; fi
    destroy_public "$r" "$vpc" || { explain_vpc "$r" "$vpc"; return 1; }
    destroy_vpc "$r" "$vpc" || { explain_vpc "$r" "$vpc"; return 1; }
  done
  # 部署中途停下时可能留下没挂上的互联网网关
  list=$(ids aws ec2 describe-internet-gateways --region "$r" --filters "${OURS[@]}" --query "InternetGateways$MINE | [?length(Attachments || \`[]\`)==\`0\`].InternetGatewayId")
  for x in $list; do run "删互联网网关 $x" aws ec2 delete-internet-gateway --region "$r" --internet-gateway-id "$x"; done
  # 弹性 IP 不挂在 VPC 上，按区域释放；刚删完 NAT 时解绑要等一下
  list=$(ids aws ec2 describe-addresses --region "$r" --filters "${OURS[@]}" --query "Addresses$MINE.AllocationId")
  for x in $list; do run "释放弹性 IP $x" retry aws ec2 release-address --region "$r" --allocation-id "$x"; done
}

destroy_region() {
  local r="$1" machine x list
  # 先停掉会启动实例的入口（状态机、函数、启动模板），之后再查一次实例和预留，拆除中途新启动的也不漏
  machine="arn:aws:states:$r:$A:stateMachine:$PREFIX-loop"
  if exists aws stepfunctions describe-state-machine --region "$r" --state-machine-arn "$machine"; then
    if owned aws stepfunctions list-tags-for-resource --region "$r" --resource-arn "$machine"; then
      list=$(ids aws stepfunctions list-executions --region "$r" --state-machine-arn "$machine" --status-filter RUNNING --query 'executions[].executionArn')
      for x in $list; do run "停止执行 ${x##*:}" aws stepfunctions stop-execution --region "$r" --execution-arn "$x"; done
      run "删状态机 $PREFIX-loop" aws stepfunctions delete-state-machine --region "$r" --state-machine-arn "$machine"
    else log "  状态机 $PREFIX-loop 没有本部署的标签，保留"; fi
  fi
  remove_function "$r" "$PREFIX-worker"
  list=$(ids aws ec2 describe-launch-templates --region "$r" --filters "${OURS[@]}" --query "LaunchTemplates$MINE.LaunchTemplateId")
  for x in $list; do run "删启动模板 $x" aws ec2 delete-launch-template --region "$r" --launch-template-id "$x"; done

  list=$(platform_instances "$r" | awk 'NF{print $1}' | tr '\n' ' ')
  if [ -n "${list// /}" ]; then
    if [ "$TERMINATE" = 1 ]; then
      # shellcheck disable=SC2086
      run "终止实例 $list" aws ec2 terminate-instances --region "$r" --instance-ids $list
      # shellcheck disable=SC2086
      [ "$APPLY" -ne 1 ] || aws ec2 wait instance-terminated --region "$r" --instance-ids $list
    elif [ "$APPLY" -eq 1 ]; then
      die "拆除过程中出现了新的平台实例 ${list}，网络先不删。在控制台释放，或加 --terminate-instances 后重跑"
    fi
  fi
  list=$(our_reservations "$r")   # 重新查：确认期间控制器可能又建了预留
  for x in $list; do run "取消容量预留 $x" aws ec2 cancel-capacity-reservation --region "$r" --capacity-reservation-id "$x"; done
  list=$(ids aws ec2 describe-key-pairs --region "$r" --filters "${OURS[@]}" --query "KeyPairs$MINE.KeyName")
  for x in $list; do run "删密钥对 $x" aws ec2 delete-key-pair --region "$r" --key-name "$x"; done
  destroy_network "$r"
  # 启动时挂的盘默认随实例删除；留下的说明有人改过模板，里面可能有数据
  list=$(ids aws ec2 describe-volumes --region "$r" --filters "${OURS[@]}" "Name=status,Values=available" --query "Volumes$MINE.VolumeId")
  for x in $list; do echo "$r: 未挂载的数据卷 ${x}（可能有数据，不需要了手工删除）" >>"$WORK/kept"; done
  if [ "$FULL" = 0 ] && exists aws dynamodb describe-table --region $R --table-name "$TABLE_NAME"; then
    for x in "REGION#$r CONFIG" "LIVE#$r STATUS"; do
      run "从状态表移除 ${x% *}" aws dynamodb delete-item --region $R --table-name "$TABLE_NAME" \
        --key "$(jq -nc --arg p "${x% *}" --arg s "${x#* }" '{pk:{S:$p},sk:{S:$s}}')"
    done
  fi
}

stop_control() { # 先停止会启动区域轮询和预留的入口
  local x list controller="arn:aws:lambda:$R:$A:function:$PREFIX-controller"
  if exists aws scheduler get-schedule --region $R --name "$PREFIX-watchdog"; then
    if [ "$(first aws scheduler get-schedule --region $R --name "$PREFIX-watchdog" --query Target.Arn --output text)" = "$controller" ]; then
      run "删定时任务 $PREFIX-watchdog" aws scheduler delete-schedule --region $R --name "$PREFIX-watchdog"
    else log "  定时任务 $PREFIX-watchdog 调用的不是本部署的控制器，保留"; fi
  fi
  if exists aws lambda get-function --region $R --function-name "$PREFIX-controller" &&
    ! owned aws lambda get-function --region $R --function-name "$PREFIX-controller"; then return 0; fi
  list=$(ids aws lambda list-event-source-mappings --region $R --function-name "$PREFIX-controller" --query 'EventSourceMappings[].UUID')
  for x in $list; do run "删流触发器 $x" aws lambda delete-event-source-mapping --region $R --uuid "$x"; done
}

delete_role() {
  local name="$1" p list
  exists aws iam get-role --role-name "$name" || return 0
  owned aws iam list-role-tags --role-name "$name" || { log "  角色 $name 没有本部署的标签，保留"; return 0; }
  if [ "$APPLY" -ne 1 ]; then plan "删角色 $name"; return 0; fi
  list=$(ids aws iam list-role-policies --role-name "$name" --query 'PolicyNames[]')
  for p in $list; do aws iam delete-role-policy --role-name "$name" --policy-name "$p"; done
  list=$(ids aws iam list-attached-role-policies --role-name "$name" --query 'AttachedPolicies[].PolicyArn')
  for p in $list; do aws iam detach-role-policy --role-name "$name" --policy-arn "$p"; done
  aws iam delete-role --role-name "$name"
  did "角色 $name"
}

uninstall_console() { # 停掉控制台服务、摘掉实例配置文件（清点时查到挂着它的实例）
  local r i assoc profile="$PREFIX-console"
  if exists aws iam get-instance-profile --instance-profile-name "$profile" &&
    ! owned aws iam get-instance-profile --instance-profile-name "$profile" --query InstanceProfile; then return 0; fi
  for r in $TARGET_REGIONS; do
    while read -r i assoc; do
      [ -n "$assoc" ] || continue
      if [ "$(first aws ssm describe-instance-information --region "$r" --filters "Key=InstanceIds,Values=$i" --query 'InstanceInformationList[0].PingStatus' --output text)" = Online ]; then
        run "经 SSM 停止 $i 上的控制台服务" aws ssm send-command --region "$r" --instance-ids "$i" --document-name AWS-RunShellScript \
          --parameters '{"commands":["systemctl disable --now gpu-hunter-console || true","rm -rf /opt/gpu-hunter /etc/gpu-hunter.env /etc/systemd/system/gpu-hunter-console.service","systemctl daemon-reload"]}'
      else
        log "  $i 不在 SSM 里，控制台服务要手工停：sudo systemctl disable --now gpu-hunter-console"
      fi
      [ "$APPLY" -ne 1 ] || sleep 5
      run "从 $i 摘掉实例配置文件 $profile" aws ec2 disassociate-iam-instance-profile --region "$r" --association-id "$assoc"
    done <"$WORK/$r.console"
  done
}

destroy_control() {
  local x bucket region backup list profile="$PREFIX-console" topic="arn:aws:sns:$R:$A:$PREFIX-notify"
  remove_function $R "$PREFIX-controller"
  if exists aws sns get-topic-attributes --region $R --topic-arn "$topic"; then
    if owned aws sns list-tags-for-resource --region $R --resource-arn "$topic"; then
      run "删 SNS 主题 $PREFIX-notify" aws sns delete-topic --region $R --topic-arn "$topic"
    else log "  主题 $PREFIX-notify 没有本部署的标签，保留"; fi
  fi
  uninstall_console
  x="/$PREFIX/api-token"
  if exists aws ssm get-parameter --region $R --name "$x"; then
    if owned aws ssm list-tags-for-resource --region $R --resource-type Parameter --resource-id "$x"; then
      run "删参数 $x" aws ssm delete-parameter --region $R --name "$x"
    else log "  参数 $x 没有本部署的标签，保留"; fi
  fi
  x="/$PREFIX/webhook-url"  # 这个参数是按文档手工建的，没有标签
  if exists aws ssm get-parameter --region $R --name "$x"; then run "删参数 $x" aws ssm delete-parameter --region $R --name "$x"; fi
  list=$(ids aws s3api list-buckets --query "Buckets[?starts_with(Name, '$PREFIX-artifacts-$A-')].Name")
  for bucket in $list; do
    region=${bucket#"$PREFIX-artifacts-$A-"}
    if owned aws s3api get-bucket-tagging --bucket "$bucket" --region "$region"; then
      run "删安装包桶 $bucket" aws s3 rb "s3://$bucket" --force --region "$region"
    else log "  桶 $bucket 没有本部署的标签，保留"; fi
  done
  if exists aws iam get-instance-profile --instance-profile-name "$profile"; then
    if owned aws iam get-instance-profile --instance-profile-name "$profile" --query InstanceProfile; then
      [ "$APPLY" -ne 1 ] || aws iam remove-role-from-instance-profile --instance-profile-name "$profile" --role-name "$PREFIX-console-role" 2>/dev/null || true
      run "删实例配置文件 $profile" aws iam delete-instance-profile --instance-profile-name "$profile"
    else log "  实例配置文件 $profile 没有本部署的标签，保留"; fi
  fi
  for x in console-role operator-role controller-role scheduler-role worker-role sfn-role console-control; do
    delete_role "$PREFIX-$x"
  done
  if exists aws dynamodb describe-table --region $R --table-name "$TABLE_NAME"; then
    if ! owned aws dynamodb list-tags-of-resource --region $R --resource-arn "arn:aws:dynamodb:$R:$A:table/$TABLE_NAME"; then
      log "  表 $TABLE_NAME 没有本部署的标签，保留"
    elif [ "$KEEP_DATA" = 1 ]; then
      echo "状态表 ${TABLE_NAME}（--keep-data）" >>"$WORK/kept"
    elif [ "$APPLY" -ne 1 ]; then
      plan "备份状态表到 deploy/out/ 后删除 $TABLE_NAME"
    else
      backup="$DEPLOY_DIR/out/backup-$PREFIX-$(date +%Y%m%d-%H%M%S).json"
      mkdir -p "$DEPLOY_DIR/out"
      aws dynamodb scan --region $R --table-name "$TABLE_NAME" --output json >"$backup"
      did "状态表备份 $backup"
      aws dynamodb update-table --region $R --table-name "$TABLE_NAME" --no-deletion-protection-enabled >/dev/null
      retry aws dynamodb delete-table --region $R --table-name "$TABLE_NAME" >/dev/null
      aws dynamodb wait table-not-exists --region $R --table-name "$TABLE_NAME"
      did "删状态表 $TABLE_NAME"
    fi
  fi
  delete_role "$PREFIX-control"  # 最后删：前面中途失败时，重跑还能认出这套部署
}

resolve_regions
log "盘点各区域的实例、网络和容量预留…"
for_each_region inventory

# 网段对不上：这份配置不是这套部署的
mismatch=""
for r in $TARGET_REGIONS; do
  while read -r vpc cidr; do
    [ -z "$vpc" ] || [ "$cidr" = "$(region_net "$r").0/26" ] ||
      mismatch="$mismatch"$'\n'"  $r $vpc 网段 ${cidr}，按配置应是 $(region_net "$r").0/26"
  done <"$WORK/$r.vpcs"
done
[ -z "$mismatch" ] || die "现有 VPC 和配置文件的 VPC_CIDR=${VPC_CIDR} 对不上，很可能用错了配置文件。什么都没动:${mismatch}"
if [ "$CONTROL_FOUND" = 0 ]; then
  found=$(for r in $TARGET_REGIONS; do cat "$WORK/$r.instances" "$WORK/$r.reservations" "$WORK/$r.vpcs" "$WORK/$r.other"; done)
  if [ -z "$found" ]; then
    log "错误: 本账号里找不到部署 $(deployment_label) 的任何资源。可能用错了配置文件。什么都没动。"
    list_deployments "$(deployments)"; exit 1
  fi
  log "注意: 控制面已经不在，只清理剩下的区域资源。"
fi

networks=$(for r in $TARGET_REGIONS; do awk -v r="$r" 'NF{print r}' "$WORK/$r.vpcs"; done | sort -u | tr '\n' ' ')
log "有本部署网络的区域: ${networks:-无}"
INSTANCES=$(for r in $TARGET_REGIONS; do awk -v r="$r" 'NF{print "    " r "  " $0}' "$WORK/$r.instances"; done)
RESERVED=$(for r in $TARGET_REGIONS; do awk -v r="$r" 'NF{print "    " r "  " $1}' "$WORK/$r.reservations"; done)
[ -z "$RESERVED" ] || { log "会取消的容量预留:"; log "$RESERVED"; }
COUNT=0
if [ -n "$INSTANCES" ]; then
  COUNT=$(printf '%s\n' "$INSTANCES" | grep -c .)
  log "平台实例 $COUNT 台:"; log "$INSTANCES"
fi
doomed_foreign >"$WORK/foreign"
SOFT=$(awk -F'\t' '$2 != "managed"' "$WORK/foreign")
HARD=$(awk -F'\t' '$2 == "managed"' "$WORK/foreign")
if [ -n "$SOFT" ]; then
  if [ "$FORCE" = 1 ]; then log "平台 VPC 里不是本部署建的资源，-f 会一起删:"; else log "平台 VPC 里有不是本部署建的资源，网络删不掉:"; fi
  print_foreign "$SOFT"
fi
if [ -n "$HARD" ]; then
  log "这些网卡属于其他 AWS 服务，-f 也不删。先在对应服务里删掉它们所属的资源:"
  print_foreign "$HARD"
fi

if [ "$APPLY" -ne 1 ]; then
  [ "$COUNT" = 0 ] || [ "$TERMINATE" = 1 ] || log "  加 --apply 时会拒绝执行：先释放实例，或加 --terminate-instances"
  [ -z "$SOFT" ] || [ "$FORCE" = 1 ] || log "  加 --apply 时会拒绝执行：先处理这些资源，或确认可以删再加 -f"
  [ -z "$HARD" ] || log "  加 --apply 时会拒绝执行：先处理其他服务的资源"
else
  [ "$COUNT" = 0 ] || [ "$TERMINATE" = 1 ] || die "还有 $COUNT 台平台实例，什么都没动。先在控制台释放，或确认不要了再加 --terminate-instances"
  [ -z "$HARD" ] || die "平台 VPC 里有其他服务的资源，什么都没动"
  [ -z "$SOFT" ] || [ "$FORCE" = 1 ] || die "平台 VPC 里有别人的资源，什么都没动。处理掉后重跑，或确认可以删再加 -f"
  word="${DEPLOYMENT_ID:-$APP}"
  confirm "$word" "将拆除部署 ${PREFIX}（账号 ${A}，控制面区域 ${R}$([ "$FULL" = 1 ] || echo "，只拆区域${ONLY_REGIONS}")）。输入 $word 确认: "
  total=0
  [ "$TERMINATE" != 1 ] || total=$COUNT
  [ "$FORCE" != 1 ] || total=$((total + $(awk -F'\t' '$2 == "instance"' "$WORK/foreign" | grep -c . || true)))
  [ "$total" = 0 ] || confirm "$total" "输入 $total 确认终止这 $total 台实例（数据不可恢复）: "
fi

if [ "$FULL" = 1 ]; then log "== 停止调度入口"; stop_control; fi
[ "$APPLY" -ne 1 ] || log "逐区域删除，每个区域做完后才打印它的结果；终止实例、等网卡释放可能要几分钟…"
for_each_region destroy_region
if [ "$FULL" = 1 ]; then log "== 控制面（${R}）和 IAM"; destroy_control; fi

if [ -s "$WORK/kept" ]; then
  log ""; log "保留未删:"; sed 's/^/  /' "$WORK/kept" >&2
  # 控制面删掉后只能靠部署 ID 找回这些网络，所以写进配置文件
  if [ "$APPLY" -eq 1 ] && [ "$WANTED_ID" = auto ] && grep -q peering "$WORK/kept"; then remember_deployment; fi
fi
if [ "$APPLY" -eq 1 ]; then log "拆除完成。"; else log "演练结束。确认后加 --apply。"; fi
