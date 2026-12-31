# shellcheck shell=bash
# 部署脚本公共部分，由其他脚本 source，不单独执行。
# 在 AWS CloudShell（bash 5）和 macOS（bash 3.2）上都能跑。所有资源建在当前凭证所在的账号。
set -euo pipefail
export AWS_PAGER=""

DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(dirname "$DEPLOY_DIR")"
APP="gpu-hunter"
DEPLOY_TAG="gpu-hunter:deployment"
PARALLEL="${PARALLEL:-6}"
BASTION_RULE="gpu-hunter bastion"   # 安全组规则说明，重跑时只动带这个说明的规则
# ALLOWED_FAMILIES=all 时放行的 GPU 和加速机型系列，和 src/console/api.py 的 LAUNCHABLE 一致（测试里校验）
ACCEL_FAMILIES="g*.* p*.* trn*.* inf*.* dl*.*"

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
      *) die "未知参数: ${1}（-h 查看用法）" ;;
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
  # 可用区超过 4 个和开 NAT 时要给 VPC 追加网段，AWS 不允许从这两段追加
  # 拆除时不查：早期版本允许过这两段，那样部署的环境也要能拆
  [ -n "${TEARDOWN:-}" ] || ! { { [ "$a" -eq 10 ] && [ "$b" -eq 0 ]; } || { [ "$a" -eq 172 ] && [ "$b" -eq 31 ]; }; } ||
    die "VPC_CIDR 不能在 10.0.0.0/16 或 172.31.0.0/16 里（AWS 不允许从这两段给 VPC 追加网段）: $VPC_CIDR"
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
  command -v jq >/dev/null || die "需要 jq"
  KEY_NAME="${KEY_NAME:-auto}"
  DEPLOYMENT_ID="${DEPLOYMENT_ID:-auto}"
  case "$DEPLOYMENT_ID" in
    auto|legacy) ;;
    *) valid_id "$DEPLOYMENT_ID" || die "DEPLOYMENT_ID 要写 auto，或 4 到 8 位小写字母和数字且至少有一个数字: $DEPLOYMENT_ID" ;;
  esac
  CONTROL_REGION="${CONTROL_REGION:-us-east-1}"
  [ -n "$(slot_of "$CONTROL_REGION")" ] || die "CONTROL_REGION 不在支持的区域清单内: $CONTROL_REGION"
  REGIONS="${REGIONS:-all}"; REGIONS="${REGIONS//,/ }"; [ "$REGIONS" != all ] || REGIONS=""
  VPC_CIDR="${VPC_CIDR:-10.200.0.0/18}"
  parse_vpc_cidr
  INSTANCE_TYPES="${INSTANCE_TYPES:-g7e.48xlarge g7.48xlarge}"; INSTANCE_TYPES="${INSTANCE_TYPES//,/ }"
  load_options
}

# ---------- 可选项：默认值和校验。有一项不对就停，不带着半截配置部署 ----------
# 这里的默认值和 config.env.example 里写的一致（测试会核对）。auto 表示按样例里说明的规则取值
yes_no() { # yes_no 名称 值 默认值
  case "$(printf '%s' "${2:-$3}" | tr '[:upper:]' '[:lower:]')" in
    yes|true|1) echo yes ;;
    no|false|0) echo no ;;
    *) die "$1 要写 yes 或 no: $2" ;;
  esac
}
int_range() { # int_range 名称 值 最小 最大
  case "$2" in ''|*[!0-9]*) die "$1 要填整数: $2" ;; esac
  { [ "$((10#$2))" -ge "$3" ] && [ "$((10#$2))" -le "$4" ]; } || die "$1 要在 $3 到 $4 之间: $2"
}
matches() { grep -Eq "$2" <<<"$1"; }
# 部署 ID 至少带一个数字，这样不会和 console、control、worker 这些资源名里的词撞上
valid_id() { matches "$1" '^[a-z0-9]{4,8}$' && matches "$1" '[0-9]'; }

load_options() {
  local t p hit add fams explicit
  int_range PARALLEL "$PARALLEL" 1 16
  # 密钥：没给公钥内容和文件时用本机的默认公钥
  PUBLIC_KEY="${PUBLIC_KEY:-}"
  PUBLIC_KEY_FILE="${PUBLIC_KEY_FILE:-auto}"
  PUBLIC_KEY_AUTO=""
  if [ "$PUBLIC_KEY_FILE" = auto ]; then
    PUBLIC_KEY_FILE=""
    if [ -z "$PUBLIC_KEY" ]; then
      PUBLIC_KEY_AUTO=1
      for t in "${HOME:-}/.ssh/id_ed25519.pub" "${HOME:-}/.ssh/id_rsa.pub"; do
        if [ -f "$t" ]; then PUBLIC_KEY_FILE="$t"; break; fi
      done
    fi
  fi
  # 网络
  NAT_GATEWAY=$(yes_no NAT_GATEWAY "${NAT_GATEWAY:-}" no)
  BASTION_CIDR="${BASTION_CIDR:-}"
  bastion_cidrs >/dev/null
  BASTION_PORTS="${BASTION_PORTS:-22}"; BASTION_PORTS="${BASTION_PORTS//,/ }"
  set -f
  for t in $BASTION_PORTS; do int_range BASTION_PORTS "$t" 1 65535; done
  set +f
  BASTION_USER="${BASTION_USER:-ec2-user}"
  BASTION_HOST="${BASTION_HOST:-auto}"
  [ "$BASTION_HOST" != auto ] || BASTION_HOST=$(bastion_cidrs | sed -n 's#/32$##p' | sed -n '1p')
  # IAM 允许申请和预留的机型（写法同 StringLike）。all（默认）放行全部加速机型系列，auto 只放行 INSTANCE_TYPES 用到的系列
  explicit="${ALLOWED_FAMILIES:-all}"
  case "$explicit" in all) explicit="$ACCEL_FAMILIES" ;; auto) explicit="" ;; esac
  fams="${explicit//,/ }"
  set -f
  for p in $fams; do matches "$p" '^[a-z0-9*?.-]+$' || die "ALLOWED_FAMILIES 不合法: $p"; done
  for t in $INSTANCE_TYPES; do
    matches "$t" '^[a-z0-9-]+\.[a-z0-9-]+$' || die "INSTANCE_TYPES 里有不合法的机型名: $t"
    hit=0
    for p in $fams; do
      # shellcheck disable=SC2254  # $p 就是要当通配模式用
      case "$t" in $p) hit=1 ;; esac
    done
    [ "$hit" = 0 ] || continue
    # 自己填过放行清单的只补这一个机型，不扩大到整个系列
    if [ -n "$explicit" ]; then add="$t"; else add="${t%%.*}.*"; fi
    fams="$fams $add"
  done
  set +f
  ALLOWED_FAMILIES="${fams# }"
  # 实例
  AMI_SSM_PARAM="${AMI_SSM_PARAM:-/aws/service/deeplearning/ami/x86_64/base-oss-nvidia-driver-gpu-ubuntu-24.04/latest/ami-id}"
  OPEN_RESERVATION_REGIONS="${OPEN_RESERVATION_REGIONS-eu-north-1}"
  ROOT_VOLUME_GB="${ROOT_VOLUME_GB:-300}"; int_range ROOT_VOLUME_GB "$ROOT_VOLUME_GB" 8 16384
  ROOT_VOLUME_TYPE="${ROOT_VOLUME_TYPE:-gp3}"
  case "$ROOT_VOLUME_TYPE" in gp3|gp2|io1|io2) ;; *) die "ROOT_VOLUME_TYPE 只能是 gp3、gp2、io1、io2: $ROOT_VOLUME_TYPE" ;; esac
  ROOT_VOLUME_IOPS="${ROOT_VOLUME_IOPS:-3000}"; int_range ROOT_VOLUME_IOPS "$ROOT_VOLUME_IOPS" 100 256000
  ROOT_VOLUME_THROUGHPUT="${ROOT_VOLUME_THROUGHPUT:-125}"; int_range ROOT_VOLUME_THROUGHPUT "$ROOT_VOLUME_THROUGHPUT" 125 2000
  EBS_KMS_KEY_ALIAS="${EBS_KMS_KEY_ALIAS:-}"
  if [ -n "$EBS_KMS_KEY_ALIAS" ]; then
    matches "$EBS_KMS_KEY_ALIAS" '^alias/[A-Za-z0-9/_-]+$' || die "EBS_KMS_KEY_ALIAS 要写成 alias/名称: $EBS_KMS_KEY_ALIAS"
    case "$EBS_KMS_KEY_ALIAS" in alias/aws/*) die "用 AWS 托管密钥时不用填 EBS_KMS_KEY_ALIAS" ;; esac
  fi
  USER_DATA_FILE="${USER_DATA_FILE:-}"
  INSTANCE_PROFILE_ROLE="${INSTANCE_PROFILE_ROLE:-}"
  [ -z "$INSTANCE_PROFILE_ROLE" ] || matches "$INSTANCE_PROFILE_ROLE" '^[A-Za-z0-9+=,.@_-]{1,64}$' \
    || die "INSTANCE_PROFILE_ROLE 填角色名，不是 ARN: $INSTANCE_PROFILE_ROLE"
  # 治理和通知
  PERMISSIONS_BOUNDARY="${PERMISSIONS_BOUNDARY:-}"
  [ -z "$PERMISSIONS_BOUNDARY" ] || matches "$PERMISSIONS_BOUNDARY" "^arn:aws:iam::($ACCOUNT_ID|aws):policy/[A-Za-z0-9+=,.@_/-]+\$" \
    || die "PERMISSIONS_BOUNDARY 要填本账号或 AWS 托管策略的 ARN: $PERMISSIONS_BOUNDARY"
  LOG_RETENTION_DAYS="${LOG_RETENTION_DAYS:-30}"
  case "$LOG_RETENTION_DAYS" in
    1|3|5|7|14|30|60|90|120|150|180|365|400|545|731|1096|1827|2192|2557|2922|3288|3653) ;;
    *) die "LOG_RETENTION_DAYS 不是 CloudWatch Logs 支持的天数: $LOG_RETENTION_DAYS" ;;
  esac
  NOTIFY_EMAILS="${NOTIFY_EMAILS:-}"; NOTIFY_EMAILS="${NOTIFY_EMAILS//,/ }"
  NOTIFY_TOPIC_ARNS="${NOTIFY_TOPIC_ARNS:-}"; NOTIFY_TOPIC_ARNS="${NOTIFY_TOPIC_ARNS//,/ }"
  set -f
  for t in $NOTIFY_TOPIC_ARNS; do
    matches "$t" '^arn:aws:sns:[a-z0-9-]+:[0-9]{12}:[A-Za-z0-9_*-]+$' || die "NOTIFY_TOPIC_ARNS 不是 SNS 主题 ARN: $t"
  done
  set +f
  EXTRA_TAGS="${EXTRA_TAGS:-}"
  parse_tags
  # 控制台默认值（首次部署写入，之后只有这里改了值才覆盖控制台里的设置）
  POLL_INTERVAL_SECONDS="${POLL_INTERVAL_SECONDS:-1}"; int_range POLL_INTERVAL_SECONDS "$POLL_INTERVAL_SECONDS" 1 600
  LAUNCH_CALLS_PER_MINUTE="${LAUNCH_CALLS_PER_MINUTE:-60}"; int_range LAUNCH_CALLS_PER_MINUTE "$LAUNCH_CALLS_PER_MINUTE" 6 120
  WORKER_RUN_MINUTES="${WORKER_RUN_MINUTES:-10}"; int_range WORKER_RUN_MINUTES "$WORKER_RUN_MINUTES" 1 14
  OVERFLOW_CONFIRM_MINUTES="${OVERFLOW_CONFIRM_MINUTES:-5}"; int_range OVERFLOW_CONFIRM_MINUTES "$OVERFLOW_CONFIRM_MINUTES" 1 60
  MAX_COUNT_PER_TYPE="${MAX_COUNT_PER_TYPE:-8}"; int_range MAX_COUNT_PER_TYPE "$MAX_COUNT_PER_TYPE" 1 64
  DEFAULT_EXPIRE_HOURS="${DEFAULT_EXPIRE_HOURS:-0}"; int_range DEFAULT_EXPIRE_HOURS "$DEFAULT_EXPIRE_HOURS" 0 720
  IDLE_DETECTION=$(yes_no IDLE_DETECTION "${IDLE_DETECTION:-}" yes)
  IDLE_THRESHOLD_PERCENT="${IDLE_THRESHOLD_PERCENT:-5}"; int_range IDLE_THRESHOLD_PERCENT "$IDLE_THRESHOLD_PERCENT" 1 99
  IDLE_MINUTES="${IDLE_MINUTES:-60}"; int_range IDLE_MINUTES "$IDLE_MINUTES" 5 10080
  # 控制台装在 EC2 上时用
  CONSOLE_INSTANCE_ID="${CONSOLE_INSTANCE_ID:-}"
  CONSOLE_REGION="${CONSOLE_REGION:-auto}"; [ "$CONSOLE_REGION" != auto ] || CONSOLE_REGION="$CONTROL_REGION"
  CONSOLE_OPERATOR_ARNS="${CONSOLE_OPERATOR_ARNS:-}"; CONSOLE_OPERATOR_ARNS="${CONSOLE_OPERATOR_ARNS//,/ }"
  CONSOLE_BIND="${CONSOLE_BIND:-127.0.0.1}"
  CONSOLE_PORT="${CONSOLE_PORT:-8080}"; int_range CONSOLE_PORT "$CONSOLE_PORT" 1 65535
}

check_files() { # 部署用到的本地文件，做任何变更前检查。拆除不需要它们，所以不放在 load_config 里
  [ -z "$USER_DATA_FILE" ] || [ -f "$USER_DATA_FILE" ] || die "找不到 USER_DATA_FILE: $USER_DATA_FILE"
  [ -z "$PUBLIC_KEY_FILE" ] || [ -f "$PUBLIC_KEY_FILE" ] || die "找不到 PUBLIC_KEY_FILE: $PUBLIC_KEY_FILE"
}

parse_tags() { # EXTRA_TAGS="team=ai,cost-center=1234" → EXTRA_TAGS_JSON
  EXTRA_TAGS_JSON=$(jq -nce --arg t "${EXTRA_TAGS:-}" '
    def trim: sub("^\\s+"; "") | sub("\\s+$"; "");
    [$t | split(",")[] | trim | select(length > 0) | . as $pair | index("=") as $i
      | if $i == null then error("no =") else {key: ($pair[:$i] | trim), value: ($pair[$i + 1:] | trim)} end]
    | if length > 40 or any(.[];
          (.key | test("^[\\p{L}\\p{N} _.:/=+@-]{1,128}$") | not) or (.value | test("^[\\p{L}\\p{N} _.:/=+@-]{0,256}$") | not)
          or (.key | test("^(aws:|gpu-hunter)"; "i")) or .key == "app" or .key == "Name")
      then error("bad tag") else from_entries end' 2>/dev/null) ||
    die "EXTRA_TAGS 写成 键=值,键=值（最多 40 个；键不能以 aws: 或 gpu-hunter 开头，不能用 app、Name）: ${EXTRA_TAGS:-}"
}

# ---------- 控制台默认值：只有 config.env 里改过的值才覆盖控制台里的设置 ----------
# applied_config 记下上次部署时配置里的值：和它一样说明配置没改，保留控制台里现在的值
console_defaults_json() {
  jq -nc --arg interval "$POLL_INTERVAL_SECONDS" --arg count "$MAX_COUNT_PER_TYPE" --arg expire "$DEFAULT_EXPIRE_HOURS" \
    --arg rate "$LAUNCH_CALLS_PER_MINUTE" --arg run "$WORKER_RUN_MINUTES" --arg confirm "$OVERFLOW_CONFIRM_MINUTES" \
    --arg idle "$IDLE_DETECTION" --arg threshold "$IDLE_THRESHOLD_PERCENT" --arg minutes "$IDLE_MINUTES" \
    --arg host "$BASTION_HOST" --arg user "$BASTION_USER" '
    {"interval_seconds":($interval|tonumber), "max_count_per_type":($count|tonumber), "default_expire_hours":($expire|tonumber),
     "launch_calls_per_minute":($rate|tonumber), "worker_run_minutes":($run|tonumber), "overflow_confirm_minutes":($confirm|tonumber),
     "idle.enabled":($idle == "yes"), "idle.threshold":($threshold|tonumber), "idle.minutes":($minutes|tonumber)}
    + (if $host == "" then {} else {"bastion.host":$host, "bastion.user":$user} end)'
}
merge_console_defaults() { # 当前设置（普通 JSON） console_defaults_json 的输出 → 要写入的字段
  jq -nc --argjson current "$1" --argjson wanted "$2" '
    {"interval_seconds":1, "max_count_per_type":8, "default_expire_hours":0, "launch_calls_per_minute":60,
     "worker_run_minutes":10, "overflow_confirm_minutes":5, "idle.enabled":true, "idle.threshold":5, "idle.minutes":60} as $builtin
    | {"interval_seconds":30} as $former   # 以前版本的默认值
    | ($current.applied_config // {}) as $applied
    | reduce ($wanted | to_entries[]) as $w ($current;
        ($w.key | split(".")) as $path
        | getpath($path) as $have
        | (if ($applied | has($w.key)) then $applied[$w.key] else ($former[$w.key] // $builtin[$w.key]) end) as $last
        | if $have == null then setpath($path; $w.value)
          elif $former[$w.key] != null and $last == $former[$w.key] and $w.value == $builtin[$w.key]
          then (if $have == $former[$w.key] then setpath($path; $w.value) else . end)   # 配置没动，只是默认值变了
          elif $last == null or $w.value == $last then .
          else setpath($path; $w.value) end)
    | {interval_seconds, max_count_per_type, default_expire_hours, launch_calls_per_minute, worker_run_minutes,
       overflow_confirm_minutes, idle, bastion}
    | with_entries(select(.value != null))
    | . + {applied_config: ($applied + $wanted)}'
}
from_ddb() { # DynamoDB 属性值格式 → 普通 JSON；没有记录时输出 {}
  jq -c 'def v: if has("S") then .S elif has("N") then (.N|tonumber) elif has("BOOL") then .BOOL elif has("NULL") then null
              elif has("L") then (.L|map(v)) else (.M|with_entries(.value |= v)) end;
         (. // {}) | with_entries(.value |= v)'
}

families_json() { printf '%s\n' "$ALLOWED_FAMILIES" | tr ' ' '\n' | grep . | jq -R . | jq -sc .; }
allowed_topics_json() { # 通知只能发到平台自己的主题和 NOTIFY_TOPIC_ARNS 里列出的主题
  jq -nc --arg own "arn:aws:sns:$CONTROL_REGION:$ACCOUNT_ID:gpu-hunter-*" --arg more "$NOTIFY_TOPIC_ARNS" \
    '[$own] + ($more | split(" ") | map(select(length > 0)))'
}

# ---------- 部署标识 ----------
# 同一账号可以有几套部署。资源名是 gpu-hunter-<ID>-…，EC2 资源另打标签 gpu-hunter:deployment=<ID>。
# 旧版本部署没有 ID（配置里写作 legacy），资源名是 gpu-hunter-…
PREFIX="" TABLE_NAME="" MINE="[]" DEPLOY_NEW=0 CONTROL_FOUND=1 WANTED_ID=""
OURS=()
set_deployment() { # set_deployment <ID|legacy>
  DEPLOYMENT_ID="$1"; [ "$1" != legacy ] || DEPLOYMENT_ID=""
  PREFIX="$APP${DEPLOYMENT_ID:+-$DEPLOYMENT_ID}"
  TABLE_NAME="$PREFIX"
  [ "$KEY_NAME" != auto ] || KEY_NAME="$PREFIX"
  # OURS 用在 describe 的 --filters，MINE 接在 --query 的列表后面：只认本部署的资源。旧版本部署要排除带部署标签的
  OURS=("Name=tag:app,Values=$APP")
  if [ -n "$DEPLOYMENT_ID" ]; then
    OURS+=("Name=tag:$DEPLOY_TAG,Values=$DEPLOYMENT_ID"); MINE="[]"
  else
    MINE="| [?length(Tags[?Key=='$DEPLOY_TAG'] || \`[]\`)==\`0\`]"   # 竖线让过滤作用在整个列表上
  fi
}
deployment_label() { echo "${DEPLOYMENT_ID:-legacy}"; }
lines() { tr '\t' '\n' | grep -v -e '^$' -e '^None$' || true; } # text 输出一行一个

# 各服务查标签的输出格式不同，统一成 {键:值} 后核对是不是本部署建的
tags_mine() {
  jq -e --arg app "$APP" --arg key "$DEPLOY_TAG" --arg id "$DEPLOYMENT_ID" '
    (.Tags // .tags // .TagList // .TagSet // {})
    | (if type == "array" then map({(.Key // .key): (.Value // .value)}) | add // {} else . end)
    | .app == $app and (.[$key] // "") == $id' >/dev/null 2>&1
}
owned() { # owned <查标签的 aws 命令...>。查不到标签按出错停下：当成“不是本部署的”会漏删或误报
  local out err message
  err=$(mktemp)
  if ! out=$("$@" --output json 2>"$err"); then
    message=$(cat "$err"); rm -f "$err"
    case "$message" in *NoSuchTagSet*) return 1 ;; esac   # 桶上一个标签都没有
    die "查不到标签，无法确认是不是本部署的资源（$*）: $message"
  fi
  rm -f "$err"
  tags_mine <<<"$out"
}
not_ours() {
  die "$1 已经存在，但没有本部署的标签（app=${APP}${DEPLOYMENT_ID:+，$DEPLOY_TAG=$DEPLOYMENT_ID}）。不覆盖别人的资源：换一个 DEPLOYMENT_ID，或先处理掉同名资源"
}

legacy_control_region() { # 旧版本没记控制面区域：从控制器角色策略里的状态表 ARN 读
  local doc
  doc=$(aws iam get-role-policy --role-name "$APP-controller-role" --policy-name "$APP-controller-role" --output json 2>/dev/null) || return 0
  jq -r '[.PolicyDocument.Statement[].Resource | if type == "array" then .[] else . end | strings
    | select(test(":table/gpu-hunter($|/)")) | split(":")[3]][0] // empty' <<<"$doc"
}
# 本平台的角色名 → 部署 ID 或 legacy；别的角色名返回非 0
role_label() {
  local suffix rest
  for suffix in console-control console-role operator-role controller-role scheduler-role worker-role sfn-role control; do
    case "$1" in
      "$APP-$suffix") echo legacy; return 0 ;;
      "$APP-"*"-$suffix")
        rest=${1#"$APP-"}; rest=${rest%"-$suffix"}
        if valid_id "$rest"; then echo "$rest"; return 0; fi ;;
    esac
  done
  return 1
}
# 账号里的全部部署。IAM 是全局服务，看得到所有区域的。每行: ID 控制面区域 VPC网段（不知道写 -）
# 按任意一个角色认：部署中途停下时可能只建了一部分
deployments() {
  local roles role label pairs="" anchor tags region cidr
  roles=$(aws iam list-roles --output text --query "Roles[?starts_with(RoleName, '$APP-')].RoleName") || return 1
  for role in $(lines <<<"$roles"); do
    label=$(role_label "$role") || continue
    pairs="$pairs$label $role"$'\n'
  done
  for label in $(awk 'NF{print $1}' <<<"$pairs" | sort -u); do
    anchor="$APP-$label-control"; [ "$label" != legacy ] || anchor="$APP-control"   # 控制面区域和网段记在这个角色上
    grep -qx "$label $anchor" <<<"$pairs" || anchor=$(awk -v l="$label" '$1 == l {print $2; exit}' <<<"$pairs")
    tags=$(aws iam list-role-tags --role-name "$anchor" --output json | jq -c '.Tags | map({(.Key): .Value}) | add // {}') || return 1
    [ "$(jq -r '.app // ""' <<<"$tags")" = "$APP" ] || continue
    region=$(jq -r '."gpu-hunter:control-region" // ""' <<<"$tags")
    cidr=$(jq -r '."gpu-hunter:vpc-cidr" // ""' <<<"$tags")
    [ -n "$region" ] || [ "$label" != legacy ] || region=$(legacy_control_region)
    echo "$label ${region:--} ${cidr:--}"
  done
}
# 控制面区域里本平台的状态表。部署或拆除到一半时角色可能不在，表还在
tables_here() {
  local names name label tag
  names=$(aws dynamodb list-tables --region "$CONTROL_REGION" --output text --query "TableNames[?starts_with(@, '$APP')]") || return 1
  for name in $(lines <<<"$names"); do
    case "$name" in
      "$APP") label=legacy ;;
      "$APP"-*) label=${name#"$APP-"}; valid_id "$label" || continue ;;
      *) continue ;;
    esac
    tag=$(first aws dynamodb list-tags-of-resource --region "$CONTROL_REGION" \
      --resource-arn "arn:aws:dynamodb:$CONTROL_REGION:$ACCOUNT_ID:table/$name" \
      --query "Tags[?Key=='app'].Value | [0]" --output text) || return 1
    [ "$tag" != "$APP" ] || echo "$label"
  done
}
list_deployments() { # deployments 的输出 → 给人看的清单
  local label region cidr
  if [ -z "$1" ]; then log "  这个账号里没有任何部署。"; return 0; fi
  log "  这个账号现有的部署:"
  while read -r label region cidr; do log "    $label  控制面区域 $region  VPC_CIDR $cidr"; done <<<"$1"
}
has_vpcs() { # 任一已启用区域还有本部署的 VPC
  local r tmp n=0 found=1
  tmp=$(mktemp -d)
  for r in $(aws ec2 describe-regions --region us-east-1 --query 'Regions[].RegionName' --output text); do
    [ -n "$(slot_of "$r")" ] || continue
    aws ec2 describe-vpcs --region "$r" --filters "${OURS[@]}" --query "Vpcs$MINE.VpcId" --output text >"$tmp/$r" 2>/dev/null &
    n=$((n + 1)); [ $((n % PARALLEL)) -ne 0 ] || wait
  done
  wait
  if grep -qs vpc- "$tmp"/*; then found=0; fi
  rm -rf "$tmp"
  return $found
}
new_id() { local id; while :; do id=$(openssl rand -hex 3); if [[ "$id" =~ [0-9] ]]; then echo "$id"; return 0; fi; done; }
remember_deployment() { # 写回配置文件：之后的部署、拆除和本机控制台都认它
  local tmp label
  label=$(deployment_label); tmp=$(mktemp)
  awk -v line="DEPLOYMENT_ID=$label" '/^DEPLOYMENT_ID=/ { if (!done) print line; done = 1; next } { print }
    END { if (!done) print line }' "$CONFIG_FILE" >"$tmp" && cat "$tmp" >"$CONFIG_FILE" ||
    die "写不进 ${CONFIG_FILE}，请手工加一行 DEPLOYMENT_ID=$label"
  rm -f "$tmp"
  log "已把 DEPLOYMENT_ID=$label 写入 $CONFIG_FILE"
}

# 确定这次操作的是哪一套部署。resolve_deployment deploy|destroy
# 结果写进 DEPLOYMENT_ID 和 PREFIX；DEPLOY_NEW=1 表示新部署；CONTROL_FOUND=0 表示控制面已经不在（只剩区域资源）
resolve_deployment() {
  local mode="$1" wanted="$DEPLOYMENT_ID" found here count elsewhere recorded
  WANTED_ID=$wanted
  if [ -n "${GPU_HUNTER_DEPLOYMENT:-}" ]; then set_deployment "$GPU_HUNTER_DEPLOYMENT"; return 0; fi  # deploy.sh 已经定好
  found=$(deployments) || die "读不到 IAM 角色，无法确认现有部署"
  here=$(tables_here) || die "读不到 ${CONTROL_REGION} 的 DynamoDB 表，无法确认现有部署"
  here=$({ awk -v r="$CONTROL_REGION" '$2 == r {print $1}' <<<"$found"; printf '%s\n' "$here"; } | grep . | sort -u || true)
  if [ "$wanted" = auto ]; then
    count=$(grep -c . <<<"$here" || true)
    if [ "$count" = 1 ]; then
      set_deployment "$here"; log "部署 ID: ${here}（本账号 ${CONTROL_REGION} 已有的部署）"
    elif [ "$count" != 0 ]; then
      die "本账号 ${CONTROL_REGION} 有多套部署: $(echo $here)。在配置文件里写 DEPLOYMENT_ID 指定一套"
    elif [ "$mode" = destroy ]; then
      log "错误: 本账号 ${CONTROL_REGION} 里没有部署。可能用错了配置文件，或 CONTROL_REGION 写错了。什么都没动。"
      list_deployments "$found"; exit 1
    else
      DEPLOY_NEW=1
      if [ "$APPLY" = 1 ]; then set_deployment "$(new_id)"; log "部署 ID: ${DEPLOYMENT_ID}（新部署）"
      else set_deployment new000; log "这是一套新部署，部署 ID 在 --apply 时生成（下面用 new000 代替）"; fi
    fi
  elif grep -qx "$wanted" <<<"$here"; then
    set_deployment "$wanted"; log "部署 ID: $wanted"
  else
    elsewhere=$(awk -v id="$wanted" '$1 == id {print $2; exit}' <<<"$found")
    if [ "$elsewhere" = - ]; then   # 上次部署中途停下，角色上还没记控制面区域
      set_deployment "$wanted"; log "部署 ID: ${wanted}（上次部署没做完）"
    elif [ -n "$elsewhere" ]; then
      log "错误: 部署 $wanted 的控制面区域是 ${elsewhere}，配置文件里 CONTROL_REGION 是 ${CONTROL_REGION}。可能用错了配置文件。什么都没动。"
      list_deployments "$found"; exit 1
    elif [ "$mode" = destroy ]; then
      set_deployment "$wanted"; CONTROL_FOUND=0
    elif [ "$wanted" = legacy ]; then
      die "本账号 ${CONTROL_REGION} 里没有旧版本部署，把 DEPLOYMENT_ID 改回 auto"
    else
      DEPLOY_NEW=1; set_deployment "$wanted"; log "部署 ID: ${wanted}（新部署）"
    fi
  fi
  [ "$mode" = deploy ] || return 0
  recorded=$(awk -v id="$(deployment_label)" '$1 == id {print $3; exit}' <<<"$found")
  if [ -n "$recorded" ] && [ "$recorded" != - ] && [ "$recorded" != "$VPC_CIDR" ] && has_vpcs; then
    die "部署 $(deployment_label) 的 VPC_CIDR 是 ${recorded}，配置文件里是 ${VPC_CIDR}。可能用错了配置文件：要另建一套部署就换 DEPLOYMENT_ID，确实要换网段先用 destroy.sh --region 拆掉各区域"
  fi
  if [ "$wanted" = auto ] && [ "$APPLY" = 1 ]; then remember_deployment; fi
}

check_account() { # 凭证和配置的账号不一致时立即停止
  local who
  command -v jq >/dev/null || die "需要 jq"
  who=$(aws sts get-caller-identity --query Account --output text) || die "AWS 凭证不可用"
  [ "$who" = "$ACCOUNT_ID" ] || die "当前凭证属于账号 ${who}，config.env 里写的是 ${ACCOUNT_ID}"
  if [ "$APPLY" -ne 1 ]; then log "演练模式：只查询，不修改。确认无误后加 --apply。"; fi
}

# 堡垒机来源网段，可以写多个（空格或逗号分隔）：单个 IP 补 /32；前缀短于 /8 的不接受
bastion_cidrs() {
  local value list="${BASTION_CIDR:-}"
  set -f
  for value in ${list//,/ }; do
    case "$value" in */*) ;; *) value="$value/32" ;; esac
    grep -Eq '^([0-9]{1,3}\.){3}[0-9]{1,3}/([89]|[12][0-9]|3[0-2])$' <<<"$value" ||
      die "BASTION_CIDR 不是合法的 IPv4 网段（前缀 /8 到 /32）: $value"
    echo "$value"
  done
  set +f
}

# ---------- 小工具 ----------
first() { # 运行查询命令，把 None 变成空串
  local out
  out=$("$@") || return 1
  case "$out" in None|null) echo "" ;; *) echo "$out" ;; esac
}
quiet_exists() { "$@" >/dev/null 2>&1; }
exists() { # exists <查单个资源的命令...>：在返回 0，服务明确说没有返回 1；限流、没权限这类错误停下，不能当成没有
  local message
  if message=$("$@" 2>&1 >/dev/null); then return 0; fi
  case "$message" in
    *NotFound*|*NoSuchEntity*|*DoesNotExist*|*NoSuchBucket*|*"(404)"*|*"does not exist"*) return 1 ;;
  esac
  die "查询失败，不能确定资源在不在（$*）: $message"
}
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
tag_list() { # tag_list [Name] → [{"Key","Value"}]：app、部署 ID、可选的 Name、EXTRA_TAGS
  jq -nc --arg app "$APP" --arg key "$DEPLOY_TAG" --arg id "$DEPLOYMENT_ID" --arg name "${1:-}" --argjson extra "$EXTRA_TAGS_JSON" \
    '[{Key:"app",Value:$app}] + (if $id == "" then [] else [{Key:$key,Value:$id}] end)
     + (if $name == "" then [] else [{Key:"Name",Value:$name}] end) + [$extra | to_entries[] | {Key:.key, Value:.value}]'
}
tag_map() { tag_list | jq -c 'map({(.Key): .Value}) | add'; }
tags_spec() { tag_list "$2" | jq -c --arg t "$1" '[{ResourceType:$t, Tags:.}]'; }
private_subnets() { # 区域 VPC → 本部署实例用的子网（JSON 数组），不含放 NAT 的公有子网
  aws ec2 describe-subnets --region "$1" --filters "Name=vpc-id,Values=$2" "${OURS[@]}" --query "Subnets$MINE" --output json |
    jq -c '[.[] | select(any(.Tags[]?; .Key == "gpu-hunter:tier" and .Value == "public") | not)]'
}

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
  local r vpc cidrs rtb sg tmp out="$DEPLOY_DIR/out/network-$ACCOUNT_ID${DEPLOYMENT_ID:+-$DEPLOYMENT_ID}.tsv"
  mkdir -p "$DEPLOY_DIR/out"
  tmp=$(mktemp -d)
  for r in $TARGET_REGIONS; do
    (
      vpc=$(first aws ec2 describe-vpcs --region "$r" --filters "${OURS[@]}" "Name=cidr,Values=$(region_net "$r").0/26" --query "Vpcs$MINE.VpcId | [0]" --output text)
      [ -n "$vpc" ] || exit 0
      # 公有子网的网段不用配到堡垒机的路由里
      cidrs=$(aws ec2 describe-vpcs --region "$r" --vpc-ids "$vpc" --query "Vpcs[0].CidrBlockAssociationSet[?CidrBlockState.State=='associated'].CidrBlock" --output text |
        tr '\t' '\n' | grep -vxF "$(region_net "$r").128/28" | paste -sd, -)
      rtb=$(first aws ec2 describe-route-tables --region "$r" --filters "Name=vpc-id,Values=$vpc" "Name=tag:Name,Values=$PREFIX" --query 'RouteTables[0].RouteTableId' --output text)
      sg=$(first aws ec2 describe-security-groups --region "$r" --filters "Name=vpc-id,Values=$vpc" "Name=group-name,Values=$PREFIX-access" --query 'SecurityGroups[0].GroupId' --output text)
      nat=$(first aws ec2 describe-nat-gateways --region "$r" --filter "Name=vpc-id,Values=$vpc" "Name=state,Values=available" --query 'NatGateways[0].NatGatewayAddresses[0].PublicIp' --output text)
      printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$r" "$vpc" "$cidrs" "$rtb" "$sg" "${nat:--}" >"$tmp/$r"
    ) &
  done
  wait
  printf 'region\tvpc_id\tcidr\troute_table_id\tsecurity_group_id\tnat_public_ip\n' >"$out"
  for r in $TARGET_REGIONS; do [ -f "$tmp/$r" ] && cat "$tmp/$r" >>"$out"; done
  rm -rf "$tmp"
  [ "$(wc -l <"$out")" -gt 1 ] || return 0
  log ""
  log "各区域网络（配 peering 用，已存到 ${out}）："
  awk -F'\t' '{printf "  %-15s %-22s %-32s %-22s %-22s %s\n", $1, $2, $3, $4, $5, $6}' "$out" >&2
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
    owned aws lambda get-function --region "$region" --function-name "$name" || not_ours "Lambda ${name}（${region}）"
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
      --zip-file "fileb://$zip" --tags "$(tag_map)" >/dev/null
    aws lambda wait function-active-v2 --region "$region" --function-name "$name"
    did "创建 Lambda $name"
  fi
}

log_retention() { # log_retention 区域 函数名
  [ "$APPLY" -eq 1 ] || return 0
  allow_duplicate aws logs create-log-group --region "$1" --log-group-name "/aws/lambda/$2" --tags "$(tag_map)"
  aws logs put-retention-policy --region "$1" --log-group-name "/aws/lambda/$2" --retention-in-days "$LOG_RETENTION_DAYS"
}
