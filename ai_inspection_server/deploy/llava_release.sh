#!/bin/bash
set -euo pipefail
cd /opt/ai-inspection/src
test -s /root/llava4b-test/test.jpg
test -s /data/models/llava4b/config.json
image=$(docker inspect patrol9b-prod --format '{{.Image}}')
units="ai-inspection-fleet ai-inspection-auditor"
for unit in $units; do systemctl is-active "$unit"; done
if docker inspect patrol-llava4b >/dev/null 2>&1; then exit 2; fi
rollback(){
  docker stop patrol-llava4b || true
  docker start patrol9b-prod
  systemctl start $units
  echo ROLLBACK
}
trap rollback ERR
systemctl stop $units
docker stop patrol9b-prod
docker run -d --name patrol-llava4b --restart unless-stopped --gpus all --read-only -v patrol4b-triton:/triton -e TRITON_CACHE_DIR=/triton --tmpfs /tmp:rw,size=2g --shm-size=1g --cap-drop ALL --security-opt no-new-privileges -e HOME=/tmp -e HF_HOME=/tmp/hf -e HF_HUB_OFFLINE=1 -e PYTHONDONTWRITEBYTECODE=1 -p 127.0.0.1:18139:8000 -v /data/models/llava4b:/model:ro -v /root/llava-release/llava_service.py:/serve.py:ro --entrypoint python3 "$image" -u /serve.py
for i in {1..90}; do
  if curl -fs http://127.0.0.1:18139/v1/models; then break; fi
  sleep 2
done
py=/opt/ai-inspection/.venv/bin/python
"$py" - <<'PY'
import base64,requests,json,concurrent.futures
url="http://127.0.0.1:18139/v1/chat/completions"
img="data:image/jpeg;base64,"+base64.b64encode(open("/root/llava4b-test/test.jpg","rb").read()).decode()
def check(n):
    parts=[dict(type="image_url",image_url=dict(url=img))]*n+[dict(type="text",text='你是物业安全巡检员。检查地库画面是否有明显火焰或浓烟，车灯和地面反光不属于火灾。只返回JSON对象，格式为{"火灾":"正常或违规","依据":"一句中文描述画面证据"}，必须二选一，不要返回坐标。')]
    resp=requests.post(url,json=dict(model="LLaVA-OneVision-2.5-4B-Instruct",messages=[dict(role="user",content=parts)],response_format=dict(type="json_object")),timeout=60)
    resp.raise_for_status()
    ans=json.loads(resp.json()["choices"][0]["message"]["content"])
    print(ans)
    assert ans["火灾"]=="正常"
check(1)
with concurrent.futures.ThreadPoolExecutor(2) as pool:
    list(pool.map(check,[1,2]))
PY
PYTHONPATH=$PWD "$py" /root/llava-release/llava_switch.py
trap - ERR
systemctl start $units
systemctl is-active $units
