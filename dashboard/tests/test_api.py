from types import SimpleNamespace
from unittest.mock import Mock
import datetime as dt
import pytest
from fastapi.testclient import TestClient
from app import db
from app.api import main
from app.api.auth import load_user

@pytest.fixture
def client(conn,dataset):
    user=dataset[0]
    main.app.dependency_overrides[load_user]=lambda:user
    main.app.dependency_overrides[main.conn_dep]=lambda:conn
    main.app.state.feishu=SimpleNamespace(media_download_url=Mock(return_value='https://example.test/image'))
    # No lifespan: startup would read deployment config. Dependencies are local fixtures.
    client=TestClient(main.app)
    yield client
    client.close()
    main.app.dependency_overrides.clear()

@pytest.mark.parametrize('query', ['from=bad','from=2026-09-03&to=2026-09-01','page=0','size=501','site_id=0','min_level=6'])
def test_bad_filters_rejected(client,query):
    assert client.get('/api/records?'+query).status_code==422

@pytest.mark.parametrize('record', ['r1security','r2env','unassigned','deleted'])
def test_photos_respect_scene_site_and_deletion(client,seed,record):
    seed('dash_record',source_id=1,record_id='unassigned',site_id=None,std_scene='环境类',photo_tokens='["test"]')
    seed('dash_record',source_id=1,record_id='deleted',site_id=1,std_scene='环境类',is_deleted=1,photo_tokens='["test"]')
    assert client.get(f'/api/photo/{record}/0?source_id=1').status_code==404
    main.app.state.feishu.media_download_url.assert_not_called()


def test_photo_authorized_and_stream_closed(client,monkeypatch):
    response=Mock(status_code=200,headers={'Content-Type':'image/jpeg'})
    response.iter_content.return_value=iter([b'image'])
    monkeypatch.setattr('requests.get',lambda *a,**kw:response)
    r=client.get('/api/photo/r1env/0?source_id=1')
    assert r.status_code==200 and r.content==b'image'
    response.close.assert_called_once()


def test_export_matches_record_filter(client):
    assert 'r1security' not in client.get('/api/export/records').text
    # A high-level filter that excludes the fixture record yields only the header.
    r=client.get('/api/export/records?min_level=5')
    assert r.status_code==200 and len(r.text.splitlines())==1


def test_ai_normal_drilldown_and_export_match_first_alarm_resolved_count(client, conn, seed):
    db.execute(conn, "UPDATE dash_record SET std_status='first_alarm',std_review='resolved' WHERE record_id='r1env'")
    seed('dash_record', source_id=1, record_id='exclude-multiple', site_id=1,
         std_scene='环境类', std_status='repeat_alarm', std_review='resolved')
    seed('dash_record', source_id=1, record_id='exclude-old-normal', site_id=1,
         std_scene='环境类', std_status='auto_cleared', std_review='resolved')
    params = {'std_status': 'first_alarm', 'std_review': 'resolved'}
    data = client.get('/api/dashboard').json()
    detail = client.get('/api/records', params=params).json()
    assert data['kpi']['closed'] == detail['total'] == 1
    assert detail['rows'][0]['record_id'] == 'r1env'
    exported = client.get('/api/export/records', params=params)
    assert exported.status_code == 200 and len(exported.text.splitlines()) == 2
    assert 'exclude-multiple' not in exported.text and 'exclude-old-normal' not in exported.text


def test_end_date_includes_fractional_last_second(client,conn):
    db.execute(conn,"UPDATE dash_record SET src_created_at=%s WHERE record_id='r1env'",[dt.datetime(2026,9,1,23,59,59,500000)])
    assert client.get('/api/records?from=2026-09-01&to=2026-09-01').json()['total']==1


def test_csv_formula_is_escaped():
    out=''.join(main._csv_stream([{'x':'=HYPERLINK("bad")'}],[('x','value')]))
    assert "'=HYPERLINK" in out


def test_scene_export_excludes_sites_without_configured_points(client, conn):
    db.execute(conn, "DELETE FROM dash_point WHERE site_id=1 AND scene='环境类'")
    assert client.get('/api/dashboard?scene=环境类').json()['sites'] == []
    result = client.get('/api/export/records?scene=环境类')
    assert result.status_code == 200 and len(result.text.splitlines()) == 1


def test_alarm_drilldown_and_export_preserve_scope_and_corrected_time(client, conn, seed):
    db.execute(conn, "UPDATE dash_record SET std_review='resolved',src_created_at=%s,src_updated_at=%s WHERE record_id='r1env'", (dt.datetime(2026,9,1,9), dt.datetime(2026,9,1,10)))
    seed('dash_record', source_id=1, record_id='normal', site_id=1, std_scene='环境类', std_status='auto_cleared', std_review='none', alarm_times=0)
    params = '?alarm_only=true&std_review=resolved'
    result = client.get('/api/records'+params).json()
    assert result['total'] == 1
    assert result['rows'][0]['handled_at'] == '2026-09-01T09:45:00'
    exported = client.get('/api/export/records'+params).text
    assert len(exported.splitlines()) == 2
    assert '处理完成时间（源时间减15分钟）' in exported
    assert '2026-09-01 09:45:00' in exported
    assert 'normal' not in exported


@pytest.mark.parametrize('path', ['/', '/index.html', '/app.js', '/map.js', '/charts.js', '/app.css', '/login.css'])
def test_entry_and_scripts_do_not_reuse_stale_conditional_cache(client, path):
    first = client.get(path)
    assert first.status_code == 200
    assert first.headers['cache-control'] == 'no-store'
    response = client.get(path, headers={'If-None-Match': first.headers['etag'],
                                         'If-Modified-Since': first.headers['last-modified']})
    assert response.status_code == 200
    assert response.content == first.content


def test_standard_site_filter_keeps_same_project_and_same_named_children_separate(client, conn, dataset, seed):
    limited, admin = dataset
    db.execute(conn,"UPDATE dash_site SET project='合并项目',std_site='标准A' WHERE id=1")
    db.execute(conn,"UPDATE dash_site SET project='合并项目',std_site='标准B' WHERE id=2")
    for sid in (1,2):
        seed('dash_order', source_id=sid+10, record_id=f'O{sid}', site_id=sid, std_status='open')
        seed('dash_order_record',source_id=sid+10,order_rec_id=f'O{sid}',rec_source_id=sid,insp_rec_id=f'r{sid}env')
    assert client.get('/api/filters').json()['std_sites']==['标准A']
    main.app.dependency_overrides[load_user]=lambda:admin
    assert client.get('/api/filters').json()['std_sites']==['标准A','标准B']
    params={'std_site':'标准A','site_id':1}
    assert [s['site_id'] for s in client.get('/api/dashboard',params=params).json()['sites']]==[1]
    assert [s['site_id'] for s in client.get('/api/points',params=params).json()['sites']]==[1]
    for route in ('records','orders'):
        rows=client.get('/api/'+route,params=params).json()['rows']
        assert rows and {r['std_site'] for r in rows}=={'标准A'}
        exported=client.get('/api/export/'+route,params=params)
        assert exported.status_code==200 and '标准A' in exported.text and '标准B' not in exported.text
        # Same child name in another standard site must not match the selected pair.
        assert client.get('/api/'+route,params={'std_site':'标准A','site_id':2}).json()['total']==0
    assert client.get('/api/dashboard',params={'std_site':'标准A','site_id':2}).json()['sites']==[]
    assert client.get('/api/points',params={'std_site':'标准A','site_id':2}).json()['sites']==[]


@pytest.mark.parametrize('endpoint',['dashboard','records','orders','points','export/records','export/orders'])
def test_dates_after_latest_visible_data_are_rejected(client,conn,endpoint):
    today=dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date()
    last=today-dt.timedelta(days=1)
    db.execute(conn,'UPDATE dash_record SET src_created_at=%s',(dt.datetime.combine(last,dt.time(12)),))
    # A normal refresh before today's data exists must not be mistaken for an empty day.
    r=client.get('/api/'+endpoint,params={'from':str(today)})
    assert r.status_code==422 and str(last) in r.json()['detail']
    r=client.get('/api/'+endpoint,params={'to':str(today+dt.timedelta(days=1))})
    assert r.status_code==422
    assert client.get('/api/'+endpoint,params={'from':str(last),'to':str(last)}).status_code==200


def test_date_limit_advances_after_sync_and_empty_accounts_keep_unfiltered_view(client,conn):
    today=dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date()
    last=today-dt.timedelta(days=1)
    db.execute(conn,'UPDATE dash_record SET src_created_at=%s',(dt.datetime.combine(last,dt.time()),))
    assert client.get('/api/filters').json()['max_date']==str(last)
    db.execute(conn,"UPDATE dash_record SET src_created_at=%s WHERE record_id='r1env'",(dt.datetime.combine(today,dt.time()),))
    assert client.get('/api/freshness').json()['max_date']==str(today)
    assert client.get('/api/records',params={'from':str(today),'to':str(today)}).status_code==200
    db.execute(conn,'UPDATE dash_record SET is_deleted=1')
    assert client.get('/api/filters').json()['max_date'] is None
    assert client.get('/api/dashboard').status_code==200
    assert client.get('/api/dashboard',params={'to':str(last)}).status_code==422


def test_current_scene_chart_filter_detail_export_and_photo_agree(client, conn):
    day = dt.datetime(2026, 9, 16, 12)
    db.execute(conn, "UPDATE dash_record SET std_scene='门岗类',scene='门岗类',src_created_at=%s WHERE record_id='r1env'", (day,))
    params = {'from': '2026-09-16', 'to': '2026-09-16', 'scene': '环境类'}
    assert client.get('/api/filters', params=params).json()['scenes'] == ['环境类']
    data = client.get('/api/dashboard', params=params).json()
    assert data['by_scene'][0]['scene'] == '环境类'
    rows = client.get('/api/records', params=params).json()['rows']
    assert len(rows) == 1 and rows[0]['scene'] == '环境类'
    exported = client.get('/api/export/records', params=params)
    assert exported.status_code == 200 and '门岗类' not in exported.text and '环境类' in exported.text
    db.execute(conn, "UPDATE dash_point SET scene='秩序类' WHERE point_code='P1env'")
    assert client.get('/api/photo/r1env/0?source_id=1').status_code == 404
    main.app.state.feishu.media_download_url.assert_not_called()


def test_handling_sample_api_and_export_match_metric(client, conn, seed):
    db.execute(conn, "UPDATE dash_record SET std_status='first_alarm',source_alarm_minutes=35,std_review='none' WHERE record_id='r1env'")
    for name, status, duration in [('zero', 'first_alarm', 0), ('repeat', 'repeat_alarm', 50), ('yes', 'first_alarm', 25)]:
        seed('dash_record', source_id=1, record_id=name, location=name, site_id=1,
             point_code='P1env', std_status=status, source_alarm_minutes=duration)
    db.execute(conn, "UPDATE dash_record SET std_status='first_alarm',source_alarm_minutes=999 WHERE record_id='r1security'")
    k = client.get('/api/dashboard').json()['kpi']
    detail = client.get('/api/records?handling_only=true').json()
    assert k['handling_samples'] == detail['total'] == 2
    assert k['avg_handling_minutes'] == 15
    assert {r['record_id'] for r in detail['rows']} == {'r1env', 'yes'}
    out = client.get('/api/export/records?handling_only=true')
    assert out.status_code == 200 and len(out.text.splitlines()) == 3
    assert 'yes' in out.text and 'zero' not in out.text and 'repeat' not in out.text
