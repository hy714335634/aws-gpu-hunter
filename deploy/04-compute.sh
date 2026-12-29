#!/usr/bin/env bash
# 第 4 步：每个区域的密钥对、默认启动模板、实例申请函数和状态机。代码有改动时重新运行即可更新。
# 启动模板名叫 gpu-hunter，不写机型（发起请求时指定）。启动时安装 GPU 闲置探针，容量预留偏好设为 none，
# 这样运行中的实例以后能单独绑定预留。模板已经存在时不改，之后在控制台“启动模板”页维护版本。
. "$(dirname "$0")/lib.sh"
usage() { echo "用法: ./04-compute.sh [--config 文件] [--region 区域]... [--apply]（先执行 03-network.sh）"; }
parse_args "$@"; load_config; check_account
[ -n "${PUBLIC_KEY:-}" ] || { [ -n "${PUBLIC_KEY_FILE:-}" ] && [ -f "$PUBLIC_KEY_FILE" ]; } \
  || die "config.env 里要填 PUBLIC_KEY（公钥内容）或 PUBLIC_KEY_FILE（公钥文件路径）"

R=$CONTROL_REGION
A=$ACCOUNT_ID
TABLE_ARN="arn:aws:dynamodb:$R:$A:table/$TABLE_NAME"
AMI_SSM_PARAM="${AMI_SSM_PARAM:-/aws/service/deeplearning/ami/x86_64/base-oss-nvidia-driver-gpu-ubuntu-24.04/latest/ami-id}"
ROOT_VOLUME_GB="${ROOT_VOLUME_GB:-300}"
WORKER_ENV=$(jq -nc --arg t "$TABLE_ARN" --arg region "$R" '{Variables:{TABLE_ARN:$t,TABLE_REGION:$region}}')
package worker
KEY_FILE="$BUILD_DIR/key.pub"
if [ -n "${PUBLIC_KEY:-}" ]; then printf '%s\n' "$PUBLIC_KEY" >"$KEY_FILE"; else cp "$PUBLIC_KEY_FILE" "$KEY_FILE"; fi
grep -Eq '^(ssh-ed25519|ssh-rsa) ' "$KEY_FILE" || die "公钥要以 ssh-ed25519 或 ssh-rsa 开头"
WANTED_KEY=$(awk '{print $1" "$2; exit}' "$KEY_FILE")

# 容量预留偏好：none 时以后能给单台运行中的实例建定向预留；实测 eu-north-1 不允许改运行中实例，用 open
OPEN_RESERVATION_REGIONS="${OPEN_RESERVATION_REGIONS-eu-north-1}"
preference_of() { case " $OPEN_RESERVATION_REGIONS " in *" $1 "*) echo open ;; *) echo none ;; esac; }

template_data() { # 安全组 根设备名 预留偏好
  jq -nc --arg ami "resolve:ssm:$AMI_SSM_PARAM" --arg sg "$1" --arg key "$KEY_NAME" --arg root "$2" --argjson gb "$ROOT_VOLUME_GB" \
    --arg pref "$3" --rawfile probe "$ROOT_DIR/src/common/gpu_probe.sh" '
    {ImageId:$ami, KeyName:$key, SecurityGroupIds:[$sg], UserData:($probe|@base64),
     CapacityReservationSpecification:{CapacityReservationPreference:$pref},
     MetadataOptions:{HttpTokens:"required", HttpPutResponseHopLimit:2},
     BlockDeviceMappings:[{DeviceName:$root, Ebs:{VolumeSize:$gb, VolumeType:"gp3", Encrypted:true, DeleteOnTermination:true}}],
     TagSpecifications:[{ResourceType:"instance", Tags:[{Key:"app",Value:"gpu-hunter"}]},
                        {ResourceType:"volume", Tags:[{Key:"app",Value:"gpu-hunter"}]}]}'
}

key_pair() { # 区域。公钥变了就换掉（只换本平台建的）
  local r="$1" current owner
  current=$(aws ec2 describe-key-pairs --region "$r" --key-names "$KEY_NAME" --include-public-key \
    --query 'KeyPairs[0].[PublicKey, Tags[?Key==`app`].Value | [0]]' --output text 2>/dev/null || true)
  if [ -n "$current" ]; then
    owner=$(echo "$current" | awk -F'\t' '{print $NF}' | tail -1)
    if [ "$(echo "$current" | awk '{print $1" "$2; exit}')" = "$WANTED_KEY" ]; then skip "密钥对 $KEY_NAME"; return 0; fi
    [ "$owner" = "$APP" ] || die "$r 已经有同名密钥对 ${KEY_NAME}（不是本平台建的，公钥也不同），换一个 KEY_NAME"
    if [ "$APPLY" -ne 1 ]; then plan "换掉密钥对 $KEY_NAME 的公钥"; return 0; fi
    aws ec2 delete-key-pair --region "$r" --key-name "$KEY_NAME" >/dev/null
  elif [ "$APPLY" -ne 1 ]; then plan "导入密钥对 $KEY_NAME"; return 0; fi
  aws ec2 import-key-pair --region "$r" --key-name "$KEY_NAME" --public-key-material "fileb://$KEY_FILE" \
    --tag-specifications "$(tags_spec key-pair "$KEY_NAME")" >/dev/null
  did "导入密钥对 ${KEY_NAME}（新启动的实例用这个公钥）"
}

compute_region() {
  local r="$1" sg name="gpu-hunter" def machine ami root min_gb
  sg=$(first aws ec2 describe-security-groups --region "$r" --filters "Name=tag:app,Values=$APP" "Name=group-name,Values=gpu-hunter-access" --query 'SecurityGroups[0].GroupId' --output text)
  if [ -z "$sg" ]; then
    if [ "$APPLY" -eq 1 ]; then die "$r 没有安全组，先运行 03-network.sh"; fi
    plan "网络完成后：导入密钥对、建启动模板、部署 Lambda 和状态机"; return 0
  fi

  key_pair "$r"

  if quiet_exists aws ec2 describe-launch-templates --region "$r" --launch-template-names "$name"; then skip "启动模板 $name"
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
    else plan "创建启动模板 ${name}（根盘 ${ROOT_VOLUME_GB}GB）"; fi
  fi

  put_lambda "$r" gpu-hunter-worker "$BUILD_DIR/worker.zip" "arn:aws:iam::$A:role/gpu-hunter-worker-role" "$WORKER_ENV" 90 256
  log_retention "$r" gpu-hunter-worker

  def=$(sed "s|__WORKER_ARN__|arn:aws:lambda:$r:$A:function:gpu-hunter-worker|" "$DEPLOY_DIR/statemachine.json")
  machine="arn:aws:states:$r:$A:stateMachine:gpu-hunter-loop"
  if quiet_exists aws stepfunctions describe-state-machine --region "$r" --state-machine-arn "$machine"; then
    if [ "$APPLY" -ne 1 ]; then plan "更新状态机 gpu-hunter-loop"; return 0; fi
    aws stepfunctions update-state-machine --region "$r" --state-machine-arn "$machine" --definition "$def" \
      --role-arn "arn:aws:iam::$A:role/gpu-hunter-sfn-role" >/dev/null
    did "更新状态机"
  elif [ "$APPLY" -eq 1 ]; then
    retry aws stepfunctions create-state-machine --region "$r" --name gpu-hunter-loop --definition "$def" \
      --role-arn "arn:aws:iam::$A:role/gpu-hunter-sfn-role" --type STANDARD --tags "key=app,value=$APP" >/dev/null
    did "状态机 gpu-hunter-loop"
  else plan "创建状态机 gpu-hunter-loop"; fi
}

resolve_regions
for_each_region compute_region
log "完成。下一步: ./05-seed.sh"
