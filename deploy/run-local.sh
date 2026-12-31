#!/usr/bin/env bash
# 在本机运行控制台。启动后打开打印出的地址；AWS profile 可以在页面里选。
# 控制台先扮演 gpu-hunter-operator-role，再经它扮演 gpu-hunter-console-control，不直接用您自己的权限操作资源。
# 您的 IAM 角色（或用户）要写进 config.env 的 CONSOLE_OPERATOR_ARNS（管理员也一样），改过后重跑 01-iam.sh --apply。
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$DIR")"
usage() { echo "用法: ./run-local.sh [--profile 名称] [--port 8080] [--no-open]（Ctrl+C 结束）"; }
PROFILE=""; PORT=""; OPEN="--open"; CONFIG="$DIR/config.env"
while [ $# -gt 0 ]; do
  case "$1" in
    --profile|--port|--config)
      [ $# -ge 2 ] || { echo "$1 缺少值" >&2; exit 2; }
      case "$1" in --profile) PROFILE="$2" ;; --port) PORT="$2" ;; --config) CONFIG="$2" ;; esac
      shift 2 ;;
    --no-open) OPEN=""; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "未知参数: $1" >&2; usage; exit 2 ;;
  esac
done
# config.env 可以没有；有的话用里面的端口作默认值
if [ -f "$CONFIG" ]; then
  # shellcheck disable=SC1090
  . "$CONFIG"
  PORT="${PORT:-${CONSOLE_PORT:-}}"
fi
export TABLE_REGION="${CONTROL_REGION:-${TABLE_REGION:-us-east-1}}"
# 连哪一套部署：配置文件里的 DEPLOYMENT_ID（部署时写入）；没写时按控制面区域里唯一的状态表认
case "${DEPLOYMENT_ID:-auto}" in
  legacy) DEPLOYMENT_ID="" ;;
  auto)
    tables=$(aws ${PROFILE:+--profile "$PROFILE"} dynamodb list-tables --region "$TABLE_REGION" --output text \
      --query "TableNames[?starts_with(@, 'gpu-hunter')]" 2>/dev/null | tr '\t' '\n' | grep -E '^gpu-hunter(-[a-z0-9]{4,8})?$') || tables=""
    [ "$(printf '%s\n' "$tables" | grep -c .)" = 1 ] || {
      echo "不知道要连哪套部署（${TABLE_REGION} 里的状态表: ${tables:-查不到}）。在 config.env 里写 DEPLOYMENT_ID（部署脚本会打印），或用 --config 指定部署时的配置文件" >&2
      exit 1; }
    DEPLOYMENT_ID=${tables#gpu-hunter}; DEPLOYMENT_ID=${DEPLOYMENT_ID#-} ;;
esac
export DEPLOYMENT_ID
export GPU_HUNTER_ACCOUNT="${ACCOUNT_ID:-}"
VENV="${VENV:-$ROOT/.venv}"
if ! "$VENV/bin/python" -c 'import boto3' >/dev/null 2>&1; then
  command -v python3 >/dev/null || { echo "需要 python3" >&2; exit 1; }
  echo "准备 Python 环境 $VENV" >&2
  python3 -m venv "$VENV"
  "$VENV/bin/pip" install -q 'boto3>=1.35'
fi
export PYTHONDONTWRITEBYTECODE=1
# shellcheck disable=SC2086
exec "$VENV/bin/python" "$ROOT/src/console/server.py" --port "${PORT:-8080}" ${PROFILE:+--profile "$PROFILE"} $OPEN
