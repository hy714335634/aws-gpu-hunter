# shellcheck shell=bash
# 部署脚本公共部分，由其他脚本 source，不单独执行。
# 在 AWS CloudShell（bash 5）和 macOS（bash 3.2）上都能跑。所有资源建在当前凭证所在的账号。
set -euo pipefail
export AWS_PAGER=""

DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(dirname "$DEPLOY_DIR")"
APP="gpu-hunter"
TABLE_NAME="gpu-hunter"
PARALLEL="${PARALLEL:-6}"
BASTION_RULE="gpu-hunter bastion"   # 安全组规则说明，重跑时只动带这个说明的规则

# 33 个商业分区区域（不含受损的 me-central-1、me-south-1）
ALL_REGIONS="us-east-1 us-east-2 us-west-1 us-west-2 ca-central-1 ca-west-1 mx-central-1 sa-east-1 sa-west-1 \
ap-northeast-1 ap-northeast-2 ap-northeast-3 ap-east-1 ap-east-2 ap-south-1 ap-south-2 ap-southeast-1 ap-southeast-2 \
ap-southeast-3 ap-southeast-4 ap-southeast-5 ap-southeast-6 ap-southeast-7 eu-west-1 eu-west-2 eu-west-3 \
eu-central-1 eu-central-2 eu-north-1 eu-south-1 eu-south-2 il-central-1 af-south-1"

# 每个区域固定一个 /24 槽位，VPC 用 VPC_CIDR 里对应 /24 的第一个 /26。编号分配后不要改。
slot_of() {
  case "$1" in
    us-east-1) echo 0 ;; us-east-2) echo 1 ;; us-west-1) echo 2 ;; us-west-2) echo 3 ;; ca-central-1) echo 4 ;;
    ca-west-1) echo 5 ;; mx-central-1) echo 6 ;; sa-east-1) echo 7 ;; sa-west-1) echo 8 ;;
    ap-northeast-1) echo 10 ;; ap-northeast-2) echo 11 ;; ap-northeast-3) echo 12 ;; ap-east-1) echo 13 ;;
    ap-east-2) echo 14 ;; ap-south-1) echo 15 ;; ap-south-2) echo 16 ;; ap-southeast-1) echo 17 ;;
    ap-southeast-2) echo 18 ;; ap-southeast-3) echo 19 ;; ap-southeast-4) echo 20 ;; ap-southeast-5) echo 21 ;;
    ap-southeast-6) echo 22 ;; ap-southeast-7) echo 23 ;; eu-west-1) echo 30 ;; eu-west-2) echo 31 ;;
    eu-west-3) echo 32 ;; eu-central-1) echo 33 ;; eu-central-2) echo 34 ;; eu-north-1) echo 35 ;;
    eu-south-1) echo 36 ;; eu-south-2) echo 37 ;; il-central-1) echo 38 ;; af-south-1) echo 39 ;;
    *) echo "" ;;
  esac
}

log()  { printf '%s\n' "$*" >&2; }
die()  { log "错误: $*"; exit 1; }
plan() { log "  [演练] 将$*"; }
did()  { log "  [执行] $*"; }
skip() { log "  [已有] $*"; }

# ---------- 参数与配置 ----------
APPLY=0
ONLY_REGIONS=""
CONFIG_FILE="$DEPLOY_DIR/config.env"
parse_args() {
  while [ $# -gt 0 ]; do
    case "$1" in
      --apply) APPLY=1 ;;
      --region) [ $# -ge 2 ] || die "--region 缺少值"; ONLY_REGIONS="$ONLY_REGIONS $2"; shift ;;
      --config) [ $# -ge 2 ] || die "--config 缺少值"; CONFIG_FILE="$2"; shift ;;
      -h|--help) usage; exit 0 ;;
      *) die "未知参数: $1（-h 查看用法）" ;;
    esac
    shift
  done
}

# 各区域 VPC 从一个 /18 里切：槽位 n 用第 n 个 /24
parse_vpc_cidr() {
  local re='^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.0/18$' a b c
  [[ "$VPC_CIDR" =~ $re ]] || die "VPC_CIDR 要写成 x.y.z.0/18，现在是: $VPC_CIDR"
  a=$((10#${BASH_REMATCH[1]})) b=$((10#${BASH_REMATCH[2]})) c=$((10#${BASH_REMATCH[3]}))
  [ "$a" -le 255 ] && [ "$b" -le 255 ] && [ "$c" -le 192 ] && [ $((c % 64)) -eq 0 ] ||
    die "VPC_CIDR 不是合法的 /18 地址（每段 0-255，第三段是 0、64、128 或 192）: $VPC_CIDR"
  { [ "$a" -eq 10 ] || { [ "$a" -eq 172 ] && [ "$b" -ge 16 ] && [ "$b" -le 31 ]; } ||
    { [ "$a" -eq 192 ] && [ "$b" -eq 168 ]; } || { [ "$a" -eq 100 ] && [ "$b" -ge 64 ] && [ "$b" -le 127 ]; }; } ||
    die "VPC_CIDR 要用私有地址段（10/8、172.16/12、192.168/16 或 100.64/10）: $VPC_CIDR"
  CIDR_PREFIX="$a.$b" CIDR_THIRD=$c
}
region_net() { echo "$CIDR_PREFIX.$((CIDR_THIRD + $(slot_of "$1")))"; } # 区域的 /24，例如 10.200.3
require() { # 配置项必填
  local name value
  for name in "$@"; do
    eval "value=\${$name:-}"
    [ -n "$value" ] || die "config.env 缺少 $name"
  done
}

load_config() {
  [ -f "$CONFIG_FILE" ] || die "找不到 ${CONFIG_FILE}。先复制 config.env.example 再填写。"
  # shellcheck disable=SC1090
  . "$CONFIG_FILE"
  require ACCOUNT_ID
  case "$ACCOUNT_ID" in [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]) ;; *) die "ACCOUNT_ID 必须是 12 位数字: $ACCOUNT_ID" ;; esac
  KEY_NAME="${KEY_NAME:-gpu-hunter}"
  CONTROL_REGION="${CONTROL_REGION:-us-east-1}"
  [ -n "$(slot_of "$CONTROL_REGION")" ] || die "CONTROL_REGION 不在支持的区域清单内: $CONTROL_REGION"
  REGIONS="${REGIONS:-}"; REGIONS="${REGIONS//,/ }"
  VPC_CIDR="${VPC_CIDR:-10.200.0.0/18}"
  parse_vpc_cidr
  INSTANCE_TYPES="${INSTANCE_TYPES:-g7e.48xlarge g7.48xlarge}"
  # IAM 允许区域函数申请的机型（写法同 StringLike）。控制台只能添加这个范围里的机型
  local t fams="${ALLOWED_FAMILIES:-g*.* p*.* trn*.* inf*.* dl*.*}"
  set -f
  for t in $INSTANCE_TYPES; do
    case "$t" in g*|p*|trn*|inf*|dl*) ;; *) case " $fams " in *" ${t%%.*}.* "*) ;; *) fams="$fams ${t%%.*}.*" ;; esac ;; esac
  done
  set +f
  ALLOWED_FAMILIES="$fams"
}
families_json() { printf '%s\n' "$ALLOWED_FAMILIES" | tr ' ' '\n' | grep . | jq -R . | jq -sc .; }

check_account() { # 凭证和配置的账号不一致时立即停止
  local who
  command -v jq >/dev/null || die "需要 jq"
  who=$(aws sts get-caller-identity --query Account --output text) || die "AWS 凭证不可用"
  [ "$who" = "$ACCOUNT_ID" ] || die "当前凭证属于账号 ${who}，config.env 里写的是 ${ACCOUNT_ID}"
  if [ "$APPLY" -ne 1 ]; then log "演练模式：只查询，不修改。确认无误后加 --apply。"; fi
}

# 堡垒机来源网段：单个 IP 补 /32；不接受 0.0.0.0/0
bastion_cidr() {
  local value="${BASTION_CIDR:-}"
  [ -n "$value" ] || return 0
  case "$value" in */*) ;; *) value="$value/32" ;; esac
  grep -Eq '^([0-9]{1,3}\.){3}[0-9]{1,3}/([1-9]|[12][0-9]|3[0-2])$' <<<"$value" || die "BASTION_CIDR 不是合法的 IPv4 网段: ${BASTION_CIDR}"
  echo "$value"
}

# ---------- 小工具 ----------
first() { # 运行查询命令，把 None 变成空串
  local out
  out=$("$@") || return 1
  case "$out" in None|null) echo "" ;; *) echo "$out" ;; esac
}
quiet_exists() { "$@" >/dev/null 2>&1; }
allow_duplicate() { # 资源已存在类错误视为成功
  local out
  if out=$("$@" 2>&1); then return 0; fi
  case "$out" in
    *InvalidPermission.Duplicate*|*ResourceConflictException*|*ResourceAlreadyExistsException*|*"already exists"*) return 0 ;;
    *) printf '%s\n' "$out" >&2; return 1 ;;
  esac
}
retry() { # IAM 角色刚建好时要等一会儿才能用
  local i
  for i in 1 2 3 4 5 6; do
    "$@" && return 0
    log "  第 $i 次失败，稍后重试…"
    sleep $((i * 3))
  done
  return 1
}
tags_spec() { echo "ResourceType=$1,Tags=[{Key=app,Value=$APP},{Key=Name,Value=$2}]"; }

# 普通 JSON 对象 → DynamoDB 属性值格式
to_ddb() {
  jq -c 'def d: if type=="string" then {S:.} elif type=="number" then {N:tostring} elif type=="boolean" then {BOOL:.}
                elif type=="null" then {NULL:true} elif type=="array" then {L:map(d)}
                else {M:with_entries(.value |= d)} end;
         with_entries(.value |= d)'
}

# ---------- 区域 ----------
TARGET_REGIONS=""
resolve_regions() { # 已启用且在清单内的区域；--region 或配置里的 REGIONS 可缩小范围
  local enabled r skipped=""
  enabled=" $(aws ec2 describe-regions --region us-east-1 --query 'Regions[].RegionName' --output text | tr '\t\n' '  ') "
  TARGET_REGIONS=""
  for r in ${ONLY_REGIONS:-${REGIONS:-$ALL_REGIONS}}; do
    [ -n "$(slot_of "$r")" ] || die "区域不在清单内: $r"
    case "$enabled" in
      *" $r "*) TARGET_REGIONS="$TARGET_REGIONS $r" ;;
      *) skipped="$skipped $r" ;;
    esac
  done
  [ -z "$skipped" ] || log "账号未启用，跳过（用 prepare-regions.sh enable-regions 启用）:$skipped"
  if [ -s "${FAILED_FILE:-}" ]; then # deploy.sh 里前面步骤失败的区域，后面的步骤不再碰
    local ok=""
    for r in $TARGET_REGIONS; do grep -qx "$r" "$FAILED_FILE" || ok="$ok $r"; done
    TARGET_REGIONS="$ok"
  fi
  [ -n "$TARGET_REGIONS" ] || die "没有可处理的区域"
}

for_each_region() { # 按区域并发执行函数，输出按区域顺序打印
  local fn="$1" tmp r n=0 failed=""
  tmp=$(mktemp -d)
  for r in $TARGET_REGIONS; do
    ( set +e; ( set -e; "$fn" "$r" ) >"$tmp/$r.log" 2>&1; echo $? >"$tmp/$r.rc" ) &
    n=$((n + 1))
    if [ $((n % PARALLEL)) -eq 0 ]; then wait; log "  …已完成 $n 个区域"; fi
  done
  wait
  for r in $TARGET_REGIONS; do
    if [ -s "$tmp/$r.log" ]; then log "== $r"; cat "$tmp/$r.log" >&2; fi
    [ "$(cat "$tmp/$r.rc" 2>/dev/null)" = "0" ] || failed="$failed $r"
  done
  rm -rf "$tmp"
  [ -n "$failed" ] || return 0
  # 由 deploy.sh 调用时记下失败区域、继续做其他区域，最后统一报告
  if [ -n "${FAILED_FILE:-}" ]; then
    for r in $failed; do echo "$r" >>"$FAILED_FILE"; done
    log "  这几个区域先放下，其他区域继续:$failed"
  else
    die "这些区域失败，处理后重新运行即可（脚本可重复执行）:$failed"
  fi
}

# 列出各区域的网络，给堡垒机配 peering 时用；同时存一份 TSV
print_network() {
  local r vpc cidrs rtb sg tmp out="$DEPLOY_DIR/out/network-$ACCOUNT_ID.tsv"
  mkdir -p "$DEPLOY_DIR/out"
  tmp=$(mktemp -d)
  for r in $TARGET_REGIONS; do
    (
      vpc=$(first aws ec2 describe-vpcs --region "$r" --filters "Name=tag:app,Values=$APP" "Name=cidr,Values=$(region_net "$r").0/26" --query 'Vpcs[0].VpcId' --output text)
      [ -n "$vpc" ] || exit 0
      cidrs=$(aws ec2 describe-vpcs --region "$r" --vpc-ids "$vpc" --query "Vpcs[0].CidrBlockAssociationSet[?CidrBlockState.State=='associated'].CidrBlock" --output text | tr '\t' ',')
      rtb=$(first aws ec2 describe-route-tables --region "$r" --filters "Name=vpc-id,Values=$vpc" "Name=tag:app,Values=$APP" --query 'RouteTables[0].RouteTableId' --output text)
      sg=$(first aws ec2 describe-security-groups --region "$r" --filters "Name=vpc-id,Values=$vpc" "Name=group-name,Values=gpu-hunter-access" --query 'SecurityGroups[0].GroupId' --output text)
      printf '%s\t%s\t%s\t%s\t%s\n' "$r" "$vpc" "$cidrs" "$rtb" "$sg" >"$tmp/$r"
    ) &
  done
  wait
  printf 'region\tvpc_id\tcidr\troute_table_id\tsecurity_group_id\n' >"$out"
  for r in $TARGET_REGIONS; do [ -f "$tmp/$r" ] && cat "$tmp/$r" >>"$out"; done
  rm -rf "$tmp"
  [ "$(wc -l <"$out")" -gt 1 ] || return 0
  log ""
  log "各区域网络（配 peering 用，已存到 ${out}）："
  awk -F'\t' '{printf "  %-15s %-22s %-32s %-22s %s\n", $1, $2, $3, $4, $5}' "$out" >&2
}

# ---------- Lambda ----------
BUILD_DIR=""
package() { # package <src 子目录> → $BUILD_DIR/<名字>.zip（handler.py 加全部公共模块）
  local name="$1" dir
  if [ -z "$BUILD_DIR" ]; then BUILD_DIR=$(mktemp -d); trap 'rm -rf "$BUILD_DIR"' EXIT; fi
  dir=$(mktemp -d)
  cp "$ROOT_DIR/src/$name/handler.py" "$ROOT_DIR"/src/common/*.py "$dir/"
  (cd "$dir" && zip -q -X "$BUILD_DIR/$name.zip" ./*.py)
  rm -rf "$dir"
}

put_lambda() { # put_lambda 区域 函数名 zip 角色ARN 环境变量JSON 超时 内存
  local region="$1" name="$2" zip="$3" role="$4" env="$5" timeout="$6" memory="$7"
  if quiet_exists aws lambda get-function --region "$region" --function-name "$name"; then
    if [ "$APPLY" -ne 1 ]; then plan "更新 Lambda $name"; return 0; fi
    aws lambda update-function-code --region "$region" --function-name "$name" --zip-file "fileb://$zip" >/dev/null
    aws lambda wait function-updated-v2 --region "$region" --function-name "$name"
    aws lambda update-function-configuration --region "$region" --function-name "$name" --role "$role" \
      --environment "$env" --timeout "$timeout" --memory-size "$memory" >/dev/null
    aws lambda wait function-updated-v2 --region "$region" --function-name "$name"
    did "更新 Lambda $name"
  else
    if [ "$APPLY" -ne 1 ]; then plan "创建 Lambda $name"; return 0; fi
    retry aws lambda create-function --region "$region" --function-name "$name" --runtime python3.13 \
      --handler handler.handler --role "$role" --environment "$env" --timeout "$timeout" --memory-size "$memory" \
      --zip-file "fileb://$zip" --tags "app=$APP" >/dev/null
    aws lambda wait function-active-v2 --region "$region" --function-name "$name"
    did "创建 Lambda $name"
  fi
}

log_retention() { # log_retention 区域 函数名
  [ "$APPLY" -eq 1 ] || return 0
  allow_duplicate aws logs create-log-group --region "$1" --log-group-name "/aws/lambda/$2"
  aws logs put-retention-policy --region "$1" --log-group-name "/aws/lambda/$2" --retention-in-days 30
}
