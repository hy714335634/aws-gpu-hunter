#!/usr/bin/env bash
# GPU 容量管理平台的准备脚本：检查区域状态、启用区域、申请 G/VT 配额。
# 不带 --apply 时只做查询，不修改任何东西。脚本不创建任何云资源。
# 需要 AWS CLI v2；兼容 macOS 自带的 bash 3.2。
set -euo pipefail

QUOTA_CODE="L-DB2E81BA"      # Running On-Demand G and VT instances (vCPU)
VPC_QUOTA_CODE="L-F678F1CE"  # VPCs per Region
VCPU_PER_INSTANCE=192        # g7e.48xlarge 和 g7.48xlarge 都是 192 vCPU

# 提供目标机型的 17 个区域，按建议的申请批次排列
BATCH1="us-east-1 us-east-2 us-west-2 ap-northeast-1 ap-northeast-2"
BATCH2="eu-north-1 eu-central-1 eu-west-2 ap-south-1 ap-southeast-2 ca-central-1 sa-east-1"
BATCH3="eu-south-2 ap-southeast-3 ap-southeast-5 ap-southeast-7 il-central-1"
HUNT="$BATCH1 $BATCH2 $BATCH3"
# 只建网络、暂时没有这两个机型的 16 个区域
NETWORK_ONLY="us-west-1 ca-west-1 mx-central-1 sa-west-1 ap-northeast-3 ap-east-1 ap-east-2 ap-south-2 ap-southeast-1 ap-southeast-4 ap-southeast-6 eu-west-1 eu-west-3 eu-central-2 eu-south-1 af-south-1"
ALL="$HUNT $NETWORK_ONLY"    # 33 个；中东 me-central-1 和 me-south-1 已排除

usage() {
  cat <<'EOF'
用法:
  ./prepare-regions.sh <命令> --account <12位账号ID> [--region 区域]... [--profile <配置名>] [--instances N] [--apply]

命令:
  check           逐区域列出：是否启用、G/VT 配额、最近一次提额申请、VPC 是否还有余量
  enable-regions  启用默认关闭的区域
  request-quota   给 17 个目标区域申请 G/VT 配额（在资源账号执行，CloudShell 或本机都行）

选项:
  --account ID    必填。当前凭证不是这个账号时脚本直接退出
  --region R      只处理这些区域（可重复）；不给时 check 和 enable-regions 处理全部，request-quota 处理 17 个目标区域
  --profile NAME  AWS CLI 配置名
  --instances N   单个区域按几台 48xlarge 申请配额，默认 4；目标配额 = N x 192 vCPU
  --apply         真正提交修改，执行前还会要求确认
EOF
}

CMD="${1:-}"; [ $# -gt 0 ] && shift
ACCOUNT=""; INSTANCES=4; APPLY=0; PICKED=""
while [ $# -gt 0 ]; do
  case "$1" in
    --account)   ACCOUNT="${2:-}"; shift 2 ;;
    --profile)   export AWS_PROFILE="${2:-}"; shift 2 ;;
    --instances) INSTANCES="${2:-}"; shift 2 ;;
    --apply)     APPLY=1; shift ;;
    --region)    case " $ALL " in *" ${2:-} "*) PICKED="$PICKED $2"; shift 2 ;; *) echo "区域不在清单内: ${2:-}" >&2; exit 2 ;; esac ;;
    *) echo "未知参数: $1" >&2; usage; exit 2 ;;
  esac
done
case "$CMD" in check|enable-regions|request-quota) ;; *) usage; exit 2 ;; esac
case "$ACCOUNT" in [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]) ;; *) echo "--account 必须是 12 位账号 ID" >&2; exit 2 ;; esac
case "$INSTANCES" in ''|*[!0-9]*|0*) echo "--instances 必须是正整数" >&2; exit 2 ;; esac
DESIRED=$((INSTANCES * VCPU_PER_INSTANCE))
export AWS_PAGER=""

CALLER=$(aws sts get-caller-identity --query Account --output text)
if [ "$CALLER" != "$ACCOUNT" ]; then
  echo "当前凭证属于账号 ${CALLER}，与 --account $ACCOUNT 不一致，退出。" >&2; exit 1
fi

STATUS_TABLE=$(aws account list-regions --region us-east-1 --max-results 50 \
  --query 'Regions[].[RegionName,RegionOptStatus]' --output text)
region_status() { echo "$STATUS_TABLE" | awk -v r="$1" '$1==r{print $2}'; }
is_enabled() { case "$(region_status "$1")" in ENABLED|ENABLED_BY_DEFAULT) return 0 ;; *) return 1 ;; esac; }
is_hunt() { case " $HUNT " in *" $1 "*) return 0 ;; *) return 1 ;; esac; }

confirm() {
  [ "$APPLY" -eq 1 ] || return 0
  printf '将对账号 %s %s。输入 yes 继续: ' "$ACCOUNT" "$1"
  read -r answer
  [ "$answer" = "yes" ] || { echo "已取消。"; exit 0; }
}

# 当前配额（整数）。账号没有单独的值时取 AWS 默认值；查不到返回 ?
quota_value() { # region service code
  local v
  v=$(aws service-quotas get-service-quota --region "$1" --service-code "$2" --quota-code "$3" \
        --query Quota.Value --output text 2>/dev/null) ||
  v=$(aws service-quotas get-aws-default-service-quota --region "$1" --service-code "$2" --quota-code "$3" \
        --query Quota.Value --output text 2>/dev/null) || v="?"
  echo "${v%.*}"
}

# 最近一次提额申请: "状态->目标值"，没有记录返回 "-"
last_request() { # region
  local out
  out=$(aws service-quotas list-requested-service-quota-change-history-by-quota --region "$1" \
          --service-code ec2 --quota-code "$QUOTA_CODE" \
          --query 'RequestedQuotas[].[Created,Status,DesiredValue]' --output text 2>/dev/null) || { echo "查询失败"; return; }
  case "$out" in ''|None) echo "-" ;; *) echo "$out" | sort | tail -1 | awk '{printf "%s->%d\n", $2, $3}' ;; esac
}

check_region() { # region
  local r="$1" st hunt="no" need="-" cur req vpcs total ours limit verdict
  st=$(region_status "$r")
  if is_hunt "$r"; then hunt="yes"; need=$DESIRED; fi
  if ! is_enabled "$r"; then
    verdict="需启用"; [ "$st" = "ENABLING" ] && verdict="启用中"
    printf '%-15s %-18s %-4s %-5s %-5s %-22s %-5s %s\n' "$r" "${st:-?}" "$hunt" - "$need" - - "$verdict"
    return
  fi
  cur=$(quota_value "$r" ec2 "$QUOTA_CODE"); req=$(last_request "$r")
  total="?"; ours=0
  if vpcs=$(aws ec2 describe-vpcs --region "$r" \
              --query 'Vpcs[].[VpcId, Tags[?Key==`app`].Value | [0]]' --output text 2>/dev/null); then
    total=$(echo "$vpcs" | awk 'NF' | wc -l | tr -d ' ')
    ours=$(echo "$vpcs" | awk '$2=="gpu-hunter"' | wc -l | tr -d ' ')
  fi
  limit=$(quota_value "$r" vpc "$VPC_QUOTA_CODE")
  verdict="通过"
  if [ "$ours" = "0" ] && [ "$total" != "?" ] && [ "$limit" != "?" ] && [ "$total" -ge "$limit" ]; then
    verdict="VPC 已到上限"
  elif [ "$hunt" = "yes" ]; then
    if [ "$cur" = "?" ]; then verdict="配额查询失败"
    elif [ "$cur" -lt "$DESIRED" ]; then
      case "$req" in
        PENDING*|CASE_OPENED*) verdict="审批中" ;;
        DENIED*|NOT_APPROVED*) verdict="被拒，走工单" ;;
        *) verdict="需提额" ;;
      esac
    fi
  fi
  printf '%-15s %-18s %-4s %-5s %-5s %-22s %-5s %s\n' "$r" "$st" "$hunt" "$cur" "$need" "$req" "$total/$limit" "$verdict"
}

do_check() {
  local r n=0
  TMPD=$(mktemp -d); trap 'rm -rf "$TMPD"' EXIT
  local targets="${PICKED:-$ALL}"
  echo "查询 $(echo $targets | wc -w | tr -d ' ') 个区域…" >&2
  for r in $targets; do
    check_region "$r" > "$TMPD/$r" &
    n=$((n + 1)); [ $((n % 8)) -eq 0 ] && wait   # 一次并发 8 个区域
  done
  wait
  printf '%-15s %-18s %-4s %-5s %-5s %-22s %-5s %s\n' REGION STATUS HUNT VCPU NEED LAST_REQUEST VPC 结论
  for r in $targets; do cat "$TMPD/$r"; done
}

do_enable() {
  confirm "启用默认关闭的区域"
  busy=$(echo "$STATUS_TABLE" | awk '$2=="ENABLING"' | wc -l | tr -d ' ')
  slots=$((6 - busy))   # 一个账号同时最多 6 个启用请求
  for r in ${PICKED:-$ALL}; do
    case "$(region_status "$r")" in
      ENABLED|ENABLED_BY_DEFAULT) ;;
      ENABLING) echo "$r  启用中" ;;
      DISABLED)
        if [ "$APPLY" -ne 1 ]; then echo "$r  将启用（演练，未提交）"
        elif [ "$slots" -le 0 ]; then echo "$r  本轮启用数量已达上限，稍后重新运行"
        elif aws account enable-region --region us-east-1 --region-name "$r"; then echo "$r  已提交启用"; slots=$((slots - 1))
        else echo "$r  提交失败" >&2
        fi ;;
      *) echo "$r  状态未知，跳过" ;;
    esac
  done
}

do_request() {
  local targets="${PICKED:-$HUNT}"
  confirm "向 $(echo $targets | wc -w | tr -d ' ') 个区域申请 G/VT 配额 $DESIRED vCPU"
  for r in $targets; do
    if ! is_enabled "$r"; then echo "$r  跳过：区域未启用"; continue; fi
    cur=$(quota_value "$r" ec2 "$QUOTA_CODE")
    if [ "$cur" = "?" ]; then echo "$r  跳过：查不到当前配额"; continue; fi
    if [ "$cur" -ge "$DESIRED" ]; then echo "$r  已够（当前 ${cur}）"; continue; fi
    req=$(last_request "$r")
    case "$req" in
      PENDING*|CASE_OPENED*) echo "$r  已有审批中的申请（${req}）"; continue ;;
      查询失败) echo "$r  跳过：查不到申请记录，避免重复提交"; continue ;;
    esac
    if [ "$APPLY" -ne 1 ]; then echo "$r  将申请 $cur → ${DESIRED}（演练，未提交）"; continue; fi
    if out=$(aws service-quotas request-service-quota-increase --region "$r" --service-code ec2 \
               --quota-code "$QUOTA_CODE" --desired-value "$DESIRED" \
               --query 'RequestedQuota.[Status,CaseId]' --output text); then
      echo "$r  已提交 $cur → $DESIRED  $out"
    else
      echo "$r  提交失败" >&2
    fi
  done
}

case "$CMD" in
  check) do_check ;;
  enable-regions) do_enable ;;
  request-quota) do_request ;;
esac
