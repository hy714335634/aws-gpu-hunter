#!/usr/bin/env bash
# 第 5 步：把各区域的资源 ID 和全局设置写进状态表，再让控制器查询机型规格、支持的可用区、价格和初始权重。
# 资源 ID 每次刷新；启用开关、权重、密钥对、模板版本和通知设置只在没有时写入，不覆盖控制台里改过的值。
# 附加标签、放行的机型和通知主题每次按配置写入。轮询间隔、请求速率、单次运行时间、超额确认时间、台数上限、有效期、
# 闲置检测和堡垒机地址：首次部署写入，
# 之后只有 config.env 里改了值才覆盖控制台里的设置。
# 实例只开在私有子网里，放 NAT 的公有子网不写进区域配置。
# 初始权重 = 0.5 × Spot placement score/10 + 0.3 × min(支持的可用区数, 4)/4。之后在控制台改。
. "$(dirname "$0")/lib.sh"
usage() { echo "用法: ./05-seed.sh [--config 文件] [--region 区域]... [--apply]"; }
parse_args "$@"; load_config; check_account; resolve_deployment deploy

R=$CONTROL_REGION
A=$ACCOUNT_ID
write_item() { # pk sk 表达式 名称JSON 值JSON
  aws dynamodb update-item --region $R --table-name $TABLE_NAME \
    --key "$(jq -nc --arg p "$1" --arg s "$2" '{pk:{S:$p},sk:{S:$s}}')" \
    --update-expression "$3" --expression-attribute-names "$4" --expression-attribute-values "$5"
}
put_fields() { # pk sk 始终覆盖的字段JSON 仅缺省时写入的字段JSON
  local built
  built=$(jq -nc --argjson s "$3" --argjson k "$4" '
    ($s | to_entries) as $s | ($k | to_entries) as $k |
    { expr: ("SET " + ([range($s|length) | "#s\(.) = :s\(.)"] + [range($k|length) | "#k\(.) = if_not_exists(#k\(.), :k\(.))"] | join(", "))),
      names: ([range($s|length) | {key:"#s\(.)", value:$s[.].key}] + [range($k|length) | {key:"#k\(.)", value:$k[.].key}] | from_entries),
      values: ([range($s|length) | {key:":s\(.)", value:$s[.].value}] + [range($k|length) | {key:":k\(.)", value:$k[.].value}] | from_entries) }')
  write_item "$1" "$2" "$(echo "$built" | jq -r .expr)" "$(echo "$built" | jq -c .names)" "$(echo "$built" | jq -c .values | to_ddb)"
}

seed_region() {
  local r="$1" vpc sg subnets lt machine set_json keep_json
  vpc=$(first aws ec2 describe-vpcs --region "$r" --filters "${OURS[@]}" "Name=cidr,Values=$(region_net "$r").0/26" --query "Vpcs$MINE.VpcId | [0]" --output text)
  if [ -z "$vpc" ]; then log "  还没有网络，跳过"; return 0; fi
  sg=$(first aws ec2 describe-security-groups --region "$r" --filters "Name=vpc-id,Values=$vpc" "Name=group-name,Values=$PREFIX-access" --query 'SecurityGroups[0].GroupId' --output text)
  subnets=$(private_subnets "$r" "$vpc" | jq -c 'map({az_id:.AvailabilityZoneId, az_name:.AvailabilityZone, subnet_id:.SubnetId}) | sort_by(.az_id)')
  lt=$(first aws ec2 describe-launch-templates --region "$r" --filters "Name=launch-template-name,Values=$PREFIX" --query 'LaunchTemplates[0].LaunchTemplateId' --output text)
  machine="arn:aws:states:$r:$A:stateMachine:$PREFIX-loop"
  exists aws stepfunctions describe-state-machine --region "$r" --state-machine-arn "$machine" || machine=""
  if [ "$APPLY" -ne 1 ]; then plan "写入区域配置（VPC ${vpc}，模板 ${lt:-无}，状态机 ${machine:-无}）"; return 0; fi
  set_json=$(jq -nc --arg r "$r" --arg vpc "$vpc" --arg sg "$sg" --arg sm "$machine" --argjson subnets "$subnets" --arg now "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    '{region:$r, gsi1pk:"REGION", gsi1sk:$r, vpc_id:$vpc, security_group_id:$sg, state_machine_arn:$sm, subnets:$subnets, updated_at:$now}')
  keep_json=$(jq -nc --arg key "$KEY_NAME" --arg lt "$lt" --arg name "$PREFIX" \
    '{enabled:true, weights:{}, launched:{}, tags:{}, key_name:$key} + (if $lt == "" then {} else {template:{id:$lt, name:$name, version:"$Default"}} end)')
  put_fields "REGION#$r" CONFIG "$set_json" "$keep_json"
  did "区域配置"
}

resolve_regions
log "1/3 区域资源"
for_each_region seed_region

log "2/3 全局设置"
TOPIC_ARN="arn:aws:sns:$R:$A:$PREFIX-notify"
if [ "$APPLY" -eq 1 ]; then
  current=$(aws dynamodb get-item --region $R --table-name $TABLE_NAME --key '{"pk":{"S":"SETTINGS"},"sk":{"S":"GLOBAL"}}' \
    --consistent-read --query Item --output json)
  merged=$(merge_console_defaults "$(printf '%s' "${current:-null}" | from_ddb)" "$(console_defaults_json)")
  set_json=$(jq -nc --arg role "arn:aws:iam::$A:role/$PREFIX-console-control" --arg a "$A" --arg id "$DEPLOYMENT_ID" \
    --argjson fams "$(families_json)" --argjson tags "$EXTRA_TAGS_JSON" --argjson topics "$(allowed_topics_json)" --argjson merged "$merged" \
    '{control_role_arn:$role, account:$a, deployment_id:$id, allowed_families:$fams, extra_tags:$tags, allowed_topics:$topics} + $merged')
  keep_json=$(jq -nc --arg topic "$TOPIC_ARN" '{notify:{topic_arn:$topic}}')
  put_fields SETTINGS GLOBAL "$set_json" "$keep_json"
  did "全局设置"
else plan "写入全局设置（账号、control role、放行的机型和通知主题、附加标签、控制台默认值、堡垒机 ${BASTION_HOST:-未配置}）"; fi

log "3/3 机型目录（规格、支持的可用区、价格、初始权重）"
if [ "$APPLY" -eq 1 ]; then
  OUT=$(mktemp); trap 'rm -f "$OUT"' EXIT
  payload=$(printf '%s\n' $INSTANCE_TYPES | jq -R . | jq -sc '{action:"discover", types:.}')
  err=$(aws lambda invoke --region $R --function-name "$PREFIX-controller" --cli-binary-format raw-in-base64-out \
    --payload "$payload" --cli-read-timeout 310 --query FunctionError --output text "$OUT")
  [ "$err" = "None" ] || die "控制器查询机型失败: $(cat "$OUT")"
  jq -r '.types | to_entries[] | "  \(.key): " + (if .value.ok then "\(.value.regions) 个区域支持，\(.value.priced) 个查到价格，\(.value.vcpus) vCPU" else .value.error end)' "$OUT" >&2
  unreachable=$(jq -r '.unreachable | join(" ")' "$OUT")
  [ -z "$unreachable" ] || log "  这些区域查询失败: $unreachable"
  write_item KICK "$(date +%s)#seed" "SET #a = :a, #t = :t" '{"#a":"action","#t":"ttl"}' \
    "$(jq -nc --arg ttl "$(($(date +%s) + 3600))" '{":a":{S:"dispatch"},":t":{N:$ttl}}')"
  log "完成。启动控制台: ./run-local.sh（本机）或 ./06-console.sh（EC2）"
else
  plan "让控制器查询这些机型: $INSTANCE_TYPES"
  log "演练结束。确认后加 --apply。"
fi
