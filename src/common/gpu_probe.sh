#!/bin/bash
# gpu-hunter-probe v1：GPU 闲置探针。装一个 systemd 服务，每分钟把各卡利用率写到串口控制台，
# 控制器用 ec2 get-console-output 读取。实例不需要网络出口，也不需要 IAM 角色。可重复执行。
install -d /usr/local/sbin
cat >/usr/local/sbin/gpu-hunter-probe <<'PROBE'
#!/bin/bash
# 每 10 秒采样一次，每分钟写一行：
#   GPUH1 t=<时间戳> u=<各卡这一分钟的最高利用率> m=<各卡显存占用%> p=<占用 GPU 的进程数> end
# 读不到利用率（例如开了 MIG）记 -1；没有 GPU 或驱动写 nogpu。
out=/dev/ttyS0
[ -w "$out" ] || out=/dev/console
while :; do
  peak=() mem=() seen=0
  for _ in 1 2 3 4 5 6; do
    if rows=$(timeout 8 nvidia-smi --query-gpu=utilization.gpu,memory.used,memory.total --format=csv,noheader,nounits 2>/dev/null); then
      seen=1 i=0
      while IFS=', ' read -r u used total; do
        [[ $u =~ ^[0-9]+$ ]] || u=-1
        [[ $used =~ ^[0-9]+$ && $total =~ ^[1-9][0-9]*$ ]] || { used=0 total=1; }
        : "${peak[i]:=-1}"
        [ "$u" -le "${peak[i]}" ] || peak[i]=$u
        mem[i]=$((used * 100 / total))
        i=$((i + 1))
      done <<<"$rows"
    fi
    sleep 10
  done
  if [ "$seen" = 1 ]; then
    procs=$(timeout 8 nvidia-smi --query-compute-apps=pid --format=csv,noheader 2>/dev/null | grep -c .)
    line="GPUH1 t=$(date +%s) u=$(IFS=,; echo "${peak[*]}") m=$(IFS=,; echo "${mem[*]}") p=$procs end"
  else
    line="GPUH1 t=$(date +%s) nogpu end"
  fi
  echo "$line" >"$out" 2>/dev/null
done
PROBE
chmod 755 /usr/local/sbin/gpu-hunter-probe
cat >/etc/systemd/system/gpu-hunter-probe.service <<'UNIT'
[Unit]
Description=gpu-hunter GPU idle probe
[Service]
ExecStart=/usr/local/sbin/gpu-hunter-probe
Restart=always
RestartSec=30
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable gpu-hunter-probe.service
systemctl restart gpu-hunter-probe.service
