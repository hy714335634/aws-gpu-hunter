#!/usr/bin/env bash
# 第 3 步：每个区域的网络。VPC（VPC_CIDR 里这个区域的 /26）、每个可用区一个子网、路由表、安全组、S3 网关端点。
# 不建 peering：堡垒机和它到各区域 VPC 的 peering、路由由您配置。脚本只管自己建的部分，不会删您加的路由。
# 可重复执行，只补缺的部分；BASTION_CIDR 改了会把旧的堡垒机规则换成新的。
. "$(dirname "$0")/lib.sh"
usage() { echo "用法: ./03-network.sh [--config 文件] [--region 区域]... [--apply]"; }
parse_args "$@"; load_config; check_account
BASTION=$(bastion_cidr)
[ -n "$BASTION" ] || log "BASTION_CIDR 没填：安全组先不放行 SSH，以后填上重跑本脚本。"

bastion_rules() { # 区域 安全组：让带 "gpu-hunter bastion" 说明的入站规则和 BASTION_CIDR 一致
  local r="$1" sg="$2" rules id cidr have=0 perm
  rules=$(aws ec2 describe-security-group-rules --region "$r" --filters "Name=group-id,Values=$sg" \
    --query "SecurityGroupRules[?IsEgress==\`false\` && Description=='$BASTION_RULE'].[SecurityGroupRuleId,CidrIpv4]" --output text)
  while read -r id cidr; do
    [ -n "$id" ] && [ "$id" != "None" ] || continue
    if [ "$cidr" = "$BASTION" ]; then have=1; skip "SSH 来源 $cidr"; continue; fi
    if [ "$APPLY" -ne 1 ]; then plan "删掉旧的 SSH 来源 $cidr"; continue; fi
    aws ec2 revoke-security-group-ingress --region "$r" --group-id "$sg" --security-group-rule-ids "$id" >/dev/null
    did "删掉旧的 SSH 来源 $cidr"
  done <<EOF
$rules
EOF
  [ -n "$BASTION" ] && [ "$have" = 0 ] || return 0
  if [ "$APPLY" -ne 1 ]; then plan "放行 $BASTION 的 SSH"; return 0; fi
  perm=$(jq -nc --arg c "$BASTION" --arg d "$BASTION_RULE" '[{IpProtocol:"tcp",FromPort:22,ToPort:22,IpRanges:[{CidrIp:$c,Description:$d}]}]')
  allow_duplicate aws ec2 authorize-security-group-ingress --region "$r" --group-id "$sg" --ip-permissions "$perm"
  did "放行 $BASTION 的 SSH"
}

net_region() {
  local r="$1" net cidr other vpc offered existing azid i block sub rtb assoc sg s3ep extra state
  net=$(region_net "$r"); cidr="$net.0/26"

  vpc=$(first aws ec2 describe-vpcs --region "$r" --filters "Name=tag:app,Values=$APP" "Name=cidr,Values=$cidr" --query 'Vpcs[0].VpcId' --output text)
  if [ -z "$vpc" ]; then
    other=$(first aws ec2 describe-vpcs --region "$r" --filters "Name=tag:app,Values=$APP" --query 'Vpcs[0].CidrBlock' --output text)
    [ -z "$other" ] || die "这个区域已有 gpu-hunter 的 VPC（${other}），和 VPC_CIDR 算出的 $cidr 不一致。改回原来的 VPC_CIDR，或先拆除这个区域。"
    if [ "$APPLY" -ne 1 ]; then plan "创建 VPC ${cidr}、子网、路由表、安全组和 S3 端点"; return 0; fi
    vpc=$(aws ec2 create-vpc --region "$r" --cidr-block "$cidr" --tag-specifications "$(tags_spec vpc gpu-hunter)" --query Vpc.VpcId --output text)
    aws ec2 wait vpc-available --region "$r" --vpc-ids "$vpc"
    aws ec2 modify-vpc-attribute --region "$r" --vpc-id "$vpc" --enable-dns-hostnames
    did "VPC $vpc $cidr"
  else skip "VPC $vpc $cidr"; fi

  # 每个可用区一个 /28，控制台里以后添加的机型不用再改网络。超过 4 个可用区时用同一槽位的第二个 /26
  offered=$(aws ec2 describe-availability-zones --region "$r" --filters Name=state,Values=available Name=zone-type,Values=availability-zone \
    --query 'AvailabilityZones[].ZoneId' --output text | tr '\t' '\n' | sort | grep . | head -8)
  if [ "$(echo "$offered" | wc -l | tr -d ' ')" -gt 4 ]; then
    extra=$(first aws ec2 describe-vpcs --region "$r" --vpc-ids "$vpc" --query "Vpcs[0].CidrBlockAssociationSet[?CidrBlock=='$net.64/26' && CidrBlockState.State!='disassociated'].CidrBlock | [0]" --output text)
    if [ -z "$extra" ]; then
      if [ "$APPLY" -ne 1 ]; then plan "给 VPC 追加网段 $net.64/26"; else
        aws ec2 associate-vpc-cidr-block --region "$r" --vpc-id "$vpc" --cidr-block "$net.64/26" >/dev/null
        for i in $(seq 1 30); do
          state=$(aws ec2 describe-vpcs --region "$r" --vpc-ids "$vpc" --query "Vpcs[0].CidrBlockAssociationSet[?CidrBlock=='$net.64/26'].CidrBlockState.State | [0]" --output text)
          [ "$state" = "associated" ] && break
          sleep 3
        done
        did "VPC 追加网段 $net.64/26"; fi
    else skip "VPC 网段 $net.64/26"; fi
  fi

  existing=$(aws ec2 describe-subnets --region "$r" --filters "Name=vpc-id,Values=$vpc" --query 'Subnets[].[AvailabilityZoneId,CidrBlock,SubnetId]' --output text)
  for azid in $offered; do
    if echo "$existing" | awk '{print $1}' | grep -qx "$azid"; then skip "子网 $azid"; continue; fi
    block=""
    for i in 0 16 32 48 64 80 96 112; do
      if ! echo "$existing" | awk '{print $2}' | grep -qx "$net.$i/28"; then block="$net.$i/28"; break; fi
    done
    if [ -z "$block" ]; then log "  网段已分完，$azid 不再建子网"; continue; fi
    if [ "$APPLY" -ne 1 ]; then plan "创建子网 $azid $block"; sub="(新建)"; else
      sub=$(aws ec2 create-subnet --region "$r" --vpc-id "$vpc" --availability-zone-id "$azid" --cidr-block "$block" \
        --tag-specifications "$(tags_spec subnet "gpu-hunter-$azid")" --query Subnet.SubnetId --output text)
      did "子网 $sub $azid $block"
    fi
    existing="$existing
$azid $block $sub"
  done

  rtb=$(first aws ec2 describe-route-tables --region "$r" --filters "Name=vpc-id,Values=$vpc" "Name=tag:app,Values=$APP" --query 'RouteTables[0].RouteTableId' --output text)
  if [ -z "$rtb" ]; then
    if [ "$APPLY" -ne 1 ]; then plan "创建路由表、安全组和 S3 端点"; return 0; fi
    rtb=$(aws ec2 create-route-table --region "$r" --vpc-id "$vpc" --tag-specifications "$(tags_spec route-table gpu-hunter)" --query RouteTable.RouteTableId --output text)
    did "路由表 $rtb"
  else skip "路由表 $rtb"; fi
  for sub in $(aws ec2 describe-subnets --region "$r" --filters "Name=vpc-id,Values=$vpc" --query 'Subnets[].SubnetId' --output text); do
    assoc=$(first aws ec2 describe-route-tables --region "$r" --filters "Name=association.subnet-id,Values=$sub" --query 'RouteTables[0].RouteTableId' --output text)
    if [ -z "$assoc" ]; then
      if [ "$APPLY" -ne 1 ]; then plan "关联子网 $sub 到 $rtb"; else
        aws ec2 associate-route-table --region "$r" --route-table-id "$rtb" --subnet-id "$sub" >/dev/null; did "关联 $sub"; fi
    fi
  done

  sg=$(first aws ec2 describe-security-groups --region "$r" --filters "Name=vpc-id,Values=$vpc" "Name=group-name,Values=gpu-hunter-access" --query 'SecurityGroups[0].GroupId' --output text)
  if [ -z "$sg" ]; then
    if [ "$APPLY" -ne 1 ]; then plan "创建安全组 gpu-hunter-access"; sg=""; else
      sg=$(aws ec2 create-security-group --region "$r" --group-name gpu-hunter-access --description "SSH from bastion; all traffic within group" \
        --vpc-id "$vpc" --tag-specifications "$(tags_spec security-group gpu-hunter-access)" --query GroupId --output text)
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
      --route-table-ids "$rtb" --tag-specifications "$(tags_spec vpc-endpoint gpu-hunter-s3)" >/dev/null
    did "S3 网关端点"
  else plan "创建 S3 网关端点（免费）"; fi
}

resolve_regions
for_each_region net_region
print_network
log "完成。下一步: ./04-compute.sh"
