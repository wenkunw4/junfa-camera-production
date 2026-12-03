from app import clock, db
from conftest import API, ADMIN


def test_runtime_ownership_and_stale_replay(client, machine, now, conn):
    at=clock.to_ms(now.now())
    url=API+'/points/runtime'
    report=dict(record_id='recP1',at=at,run_status='online',last_ai_at=at,heartbeat_at=at)
    assert client.post(url,json={'items':[report]}).status_code==401
    assert client.post(url,headers=machine,json={'items':[report]}).json()['accepted']==1
    foreign=dict(report,record_id='recP3')
    assert client.post(url,headers=machine,json={'items':[foreign]}).json()['accepted']==0
    now.tick(minutes=20)
    failed=dict(report,at=clock.to_ms(now.now()),run_status='error',error_code='ai_error',last_ai_at=None)
    assert client.post(url,headers=machine,json={'items':[failed]}).status_code==200
    client.post(url,headers=machine,json={'items':[report]})
    row=db.one(conn,'SELECT * FROM ai_inspection_point_runtime WHERE record_id=%s',('recP1',))
    assert row['run_status']=='error'
    assert row['last_ai_at']==clock.from_ms(at)
    assert row['heartbeat_at']==clock.from_ms(at)
    data=client.get(API+'/admin/cameras',headers=ADMIN).json()
    point=next(r for r in data['rows'] if r['id']=='recP1')
    assert point['last_ai_at'] is not None
    assert point['runtime_error']=='ai_error'


def test_bad_runtime_payload_does_not_write(client,machine,now,conn):
    at=clock.to_ms(now.now())
    for item in [dict(record_id='recP1',at=at,run_status='online',error_code='raw-secret'),
                 dict(record_id='recP1',at=at,run_status='online',last_ai_at=at+1000),
                 dict(record_id='recP1',at=at+3600000,run_status='online')]:
        assert client.post(API+'/points/runtime',headers=machine,json={'items':[item]}).json()['accepted']==0
    assert db.scalar(conn,'SELECT COUNT(*) FROM ai_inspection_point_runtime')==0


def test_heartbeat_does_not_overwrite_ai_time(client,machine,now,conn):
    at=clock.to_ms(now.now())
    url=API+'/points/runtime'
    client.post(url,headers=machine,json={'items':[dict(record_id='recP1',at=at,run_status='online',last_ai_at=at)]})
    now.tick(minutes=1)
    beat=clock.to_ms(now.now())
    r=client.post(url,headers=machine,json={'items':[dict(record_id='recP1',at=beat,run_status='checking',heartbeat_at=beat)]})
    assert r.json()['accepted']==1
    row=db.one(conn,'SELECT * FROM ai_inspection_point_runtime WHERE record_id=%s',('recP1',))
    assert row['heartbeat_at']==clock.from_ms(beat)
    assert row['last_ai_at']==clock.from_ms(at)


def test_last_analysis_and_offline_reason_are_independent():
    from app.camera_inventory import runtime_labels
    sample = dict(run_status='online', error_code='ai_rate_limit', last_ai_at=None)
    hosts = [dict(heartbeat=True, online=True)]
    assert runtime_labels('offline', sample, hosts)[:3] == ('healthy', '', '分析失败')
    hosts[0]['online'] = False
    assert runtime_labels('healthy', sample, hosts)[:2] == ('offline', '客户端离线')
    hosts[0]['online'] = True
    sample.update(run_status='offline', error_code='stream_path')
    assert runtime_labels('healthy', sample, hosts)[:2] == ('offline', '取流路径不存在')
    assert runtime_labels('unlaunched', None, [])[:2] == ('unlaunched', '')
