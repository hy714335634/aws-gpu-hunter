#!/usr/bin/env bash
# 第 4 步：每个区域的密钥对、默认启动模板、实例申请函数和状态机。代码有改动时重新运行即可更新。
# 启动模板名和部署同名（gpu-hunter-<ID>），不写机型（发起请求时指定），也不写子网：启动时由实例申请函数在本区域各可用区的私有子网里
# 依次尝试（EC2 启动模板只能写一个子网，写了反而只能开在一个可用区）。启动时安装 GPU 闲置探针，容量预留偏好设为 none，
# 这样运行中的实例以后能单独绑定预留。模板已经存在时不改，之后在控制台“启动模板”页维护版本。
. "$(dirname "$0")/lib.sh"
usage() { echo "用法: ./04-compute.sh [--config 文件] [--region 区域]... [--apply]（先执行 03-network.sh）"; }
parse_args "$@"; load_config; check_account; resolve_deployment deploy

R=$CONTROL_REGION
A=$ACCOUNT_ID
TABLE_ARN="arn:aws:dynamodb:$R:$A:table/$TABLE_NAME"
WORKER_ENV=$(jq -nc --arg t "$TABLE_ARN" --arg region "$R" --arg id "$DEPLOYMENT_ID" '{Variables:{TABLE_ARN:$t,TABLE_REGION:$region,DEPLOYMENT_ID:$id}}')
package worker
KEY_FILE="$BUILD_DIR/key.pub"
WANTED_KEY=""
if [ -n "$PUBLIC_KEY" ]; then printf '%s\n' "$PUBLIC_KEY" >"$KEY_FILE"
elif [ -n "$PUBLIC_KEY_FILE" ]; then
  [ -f "$PUBLIC_KEY_FILE" ] || die "找不到 PUBLIC_KEY_FILE: $PUBLIC_KEY_FILE"
  cp "$PUBLIC_KEY_FILE" "$KEY_FILE"
fi
if [ -f "$KEY_FILE" ]; then
  grep -Eq '^(ssh-ed25519|ssh-rsa) ' "$KEY_FILE" || die "公钥要以 ssh-ed25519 或 ssh-rsa 开头"
  WANTED_KEY=$(awk '{print $1" "$2; exit}' "$KEY_FILE")
fi

USER_DATA="$ROOT_DIR/src/common/gpu_probe.sh"
if [ -n "$USER_DATA_FILE" ]; then
  command -v python3 >/dev/null || die "USER_DATA_FILE 需要 python3"
  USER_DATA="$BUILD_DIR/userdata"
  python3 "$ROOT_DIR/src/common/userdata.py" "$USER_DATA_FILE" >"$USER_DATA" || die "启动脚本不能用: $USER_DATA_FILE"
fi
PROFILE_NAME=""
if [ -n "$INSTANCE_PROFILE_ROLE" ]; then
  PROFILE_NAME=$(first aws iam list-instance-profiles-for-role --role-name "$INSTANCE_PROFILE_ROLE" --query 'InstanceProfiles[0].InstanceProfileName' --output text) \
    || die "读不到角色 $INSTANCE_PROFILE_ROLE"
  [ -n "$PROFILE_NAME" ] || die "角色 $INSTANCE_PROFILE_ROLE 没有实例配置文件（instance profile），先为它创建一个"
  admin=$(first aws iam list-attached-role-policies --role-name "$INSTANCE_PROFILE_ROLE" --query "AttachedPolicies[?PolicyName=='AdministratorAccess'].PolicyName | [0]" --output text)
  [ -z "$admin" ] || log "注意：实例角色 $INSTANCE_PROFILE_ROLE 带 AdministratorAccess，GPU 实例上的程序和控制台操作者都能用到这个权限"
fi

# 容量预留偏好：none 时以后能给单台运行中的实例建定向预留；实测 eu-north-1 不允许改运行中实例，用 open
preference_of() { case " $OPEN_RESERVATION_REGIONS " in *" $1 "*) echo open ;; *) echo none ;; esac; }

template_data() { # 安全组 根设备名 预留偏好
  jq -nc --arg ami "resolve:ssm:$AMI_SSM_PARAM" --arg sg "$1" --arg key "$KEY_NAME" --arg root "$2" --arg pref "$3" \
    --argjson gb "$ROOT_VOLUME_GB" --arg type "$ROOT_VOLUME_TYPE" --arg iops "$ROOT_VOLUME_IOPS" --arg throughput "$ROOT_VOLUME_THROUGHPUT" \
    --arg kms "$EBS_KMS_KEY_ALIAS" --arg profile "$PROFILE_NAME" --rawfile userdata "$USER_DATA" --argjson tags "$(tag_list)" '
    {ImageId:$ami, KeyName:$key, SecurityGroupIds:[$sg], UserData:($userdata|@base64),
     CapacityReservationSpecification:{CapacityReservationPreference:$pref},
     MetadataOptions:{HttpTokens:"required", HttpPutResponseHopLimit:2},
     BlockDeviceMappings:[{DeviceName:$root, Ebs:({VolumeSize:$gb, VolumeType:$type, Encrypted:true, DeleteOnTermination:true}
       + (if ($type | IN("gp3", "io1", "io2")) then {Iops:($iops|tonumber)} else {} end)
       + (if $type == "gp3" then {Throughput:($throughput|tonumber)} else {} end)
       + (if $kms != "" then {KmsKeyId:$kms} else {} end))}],
     TagSpecifications:[{ResourceType:"instance", Tags:$tags}, {ResourceType:"volume", Tags:$tags}]}
    + (if $profile != "" then {IamInstanceProfile:{Name:$profile}} else {} end)'
}

key_pair() { # 区域。公钥变了就换掉（只换本平台建的）
  local r="$1" current owner ours=""
  current=$(aws ec2 describe-key-pairs --region "$r" --key-names "$KEY_NAME" --include-public-key \
    --query 'KeyPairs[0].[PublicKey, Tags[?Key==`app`].Value | [0]]' --output text 2>/dev/null || true)
  if [ -n "$current" ]; then
    owner=$(echo "$current" | awk -F'\t' '{print $NF}' | tail -1)
    # 没指定公钥时沿用本平台已导入的密钥对，换一台机器部署不会把它换掉
    if owned aws ec2 describe-key-pairs --region "$r" --key-names "$KEY_NAME" --query 'KeyPairs[0]'; then ours=1; fi
    [ "$owner" != "$APP" ] || [ -n "$ours" ] || die "$r 的密钥对 ${KEY_NAME} 属于另一套部署，换一个 KEY_NAME（默认 auto 即可）"
    if [ -n "$ours" ] && { [ -n "$PUBLIC_KEY_AUTO" ] || [ -z "$WANTED_KEY" ]; }; then skip "密钥对 ${KEY_NAME}（沿用已导入的公钥）"; return 0; fi
    if [ "$(echo "$current" | awk '{print $1" "$2; exit}')" = "$WANTED_KEY" ]; then skip "密钥对 $KEY_NAME"; return 0; fi
    [ -n "$ours" ] || die "$r 已经有同名密钥对 ${KEY_NAME}（不是本平台建的，公钥也不同），换一个 KEY_NAME"
    if [ "$APPLY" -ne 1 ]; then plan "换掉密钥对 $KEY_NAME 的公钥"; return 0; fi
    aws ec2 delete-key-pair --region "$r" --key-name "$KEY_NAME" >/dev/null
  elif [ -z "$WANTED_KEY" ]; then
    die "没有可用的 SSH 公钥：在 config.env 里填 PUBLIC_KEY 或 PUBLIC_KEY_FILE（CloudShell 里没有默认公钥）"
  elif [ "$APPLY" -ne 1 ]; then plan "导入密钥对 ${KEY_NAME}（公钥来自 ${PUBLIC_KEY_FILE:-PUBLIC_KEY}）"; return 0; fi
  aws ec2 import-key-pair --region "$r" --key-name "$KEY_NAME" --public-key-material "fileb://$KEY_FILE" \
    --tag-specifications "$(tags_spec key-pair "$KEY_NAME")" >/dev/null
  did "导入密钥对 ${KEY_NAME}（新启动的实例用这个公钥）"
}

compute_region() {
  local r="$1" sg name="$PREFIX" def machine ami root min_gb
  sg=$(first aws ec2 describe-security-groups --region "$r" --filters "${OURS[@]}" "Name=group-name,Values=$PREFIX-access" --query "SecurityGroups$MINE.GroupId | [0]" --output text)
  if [ -z "$sg" ]; then
    if [ "$APPLY" -eq 1 ]; then die "$r 没有安全组，先运行 03-network.sh"; fi
    plan "网络完成后：导入密钥对、建启动模板、部署 Lambda 和状态机"; return 0
  fi

  key_pair "$r"
  if [ -n "$EBS_KMS_KEY_ALIAS" ]; then
    quiet_exists aws kms describe-key --region "$r" --key-id "$EBS_KMS_KEY_ALIAS" || die "$r 没有 KMS 密钥 ${EBS_KMS_KEY_ALIAS}（每个部署区域都要有）"
  fi

  if quiet_exists aws ec2 describe-launch-templates --region "$r" --launch-template-names "$name"; then
    owned aws ec2 describe-launch-templates --region "$r" --launch-template-names "$name" --query 'LaunchTemplates[0]' || not_ours "启动模板 ${name}（${r}）"
    skip "启动模板 ${name}（不修改；根盘、启动脚本、实例角色在控制台的启动模板页改）"
  else
    # 根卷要挂在镜像自己的根设备名上（Ubuntu 是 /dev/sda1，Amazon Linux 是 /dev/xvda），写错会多出一块盘
    ami=$(aws ssm get-parameter --region "$r" --name "$AMI_SSM_PARAM" --query Parameter.Value --output text) || die "$r 读不到镜像参数 $AMI_SSM_PARAM"
    read -r root min_gb <<EOF
$(aws ec2 describe-images --region "$r" --image-ids "$ami" --query 'Images[0].[RootDeviceName,BlockDeviceMappings[0].Ebs.VolumeSize]' --output text)
EOF
    [ -n "$root" ] && [ "$root" != "None" ] || die "$r 查不到镜像 $ami"
    [ "$ROOT_VOLUME_GB" -ge "${min_gb:-0}" ] || die "ROOT_VOLUME_GB=${ROOT_VOLUME_GB} 小于镜像快照 ${min_gb}GB"
    if [ "$APPLY" -eq 1 ]; then
      aws ec2 create-launch-template --region "$r" --launch-template-name "$name" --launch-template-data "$(template_data "$sg" "$root" "$(preference_of "$r")")" \
        --tag-specifications "$(tags_spec launch-template "$name")" >/dev/null
      did "启动模板 $name"
    else plan "创建启动模板 ${name}（根盘 ${ROOT_VOLUME_GB}GB ${ROOT_VOLUME_TYPE}${EBS_KMS_KEY_ALIAS:+，密钥 $EBS_KMS_KEY_ALIAS}${PROFILE_NAME:+，实例角色 $PROFILE_NAME}${USER_DATA_FILE:+，启动脚本 $USER_DATA_FILE}）"; fi
  fi

  put_lambda "$r" "$PREFIX-worker" "$BUILD_DIR/worker.zip" "arn:aws:iam::$A:role/$PREFIX-worker-role" "$WORKER_ENV" 900 256
  log_retention "$r" "$PREFIX-worker"

  def=$(sed "s|__WORKER_ARN__|arn:aws:lambda:$r:$A:function:$PREFIX-worker|" "$DEPLOY_DIR/statemachine.json")
  machine="arn:aws:states:$r:$A:stateMachine:$PREFIX-loop"
  if quiet_exists aws stepfunctions describe-state-machine --region "$r" --state-machine-arn "$machine"; then
    owned aws stepfunctions list-tags-for-resource --region "$r" --resource-arn "$machine" || not_ours "状态机 $PREFIX-loop（${r}）"
    if [ "$APPLY" -ne 1 ]; then plan "更新状态机 $PREFIX-loop"; return 0; fi
    aws stepfunctions update-state-machine --region "$r" --state-machine-arn "$machine" --definition "$def" \
      --role-arn "arn:aws:iam::$A:role/$PREFIX-sfn-role" >/dev/null
    did "更新状态机"
  elif [ "$APPLY" -eq 1 ]; then
    retry aws stepfunctions create-state-machine --region "$r" --name "$PREFIX-loop" --definition "$def" \
      --role-arn "arn:aws:iam::$A:role/$PREFIX-sfn-role" --type STANDARD --tags "$(tag_list | jq -c 'map({key:.Key, value:.Value})')" >/dev/null
    did "状态机 $PREFIX-loop"
  else plan "创建状态机 $PREFIX-loop"; fi
}

resolve_regions
for_each_region compute_region
log "完成。下一步: ./05-seed.sh"
