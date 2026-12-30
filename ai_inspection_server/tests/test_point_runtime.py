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
    assert runtime_labels('healthy', sample, hosts)[:3] == ('healthy', '', '取流路径不存在')
    assert runtime_labels('unlaunched', None, [])[:2] == ('unlaunched', '')


def test_runtime_tags_filter_same_points_as_summary(client, machine, now, conn, ctx):
    fields = {"摄像头品牌": "测试", "link": "rtsp://demo:demo@192.0.2.1/a"}
    db.execute(conn, "UPDATE ai_inspection_point SET sub_plot='甲', status='有效',fields_enc=%s WHERE record_id='recP1'",
               (ctx.vault.seal(fields),))
    db.execute(conn, "UPDATE ai_inspection_machine SET sub_plot='甲',last_heartbeat_at=%s WHERE machine_id='gyh-01'", (now.now(),))
    for phase, code, parent, label in [
        ('error', 'capture_error', 'unknown', '取帧失败，连接待确认'),
        ('offline', 'stream_path', 'healthy', '取流路径不存在'),
        ('online', '', 'healthy', '分析成功'),
        ('error', 'ai_rate_limit', 'healthy', '分析失败'),
        ('offline', 'stream_auth', 'offline', '账号或密码校验失败'),
        ('offline', 'stream_unreachable', 'offline', '摄像头 IP 或端口不通'),
        ('offline', 'stream_timeout', 'unknown', '取流超时，连接待确认'),
    ]:
        now.tick(minutes=1)
        at = clock.to_ms(now.now())
        sample = dict(record_id='recP1', at=at, run_status=phase, error_code=code)
        if phase == 'online':
            sample['last_ai_at'] = at
        assert client.post(API+'/points/runtime', headers=machine, json={'items':[sample]}).json()['accepted'] == 1
        result = client.get(API+'/admin/cameras', headers=ADMIN, params={'status':label,'sub_plot':'甲'}).json()
        assert result['summary']['runtime_details'][parent][label] == result['total'] == 1
        assert [row['id'] for row in result['rows']] == ['recP1']
        summary = result['summary']
        assert summary['healthy'] + summary['offline_total'] + summary['never_online'] == summary['total']
        assert sum(summary['dropped_reasons'].values()) == summary['offline_total']
        assert sum(summary['runtime_details']['offline'].values()) == summary['offline'] + summary['incomplete'] + summary['unlaunched']
        assert sum(sum(counts.values()) for counts in summary['runtime_details'].values()) == summary['total']


def test_current_failure_detail_replaces_previous_detail_and_clears_on_success(client, machine, now, conn):
    url = API + '/points/runtime'
    report = dict(record_id='recP1', at=clock.to_ms(now.now()), run_status='error',
                  error_code='capture_error', error_detail='ffmpeg: rtsp://user:secret@camera/stream I/O error')
    assert client.post(url, headers=machine, json={'items': [report]}).json()['accepted'] == 1
    def stored_detail():
        return db.one(conn, 'SELECT error_detail FROM ai_inspection_point_runtime WHERE record_id=%s', ('recP1',))['error_detail']
    assert stored_detail() == 'ffmpeg: [连接地址已隐藏] I/O error'
    success = dict(record_id='recP1', at=report['at'] + 1, run_status='online')
    assert client.post(url, headers=machine, json={'items': [success]}).json()['accepted'] == 1
    client.post(url, headers=machine, json={'items': [report]})
    assert stored_detail() == ''


def test_capture_evidence_overrides_configuration():
    from app.camera_inventory import runtime_labels
    from app.capture_status import round_outcome
    hosts = [dict(heartbeat=True, online=True)]
    for detail, expected, outcome in [
        ('现场取帧失败', 'unknown', '连接待确认'),
        ('中台未收到终端视频帧', 'unknown', '连接待确认'),
        ('中台视频帧解码或写入失败', 'healthy', '截图失败'),
        ('已连接摄像头，现场取帧失败', 'healthy', '截图失败'),
        ('RTSP 连接失败', 'offline', '离线'),
        ('RTSP 鉴权失败', 'offline', '离线'),
    ]:
        sample = dict(run_status='error', error_code='capture_error', error_detail=detail)
        for base in ('healthy', 'offline'):
            assert runtime_labels(base, sample, hosts)[0] == expected
        assert round_outcome('截图失败', detail) == outcome
