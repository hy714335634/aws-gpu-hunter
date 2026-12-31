#!/usr/bin/env bash
# 在控制台 EC2（Amazon Linux 2023）上以 root 运行，由 06-console.sh 调用。可重复执行。
# 用法: console-install.sh <环境变量文件>
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
ENV_FILE="$1"
APP_DIR=/opt/gpu-hunter
[ "$(id -u)" -eq 0 ] || { echo "需要 root" >&2; exit 1; }
if [ -f /etc/gpu-hunter.env ]; then   # 一台实例只装一套部署的控制台
  old=$(sed -n 's/^DEPLOYMENT_ID=//p' /etc/gpu-hunter.env); new=$(sed -n 's/^DEPLOYMENT_ID=//p' "$ENV_FILE")
  [ "$old" = "$new" ] || { echo "这台实例上装的是另一套部署的控制台（DEPLOYMENT_ID=${old:-legacy}），换一台实例" >&2; exit 1; }
fi
command -v python3.11 >/dev/null || dnf -y -q install python3.11
id gpu-hunter >/dev/null 2>&1 || useradd --system --home-dir "$APP_DIR" --shell /sbin/nologin gpu-hunter
install -d -m 755 "$APP_DIR" "$APP_DIR/app"
[ -x "$APP_DIR/venv/bin/python" ] || python3.11 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install -q --upgrade 'boto3>=1.35'
rm -f "$APP_DIR"/app/*.py  # 去掉旧版本遗留的模块
install -d -m 755 "$APP_DIR/app/web"
install -m 644 "$SRC"/*.py "$SRC"/gpu_probe.sh "$APP_DIR/app/"
install -m 644 "$SRC"/web/index.html "$SRC"/web/app.js "$SRC"/web/app.css "$APP_DIR/app/web/"
install -m 640 -g gpu-hunter "$ENV_FILE" /etc/gpu-hunter.env
cat >/etc/systemd/system/gpu-hunter-console.service <<'UNIT'
[Unit]
Description=GPU hunter console
After=network-online.target
Wants=network-online.target

[Service]
User=gpu-hunter
EnvironmentFile=/etc/gpu-hunter.env
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/opt/gpu-hunter/venv/bin/python /opt/gpu-hunter/app/server.py
Restart=always
RestartSec=5
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable -q gpu-hunter-console
systemctl restart gpu-hunter-console
# 启动时要读 SSM 里的令牌，给几秒
port=$(sed -n 's/^GPU_HUNTER_PORT=//p' /etc/gpu-hunter.env)
bind=$(sed -n 's/^GPU_HUNTER_BIND=//p' /etc/gpu-hunter.env)
case "$bind" in 0.0.0.0) bind=127.0.0.1 ;; esac
for _ in 1 2 3 4 5 6 7 8 9 10; do
  sleep 2
  if curl -fsS -o /dev/null "http://$bind:$port/"; then echo "控制台服务已启动（$bind:${port}）"; exit 0; fi
done
echo "服务没有起来，最近的日志:" >&2
journalctl -u gpu-hunter-console -n 30 --no-pager >&2
exit 1
