#!/usr/bin/env bash
# 第 2 步：控制面（CONTROL_REGION）。状态表、访问令牌、通知主题、控制器 Lambda、变更流触发器、每分钟定时任务。
. "$(dirname "$0")/lib.sh"
usage() { echo "用法: ./02-control.sh [--config 文件] [--apply]（先执行 01-iam.sh）"; }
parse_args "$@"; load_config; check_account

R=$CONTROL_REGION
A=$ACCOUNT_ID
role_arn() { echo "arn:aws:iam::$A:role/$1"; }

log "1/5 DynamoDB 表"
if quiet_exists aws dynamodb describe-table --region $R --table-name $TABLE_NAME; then
  skip "表 $TABLE_NAME"
elif [ "$APPLY" -eq 1 ]; then
  aws dynamodb create-table --region $R --table-name $TABLE_NAME \
    --attribute-definitions AttributeName=pk,AttributeType=S AttributeName=sk,AttributeType=S \
      AttributeName=gsi1pk,AttributeType=S AttributeName=gsi1sk,AttributeType=S \
    --key-schema AttributeName=pk,KeyType=HASH AttributeName=sk,KeyType=RANGE \
    --global-secondary-indexes "IndexName=gsi1,KeySchema=[{AttributeName=gsi1pk,KeyType=HASH},{AttributeName=gsi1sk,KeyType=RANGE}],Projection={ProjectionType=ALL}" \
    --billing-mode PAY_PER_REQUEST --stream-specification StreamEnabled=true,StreamViewType=NEW_AND_OLD_IMAGES \
    --deletion-protection-enabled --tags "Key=app,Value=$APP" >/dev/null
  aws dynamodb wait table-exists --region $R --table-name $TABLE_NAME
  did "表 $TABLE_NAME"
else plan "创建表 ${TABLE_NAME}（按需计费、变更流、删除保护）"; fi

if [ "$APPLY" -eq 1 ]; then
  ttl=$(aws dynamodb describe-time-to-live --region $R --table-name $TABLE_NAME --query TimeToLiveDescription.TimeToLiveStatus --output text)
  case "$ttl" in
    ENABLED|ENABLING) skip "事件和统计过期清理" ;;
    *) aws dynamodb update-time-to-live --region $R --table-name $TABLE_NAME --time-to-live-specification Enabled=true,AttributeName=ttl >/dev/null; did "事件和统计过期清理" ;;
  esac
else plan "开启 TTL"; fi

log "2/5 通知主题和访问令牌"
TOPIC_ARN="arn:aws:sns:$R:$A:gpu-hunter-notify"
if [ "$APPLY" -eq 1 ]; then
  if quiet_exists aws sns get-topic-attributes --region $R --topic-arn "$TOPIC_ARN"; then skip "SNS 主题 gpu-hunter-notify"; else
    aws sns create-topic --region $R --name gpu-hunter-notify --tags "Key=app,Value=$APP" >/dev/null
    did "SNS 主题 gpu-hunter-notify（默认通知主题，控制台里可以换成别的）"
  fi
  for email in ${NOTIFY_EMAILS:-}; do
    existing=$(first aws sns list-subscriptions-by-topic --region $R --topic-arn "$TOPIC_ARN" --query "Subscriptions[?Endpoint=='$email'].SubscriptionArn | [0]" --output text)
    if [ -n "$existing" ]; then skip "订阅 $email"; else
      aws sns subscribe --region $R --topic-arn "$TOPIC_ARN" --protocol email --notification-endpoint "$email" >/dev/null
      did "订阅 ${email}（对方要点确认邮件）"
    fi
  done
else plan "创建 SNS 主题 gpu-hunter-notify，订阅: ${NOTIFY_EMAILS:-（未配置邮箱）}"; fi

if quiet_exists aws ssm get-parameter --region $R --name /gpu-hunter/api-token; then
  skip "/gpu-hunter/api-token"
elif [ "$APPLY" -eq 1 ]; then
  secret=$(mktemp); openssl rand -hex 24 | tr -d '\n' >"$secret"
  aws ssm put-parameter --region $R --name /gpu-hunter/api-token --type SecureString --value "file://$secret" --tags "Key=app,Value=$APP" >/dev/null
  rm -f "$secret"
  did "云上控制台的访问令牌，存入 SSM SecureString /gpu-hunter/api-token"
else plan "生成随机令牌存入 SSM /gpu-hunter/api-token"; fi

log "3/5 控制器 Lambda"
package controller
ENVJSON=$(jq -nc --arg t "$TABLE_NAME" --arg r "$(role_arn gpu-hunter-control)" --arg region "$R" \
  '{Variables:{TABLE_NAME:$t,TABLE_REGION:$region,CONTROL_ROLE_ARN:$r,WEBHOOK_PARAM:"/gpu-hunter/webhook-url"}}')
put_lambda $R gpu-hunter-controller "$BUILD_DIR/controller.zip" "$(role_arn gpu-hunter-controller-role)" "$ENVJSON" 300 512
log_retention $R gpu-hunter-controller

log "4/5 变更流触发器"
if [ "$APPLY" -eq 1 ]; then
  STREAM=$(aws dynamodb describe-table --region $R --table-name $TABLE_NAME --query Table.LatestStreamArn --output text)
  mapped=$(first aws lambda list-event-source-mappings --region $R --function-name gpu-hunter-controller --event-source-arn "$STREAM" --query 'EventSourceMappings[0].UUID' --output text)
  # 只唤醒控制器处理指令、新节点、要通知的事件和满足的任务；待分配数量占用频繁改 META，不能整体订阅
  FILTER=$(jq -nc '{Filters:[
    {Pattern:({eventName:["INSERT"],dynamodb:{Keys:{pk:{S:["KICK"]}}}}|tojson)},
    {Pattern:({eventName:["INSERT"],dynamodb:{Keys:{sk:{S:["NODE"]}}}}|tojson)},
    {Pattern:({eventName:["INSERT"],dynamodb:{NewImage:{level:{S:["error","node"]}}}}|tojson)},
    {Pattern:({eventName:["MODIFY"],dynamodb:{Keys:{sk:{S:["META"]}},NewImage:{status:{S:["satisfied"]}}}}|tojson)}]}')
  if [ -n "$mapped" ]; then
    aws lambda update-event-source-mapping --region $R --uuid "$mapped" --filter-criteria "$FILTER" >/dev/null
    did "更新流触发器"
  else
    retry aws lambda create-event-source-mapping --region $R --function-name gpu-hunter-controller --event-source-arn "$STREAM" \
      --starting-position LATEST --batch-size 10 --maximum-batching-window-in-seconds 1 --maximum-retry-attempts 5 \
      --bisect-batch-on-function-error --filter-criteria "$FILTER" >/dev/null
    did "流触发器"
  fi
else plan "把表的变更流接到控制器"; fi

log "5/5 每分钟定时任务（补启动区域循环、过期任务、容量预留、闲置检测、提醒和汇总）"
TARGET=$(jq -nc --arg a "arn:aws:lambda:$R:$A:function:gpu-hunter-controller" --arg r "$(role_arn gpu-hunter-scheduler-role)" \
  '{Arn:$a,RoleArn:$r,Input:"{\"action\":\"watchdog\"}",RetryPolicy:{MaximumRetryAttempts:0}}')
if quiet_exists aws scheduler get-schedule --region $R --name gpu-hunter-watchdog; then
  if [ "$APPLY" -eq 1 ]; then
    aws scheduler update-schedule --region $R --name gpu-hunter-watchdog --schedule-expression "rate(1 minute)" \
      --flexible-time-window Mode=OFF --target "$TARGET" >/dev/null
    did "更新定时任务 gpu-hunter-watchdog"
  else skip "定时任务 gpu-hunter-watchdog"; fi
elif [ "$APPLY" -eq 1 ]; then
  retry aws scheduler create-schedule --region $R --name gpu-hunter-watchdog --schedule-expression "rate(1 minute)" \
    --flexible-time-window Mode=OFF --target "$TARGET" >/dev/null
  did "定时任务 gpu-hunter-watchdog"
else plan "创建 EventBridge Scheduler 定时任务 gpu-hunter-watchdog（每分钟）"; fi

log ""
log "群机器人通知（可选）:"
log "  aws ssm put-parameter --region $R --name /gpu-hunter/webhook-url --type SecureString --value '<机器人地址>'"
log "完成。下一步: ./03-network.sh"
