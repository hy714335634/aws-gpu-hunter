#!/usr/bin/env bash
# 第 1 步：IAM 角色和控制台的实例配置文件。IAM 是全局服务，执行一次即可（可重复执行）。
. "$(dirname "$0")/lib.sh"
usage() { echo "用法: ./01-iam.sh [--config 文件] [--apply]"; }
parse_args "$@"; load_config; check_account

R=$CONTROL_REGION
A=$ACCOUNT_ID
TABLE_ARN="arn:aws:dynamodb:$R:$A:table/$TABLE_NAME"
INDEX_ARN="$TABLE_ARN/index/gsi1"
CONTROL_ARN="arn:aws:iam::$A:role/gpu-hunter-control"
FAMILIES=$(families_json)
log "账号 ${A}，允许申请的机型: $ALLOWED_FAMILIES"

READ_WRITE='"dynamodb:GetItem","dynamodb:BatchGetItem","dynamodb:PutItem","dynamodb:UpdateItem","dynamodb:DeleteItem","dynamodb:Query","dynamodb:ConditionCheckItem"'

# 需要扮演控制台角色的其他身份（例如堡垒机账号里的角色）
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
put_role() { # put_role 名称 信任策略 权限策略
  local name="$1" assume="$2" policy="$3"
  policy=$(echo "$policy" | jq -c .) || die "$name 的策略不是合法 JSON"
  if quiet_exists aws iam get-role --role-name "$name"; then
    if [ "$APPLY" -ne 1 ]; then plan "更新角色 $name"; return 0; fi
    aws iam update-assume-role-policy --role-name "$name" --policy-document "$assume"
    aws iam put-role-policy --role-name "$name" --policy-name "$name" --policy-document "$policy"
    did "更新角色 $name"
  else
    if [ "$APPLY" -ne 1 ]; then plan "创建角色 $name"; return 0; fi
    aws iam create-role --role-name "$name" --assume-role-policy-document "$assume" --tags "Key=app,Value=$APP" >/dev/null
    aws iam put-role-policy --role-name "$name" --policy-name "$name" --policy-document "$policy"
    did "创建角色 $name"
  fi
}
logs_statement() { # 函数名
  printf '{"Effect":"Allow","Action":["logs:CreateLogGroup","logs:CreateLogStream","logs:PutLogEvents"],"Resource":["arn:aws:logs:*:%s:log-group:/aws/lambda/%s","arn:aws:logs:*:%s:log-group:/aws/lambda/%s:*"]}' "$A" "$1" "$A" "$1"
}
assume_control() { printf '{"Effect":"Allow","Action":"sts:AssumeRole","Resource":"%s"}' "$CONTROL_ARN"; }

CONSOLE_TRUST=$(jq -nc --argjson ops "$OPERATORS" '{Version:"2012-10-17",Statement:(
  [{Effect:"Allow",Principal:{Service:"ec2.amazonaws.com"},Action:"sts:AssumeRole"}]
  + (if ($ops|length) > 0 then [{Effect:"Allow",Principal:{AWS:$ops},Action:"sts:AssumeRole"}] else [] end))}')
put_role gpu-hunter-console-role "$CONSOLE_TRUST" "$(cat <<EOF
{"Version":"2012-10-17","Statement":[
  {"Effect":"Allow","Action":[$READ_WRITE],"Resource":["$TABLE_ARN","$INDEX_ARN"]},
  $(assume_control),
  {"Effect":"Allow","Action":"ssm:GetParameter","Resource":"arn:aws:ssm:$R:$A:parameter/gpu-hunter/api-token"},
  {"Sid":"ListTopics","Effect":"Allow","Action":"sns:ListTopics","Resource":"*"},
  {"Effect":"Allow","Action":"sns:GetTopicAttributes","Resource":"arn:aws:sns:*:$A:*"}
]}
EOF
)"

# 控制台 EC2 用的实例配置文件
if quiet_exists aws iam get-instance-profile --instance-profile-name gpu-hunter-console; then skip "实例配置文件 gpu-hunter-console"
elif [ "$APPLY" -eq 1 ]; then
  aws iam create-instance-profile --instance-profile-name gpu-hunter-console --tags "Key=app,Value=$APP" >/dev/null
  aws iam add-role-to-instance-profile --instance-profile-name gpu-hunter-console --role-name gpu-hunter-console-role
  did "实例配置文件 gpu-hunter-console"
else plan "创建实例配置文件 gpu-hunter-console"; fi

put_role gpu-hunter-controller-role "$(trust lambda.amazonaws.com)" "$(cat <<EOF
{"Version":"2012-10-17","Statement":[
  $(logs_statement gpu-hunter-controller),
  {"Effect":"Allow","Action":[$READ_WRITE],"Resource":["$TABLE_ARN","$INDEX_ARN"]},
  {"Effect":"Allow","Action":["dynamodb:DescribeStream","dynamodb:GetRecords","dynamodb:GetShardIterator","dynamodb:ListStreams"],"Resource":"$TABLE_ARN/stream/*"},
  $(assume_control),
  {"Effect":"Allow","Action":"sns:Publish","Resource":"arn:aws:sns:*:$A:*"},
  {"Effect":"Allow","Action":"ssm:GetParameter","Resource":"arn:aws:ssm:$R:$A:parameter/gpu-hunter/webhook-url"}
]}
EOF
)"

put_role gpu-hunter-scheduler-role "$(trust scheduler.amazonaws.com "$A")" "$(cat <<EOF
{"Version":"2012-10-17","Statement":[
  {"Effect":"Allow","Action":"lambda:InvokeFunction","Resource":"arn:aws:lambda:$R:$A:function:gpu-hunter-controller"}
]}
EOF
)"

PASS_ROLE=""
if [ -n "${INSTANCE_PROFILE_ROLE:-}" ]; then
  PASS_ROLE=",{\"Sid\":\"PassInstanceRole\",\"Effect\":\"Allow\",\"Action\":\"iam:PassRole\",\"Resource\":\"arn:aws:iam::$A:role/$INSTANCE_PROFILE_ROLE\",\"Condition\":{\"StringEquals\":{\"iam:PassedToService\":\"ec2.amazonaws.com\"}}}"
fi
put_role gpu-hunter-worker-role "$(trust lambda.amazonaws.com)" "$(cat <<EOF
{"Version":"2012-10-17","Statement":[
  $(logs_statement gpu-hunter-worker),
  {"Sid":"Instance","Effect":"Allow","Action":"ec2:RunInstances","Resource":"arn:aws:ec2:*:$A:instance/*",
   "Condition":{"StringLike":{"ec2:InstanceType":$FAMILIES},"StringEquals":{"aws:RequestTag/app":"$APP"}}},
  {"Sid":"Volume","Effect":"Allow","Action":"ec2:RunInstances","Resource":"arn:aws:ec2:*:$A:volume/*",
   "Condition":{"StringEquals":{"aws:RequestTag/app":"$APP"}}},
  {"Sid":"OurNetworkAndTemplates","Effect":"Allow","Action":"ec2:RunInstances",
   "Resource":["arn:aws:ec2:*:$A:subnet/*","arn:aws:ec2:*:$A:security-group/*","arn:aws:ec2:*:$A:launch-template/*"],
   "Condition":{"StringEquals":{"ec2:ResourceTag/app":"$APP"}}},
  {"Sid":"OtherLaunchResources","Effect":"Allow","Action":"ec2:RunInstances",
   "Resource":["arn:aws:ec2:*:$A:network-interface/*","arn:aws:ec2:*:$A:key-pair/*","arn:aws:ec2:*::snapshot/*"]},
  {"Sid":"ImagesFromAmazonOrSelf","Effect":"Allow","Action":"ec2:RunInstances","Resource":"arn:aws:ec2:*::image/*",
   "Condition":{"StringEquals":{"ec2:Owner":["amazon","$A"]}}},
  {"Sid":"TagAtLaunch","Effect":"Allow","Action":"ec2:CreateTags",
   "Resource":["arn:aws:ec2:*:$A:instance/*","arn:aws:ec2:*:$A:volume/*"],
   "Condition":{"StringEquals":{"ec2:CreateAction":"RunInstances"}}},
  {"Sid":"Describe","Effect":"Allow","Action":["ec2:DescribeInstances","ec2:DescribeImages"],"Resource":"*"},
  {"Sid":"ResolveAmi","Effect":"Allow","Action":"ssm:GetParameters","Resource":"arn:aws:ssm:*::parameter/aws/service/*"},
  {"Sid":"SharedTable","Effect":"Allow","Action":[$READ_WRITE],"Resource":["$TABLE_ARN","$INDEX_ARN"]}
  $PASS_ROLE
]}
EOF
)"

put_role gpu-hunter-sfn-role "$(trust states.amazonaws.com "$A")" "$(cat <<EOF
{"Version":"2012-10-17","Statement":[
  {"Effect":"Allow","Action":"lambda:InvokeFunction","Resource":["arn:aws:lambda:*:$A:function:gpu-hunter-worker","arn:aws:lambda:*:$A:function:gpu-hunter-worker:*"]},
  {"Effect":"Allow","Action":"states:StartExecution","Resource":"arn:aws:states:*:$A:stateMachine:gpu-hunter-loop"}
]}
EOF
)"

# 控制台、控制器扮演这个角色操作 EC2
CONTROL_TRUST=$(jq -nc --arg a "arn:aws:iam::$A:role/gpu-hunter-console-role" --arg b "arn:aws:iam::$A:role/gpu-hunter-controller-role" --argjson ops "$OPERATORS" \
  '{Version:"2012-10-17",Statement:[{Effect:"Allow",Principal:{AWS:([$a,$b] + $ops)},Action:"sts:AssumeRole"}]}')
OURS="\"Condition\":{\"StringEquals\":{\"aws:ResourceTag/app\":\"$APP\"}}"
CONTROL_POLICY=$(cat <<EOF
{"Version":"2012-10-17","Statement":[
  {"Sid":"Loops","Effect":"Allow","Action":"states:StartExecution","Resource":"arn:aws:states:*:$A:stateMachine:gpu-hunter-loop"},
  {"Sid":"Read","Effect":"Allow","Action":["ec2:DescribeInstances","ec2:DescribeInstanceTypes","ec2:DescribeInstanceTypeOfferings","ec2:DescribeAvailabilityZones","ec2:DescribeImages","ec2:DescribeLaunchTemplates","ec2:DescribeLaunchTemplateVersions","ec2:DescribeSecurityGroups","ec2:DescribeKeyPairs","ec2:DescribeCapacityReservations","ec2:GetSpotPlacementScores","pricing:GetProducts","servicequotas:GetServiceQuota","servicequotas:ListRequestedServiceQuotaChangeHistoryByQuota"],"Resource":"*"},
  {"Sid":"AmiParameters","Effect":"Allow","Action":["ssm:GetParameter","ssm:GetParameters"],"Resource":"arn:aws:ssm:*::parameter/aws/service/*"},
  {"Sid":"Templates","Effect":"Allow","Action":["ec2:CreateLaunchTemplateVersion","ec2:ModifyLaunchTemplate"],"Resource":"arn:aws:ec2:*:$A:launch-template/*",$OURS},
  {"Sid":"ReleaseOurInstances","Effect":"Allow","Action":"ec2:TerminateInstances","Resource":"arn:aws:ec2:*:$A:instance/*",$OURS},
  {"Sid":"ProbeOutput","Effect":"Allow","Action":"ec2:GetConsoleOutput","Resource":"arn:aws:ec2:*:$A:instance/*",$OURS},
  {"Sid":"CreateReservation","Effect":"Allow","Action":"ec2:CreateCapacityReservation","Resource":"arn:aws:ec2:*:$A:capacity-reservation/*",
   "Condition":{"StringEquals":{"aws:RequestTag/app":"$APP"}}},
  {"Sid":"TagReservation","Effect":"Allow","Action":"ec2:CreateTags","Resource":"arn:aws:ec2:*:$A:capacity-reservation/*",
   "Condition":{"StringEquals":{"ec2:CreateAction":"CreateCapacityReservation"}}},
  {"Sid":"BindAndCancelReservation","Effect":"Allow","Action":["ec2:ModifyInstanceCapacityReservationAttributes","ec2:CancelCapacityReservation"],
   "Resource":["arn:aws:ec2:*:$A:instance/*","arn:aws:ec2:*:$A:capacity-reservation/*"],$OURS},
  {"Sid":"QuotaRequests","Effect":"Allow","Action":"servicequotas:RequestServiceQuotaIncrease","Resource":"arn:aws:servicequotas:*:$A:ec2/*"},
  {"Sid":"QuotaServiceRole","Effect":"Allow","Action":"iam:CreateServiceLinkedRole","Resource":"arn:aws:iam::$A:role/aws-service-role/servicequotas.amazonaws.com/*",
   "Condition":{"StringEquals":{"iam:AWSServiceName":"servicequotas.amazonaws.com"}}}
]}
EOF
)
# 上面两个角色刚建好时，信任它们可能要等几秒
retry put_role gpu-hunter-control "$CONTROL_TRUST" "$CONTROL_POLICY"
log "完成。下一步: ./02-control.sh"
