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

def test_fleet_binding_and_relay_config(client,conn,machine,monkeypatch,tmp_path):
    from app import central_frames as cf
    from conftest import API
    secret="fleet-secret"
    monkeypatch.setenv("JUNFA_FLEET_KEY",secret)
    monkeypatch.setenv("JUNFA_FLEET_ROOT",str(tmp_path))
    owner=conn.raw.execute("SELECT id FROM ai_inspection_machine LIMIT 1").fetchone()[0]
    master={"Authorization":"Bearer "+secret}
    worker={"Authorization":"Bearer "+cf.site_token(secret,owner)}
    assert client.get(API+"/frames/fleet",headers=machine).status_code==403
    assert client.get(API+"/frames/fleet",headers=master).json()["sites"]==[]
    assert client.get(API+"/config",headers=worker).status_code==409
    assert not client.get(API+"/frames/ready",headers=machine).json()["ready"]
    (tmp_path/"ready").touch()
    from app import configpkg
    original=configpkg.get
    def with_model(*args):
        version,pkg=original(*args)
        return version,dict(pkg,model={"fields":{"厂商":"test","模型版本":"vision","API KEY":"dummy","接口地址":"https://example.org"}})
    monkeypatch.setattr(configpkg,"get",with_model)
    assert client.get(API+"/frames/ready",headers=machine).json()["ready"]
    result=client.get(API+"/config?relay=1",headers=machine).json()["config"]
    assert "model" not in result and "rules" not in result
    assert all(set(p)=={"record_id","auto_no","link"} for p in result["points"])
    beat={"stats":{"relay_only":True,"fleet_relay":True},"version":"3.0.19"}
    assert client.post(API+"/heartbeat",headers=machine,json=beat).status_code==200
    assert client.get(API+"/frames/fleet",headers=master).json()["sites"][0]["id"]==owner
    assert client.get(API+"/config",headers=worker).json()["config"]["release"] is None
    assert client.post(API+"/heartbeat",headers=worker,json=beat).status_code==403
    queue=cf.FrameQueue.fleet(owner)
    received=[]
    t=threading.Thread(target=lambda:received.append(queue.capture(owner,"rec1")))
    t.start()
    for _ in range(80):
        jobs=client.get(API+"/frames/jobs",headers=machine).json()["jobs"]
        if jobs:break
        time.sleep(.02)
    assert client.put(API+"/frames/jobs/"+jobs[0]["id"],headers=machine,content=b"encoded").status_code==200
    t.join(2)
    assert received==[b"encoded"]
    client.post(API+"/heartbeat",headers=machine,json={"stats":{}})
    assert client.get(API+"/config",headers=worker).status_code==409
