#!/bin/bash
set -euo pipefail
cd /opt/ai-inspection
test -x a15-venv/bin/python
test -f src/deploy/fleet.py
test -d /var/lib/junfa-a15
ffmpeg -hide_banner -decoders 2>&1 | grep -w hevc
ffmpeg -hide_banner -decoders 2>&1 | grep -w h264
runuser -u junfa-a15 -- env PYTHONPATH=/opt/ai-inspection/src:/opt/ai-inspection/src/ai_inspection:/opt/ai-inspection/src/deploy /opt/ai-inspection/a15-venv/bin/python -c 'import fleet, fcntl; print("Fleet import OK")'
umask 077
if [[ ! -e fleet.env ]]; then
    .venv/bin/python -c 'import secrets; print("JUNFA_FLEET_KEY="+secrets.token_hex(32))' >fleet.env
    printf '%s\n' JUNFA_INFLIGHT=96 JUNFA_MODEL_INFLIGHT=48 JUNFA_DECODERS=4 JUNFA_SITE_INFLIGHT=6 >>fleet.env
fi
grep -Eq '^JUNFA_FLEET_KEY=[a-f0-9]{64}$' fleet.env
install -m 644 src/deploy/ai-inspection-fleet.service /etc/systemd/system/
drop=/etc/systemd/system/ai-inspection-api.service.d/fleet.conf
install -d /etc/systemd/system/ai-inspection-api.service.d
legacy=0
if systemctl is-active --quiet ai-inspection-a15; then legacy=1; fi
rollback(){
    if [[ "$legacy" == 1 ]]; then
        systemctl disable --now ai-inspection-fleet || true
        printf '%s\n' '[Service]' >"$drop"
        systemctl daemon-reload
        systemctl restart ai-inspection-api
        systemctl enable --now ai-inspection-a15
    fi
    journalctl -u ai-inspection-fleet -n 15 --no-pager
    exit 1
}
if [[ "$legacy" == 1 ]]; then systemctl stop ai-inspection-a15; fi
printf '%s\n' '[Service]' 'EnvironmentFile=/opt/ai-inspection/fleet.env' >"$drop"
systemctl daemon-reload || rollback
systemctl restart ai-inspection-api || rollback
start=$(date +%s)
systemctl enable ai-inspection-fleet || rollback
systemctl restart ai-inspection-fleet || rollback
for i in {1..45}; do
    if systemctl is-active --quiet ai-inspection-fleet && [[ $(stat -c %Y /var/lib/junfa-a15/fleet/ready 2>/dev/null || echo 0) -ge $start ]]; then
        systemctl disable ai-inspection-a15 || true
        echo '统一调度服务已连接中台，请检查地块数、点位数与巡检结果'
        journalctl -u ai-inspection-fleet -n 8 --no-pager
        exit 0
    fi
    sleep 2
done
rollback
