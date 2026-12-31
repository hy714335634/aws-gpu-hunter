#!/usr/bin/env bash
# 第 1 步：IAM 角色和控制台的实例配置文件。IAM 是全局服务，执行一次即可（可重复执行）。
# 角色名带部署 ID；权限只覆盖本部署的表、函数和打了本部署标签的资源。
. "$(dirname "$0")/lib.sh"
usage() { echo "用法: ./01-iam.sh [--config 文件] [--apply]"; }
parse_args "$@"; load_config; check_account; resolve_deployment deploy

R=$CONTROL_REGION
A=$ACCOUNT_ID
TABLE_ARN="arn:aws:dynamodb:$R:$A:table/$TABLE_NAME"
INDEX_ARN="$TABLE_ARN/index/gsi1"
CONTROL_ARN="arn:aws:iam::$A:role/$PREFIX-control"                   # 控制器操作 EC2 用
CONSOLE_CONTROL_ARN="arn:aws:iam::$A:role/$PREFIX-console-control"   # 控制台操作 EC2 用
FAMILIES=$(families_json)
log "账号 ${A}，允许申请和预留的机型: $ALLOWED_FAMILIES"
[ -z "$PERMISSIONS_BOUNDARY" ] || log "所有角色加权限边界: $PERMISSIONS_BOUNDARY"
TOPICS=$(allowed_topics_json)
# 控制台能申请提额的配额：EC2 按需实例的 vCPU 配额（和 src/common/catalog.py 的 QUOTAS 一致）
QUOTA_CODES="L-DB2E81BA L-417A185B L-2C3B7624 L-1945791B L-6E869C2A L-74FC7D96 L-7295265B L-F7808C92 L-1216C47A"
QUOTA_ARNS=$(printf '%s\n' $QUOTA_CODES | jq -R --arg a "$A" '"arn:aws:servicequotas:*:\($a):ec2/\(.)"' | jq -sc .)

READ_WRITE='"dynamodb:GetItem","dynamodb:PutItem","dynamodb:UpdateItem","dynamodb:Query"'
# 操作记录只许追加
AUDIT_APPEND_ONLY="{\"Sid\":\"AuditAppendOnly\",\"Effect\":\"Deny\",\"Action\":[\"dynamodb:UpdateItem\",\"dynamodb:DeleteItem\"],\"Resource\":\"$TABLE_ARN\",\"Condition\":{\"ForAnyValue:StringEquals\":{\"dynamodb:LeadingKeys\":[\"AUDIT\"]}}}"

# 需要扮演控制台角色的其他身份（运行本机控制台的人、堡垒机账号里的角色）
for arn in ${CONSOLE_OPERATOR_ARNS:-}; do
  case "$arn" in
    arn:aws:iam::[0-9]*:role/*|arn:aws:iam::[0-9]*:user/*) ;;
    *) die "CONSOLE_OPERATOR_ARNS 只能是 IAM 角色或用户 ARN: $arn" ;;
  esac
done
OPERATORS=$(jq -nc --arg ops "${CONSOLE_OPERATOR_ARNS:-}" '$ops | split(" ") | map(select(length > 0))')

trust() { # trust <服务> [来源账号]
  if [ -n "${2:-}" ]; then
    jq -nc --arg s "$1" --arg a "$2" '{Version:"2012-10-17",Statement:[{Effect:"Allow",Principal:{Service:$s},Action:"sts:AssumeRole",Condition:{StringEquals:{"aws:SourceAccount":$a}}}]}'
  else
    jq -nc --arg s "$1" '{Version:"2012-10-17",Statement:[{Effect:"Allow",Principal:{Service:$s},Action:"sts:AssumeRole"}]}'
  fi
}
put_role() { # put_role 名称 信任策略 权限策略 [创建时另打的标签]。经 retry 调用时 set -e 不生效，所以用 && 串起来
  local name="$1" assume="$2" policy="$3" extra="${4:-[]}" boundary=()
  policy=$(echo "$policy" | jq -c .) || die "$name 的策略不是合法 JSON"
  if quiet_exists aws iam get-role --role-name "$name"; then
    owned aws iam list-role-tags --role-name "$name" || not_ours "IAM 角色 $name"
    if [ "$APPLY" -ne 1 ]; then plan "更新角色 $name"; return 0; fi
    aws iam update-assume-role-policy --role-name "$name" --policy-document "$assume" &&
      aws iam put-role-policy --role-name "$name" --policy-name "$name" --policy-document "$policy" &&
      { [ -z "$PERMISSIONS_BOUNDARY" ] || aws iam put-role-permissions-boundary --role-name "$name" --permissions-boundary "$PERMISSIONS_BOUNDARY"; } &&
      did "更新角色 $name"
  else
    if [ "$APPLY" -ne 1 ]; then plan "创建角色 $name"; return 0; fi
    [ -z "$PERMISSIONS_BOUNDARY" ] || boundary=(--permissions-boundary "$PERMISSIONS_BOUNDARY")
    aws iam create-role --role-name "$name" --assume-role-policy-document "$assume" --tags "$(jq -nc --argjson a "$(tag_list)" --argjson b "$extra" '$a + $b')" \
      ${boundary[@]+"${boundary[@]}"} >/dev/null &&
      aws iam put-role-policy --role-name "$name" --policy-name "$name" --policy-document "$policy" &&
      did "创建角色 $name"
  fi
}
logs_statement() { # 函数名
  printf '{"Effect":"Allow","Action":["logs:CreateLogGroup","logs:CreateLogStream","logs:PutLogEvents"],"Resource":["arn:aws:logs:*:%s:log-group:/aws/lambda/%s","arn:aws:logs:*:%s:log-group:/aws/lambda/%s:*"]}' "$A" "$1" "$A" "$1"
}
assume_role() { printf '{"Effect":"Allow","Action":"sts:AssumeRole","Resource":"%s"}' "$1"; }
# mine_cond <条件键前缀> [附加条件 JSON]：只放行本部署的资源。旧版本部署只认没有部署标签的
mine_cond() {
  local more="${2:-}"
  [ -n "$more" ] || more='{}'
  jq -nc --arg p "$1" --arg app "$APP" --arg key "$DEPLOY_TAG" --arg id "$DEPLOYMENT_ID" --argjson more "$more" '
    ($more | .StringEquals += {($p + "/app"): $app})
    | if $id == "" then .Null += {($p + "/" + $key): "true"} else .StringEquals[$p + "/" + $key] = $id end'
}

# 控制台在 EC2 上用 console-role（实例角色），在本机由 CONSOLE_OPERATOR_ARNS 里的人扮演 operator-role，
# 两者权限相同，只是后者不能读访问令牌。装到 EC2 上时还会给实例角色挂 AmazonSSMManagedInstanceCore，
# 那个托管策略能读账号里所有 SSM 参数，这里用显式 Deny 收回
CONSOLE_STATEMENTS="{\"Effect\":\"Allow\",\"Action\":[$READ_WRITE,\"dynamodb:DeleteItem\"],\"Resource\":[\"$TABLE_ARN\",\"$INDEX_ARN\"]},
  $AUDIT_APPEND_ONLY,
  $(assume_role "$CONSOLE_CONTROL_ARN"),
  {\"Sid\":\"ListTopics\",\"Effect\":\"Allow\",\"Action\":\"sns:ListTopics\",\"Resource\":\"*\"},
  {\"Effect\":\"Allow\",\"Action\":\"sns:GetTopicAttributes\",\"Resource\":$TOPICS}"
put_role "$PREFIX-console-role" "$(trust ec2.amazonaws.com)" "$(cat <<EOF
{"Version":"2012-10-17","Statement":[
  $CONSOLE_STATEMENTS,
  {"Effect":"Allow","Action":"ssm:GetParameter","Resource":"arn:aws:ssm:$R:$A:parameter/$PREFIX/api-token"},
  {"Sid":"NoOtherParameters","Effect":"Deny","Action":["ssm:GetParameter","ssm:GetParameters","ssm:GetParameterHistory","ssm:GetParametersByPath"],
   "NotResource":["arn:aws:ssm:$R:$A:parameter/$PREFIX/api-token","arn:aws:ssm:*::parameter/aws/service/*"]}
]}
EOF
)"
OPERATOR_ARN=""
if [ "$OPERATORS" != "[]" ]; then
  OPERATOR_ARN="arn:aws:iam::$A:role/$PREFIX-operator-role"
  put_role "$PREFIX-operator-role" "$(jq -nc --argjson ops "$OPERATORS" '{Version:"2012-10-17",Statement:[{Effect:"Allow",Principal:{AWS:$ops},Action:"sts:AssumeRole"}]}')" \
    "{\"Version\":\"2012-10-17\",\"Statement\":[$CONSOLE_STATEMENTS]}"
elif quiet_exists aws iam get-role --role-name "$PREFIX-operator-role" && owned aws iam list-role-tags --role-name "$PREFIX-operator-role"; then
  # 清空了 CONSOLE_OPERATOR_ARNS 就收回访问
  if [ "$APPLY" -ne 1 ]; then plan "删除角色 $PREFIX-operator-role（CONSOLE_OPERATOR_ARNS 为空）"; else
    aws iam delete-role-policy --role-name "$PREFIX-operator-role" --policy-name "$PREFIX-operator-role"
    aws iam delete-role --role-name "$PREFIX-operator-role"
    did "删除角色 $PREFIX-operator-role（CONSOLE_OPERATOR_ARNS 为空）"
  fi
fi

# 控制台 EC2 用的实例配置文件
PROFILE="$PREFIX-console"
if quiet_exists aws iam get-instance-profile --instance-profile-name "$PROFILE"; then
  owned aws iam get-instance-profile --instance-profile-name "$PROFILE" --query InstanceProfile || not_ours "实例配置文件 $PROFILE"
  skip "实例配置文件 $PROFILE"
elif [ "$APPLY" -eq 1 ]; then
  aws iam create-instance-profile --instance-profile-name "$PROFILE" --tags "$(tag_list)" >/dev/null
  aws iam add-role-to-instance-profile --instance-profile-name "$PROFILE" --role-name "$PREFIX-console-role"
  did "实例配置文件 $PROFILE"
else plan "创建实例配置文件 $PROFILE"; fi

put_role "$PREFIX-controller-role" "$(trust lambda.amazonaws.com)" "$(cat <<EOF
{"Version":"2012-10-17","Statement":[
  $(logs_statement "$PREFIX-controller"),
  {"Effect":"Allow","Action":[$READ_WRITE],"Resource":["$TABLE_ARN","$INDEX_ARN"]},
  $AUDIT_APPEND_ONLY,
  {"Effect":"Allow","Action":["dynamodb:DescribeStream","dynamodb:GetRecords","dynamodb:GetShardIterator","dynamodb:ListStreams"],"Resource":"$TABLE_ARN/stream/*"},
  $(assume_role "$CONTROL_ARN"),
  {"Effect":"Allow","Action":"sns:Publish","Resource":$TOPICS},
  {"Effect":"Allow","Action":"ssm:GetParameter","Resource":"arn:aws:ssm:$R:$A:parameter/$PREFIX/webhook-url"}
]}
EOF
)"

put_role "$PREFIX-scheduler-role" "$(trust scheduler.amazonaws.com "$A")" "$(cat <<EOF
{"Version":"2012-10-17","Statement":[
  {"Effect":"Allow","Action":"lambda:InvokeFunction","Resource":"arn:aws:lambda:$R:$A:function:$PREFIX-controller"}
]}
EOF
)"

PASS_ROLE=""
if [ -n "$INSTANCE_PROFILE_ROLE" ]; then
  PASS_ROLE=",{\"Sid\":\"PassInstanceRole\",\"Effect\":\"Allow\",\"Action\":\"iam:PassRole\",\"Resource\":\"arn:aws:iam::$A:role/$INSTANCE_PROFILE_ROLE\",\"Condition\":{\"StringEquals\":{\"iam:PassedToService\":\"ec2.amazonaws.com\"}}}"
fi
KMS_KEY=""
if [ -n "$EBS_KMS_KEY_ALIAS" ]; then
  # 只能用带这个别名的密钥加密根盘
  alias_is="\"ForAnyValue:StringEquals\":{\"kms:ResourceAliases\":\"$EBS_KMS_KEY_ALIAS\"}"
  # 只能经 EC2 使用这把密钥，函数自己不能直接解密
  via="\"StringLike\":{\"kms:ViaService\":\"ec2.*.amazonaws.com\"}"
  KMS_KEY=",{\"Sid\":\"EbsKey\",\"Effect\":\"Allow\",\"Action\":[\"kms:Decrypt\",\"kms:DescribeKey\",\"kms:GenerateDataKeyWithoutPlaintext\",\"kms:ReEncrypt*\"],\"Resource\":\"arn:aws:kms:*:$A:key/*\",\"Condition\":{$alias_is,$via}},"
  KMS_KEY="$KMS_KEY{\"Sid\":\"EbsKeyGrant\",\"Effect\":\"Allow\",\"Action\":\"kms:CreateGrant\",\"Resource\":\"arn:aws:kms:*:$A:key/*\",\"Condition\":{$alias_is,$via,\"Bool\":{\"kms:GrantIsForAWSResource\":\"true\"}}}"
fi
# 实例申请函数：只能在本部署的子网、安全组和启动模板上开放行的机型，镜像限 Amazon 的或本账号带 app 标签的。
# Deny 挡住公有子网、公网 IP、IMDSv1 和本账号其他快照，并且不让它改全局设置、机型目录、操作记录和指令
put_role "$PREFIX-worker-role" "$(trust lambda.amazonaws.com)" "$(cat <<EOF
{"Version":"2012-10-17","Statement":[
  $(logs_statement "$PREFIX-worker"),
  {"Sid":"Instance","Effect":"Allow","Action":"ec2:RunInstances","Resource":"arn:aws:ec2:*:$A:instance/*",
   "Condition":$(mine_cond aws:RequestTag "{\"StringLike\":{\"ec2:InstanceType\":$FAMILIES}}")},
  {"Sid":"Volume","Effect":"Allow","Action":"ec2:RunInstances","Resource":"arn:aws:ec2:*:$A:volume/*",
   "Condition":$(mine_cond aws:RequestTag)},
  {"Sid":"OurNetworkAndTemplates","Effect":"Allow","Action":"ec2:RunInstances",
   "Resource":["arn:aws:ec2:*:$A:subnet/*","arn:aws:ec2:*:$A:security-group/*","arn:aws:ec2:*:$A:launch-template/*"],
   "Condition":$(mine_cond ec2:ResourceTag)},
  {"Sid":"NeverInPublicSubnet","Effect":"Deny","Action":"ec2:RunInstances","Resource":"arn:aws:ec2:*:$A:subnet/*",
   "Condition":{"StringEquals":{"ec2:ResourceTag/gpu-hunter:tier":"public"}}},
  {"Sid":"NeverPublicIp","Effect":"Deny","Action":"ec2:RunInstances","Resource":"arn:aws:ec2:*:$A:network-interface/*",
   "Condition":{"Bool":{"ec2:AssociatePublicIpAddress":"true"}}},
  {"Sid":"RequireImdsv2","Effect":"Deny","Action":"ec2:RunInstances","Resource":"arn:aws:ec2:*:$A:instance/*",
   "Condition":{"StringEquals":{"ec2:MetadataHttpTokens":"optional"}}},
  {"Sid":"OtherLaunchResources","Effect":"Allow","Action":"ec2:RunInstances",
   "Resource":["arn:aws:ec2:*:$A:network-interface/*","arn:aws:ec2:*:$A:key-pair/*","arn:aws:ec2:*::snapshot/*"]},
  {"Sid":"AmazonImages","Effect":"Allow","Action":"ec2:RunInstances","Resource":"arn:aws:ec2:*::image/*",
   "Condition":{"StringEquals":{"ec2:Owner":"amazon"}}},
  {"Sid":"OurTaggedImages","Effect":"Allow","Action":"ec2:RunInstances","Resource":"arn:aws:ec2:*::image/*",
   "Condition":{"StringEquals":{"ec2:Owner":"$A","ec2:ResourceTag/app":"$APP"}}},
  {"Sid":"NoOtherOwnSnapshots","Effect":"Deny","Action":"ec2:RunInstances","Resource":"arn:aws:ec2:*::snapshot/*",
   "Condition":{"StringEquals":{"ec2:Owner":"$A"},"StringNotEquals":{"ec2:ResourceTag/app":"$APP"}}},
  {"Sid":"TagAtLaunch","Effect":"Allow","Action":"ec2:CreateTags",
   "Resource":["arn:aws:ec2:*:$A:instance/*","arn:aws:ec2:*:$A:volume/*"],
   "Condition":{"StringEquals":{"ec2:CreateAction":"RunInstances"}}},
  {"Sid":"Describe","Effect":"Allow","Action":["ec2:DescribeInstances","ec2:DescribeImages"],"Resource":"*"},
  {"Sid":"ResolveAmi","Effect":"Allow","Action":"ssm:GetParameters","Resource":"arn:aws:ssm:*::parameter/aws/service/*"},
  {"Sid":"SharedTable","Effect":"Allow","Action":[$READ_WRITE,"dynamodb:DeleteItem"],"Resource":["$TABLE_ARN","$INDEX_ARN"]},
  {"Sid":"NoConfigWrites","Effect":"Deny","Action":["dynamodb:PutItem","dynamodb:UpdateItem","dynamodb:DeleteItem"],"Resource":"$TABLE_ARN",
   "Condition":{"ForAnyValue:StringLike":{"dynamodb:LeadingKeys":["SETTINGS","TYPE#*","AUDIT","KICK"]}}}
  $PASS_ROLE$KMS_KEY
]}
EOF
)"

put_role "$PREFIX-sfn-role" "$(trust states.amazonaws.com "$A")" "$(cat <<EOF
{"Version":"2012-10-17","Statement":[
  {"Effect":"Allow","Action":"lambda:InvokeFunction","Resource":["arn:aws:lambda:*:$A:function:$PREFIX-worker","arn:aws:lambda:*:$A:function:$PREFIX-worker:*"]},
  {"Effect":"Allow","Action":"states:StartExecution","Resource":"arn:aws:states:*:$A:stateMachine:$PREFIX-loop"}
]}
EOF
)"

# 操作 EC2 的角色分两个：控制器用的能启动区域轮询、建和取消容量预留、释放超时未确认的超额实例；控制台用的能改启动模板、释放实例、申请配额
MINE_ONLY="\"Condition\":$(mine_cond aws:ResourceTag)"
DESCRIBE='"ec2:DescribeInstances","ec2:DescribeInstanceTypes","ec2:DescribeInstanceTypeOfferings","ec2:DescribeAvailabilityZones","ec2:GetSpotPlacementScores","pricing:GetProducts","servicequotas:GetServiceQuota"'
RESERVE_COND=$(mine_cond aws:RequestTag "{\"StringLikeIfExists\":{\"ec2:InstanceType\":$FAMILIES},\"NumericLessThanEqualsIfExists\":{\"ec2:InstanceCount\":\"1\"}}")
CONTROL_POLICY=$(cat <<EOF
{"Version":"2012-10-17","Statement":[
  {"Sid":"Loops","Effect":"Allow","Action":"states:StartExecution","Resource":"arn:aws:states:*:$A:stateMachine:$PREFIX-loop"},
  {"Sid":"Read","Effect":"Allow","Action":[$DESCRIBE,"ec2:DescribeCapacityReservations"],"Resource":"*"},
  {"Sid":"ProbeOutput","Effect":"Allow","Action":"ec2:GetConsoleOutput","Resource":"arn:aws:ec2:*:$A:instance/*",$MINE_ONLY},
  {"Sid":"ReleaseSurplusInstances","Effect":"Allow","Action":"ec2:TerminateInstances","Resource":"arn:aws:ec2:*:$A:instance/*",$MINE_ONLY},
  {"Sid":"CreateReservation","Effect":"Allow","Action":"ec2:CreateCapacityReservation","Resource":"arn:aws:ec2:*:$A:capacity-reservation/*",
   "Condition":$RESERVE_COND},
  {"Sid":"TagReservation","Effect":"Allow","Action":"ec2:CreateTags","Resource":"arn:aws:ec2:*:$A:capacity-reservation/*",
   "Condition":{"StringEquals":{"ec2:CreateAction":"CreateCapacityReservation"}}},
  {"Sid":"BindAndCancelReservation","Effect":"Allow","Action":["ec2:ModifyInstanceCapacityReservationAttributes","ec2:CancelCapacityReservation"],
   "Resource":["arn:aws:ec2:*:$A:instance/*","arn:aws:ec2:*:$A:capacity-reservation/*"],$MINE_ONLY}
]}
EOF
)
CONSOLE_CONTROL_POLICY=$(cat <<EOF
{"Version":"2012-10-17","Statement":[
  {"Sid":"Read","Effect":"Allow","Action":[$DESCRIBE,"ec2:DescribeImages","ec2:DescribeLaunchTemplates","ec2:DescribeLaunchTemplateVersions","ec2:DescribeSecurityGroups","ec2:DescribeKeyPairs","servicequotas:ListRequestedServiceQuotaChangeHistoryByQuota"],"Resource":"*"},
  {"Sid":"AmiParameters","Effect":"Allow","Action":["ssm:GetParameter","ssm:GetParameters"],"Resource":"arn:aws:ssm:*::parameter/aws/service/*"},
  {"Sid":"Templates","Effect":"Allow","Action":["ec2:CreateLaunchTemplateVersion","ec2:ModifyLaunchTemplate"],"Resource":"arn:aws:ec2:*:$A:launch-template/*",$MINE_ONLY},
  {"Sid":"ReleaseOurInstances","Effect":"Allow","Action":"ec2:TerminateInstances","Resource":"arn:aws:ec2:*:$A:instance/*",$MINE_ONLY},
  {"Sid":"ProbeOutput","Effect":"Allow","Action":"ec2:GetConsoleOutput","Resource":"arn:aws:ec2:*:$A:instance/*",$MINE_ONLY},
  {"Sid":"QuotaRequests","Effect":"Allow","Action":"servicequotas:RequestServiceQuotaIncrease","Resource":$QUOTA_ARNS},
  {"Sid":"QuotaServiceRole","Effect":"Allow","Action":"iam:CreateServiceLinkedRole","Resource":"arn:aws:iam::$A:role/aws-service-role/servicequotas.amazonaws.com/*",
   "Condition":{"StringEquals":{"iam:AWSServiceName":"servicequotas.amazonaws.com"}}}
]}
EOF
)
trust_roles() { jq -nc '{Version:"2012-10-17",Statement:[{Effect:"Allow",Principal:{AWS:[$ARGS.positional[] | select(. != "")]},Action:"sts:AssumeRole"}]}' --args "$@"; }
# 这套部署的控制面区域和网段记在这个角色上：别的配置文件来部署或拆除时据此发现用错了。建角色时就带上，中途停下也认得出
RECORD=$(jq -nc --arg r "$R" --arg c "$VPC_CIDR" '[{Key:"gpu-hunter:control-region",Value:$r},{Key:"gpu-hunter:vpc-cidr",Value:$c}]')
# 被信任的角色刚建好时，信任策略可能要等几秒才认
retry put_role "$PREFIX-control" "$(trust_roles "arn:aws:iam::$A:role/$PREFIX-controller-role")" "$CONTROL_POLICY" "$RECORD"
retry put_role "$PREFIX-console-control" "$(trust_roles "arn:aws:iam::$A:role/$PREFIX-console-role" "$OPERATOR_ARN")" "$CONSOLE_CONTROL_POLICY"
[ "$APPLY" -ne 1 ] || aws iam tag-role --role-name "$PREFIX-control" --tags "$RECORD"   # 已有的角色补上或更新
log "完成。下一步: ./02-control.sh"
