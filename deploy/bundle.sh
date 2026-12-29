#!/usr/bin/env bash
# 打包成一个文件，上传到 CloudShell（右上角 Actions → Upload file）后解压就能部署。
# 含 deploy/config.env（如果有；里面没有密钥，只有账号和公钥）。
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="${1:-$ROOT/gpu-hunter.tar.gz}"
cd "$ROOT"
files=(deploy src web prepare-regions.sh)
COPYFILE_DISABLE=1 tar --exclude='__pycache__' --exclude='*.pyc' --exclude='.DS_Store' --exclude='deploy/out' \
  --exclude='deploy/config.test.env' --exclude='gpu-hunter.tar.gz' -czf "$OUT" "${files[@]}"
echo "已打包 $OUT"
echo "CloudShell 里执行:"
echo "  mkdir -p gpu-hunter && tar xzf $(basename "$OUT") -C gpu-hunter && cd gpu-hunter"
echo "  cp deploy/config.env.example deploy/config.env && nano deploy/config.env   # 已带 config.env 就跳过"
echo "  ./deploy/deploy.sh            # 演练"
echo "  ./deploy/deploy.sh --apply"
