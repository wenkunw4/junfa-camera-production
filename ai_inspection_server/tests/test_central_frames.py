import threading
import time

import pytest
from fastapi import HTTPException
from app.central_frames import FrameQueue, relay_ready


def test_single_claim_and_ownership(tmp_path):
    queue = FrameQueue(tmp_path)
    results = []
    thread = threading.Thread(target=lambda: results.append(queue.capture(1, "recP1")))
    thread.start()
    for _ in range(100):
        jobs = queue.claim(1)
        if jobs:
            break
        time.sleep(.02)
    assert len(jobs) == 1 and not queue.claim(1)
    ticket = jobs[0]["id"]
    with pytest.raises(HTTPException):
        queue.finish(2, ticket, b"invalid", "")
    queue.finish(1, ticket, b"video", "")
    thread.join(2)
    assert results == [b"video"]


def test_gate_requires_relay_heartbeat():
    machine = dict(plot="伊顿庄园A15", sub_plot="伊顿庄园A15", stats_json="{}")
    assert not relay_ready(machine)
    machine["stats_json"] = '{"relay_only":true}'
    assert relay_ready(machine)
    assert not relay_ready(dict(machine, plot="其他"))

def test_api_pilot(client, conn, machine, monkeypatch):
    from app.central_frames import SITE
    from conftest import API, ADMIN
    worker = {"Authorization": "Bearer worker-secret"}
    monkeypatch.setenv("AI_INSPECTION_A15_WORKER_TOKEN", "worker-secret")
    assert client.get(API+"/frames/jobs", headers=machine).status_code == 403
    conn.raw.execute("UPDATE ai_inspection_machine SET plot=?,sub_plot=?", (SITE,SITE))
    conn.raw.execute("UPDATE ai_inspection_point SET plot=?,sub_plot=?", (SITE,SITE))
    point = conn.raw.execute("SELECT record_id FROM ai_inspection_point LIMIT 1").fetchone()[0]
    assert client.post(API+"/frames/capture/"+point,headers=worker).status_code == 409
    assert client.post(API+"/heartbeat",headers=machine,json={"version":"3.0.18","stats":{"relay_only":True}}).status_code == 200
    assert client.post(API+"/heartbeat", headers=worker,json={}).status_code == 403
    assert client.get(API+"/config",headers=worker).json()["config"]["release"] is None
    assert client.post(API+"/frames/capture/other",headers=worker).status_code == 404
    assert client.get(API+"/admin/cameras/"+point+"/rounds",headers=ADMIN).json()=={"rows":[]}
    assert client.get(API+"/frames/ready", headers=machine).json()["ready"]
    result=[]
    thread=threading.Thread(target=lambda:result.append(client.post(API+"/frames/capture/"+point,headers=worker)))
    thread.start()
    for _ in range(50):
        jobs=client.get(API+"/frames/jobs",headers=machine).json()["jobs"]
        if jobs:
            break
        time.sleep(.03)
    assert client.put(API+"/frames/jobs/"+jobs[0]["id"],headers=machine,content=b"frame").status_code==200
    thread.join(3)
    assert result[0].content==b"frame"
