import datetime as dt

from app.camera_inventory import classify, connection
from conftest import PLOT_A

API = '/ai_inspection/v1/admin/cameras'
ADMIN = {'Authorization': 'Bearer admin-token'}


def test_inventory_privacy_and_filters(client, synced):
    assert client.get(API).status_code == 401
    r = client.get(API, headers=ADMIN)
    assert r.status_code == 200
    assert r.headers['cache-control'] == 'no-store'
    assert 'Cam-Pass-1' not in r.text and 'rtsp://' not in r.text
    data = r.json()
    assert data['total'] == 3
    assert data['summary']['offline'] == 0
    assert data['summary']['incomplete'] == 3
    assert data['summary']['eligible'] == 0
    assert data['summary']['healthy'] == 0
    row = next(x for x in data['rows'] if x['id'] == 'recP1')
    assert row['ip'] == '10.0.0.1' and row['has_password']
    assert 'username' not in row and 'password' not in row
    assert client.get(API, headers=ADMIN, params={'q':'Cam-Pass-1'}).json()['total'] == 0
    assert client.get(API, headers=ADMIN, params={'q':'10.0.0.1'}).json()['total'] == 1
    assert client.get(API, headers=ADMIN, params={'sub_plot':''}).json()['total'] == 2
    assert client.get(API, headers=ADMIN, params={'page':2,'size':2}).json()['rows'][0]['id']
    assert client.get(API, headers=ADMIN, params={'status':'bad'}).status_code == 422


def test_credentials_require_admin_and_are_separate(client, synced):
    assert client.post(API+'/recP1/credentials').status_code == 401
    r = client.post(API+'/recP1/credentials', headers=ADMIN)
    assert r.json() == {'username':'admin','password':'Cam-Pass-1'}
    assert r.headers['cache-control'] == 'no-store'
    assert client.post(API+'/missing/credentials', headers=ADMIN).status_code == 404


def test_connection_preserves_secret_and_decodes_rtsp():
    c = connection({'link':[{'text':'rtsp://user:p%40ss@10.0.0.1:554/a'}],
                    '摄像头密码':[{'text':' secret '}]})
    assert c['password'] == ' secret '
    assert c['ip'] == '10.0.0.1' and c['port'] == '554'
    assert not c['brand']
    assert connection({'link':'rtsp://u:p%40ss@host/x'})['password'] == 'p@ss'
    assert connection({'link':'rtsp://['})['ip'] == ''


def test_inventory_projection_backfill_and_legacy_edit(client, synced, conn, ctx):
    from app import camera_inventory, db

    db.execute(conn, "UPDATE ai_inspection_point SET inventory_enc=NULL")
    legacy = client.get(API, headers=ADMIN).json()
    assert camera_inventory.backfill(conn, ctx.vault, batch_size=2) == (3, 0)
    assert camera_inventory.backfill(conn, ctx.vault, batch_size=2) == (0, 0)
    projected = client.get(API, headers=ADMIN).json()
    assert projected == legacy

    token = db.scalar(conn, "SELECT inventory_enc FROM ai_inspection_point WHERE record_id='recP1'")
    summary = ctx.vault.open(token[64:])
    assert summary["username"] is True and summary["password"] is True
    assert 'link' not in summary
    db.execute(conn, "UPDATE ai_inspection_point SET fields_enc=%s WHERE record_id='recP1'",
               (ctx.vault.seal({'摄像头品牌':'更新的品牌', 'link':'rtsp://test:secret@192.0.2.1/a'}),))
    result = client.get(API, headers=ADMIN, params={'brand':'更新的品牌','include_stats':'false'}).json()
    assert result['total'] == 1 and result['rows'][0]['ip'] == '192.0.2.1'
    assert camera_inventory.backfill(conn, ctx.vault, batch_size=2) == (1, 0)


def test_completeness_and_deleted_assets(client, synced, conn, ctx):
    from app import db
    fields={'摄像头品牌':'测试品牌','摄像头IP':'192.0.2.1','摄像头账号':'test','摄像头密码':' secret ', 'link':'rtsp://test:secret@192.0.2.1/a'}
    db.execute(conn, "UPDATE ai_inspection_point SET fields_enc=%s, sub_plot='子地块' WHERE record_id=%s",
               (ctx.vault.seal(fields),'recP1'))
    r=client.get(API,headers=ADMIN,params={'incomplete':'true'}).json()
    assert r['total']==2 and r['summary']['incomplete']==2
    assert client.get(API,headers=ADMIN,params={'brand':'测试品牌'}).json()['total']==1
    db.execute(conn, 'UPDATE ai_inspection_point SET is_deleted=1 WHERE record_id=%s',('recP1',))
    assert client.get(API,headers=ADMIN).json()['total']==2
    assert client.post(API+'/recP1/credentials',headers=ADMIN).status_code==404


def test_status_uses_validity_and_missing_takes_priority():
    assert classify({'status':'有效'}) == 'healthy'
    assert classify({'status':'无效'}) == 'offline'
    assert classify({'fs_status':'有效'}) == 'healthy'
    assert classify({'status':'无效','fs_status':'有效'}) == 'offline'
    assert classify({'status':'有效','missing':['sub_plot']}) == 'incomplete'
    assert classify({'status':'无效','missing':['password']}) == 'incomplete'
    assert classify({'status':''}) == 'incomplete'


def test_site_summary_groups_by_standard_plot(client, synced, conn):
    from app import db
    db.execute(conn, "UPDATE ai_inspection_point SET sub_plot='子地块甲' WHERE record_id='recP2'")
    data=client.get(API,headers=ADMIN).json()
    assert data['summary']['sites']==2
    group=next(g for g in data['sites'] if g['total']==2)
    assert group['sub_plots']==['子地块甲']
    db.execute(conn, "UPDATE ai_inspection_point SET plot='' WHERE record_id='recP3'")
    data=client.get(API,headers=ADMIN).json()
    assert data['summary']['sites']==1
    assert data['summary']['missing_plot']==1
    assert data['rows'][-1]['id']=='recP3'


def test_runtime_eligibility_requires_all_fields_and_active_status(client, synced, conn, ctx):
    from app import db
    fields={'品牌':'品牌甲','link':'rtsp://admin:secret@192.0.2.1/a'}
    db.execute(conn, "UPDATE ai_inspection_point SET fields_enc=%s, sub_plot='子地块', fs_status='有效' WHERE record_id='recP1'", (ctx.vault.seal(fields),))
    def row():
        return next(r for r in client.get(API,headers=ADMIN).json()['rows'] if r['id']=='recP1')
    assert row()['eligible'] and row()['status']=='unlaunched'
    for field in ('plot','sub_plot'):
        old=row()[field]
        db.execute(conn, f"UPDATE ai_inspection_point SET {field}='' WHERE record_id='recP1'")
        assert not row()['eligible'] and field in row()['missing']
        assert row()['status']=='incomplete'
        db.execute(conn, f"UPDATE ai_inspection_point SET {field}=%s WHERE record_id='recP1'", (old,))
    db.execute(conn, "UPDATE ai_inspection_point SET status='无效', fs_status='无效' WHERE record_id='recP1'")
    assert row()['status']=='unlaunched' and not row()['missing']
    db.execute(conn, "UPDATE ai_inspection_point SET status='', fs_status='' WHERE record_id='recP1'")
    assert not row()['eligible']
    fields.pop('link')
    db.execute(conn, "UPDATE ai_inspection_point SET fields_enc=%s WHERE record_id='recP1'", (ctx.vault.seal(fields),))
    assert 'stream' in row()['missing'] and row()['status']=='incomplete'


def test_offline_error_log_is_redacted(client, synced, conn, ctx):
    from app import db
    fields={'品牌':'品牌甲','link':'rtsp://admin:secret@192.0.2.1/a'}
    db.execute(conn, "UPDATE ai_inspection_point SET fields_enc=%s, sub_plot='子地块', status='无效', err_log=%s WHERE record_id='recP1'", (ctx.vault.seal(fields),'timeout rtsp://admin:secret@192.0.2.1/a password=secret'))
    data=client.get(API,headers=ADMIN).json()
    row=next(r for r in data['rows'] if r['id']=='recP1')
    assert row['status']=='unlaunched'
    assert not row['error_log']
    from app.camera_inventory import safe_error
    redacted = safe_error('timeout rtsp://admin:secret@192.0.2.1/a password=secret', fields)
    assert 'timeout' in redacted and 'secret' not in redacted and 'rtsp://' not in redacted
    assert 'secret' not in row['error_log'] and 'rtsp://' not in row['error_log']
    assert data['summary']['total']==sum(data['summary'][k] for k in ('healthy','offline','incomplete','unknown','unlaunched'))


def test_heartbeat_uses_latest_existing_status_time(client,synced,conn):
    from app import db
    from app.camera_inventory import stamp
    older=dt.datetime(2026,11,26,10)
    newer=dt.datetime(2026,11,26,11)
    for ok,fail,expected in [(None,None,None),(older,None,older),(None,newer,newer),(older,newer,newer),(newer,older,newer)]:
        db.execute(conn,'UPDATE ai_inspection_point SET last_ok_at=%s,last_fail_at=%s WHERE record_id=%s',(ok,fail,'recP1'))
        row=next(r for r in client.get(API,headers=ADMIN).json()['rows'] if r['id']=='recP1')
        assert row['heartbeat_at']==stamp(expected)
        assert row['last_ok']==stamp(ok) and row['last_fail']==stamp(fail)
        assert row['last_ai_at'] is None


def test_latest_dispatch_uses_confirmed_orders_only(client,machine,conn,now):
    from app import db, clock
    from app.camera_inventory import stamp
    from test_events_feishu import new_event
    db.update(conn,'ai_inspection_site',dict(channel='feishu'),'plot=%s',(PLOT_A,))
    first=clock.now()
    for minutes,state,point in [(0,'created','recP1'),(5,'created','recP1'),(10,'failed','recP1'),(15,'verifying','recP1')]:
        eid=new_event(client,machine)
        sent=first+dt.timedelta(minutes=minutes)
        db.insert(conn,'ai_inspection_order',dict(event_id=eid,channel='tianwen',state=state,sent_at=sent,created_at=sent,updated_at=sent))
    rows=client.get(API,headers=ADMIN).json()['rows']
    assert next(r for r in rows if r['id']=='recP1')['last_dispatch_at']==stamp(first+dt.timedelta(minutes=5))
    assert next(r for r in rows if r['id']=='recP2')['last_dispatch_at'] is None


def test_statistics_ignore_detail_filters(client,synced):
    baseline=client.get(API,headers=ADMIN).json()
    for filters in ({'q':'no-such-camera'},{'brand':'no-such-brand'},{'scene':'no-such-scene'},{'status':'healthy'},{'incomplete':'true'}):
        result=client.get(API,headers=ADMIN,params=filters).json()
        assert result['summary']==baseline['summary']
        assert result['brands']==baseline['brands']
    point=baseline['rows'][0]
    scoped=client.get(API,headers=ADMIN,params={'plot':point['plot'],'sub_plot':point['sub_plot']}).json()
    assert scoped['summary']['total']==scoped['total']
    no_stats=client.get(API,headers=ADMIN,params={'include_stats':'false'}).json()
    assert no_stats['summary']=={} and no_stats['sites']==[]


def test_order_metrics_use_remote_misjudgment_and_site_scope(client,machine,conn):
    from app import db, clock
    from test_events_feishu import new_event
    db.update(conn,'ai_inspection_site',dict(channel='feishu'),'plot=%s',(PLOT_A,))
    for state,reason,misjudge in [('created','tianwen_void',1),('created','ops_closed',1),('created','',0),('failed','tianwen_void',1)]:
        eid=new_event(client,machine)
        db.update(conn,'ai_inspection_event',dict(close_reason=reason,is_misjudge=misjudge),'event_id=%s',(eid,))
        db.insert(conn,'ai_inspection_order',dict(event_id=eid,channel='tianwen',state=state,tw_order_id=eid,sent_at=clock.now(),created_at=clock.now(),updated_at=clock.now()))
        if reason=='tianwen_void':
            db.update(conn,'ai_inspection_order',dict(handling_status=2,ai_misjudge_note='天问反馈'),'event_id=%s',(eid,))
    db.update(conn,'ai_inspection_point',dict(scene='点位关联场景'),'record_id=%s',('recP1',))
    result=client.get(API,headers=ADMIN).json()
    assert result['misjudge_analysis']['scenes']==[{'scene':'点位关联场景','dispatched':3,'misjudged':1}]
    summary=result['summary']
    assert summary['completed_orders']==0
    assert summary['in_progress_orders']==2
    rows=client.get(API,headers=ADMIN).json()['rows']
    assert next(r for r in rows if r['id']=='recP1')['ai_misjudged']==1
    assert summary['dispatched_orders']==3
    assert summary['ai_misjudged']==1
    assert summary['ai_misjudge_rate']==1/3
    assert sum(row["ai_misjudged"] for row in result["order_sites"]) == 1
    summary=client.get(API,headers=ADMIN,params={'plot':'不存在的地块'}).json()['summary']
    assert summary['dispatched_orders']==0 and summary['ai_misjudged']==0
    assert summary['ai_misjudge_rate'] is None



def test_confirmed_tianwen_categories_reference_the_dispatch(client, machine, conn):
    from app import clock, db
    from test_events_feishu import new_event
    db.update(conn, "ai_inspection_site", dict(channel="feishu"), "plot=%s", (PLOT_A,))

    records = [
        ("created", "t1", "tianwen", "秩序", "绿化", "", "甲"),
        ("created", "t2", "tianwen", "", "保洁", "", "甲"),
        ("created", "t3", "tianwen", "", "", "环境类", "乙"),
        ("created", "t4", "tianwen", "", "绿化", "", "甲"),
        ("failed", "t5", "tianwen", "绿化", "绿化", "", "甲"),
        ("created", "", "tianwen", "绿化", "绿化", "", "甲"),
        ("created", "f1", "feishu", "", "绿化", "", "甲"),
    ]
    for state, receipt, channel, dispatched, category, scene, sub_plot in records:
        eid = new_event(client, machine)
        db.update(conn, "ai_inspection_event", dict(category=category, scene=scene, plot="测试地块", sub_plot=sub_plot),
                  "event_id=%s", (eid,))
        now = clock.now()
        db.insert(conn, "ai_inspection_order", dict(
            event_id=eid, state=state, tw_order_id=receipt, channel=channel,
            dispatch_category=dispatched, sent_at=now, created_at=now, updated_at=now))

    params = {"plot":"测试地块","q":"不影响统计的搜索"}
    data = client.get(API, headers=ADMIN, params=params).json()
    assert data["summary"]["dispatched_by_category"] == {"秩序":1, "保洁":2, "绿化":1}
    assert data["order_sites"] == [{
        "plot":"测试地块", "dispatched_orders":6, "completed_orders":0, "in_progress_orders":6, "ai_misjudged":0,
    }]
    data = client.get(API, headers=ADMIN, params={**params, "sub_plot":"甲"}).json()
    assert data["summary"]["dispatched_by_category"] == {"秩序":1, "保洁":1, "绿化":1}
    assert data["order_sites"][0]["in_progress_orders"] == data["summary"]["in_progress_orders"] == 5



def test_terminal_rollout_separates_never_reported_sites_from_offline_terminals(client, conn):
    from app import clock, db

    now = clock.now()
    for plot, sub in (("万宏国际", "A"), ("已上线地块", "A"), ("已上线地块", "B"), ("已撤销地块", "A")):
        db.insert(conn, "ai_inspection_site", dict(plot=plot, sub_plot=sub, created_at=now, updated_at=now))
    for machine, plot, heartbeat, revoked in (
        ("online-1", "已上线地块", now, None),
        ("offline-1", "已上线地块", now - dt.timedelta(days=1), None),
        ("pending-1", "万宏国际", None, None),
        ("revoked-1", "已撤销地块", now - dt.timedelta(days=1), now),
    ):
        db.insert(conn, "ai_inspection_machine", dict(
            machine_id=machine, plot=plot, sub_plot="A", token_hash=machine, created_at=now,
            last_heartbeat_at=heartbeat, revoked_at=revoked))

    result = client.get(API, headers=ADMIN).json()
    assert result["summary"]["machines_online"] == 1
    assert result["summary"]["machines_offline"] == 1
    assert result["summary"]["machines_unlaunched"] == 1
    assert result["summary"]["machines"] == 3
    assert "万宏国际" in result["unlaunched_plots"]
    assert "已撤销地块" not in result["unlaunched_plots"]
    assert "已上线地块" not in result["unlaunched_plots"]
    assert "万宏国际" in result["options"]["plots"]

    scoped = client.get(API, headers=ADMIN, params={"plot":"万宏国际"}).json()
    assert scoped["summary"]["unlaunched_plots"] == 1
    assert scoped["summary"]["machines_online"] == scoped["summary"]["machines_offline"] == 0
    assert scoped["unlaunched_plots"] == ["万宏国际"]
    assert scoped["summary"]["machines_unlaunched"] == 1

    scoped = client.get(API, headers=ADMIN, params={"plot":"已上线地块","sub_plot":"B"}).json()
    assert scoped["unlaunched_plots"] == ["已上线地块"]



def test_digital_scope_limits_sites_and_marks_all_unlaunched_cameras(client, conn, synced):
    import json
    from app import clock, db, digital_scope, runtime

    point = db.one(conn, "SELECT plot,sub_plot FROM ai_inspection_point WHERE record_id=%s", ("recP1",))
    plot, sub = point["plot"], point["sub_plot"]
    runtime.kv_set(conn, digital_scope.KEY, json.dumps([plot]))
    result = client.get(API, headers=ADMIN).json()
    assert result["options"]["plots"] == [plot]
    assert result["total"] == result["summary"]["unlaunched"] > 0
    assert result["summary"]["healthy"] == result["summary"]["offline"] == result["summary"]["incomplete"] == 0
    assert all(row["plot"] == plot and row["status"] == "unlaunched" for row in result["rows"])
    assert client.get(API, headers=ADMIN, params={"status": "incomplete"}).json()["total"] == 0

    now = clock.now()
    db.insert(conn, "ai_inspection_machine", dict(
        machine_id="deployed", plot=plot, sub_plot=sub, token_hash="test-token-hash",
        created_at=now, last_heartbeat_at=now))
    result = client.get(API, headers=ADMIN, params={"plot":plot,"sub_plot":sub}).json()
    assert result["summary"]["unlaunched"] == 0


def test_project_selection_limits_inventory_and_counts(client, synced, conn):
    from app import db
    from conftest import PLOT_A

    db.insert(conn, "ai_inspection_plot_project", dict(plot=PLOT_A, project="联动测试项目"))
    result = client.get(API, headers=ADMIN, params={"project": "联动测试项目"}).json()
    assert result["options"]["plots"] == [PLOT_A]
    assert result["total"] == result["summary"]["total"] == 2
    assert {row["plot"] for row in result["rows"]} == {PLOT_A}

def test_sandbox_events_are_open_not_misjudged_and_scoped(client, machine, conn):
    from app import db
    from test_events_feishu import new_event
    for state, misjudge, alarms in [('open', 0, 5), ('open', 0, 2), ('closed', 0, 9), ('open', 1, 11)]:
        event_id = new_event(client, machine)
        db.update(conn, 'ai_inspection_event', dict(status=state, is_misjudge=misjudge, alarm_count=alarms),
                  'event_id=%s', (event_id,))
    sites = client.get(API, headers=ADMIN).json()['sites']
    assert sum(s['pending_events'] for s in sites) == 2
    assert max(s['peak_alarms'] for s in sites) == 5
    assert not client.get(API, headers=ADMIN, params={'sub_plot': '未登记子地块'}).json()['sites']


def test_overview_offline_total_link_matches_inventory(client, synced):
    overview = client.get(API, headers=ADMIN).json()
    response = client.get(API, headers=ADMIN, params={'status':'offline_total'})
    assert response.status_code == 200
    assert response.json()['total'] == overview['summary']['offline_total']
    assert all(r['status'] in ('offline','unlaunched','incomplete') for r in response.json()['rows'])


def test_estate_page_is_bounded_and_respects_project_and_tag_scope(client, conn, synced):
    from app import db
    db.insert(conn, "ai_inspection_plot_project", dict(plot=PLOT_A, project="联动测试项目"))
    db.update(conn, "ai_inspection_point", dict(rule_codes_json='["fire","water"]'), "record_id=%s", ("recP1",))
    def load(**params):
        return client.get(API, headers=ADMIN, params=dict(size=500, **params))
    assert load().status_code == 422
    assert load(estate=True, plot=PLOT_A).status_code == 422
    assert load(estate=True, include_stats=False).status_code == 422
    query = dict(estate=True, include_stats=False, plot=PLOT_A, scene="tag:water")
    assert load(**query, project="其他项目").json()["total"] == 0
    page = load(**query, project="联动测试项目").json()
    assert page["total"] == 1 and page["rows"][0]["id"] == "recP1"
    assert "summary" not in page and page["rows"][0]["rule_codes"] == ["fire", "water"]


def test_same_event_counts_once_and_matches_two_scenes(client, machine, conn):
    from app import db, clock
    from test_events_feishu import new_event
    eid = new_event(client, machine)
    db.update(conn, "ai_inspection_event", dict(first_alarm_at=clock.now(), matched_rule_codes_json='["fire","water"]'),
              "event_id=%s", (eid,))
    summary = client.get(API, headers=ADMIN).json()["summary"]["inspection_day"]
    assert summary["detected"] == 1
    assert summary["types"] == {"fire": 1, "water": 1}


def test_latest_skips_scoped_by_plot_and_day(client, synced, tmp_path, monkeypatch):
    import sqlite3
    from app import clock
    path = tmp_path/"rounds.db"
    monkeypatch.setenv("JUNFA_A15_HISTORY", str(path))
    start = clock.to_ms(clock.now().replace(hour=0, minute=0, second=0, microsecond=0))
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE rounds(point,at,outcome)")
        db.executemany("INSERT INTO rounds VALUES ('recP1',?,'画面未变')", [(start-1,), (start,), (start+1,)])
    db.close()
    url = "/ai_inspection/v1/admin/camera-skips"
    assert client.get(url, params={"plot":PLOT_A}).status_code == 401
    rows = client.get(url, headers=ADMIN, params={"plot":PLOT_A}).json()["rows"]
    assert len(rows)==1 and rows[0]["count"]==2 and rows[0]["seq"]==3
    assert client.get(url, headers=ADMIN, params={"plot":PLOT_A, "sub_plot":"missing"}).json()["rows"]==[]

def test_connectivity_three_buckets(client, synced, conn):
    from app import camera_inventory, clock, db
    classify_link = camera_inventory.connection_status
    for state in ("incomplete", "offline", "unknown", "unlaunched"):
        assert classify_link(state, {}, {"heartbeat_at":clock.now()}) == "unlaunched"
        assert classify_link(state, {}, {"last_ai_at":clock.now()}) == "offline"
        assert classify_link(state, {"last_ok_at":clock.now()}, None) == "offline"
    assert classify_link("healthy", {}, None) == "healthy"
    db.execute(conn, "UPDATE ai_inspection_point SET last_ok_at=%s WHERE record_id='recP1'", (clock.now(),))
    data = client.get(API, headers=ADMIN).json()
    for group in [data["summary"], *data["sites"]]:
        assert group["total"] == group["healthy"] + group["offline_total"] + group["never_online"]
    assert data["summary"]["offline_total"] and data["summary"]["never_online"]
    for key, expected in (("offline_total","offline"),("never_online","unlaunched")):
        filtered = client.get(API, headers=ADMIN, params={"status": key}).json()
        assert filtered["total"] == data["summary"][key]
        assert all(r["connection_status"] == expected for r in filtered["rows"])
