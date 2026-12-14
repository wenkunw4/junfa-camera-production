#!/bin/bash
set -euo pipefail
cd /opt/ai-inspection
test -f src/ai_inspection/src/central_capture.py
.venv/bin/python -c 'import sys; assert sys.version_info >= (3,10)'
ffmpeg -hide_banner -decoders 2>&1 | grep -w hevc
ffmpeg -hide_banner -decoders 2>&1 | grep -w h264
.venv/bin/python -m venv a15-venv
a15-venv/bin/python -m pip install -r src/ai_inspection/requirements.txt 'apscheduler<4' 'openai<3'
id junfa-a15 >/dev/null 2>&1 || useradd --system --home-dir /var/lib/junfa-a15 --shell /sbin/nologin junfa-a15
install -d -m 700 -o junfa-a15 /var/lib/junfa-a15
runuser -u junfa-a15 -- /opt/ai-inspection/a15-venv/bin/python -c 'import sys; sys.path.insert(0,"/opt/ai-inspection/src/ai_inspection"); import main,src.central_capture'
umask 077
if [[ ! -e a15.env ]]; then
    .venv/bin/python -c 'import secrets; print("AI_INSPECTION_A15_WORKER_TOKEN="+secrets.token_hex(32))' > a15.env
fi
grep -Eq '^AI_INSPECTION_A15_WORKER_TOKEN=[a-f0-9]{64}$' a15.env
install -d /etc/systemd/system/ai-inspection-api.service.d
printf '%s\n' '[Service]' 'EnvironmentFile=/opt/ai-inspection/a15.env' >/etc/systemd/system/ai-inspection-api.service.d/a15.conf
install -m 644 src/deploy/ai-inspection-a15.service /etc/systemd/system/
systemctl daemon-reload
systemctl restart ai-inspection-api
systemctl is-active ai-inspection-api
echo 'A15 prepared, worker not started'
