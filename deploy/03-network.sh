#!/usr/bin/env bash
# 第 3 步：每个区域的网络。VPC（VPC_CIDR 里这个区域的 /26）、每个可用区一个私有子网、路由表、安全组、S3 网关端点。
# NAT_GATEWAY=yes 时另建公有子网（这个区域 /24 的 .128/28）、互联网网关、弹性 IP 和一个 NAT 网关，私有子网默认路由指向 NAT。
# 不建 peering：堡垒机和它到各区域 VPC 的 peering、路由由您配置。脚本只管自己建的部分，不会删您加的路由。
# 可重复执行，只补缺的部分；BASTION_CIDR、BASTION_PORTS 改了会把旧的堡垒机规则换成新的。关掉 NAT_GATEWAY 不会删已建的 NAT。
. "$(dirname "$0")/lib.sh"
usage() { echo "用法: ./03-network.sh [--config 文件] [--region 区域]... [--apply]"; }
parse_args "$@"; load_config; check_account; resolve_deployment deploy
BASTION=$(bastion_cidrs)
[ -n "$BASTION" ] || log "BASTION_CIDR 没填：安全组先不放行 SSH，以后填上重跑本脚本。"
[ "$NAT_GATEWAY" != yes ] || log "NAT_GATEWAY=yes：每个区域一个 NAT 网关和一个公网 IPv4 地址，按小时和流量计费（us-east-1 约 \$0.05/小时，另加 \$0.045/GB；其他区域单价不同）。"

bastion_rules() { # 区域 安全组：让带 "gpu-hunter bastion" 说明的入站规则和 BASTION_CIDR × BASTION_PORTS 一致
  local r="$1" sg="$2" rules id cidr port want have="" perm
  want=$(for cidr in $BASTION; do for port in $BASTION_PORTS; do echo "$cidr $port"; done; done)
  rules=$(aws ec2 describe-security-group-rules --region "$r" --filters "Name=group-id,Values=$sg" \
    --query "SecurityGroupRules[?IsEgress==\`false\` && Description=='$BASTION_RULE'].[SecurityGroupRuleId,CidrIpv4,FromPort]" --output text)
  while read -r id cidr port; do
    [ -n "$id" ] && [ "$id" != "None" ] || continue
    if grep -qxF "$cidr $port" <<<"$want"; then have="$have$cidr $port"$'\n'; skip "来源 $cidr 端口 $port"; continue; fi
    if [ "$APPLY" -ne 1 ]; then plan "删掉旧的来源 $cidr 端口 $port"; continue; fi
    aws ec2 revoke-security-group-ingress --region "$r" --group-id "$sg" --security-group-rule-ids "$id" >/dev/null
    did "删掉旧的来源 $cidr 端口 $port"
  done <<EOF
$rules
EOF
  while read -r cidr port; do
    [ -n "$cidr" ] || continue
    grep -qxF "$cidr $port" <<<"$have" && continue
    if [ "$APPLY" -ne 1 ]; then plan "放行 $cidr 访问 $port 端口"; continue; fi
    perm=$(jq -nc --arg c "$cidr" --argjson p "$port" --arg d "$BASTION_RULE" '[{IpProtocol:"tcp",FromPort:$p,ToPort:$p,IpRanges:[{CidrIp:$c,Description:$d}]}]')
    allow_duplicate aws ec2 authorize-security-group-ingress --region "$r" --group-id "$sg" --ip-permissions "$perm"
    did "放行 $cidr 访问 $port 端口"
  done <<EOF
$want
EOF
}

add_cidr() { # 区域 VPC 网段：给 VPC 追加网段，已经有就跳过
  local r="$1" vpc="$2" cidr="$3" found state i
  found=$(first aws ec2 describe-vpcs --region "$r" --vpc-ids "$vpc" --query "Vpcs[0].CidrBlockAssociationSet[?CidrBlock=='$cidr' && CidrBlockState.State!='disassociated'].CidrBlock | [0]" --output text)
  if [ -n "$found" ]; then skip "VPC 网段 $cidr"; return 0; fi
  if [ "$APPLY" -ne 1 ]; then plan "给 VPC 追加网段 $cidr"; return 0; fi
  aws ec2 associate-vpc-cidr-block --region "$r" --vpc-id "$vpc" --cidr-block "$cidr" >/dev/null
  for i in $(seq 1 30); do
    state=$(aws ec2 describe-vpcs --region "$r" --vpc-ids "$vpc" --query "Vpcs[0].CidrBlockAssociationSet[?CidrBlock=='$cidr'].CidrBlockState.State | [0]" --output text)
    [ "$state" = "associated" ] && break
    sleep 3
  done
  did "VPC 追加网段 $cidr"
}

bpa_warn() { # 区域：账号级的公网访问阻止会让 NAT 不通，只提示不修改
  local mode
  mode=$(aws ec2 describe-vpc-block-public-access-options --region "$1" --query 'VpcBlockPublicAccessOptions.InternetGatewayBlockMode' --output text 2>/dev/null) || return 0
  [ "$mode" != block-bidirectional ] ||
    log "  注意：这个区域开着 VPC Block Public Access（双向阻止），NAT 出不了公网。要给公有子网加排除项，或改成只阻止入站；脚本不改账号设置"
}

nat_zone() { # 区域 可用区清单：NAT 放在第一个提供目标机型的可用区（受限可用区放不了新机型），没有就用第一个
  local offered z
  offered=$(aws ec2 describe-instance-type-offerings --region "$1" --location-type availability-zone-id \
    --filters "Name=instance-type,Values=${INSTANCE_TYPES// /,}" --query 'InstanceTypeOfferings[].Location' --output text | tr '\t' '\n' | sort -u)
  for z in $offered; do
    if grep -qx "$z" <<<"$2"; then echo "$z"; return 0; fi
  done
  head -1 <<<"$2"
}

nat_gateway() { # 区域 VPC 私有路由表 可用区清单：公有子网、互联网网关、NAT，私有子网默认路由指向 NAT
  local r="$1" vpc="$2" rtb="$3" cidr pub igw prt assoc target eip nat az route
  cidr="$(region_net "$r").128/28"
  add_cidr "$r" "$vpc" "$cidr"
  pub=$(first aws ec2 describe-subnets --region "$r" --filters "Name=vpc-id,Values=$vpc" "Name=tag:gpu-hunter:tier,Values=public" --query 'Subnets[0].SubnetId' --output text)
  if [ -n "$pub" ]; then skip "公有子网 $pub"
  elif [ "$APPLY" -ne 1 ]; then plan "创建公有子网 $cidr"
  else
    az=$(nat_zone "$r" "$4")
    pub=$(aws ec2 create-subnet --region "$r" --vpc-id "$vpc" --availability-zone-id "$az" --cidr-block "$cidr" \
      --tag-specifications "$(tags_spec subnet "$PREFIX-public-$az" | jq -c '.[0].Tags += [{Key:"gpu-hunter:tier",Value:"public"}]')" \
      --query Subnet.SubnetId --output text)
    did "公有子网 $pub $az $cidr"
  fi

  igw=$(first aws ec2 describe-internet-gateways --region "$r" --filters "Name=attachment.vpc-id,Values=$vpc" --query 'InternetGateways[0].InternetGatewayId' --output text)
  if [ -n "$igw" ]; then skip "互联网网关 $igw"
  elif [ "$APPLY" -ne 1 ]; then plan "创建互联网网关"
  else
    # 上次建了没挂上的接着用
    igw=$(aws ec2 describe-internet-gateways --region "$r" --filters "${OURS[@]}" --query "InternetGateways$MINE" --output json |
      jq -r '[.[] | select((.Attachments | length) == 0) | .InternetGatewayId][0] // empty')
    [ -n "$igw" ] || igw=$(aws ec2 create-internet-gateway --region "$r" --tag-specifications "$(tags_spec internet-gateway "$PREFIX")" --query InternetGateway.InternetGatewayId --output text)
    aws ec2 attach-internet-gateway --region "$r" --internet-gateway-id "$igw" --vpc-id "$vpc"
    did "互联网网关 $igw"
  fi

  prt=$(first aws ec2 describe-route-tables --region "$r" --filters "Name=vpc-id,Values=$vpc" "Name=tag:Name,Values=$PREFIX-public" --query 'RouteTables[0].RouteTableId' --output text)
  if [ -n "$prt" ]; then skip "公有路由表 $prt"
  elif [ "$APPLY" -ne 1 ]; then plan "创建公有路由表（默认路由指向互联网网关）"
  else
    prt=$(aws ec2 create-route-table --region "$r" --vpc-id "$vpc" --tag-specifications "$(tags_spec route-table "$PREFIX-public")" --query RouteTable.RouteTableId --output text)
    did "公有路由表 $prt"
  fi
  if [ "$APPLY" -eq 1 ]; then
    target=$(first aws ec2 describe-route-tables --region "$r" --route-table-ids "$prt" --query "RouteTables[0].Routes[?DestinationCidrBlock=='0.0.0.0/0'].GatewayId | [0]" --output text)
    [ -n "$target" ] || aws ec2 create-route --region "$r" --route-table-id "$prt" --destination-cidr-block 0.0.0.0/0 --gateway-id "$igw" >/dev/null
    assoc=$(first aws ec2 describe-route-tables --region "$r" --filters "Name=association.subnet-id,Values=$pub" --query 'RouteTables[0].RouteTableId' --output text)
    [ -n "$assoc" ] || aws ec2 associate-route-table --region "$r" --route-table-id "$prt" --subnet-id "$pub" >/dev/null
  fi

  nat=$(first aws ec2 describe-nat-gateways --region "$r" --filter "Name=vpc-id,Values=$vpc" "Name=state,Values=pending,available" --query 'NatGateways[0].NatGatewayId' --output text)
  if [ -n "$nat" ]; then skip "NAT 网关 $nat"
  elif [ "$APPLY" -ne 1 ]; then plan "分配弹性 IP、创建 NAT 网关（按小时计费）"
  else
    eip=$(aws ec2 describe-addresses --region "$r" --filters "${OURS[@]}" --query "Addresses$MINE" --output json |
      jq -r '[.[] | select(.AssociationId == null) | .AllocationId][0] // empty')
    [ -n "$eip" ] || eip=$(aws ec2 allocate-address --region "$r" --domain vpc --tag-specifications "$(tags_spec elastic-ip "$PREFIX-nat")" --query AllocationId --output text)
    nat=$(aws ec2 create-nat-gateway --region "$r" --subnet-id "$pub" --allocation-id "$eip" \
      --tag-specifications "$(tags_spec natgateway "$PREFIX")" --query NatGateway.NatGatewayId --output text)
    did "NAT 网关 $nat"
  fi
  if [ "$APPLY" -ne 1 ]; then plan "私有子网默认路由指向 NAT"; return 0; fi
  aws ec2 wait nat-gateway-available --region "$r" --nat-gateway-ids "$nat" ||
    die "NAT 网关 $nat 没有建成：$(aws ec2 describe-nat-gateways --region "$r" --nat-gateway-ids "$nat" --query 'NatGateways[0].FailureMessage' --output text)"

  route=$(aws ec2 describe-route-tables --region "$r" --route-table-ids "$rtb" --output json | jq -r '.RouteTables[0].Routes[]
    | select(.DestinationCidrBlock == "0.0.0.0/0") | "\(.NatGatewayId // .GatewayId // .TransitGatewayId // .NetworkInterfaceId // "其他目标") \(.State)"')
  case "$route" in
    "") aws ec2 create-route --region "$r" --route-table-id "$rtb" --destination-cidr-block 0.0.0.0/0 --nat-gateway-id "$nat" >/dev/null
      did "私有子网默认路由指向 $nat" ;;
    "$nat "*) skip "私有子网默认路由指向 $nat" ;;
    *" blackhole") aws ec2 replace-route --region "$r" --route-table-id "$rtb" --destination-cidr-block 0.0.0.0/0 --nat-gateway-id "$nat" >/dev/null
      did "私有子网默认路由换成 $nat" ;;
    *) log "  注意：私有路由表 $rtb 的默认路由指向 ${route%% *}，不是本平台建的，保持不变；实例不会经 NAT 出网" ;;
  esac
}

net_region() {
  local r="$1" net cidr other vpc zones count existing azid i block sub rtb assoc sg s3ep nat
  net=$(region_net "$r"); cidr="$net.0/26"
  zones=$(aws ec2 describe-availability-zones --region "$r" --filters Name=state,Values=available Name=zone-type,Values=availability-zone \
    --query 'AvailabilityZones[].ZoneId' --output text | tr '\t' '\n' | sort | grep . | head -8)
  count=$(echo "$zones" | wc -l | tr -d ' ')
  [ "$NAT_GATEWAY" != yes ] || bpa_warn "$r"

  vpc=$(first aws ec2 describe-vpcs --region "$r" --filters "${OURS[@]}" "Name=cidr,Values=$cidr" --query "Vpcs$MINE.VpcId | [0]" --output text)
  if [ -z "$vpc" ]; then
    other=$(first aws ec2 describe-vpcs --region "$r" --filters "${OURS[@]}" --query "Vpcs$MINE.CidrBlock | [0]" --output text)
    [ -z "$other" ] || die "这个区域已有本部署的 VPC（${other}），和 VPC_CIDR 算出的 $cidr 不一致。改回原来的 VPC_CIDR，或先拆除这个区域。"
    if [ "$APPLY" -ne 1 ]; then
      block="$cidr"; [ "$count" -le 4 ] || block="$cidr 和 $net.64/26"
      plan "创建 VPC ${block}，$count 个可用区各一个私有子网（$(echo $zones)），路由表、安全组和 S3 端点"
      [ "$NAT_GATEWAY" != yes ] || plan "创建公有子网 $net.128/28、互联网网关、弹性 IP 和 NAT 网关，私有子网默认路由指向 NAT"
      return 0
    fi
    vpc=$(aws ec2 create-vpc --region "$r" --cidr-block "$cidr" --tag-specifications "$(tags_spec vpc "$PREFIX")" --query Vpc.VpcId --output text)
    aws ec2 wait vpc-available --region "$r" --vpc-ids "$vpc"
    aws ec2 modify-vpc-attribute --region "$r" --vpc-id "$vpc" --enable-dns-hostnames
    did "VPC $vpc $cidr"
  else skip "VPC $vpc $cidr"; fi

  # 每个可用区一个 /28，控制台里以后添加的机型不用再改网络。超过 4 个可用区时用同一槽位的第二个 /26
  [ "$count" -le 4 ] || add_cidr "$r" "$vpc" "$net.64/26"

  existing=$(aws ec2 describe-subnets --region "$r" --filters "Name=vpc-id,Values=$vpc" \
    --query 'Subnets[].[AvailabilityZoneId,CidrBlock,SubnetId,Tags[?Key==`gpu-hunter:tier`].Value | [0],Tags[?Key==`app`].Value | [0]]' --output text)
  for azid in $zones; do
    # 别人在这个 VPC 里建的子网只占网段，不算本平台的
    if echo "$existing" | awk -v app="$APP" '$4 != "public" && $5 == app {print $1}' | grep -qx "$azid"; then skip "子网 $azid"; continue; fi
    block=""
    for i in 0 16 32 48 64 80 96 112; do
      if ! echo "$existing" | awk '{print $2}' | grep -qx "$net.$i/28"; then block="$net.$i/28"; break; fi
    done
    if [ -z "$block" ]; then log "  网段已分完，$azid 不再建子网"; continue; fi
    if [ "$APPLY" -ne 1 ]; then plan "创建子网 $azid $block"; sub="(新建)"; else
      sub=$(aws ec2 create-subnet --region "$r" --vpc-id "$vpc" --availability-zone-id "$azid" --cidr-block "$block" \
        --tag-specifications "$(tags_spec subnet "$PREFIX-$azid")" --query Subnet.SubnetId --output text)
      did "子网 $sub $azid $block"
    fi
    existing="$existing
$azid $block $sub private $APP"
  done

  rtb=$(first aws ec2 describe-route-tables --region "$r" --filters "Name=vpc-id,Values=$vpc" "Name=tag:Name,Values=$PREFIX" --query 'RouteTables[0].RouteTableId' --output text)
  if [ -z "$rtb" ]; then
    if [ "$APPLY" -ne 1 ]; then
      plan "创建路由表、安全组和 S3 端点"
      [ "$NAT_GATEWAY" != yes ] || plan "创建公有子网、互联网网关、弹性 IP 和 NAT 网关"
      return 0
    fi
    rtb=$(aws ec2 create-route-table --region "$r" --vpc-id "$vpc" --tag-specifications "$(tags_spec route-table "$PREFIX")" --query RouteTable.RouteTableId --output text)
    did "路由表 $rtb"
  else skip "路由表 $rtb"; fi
  for sub in $(private_subnets "$r" "$vpc" | jq -r '.[].SubnetId'); do
    assoc=$(first aws ec2 describe-route-tables --region "$r" --filters "Name=association.subnet-id,Values=$sub" --query 'RouteTables[0].RouteTableId' --output text)
    if [ -z "$assoc" ]; then
      if [ "$APPLY" -ne 1 ]; then plan "关联子网 $sub 到 $rtb"; else
        aws ec2 associate-route-table --region "$r" --route-table-id "$rtb" --subnet-id "$sub" >/dev/null; did "关联 $sub"; fi
    fi
  done

  sg=$(first aws ec2 describe-security-groups --region "$r" --filters "Name=vpc-id,Values=$vpc" "Name=group-name,Values=$PREFIX-access" --query 'SecurityGroups[0].GroupId' --output text)
  if [ -z "$sg" ]; then
    if [ "$APPLY" -ne 1 ]; then plan "创建安全组 $PREFIX-access"; sg=""; else
      sg=$(aws ec2 create-security-group --region "$r" --group-name "$PREFIX-access" --description "SSH from bastion; all traffic within group" \
        --vpc-id "$vpc" --tag-specifications "$(tags_spec security-group "$PREFIX-access")" --query GroupId --output text)
      did "安全组 $sg"; fi
  else skip "安全组 $sg"; fi
  if [ -n "$sg" ]; then
    if [ "$APPLY" -eq 1 ]; then
      allow_duplicate aws ec2 authorize-security-group-ingress --region "$r" --group-id "$sg" \
        --ip-permissions "IpProtocol=-1,UserIdGroupPairs=[{GroupId=$sg}]"
    fi
    bastion_rules "$r" "$sg"
  fi

  s3ep=$(first aws ec2 describe-vpc-endpoints --region "$r" --filters "Name=vpc-id,Values=$vpc" "Name=service-name,Values=com.amazonaws.$r.s3" --query 'VpcEndpoints[0].VpcEndpointId' --output text)
  if [ -n "$s3ep" ]; then skip "S3 网关端点"
  elif [ "$APPLY" -eq 1 ]; then
    aws ec2 create-vpc-endpoint --region "$r" --vpc-id "$vpc" --service-name "com.amazonaws.$r.s3" --vpc-endpoint-type Gateway \
      --route-table-ids "$rtb" --tag-specifications "$(tags_spec vpc-endpoint "$PREFIX-s3")" >/dev/null
    did "S3 网关端点"
  else plan "创建 S3 网关端点（免费）"; fi

  if [ "$NAT_GATEWAY" = yes ]; then
    nat_gateway "$r" "$vpc" "$rtb" "$zones"
  else
    nat=$(first aws ec2 describe-nat-gateways --region "$r" --filter "Name=vpc-id,Values=$vpc" "Name=state,Values=pending,available" --query 'NatGateways[0].NatGatewayId' --output text)
    [ -z "$nat" ] || log "  这个区域还有 NAT 网关 ${nat}（按小时计费）。这次没开 NAT_GATEWAY，脚本不删它；destroy.sh 会删"
  fi
}

resolve_regions
for_each_region net_region
print_network
log "完成。下一步: ./04-compute.sh"
