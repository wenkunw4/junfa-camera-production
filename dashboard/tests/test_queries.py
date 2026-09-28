import datetime as dt
from app import db
from app.api import queries as q
from app.api.auth import CurrentUser


def test_dashboard_filters_outer_sites_and_point_scenes(conn, dataset):
    limited, admin = dataset
    out = q.dashboard(conn, admin, q.Filters(project='A', site_id=1))
    assert [s['site_id'] for s in out['sites']] == [1]
    assert out['kpi']['records'] == 2
    out = q.dashboard(conn, limited, q.Filters())
    assert len(out['sites']) == 1 and out['sites'][0]['p_total'] == 1
    assert out['kpi']['records'] == 1
    assert q.dashboard(conn, limited, q.Filters(scene='秩序类'))['sites'] == []


def test_points_same_name_and_intersection_filters(conn, dataset):
    limited, admin = dataset
    out = q.point_grid(conn, admin, q.Filters(project='A', sub_site='同名地块'))
    assert [s['site_id'] for s in out['sites']] == [1]
    assert q.point_grid(conn, admin, q.Filters(project='B', site_id=1))['sites'] == []
    out = q.point_grid(conn, limited, q.Filters())
    assert [p['scene'] for p in out['sites'][0]['points']] == ['环境类']


def test_deleted_records_do_not_light_points(conn, dataset):
    limited, _ = dataset
    db.execute(conn, "UPDATE dash_record SET is_deleted=1 WHERE record_id='r1env'")
    p = q.point_grid(conn, limited, q.Filters())['sites'][0]['points'][0]
    assert p['state'] == 'idle'


def test_no_grants_cannot_read_data(conn, dataset):
    user = CurrentUser(3,'none','viewer',False,[],grant_count=0)
    assert q.dashboard(conn,user,q.Filters())['sites'] == []
    assert q.records_page(conn,user,q.Filters())['total'] == 0
    assert q.point_grid(conn,user,q.Filters())['sites'] == []
    assert q.freshness(conn,user)['source_count'] == 0


def test_real_orders_and_drilldown_match_with_duplicate_links(conn, dataset, seed):
    limited, admin = dataset
    now = dt.datetime.now()
    # Two different sources may share a record_id; multiple inspection links must not multiply counts.
    for source, sid, status in [(11,1,'done'), (12,2,'open')]:
        seed('dash_order', source_id=source, record_id='same-id', site_id=sid,
             std_status=status, src_created_at=now, order_no=f'O{sid}')
        for suffix in ['env','security']:
            seed('dash_order_record', source_id=source, order_rec_id='same-id',
                 rec_source_id=sid, insp_rec_id=f'r{sid}{suffix}')
    out = q.dashboard(conn,admin,q.Filters())
    page = q.orders_page(conn,admin,q.Filters())
    assert out['kpi']['orders'] == page['total'] == len(page['rows']) == 2
    assert out['kpi']['order_done'] == 1
    assert out['kpi']['escalated'] == 4
    assert q.orders_page(conn,limited,q.Filters())['rows'][0]['scene'] == '环境类'
    assert q.dashboard(conn,admin,q.Filters(project='A'))['kpi']['orders'] == 1


def test_order_date_is_order_creation_not_record_creation(conn, dataset, seed):
    _, admin = dataset
    seed('dash_order',source_id=11, record_id='older', site_id=1, std_status='done',
         src_created_at=dt.datetime(2020,1,1))
    seed('dash_order_record',source_id=11,order_rec_id='older',rec_source_id=1,insp_rec_id='r1env')
    f = q.Filters(date_from='2026-01-01')
    assert q.dashboard(conn,admin,f)['kpi']['orders'] == q.orders_page(conn,admin,f)['total'] == 0


def test_ai_normal_counts_only_first_alarm_and_resolved_across_summary_trend_and_detail(conn, dataset, seed):
    limited, admin = dataset
    day = dt.datetime(2026, 9, 1, 10)
    for rid, status, review, sid, scene, deleted, when in [
        ('match', 'first_alarm', 'resolved', 1, '环境类', 0, day),
        ('pending', 'first_alarm', 'none', 1, '环境类', 0, day),
        ('multi', 'repeat_alarm', 'resolved', 1, '环境类', 0, day),
        ('old_normal', 'auto_cleared', 'resolved', 1, '环境类', 0, day),
        ('deleted', 'first_alarm', 'resolved', 1, '环境类', 1, day),
        ('other_scene', 'first_alarm', 'resolved', 1, '秩序类', 0, day),
        ('other_site', 'first_alarm', 'resolved', 2, '环境类', 0, day),
        ('other_day', 'first_alarm', 'resolved', 1, '环境类', 0, day + dt.timedelta(days=1)),
    ]:
        seed('dash_record', source_id=sid, record_id=rid, site_id=sid,
             point_code=f"P{sid}{'env' if scene == '环境类' else 'security'}",
             std_scene=scene, std_status=status, std_review=review,
             is_deleted=deleted, src_created_at=when)
    for user, expected in [(limited, 1), (admin, 3)]:
        f = q.Filters(date_from='2026-09-01', date_to='2026-09-01')
        result = q.dashboard(conn, user, f)
        detail = q.records_page(conn, user, f, std_status='first_alarm', std_review='resolved')
        assert result['kpi']['closed'] == expected == detail['total']
        assert sum(row['closed'] or 0 for row in result['sites']) == expected
        assert sum(row['closed'] or 0 for row in result['by_day']) == expected
    filtered = q.dashboard(conn, admin, q.Filters(std_site='A', site_id=1, scene='环境类',
                                                date_from='2026-09-01', date_to='2026-09-01'))
    assert filtered['kpi']['closed'] == 1


def test_trend_zero_days_and_current_status(conn):
    rows = [{'d':'2026-09-01','n':2,'closed':1}, {'d':'2026-09-03','n':1,'closed':0}]
    out = q.fill_days(rows,q.Filters(date_from='2026-09-01',date_to='2026-09-04'))
    assert [r['n'] for r in out] == [2,0,1,0]
    assert out[0]['closed'] == 1
    assert len(q.fill_days([],q.Filters(date_from='2026-09-01',date_to='2026-09-03'))) == 3


def test_freshness_stale_and_permission_scope(conn,dataset,seed):
    limited, _ = dataset
    seed('dash_sync_job',job_type='registry',started_at=dt.datetime.now(),finished_at=dt.datetime.now(),status='success',detail='PRIVATE')
    assert q.freshness(conn,limited)['stale'] is False
    db.execute(conn,"UPDATE dash_source SET last_checked_at=%s WHERE id=1", [dt.datetime.now()-dt.timedelta(days=3)])
    out=q.freshness(conn,limited)
    assert out['stale'] and len(out['problem_sources']) == 1
    assert out['source_count'] == 2
    assert 'PRIVATE' not in str(out)


def test_record_level_filter_and_scene_options(conn,dataset):
    limited, admin=dataset
    assert q.records_page(conn,limited,q.Filters(),min_level=5)['total']==0
    assert q.records_page(conn,limited,q.Filters(),min_level=4)['total']==1
    assert q.filter_options(conn,limited)['scenes']==['环境类']


def test_scene_filters_sites_and_historical_facts_consistently(conn, dataset, seed):
    _, admin = dataset
    # 地块 B 保留历史巡检和工单，但已没有环境类点位配置。
    db.execute(conn, "DELETE FROM dash_point WHERE site_id=2 AND scene='环境类'")
    for sid in (1, 2):
        seed('dash_order', source_id=sid+10, record_id=f'order{sid}', site_id=sid,
             std_status='done', src_created_at=dt.datetime.now())
        seed('dash_order_record', source_id=sid+10, order_rec_id=f'order{sid}',
             rec_source_id=sid, insp_rec_id=f'r{sid}env')
    f = q.Filters(scene='环境类')
    # 管理员、全部地块账号、通配授权账号都要执行相同的场景归属判断。
    users = [admin, CurrentUser(4, 'all', 'viewer', True, [], grant_count=0),
             CurrentUser(2, 'wildcard', 'viewer', False, [], grant_count=1)]
    for user in users:
        out = q.dashboard(conn, user, f)
        assert [s['site_id'] for s in out['sites']] == [1]
        assert out['kpi']['records'] == sum(s['records'] for s in out['sites']) == q.records_page(conn, user, f)['total'] == 1
        assert out['kpi']['orders'] == sum(s['orders'] for s in out['sites']) == q.orders_page(conn, user, f)['total'] == 1
        assert [s['site_id'] for s in q.site_compare(conn, user, f)] == [1]
    assert len(q.dashboard(conn, admin, q.Filters())['sites']) == 2
    assert q.dashboard(conn, admin, q.Filters(scene='环境类', site_id=2))['sites'] == []


def test_scene_keeps_sites_without_alarms_and_with_only_inactive_points(conn, dataset):
    limited, admin = dataset
    db.execute(conn, "DELETE FROM dash_record WHERE site_id=1 AND std_scene='环境类'")
    db.execute(conn, "UPDATE dash_point SET is_active=0 WHERE site_id=1 AND scene='环境类'")
    db.execute(conn, "DELETE FROM dash_point WHERE site_id=2 AND scene='环境类'")
    out = q.dashboard(conn, admin, q.Filters(scene='环境类', date_from='2099-01-01'))
    assert [s['site_id'] for s in out['sites']] == [1]
    assert out['sites'][0]['records'] == 0
    assert out['sites'][0]['p_total'] == out['sites'][0]['p_dead'] == 1
    options = q.filter_options(conn, admin)
    sites = {s['id']: s['scenes'] for s in options['sites']}
    assert '环境类' in sites[1] and '环境类' not in sites[2]
    # 没有告警的授权场景仍可选择，不能暴露该用户无权查看的秩序类。
    options = q.filter_options(conn, limited)
    assert options['scenes'] == options['sites'][0]['scenes'] == ['环境类']
    assert q.dashboard(conn, limited, q.Filters(scene='秩序类'))['sites'] == []


def test_point_kpi_counts_current_config_with_permission_and_scene_filters(conn, dataset, seed):
    limited, admin = dataset
    db.execute(conn, "UPDATE dash_point SET err_log='timeout' WHERE record_id='p1env'")
    seed('dash_point', record_id='disabled', site_id=1, scene='环境类', is_active=0)
    def counts(user, filters):
        out = q.dashboard(conn, user, filters)
        k = out['kpi']
        assert k['points_total'] == sum(s['p_total'] for s in out['sites'])
        assert k['points_invalid'] == sum(s['p_dead'] for s in out['sites'])
        return k['points_total'], k['points_valid'], k['points_invalid']
    assert counts(admin, q.Filters()) == (5, 4, 1)
    assert counts(limited, q.Filters()) == (2, 1, 1)  # 故障仍为有效配置。
    assert counts(admin, q.Filters(project='B')) == (2, 2, 0)
    assert counts(admin, q.Filters(scene='环境类')) == (3, 2, 1)
    assert counts(limited, q.Filters(scene='秩序类')) == (0, 0, 0)
    assert counts(admin, q.Filters(date_from='2000-01-01', date_to='2000-01-02')) == (5, 4, 1)


def test_handled_time_is_adjusted_only_for_resolved_records(conn, dataset):
    limited, _ = dataset
    start = dt.datetime(2026, 9, 1, 23, 30)
    db.execute(conn, "UPDATE dash_record SET std_review='resolved',src_created_at=%s,src_updated_at=%s WHERE record_id='r1env'", (start, dt.datetime(2026, 9, 2, 0, 10)))
    row = q.records_page(conn, limited, q.Filters())['rows'][0]
    assert row['handled_at'] == dt.datetime(2026, 9, 1, 23, 55)
    assert row['handling_minutes'] is None  # 不用时间戳推算源报警时长。
    db.execute(conn, "UPDATE dash_record SET src_updated_at=%s WHERE record_id='r1env'", (start,))
    row = q.records_page(conn, limited, q.Filters())['rows'][0]
    assert row['handled_at'] == start - dt.timedelta(minutes=15)
    assert row['handling_minutes'] is None
    db.execute(conn, "UPDATE dash_record SET std_review='auto_cleared' WHERE record_id='r1env'")
    assert q.records_page(conn, limited, q.Filters())['rows'][0]['handled_at'] is None


def test_order_time_uses_latest_resolved_link_and_respects_visible_scene(conn, dataset, seed):
    limited, admin = dataset
    seed('dash_order', source_id=11, record_id='order', site_id=1, std_status='open', src_created_at=dt.datetime(2026, 9, 1, 8))
    for suffix, hour in [('env', 10), ('security', 12)]:
        seed('dash_order_record', source_id=11, order_rec_id='order', rec_source_id=1, insp_rec_id='r1'+suffix)
        db.execute(conn, "UPDATE dash_record SET std_review='resolved',src_updated_at=%s WHERE record_id=%s", (dt.datetime(2026, 9, 1, hour), 'r1'+suffix))
    row = q.orders_page(conn, admin, q.Filters())['rows'][0]
    assert row['handled_at'] == dt.datetime(2026, 9, 1, 11, 45)
    assert row['std_status'] == 'open'  # 不覆盖工单自己的状态。
    row = q.orders_page(conn, limited, q.Filters())['rows'][0]
    assert row['handled_at'] == dt.datetime(2026, 9, 1, 9, 45)  # 不透露未授权场景的时间。
    db.execute(conn, "UPDATE dash_record SET std_review='escalated' WHERE record_id='r1security'")
    assert q.orders_page(conn, admin, q.Filters())['rows'][0]['handled_at'] is None
    db.execute(conn, 'DELETE FROM dash_order_record')
    assert q.orders_page(conn, admin, q.Filters())['rows'][0]['handled_at'] is None


def test_alarm_metrics_do_not_sum_streaks_or_count_normal_and_disabled_points(conn, dataset, seed):
    limited, admin = dataset
    start = dt.datetime(2026, 9, 1, 9)
    db.execute(conn, 'UPDATE dash_record SET src_created_at=%s,alarm_times=100', (start,))
    db.execute(conn, "UPDATE dash_record SET std_review='resolved',std_status='first_alarm',source_alarm_minutes=45,src_updated_at=%s WHERE record_id='r1env'", (start+dt.timedelta(minutes=45),))
    db.execute(conn, "UPDATE dash_point SET is_active=0 WHERE record_id='p2env'")
    seed('dash_record', source_id=1, record_id='normal', site_id=1, point_code='P1env', std_scene='环境类', std_status='auto_cleared', std_review='none', alarm_times=0, src_created_at=start)
    seed('dash_record', source_id=1, record_id='same-point', site_id=1, point_code='P1env', std_scene='环境类', std_status='first_alarm', std_review='resolved', alarm_times=101, src_created_at=start)
    out = q.dashboard(conn, admin, q.Filters())
    k = out['kpi']
    assert k['records'] == 6 and k['alarm_records'] == 5
    assert k['alarming_points'] == 3 and k['alarm_point_rate'] == 100
    assert k['handled_records'] == 2 and k['handled_rate'] == 40
    assert k['avg_handling_minutes'] == 30 and k['handling_samples'] == 1 and k['handling_missing'] == 1
    assert sum(s['alarm_records'] for s in out['sites']) == 5
    assert q.records_page(conn, admin, q.Filters(), alarm_only=True)['total'] == 5
    limited_k = q.dashboard(conn, limited, q.Filters())['kpi']
    assert limited_k['alarm_records'] == 2 and limited_k['alarming_points'] == 1
    none = q.dashboard(conn, admin, q.Filters(date_from='2099-01-01'))['kpi']
    assert none['alarm_records'] == 0 and none['handled_rate'] is None and none['avg_handling_minutes'] is None
    db.execute(conn, "UPDATE dash_record SET source_alarm_minutes=0 WHERE record_id='r1env'")
    assert q.dashboard(conn, limited, q.Filters())['kpi']['handling_invalid'] == 1


def test_misjudge_rate_excludes_first_alarms_from_both_numerator_and_denominator(conn,dataset):
    limited,admin=dataset
    db.execute(conn,"UPDATE dash_record SET is_misjudge='是'")
    db.execute(conn,"UPDATE dash_record SET std_status='first_alarm' WHERE record_id='r1env'")
    db.execute(conn,"UPDATE dash_record SET is_misjudge=NULL WHERE record_id='r2env'")
    db.execute(conn,"UPDATE dash_record SET is_misjudge='否' WHERE record_id='r2security'")
    k=q.dashboard(conn,admin,q.Filters())['kpi']
    assert (k['misjudge_records'],k['misjudge_base'],k['misjudge_unmarked'])==(1,3,1)
    assert k['misjudge_rate']==33.3
    rows=q.records_page(conn,admin,q.Filters(),misjudge_only=True)
    assert rows['total']==1 and rows['rows'][0]['record_id']=='r1security'
    assert q.dashboard(conn,limited,q.Filters())['kpi']['misjudge_rate'] is None
    assert q.records_page(conn,limited,q.Filters(),misjudge_only=True)['total']==0
    assert q.dashboard(conn,admin,q.Filters(scene='环境类'))['kpi']['misjudge_base']==1


def test_feedback_rate_counts_orders_once_and_preserves_scope(conn,dataset,seed):
    limited,admin=dataset
    now=dt.datetime.now()
    for rid,site,one,two in [('both',1,1,1),('none',1,0,0),('other',2,0,1)]:
        seed('dash_order',source_id=site+10,record_id=rid,site_id=site,std_status='open',src_created_at=now,has_order_feedback=one,has_ai_feedback=two)
        for suffix in ('env','security'):
            seed('dash_order_record',source_id=site+10,order_rec_id=rid,rec_source_id=site,insp_rec_id=f'r{site}{suffix}')
    k=q.dashboard(conn,admin,q.Filters())['kpi']
    assert (k['orders'],k['feedback_orders'],k['feedback_rate'])==(3,2,66.7)
    k=q.dashboard(conn,limited,q.Filters())['kpi']
    assert (k['orders'],k['feedback_orders'],k['feedback_rate'])==(2,1,50)
    assert q.orders_page(conn,limited,q.Filters(),feedback_only=True)['total']==1
    db.execute(conn,"UPDATE dash_order SET has_ai_feedback=NULL WHERE record_id='none'")
    k=q.dashboard(conn,limited,q.Filters())['kpi']
    assert k['feedback_unknown']==1 and k['feedback_rate'] is None
    assert q.dashboard(conn,admin,q.Filters(date_from='2099-01-01'))['kpi']['feedback_rate'] is None


def test_point_alarm_sort_matches_records_and_points_before_pagination(conn, dataset, seed):
    limited, admin = dataset
    now = dt.datetime.now().replace(microsecond=0)
    # An older, frequently alarming point outranks a newer record with a large streak.
    for n in range(3):
        seed('dash_record', source_id=1, record_id=f'frequent{n}', site_id=1,
             point_code='P1env', std_scene='环境类', alarm_times=1,
             std_status='first_alarm', src_created_at=now-dt.timedelta(hours=n+1))
    db.execute(conn, "UPDATE dash_record SET alarm_times=99 WHERE record_id='r1security'")
    # These must not inflate the total: deleted, pure normal, outside date, inactive source.
    seed('dash_source', id=99, app_token='inactive', table_id='99', table_kind='record', is_active=0)
    for name, extra in [('deleted', {'is_deleted': 1}), ('normal', {'alarm_times': 0}),
                        ('old', {'src_created_at': dt.datetime(2000, 1, 1)}), ('inactive', {'source_id': 99})]:
        row = dict(source_id=1, record_id=name, site_id=1, point_code='P1env',
                   std_scene='环境类', alarm_times=1, src_created_at=now)
        row.update(extra); seed('dash_record', **row)
    # Same code in another site stays isolated; an old scene on this point follows current configuration.
    seed('dash_record', source_id=2, record_id='other-site', site_id=2,
         point_code='P1env', std_scene='环境类', alarm_times=1, src_created_at=now)
    seed('dash_record', source_id=1, record_id='other-scene', site_id=1,
         point_code='P1env', std_scene='秩序类', alarm_times=1, src_created_at=now)
    f = q.Filters(site_id=1, date_from=str((now-dt.timedelta(days=1)).date()))
    points = q.point_grid(conn, admin, f)['sites'][0]['points']
    assert [(p['code'],p['point_alarm_records']) for p in points] == [('P1env',5),('P1security',1)]
    first = q.records_page(conn, admin, f, size=1)
    assert first['rows'][0]['point_code'] == 'P1env'
    assert first['rows'][0]['point_alarm_records'] == 5
    pages = [q.records_page(conn,admin,f,size=1,page=i)['rows'][0]
             for i in range(1,first['total']+1)]
    assert [r['point_alarm_records'] for r in pages] == sorted([r['point_alarm_records'] for r in pages],reverse=True)
    assert len({r['id'] for r in pages}) == first['total']
    # Detail-only filters do not change the point total used by the points tab.
    filtered = q.records_page(conn,limited,f,std_status='first_alarm')['rows']
    assert len(filtered)==3 and all(r['point_alarm_records']==5 for r in filtered)
    assert all(r['scene']=='环境类' for r in q.records_page(conn,limited,f)['rows'])
    assert len(q.point_grid(conn,limited,f)['sites'][0]['points'])==1
    # Restrict date and verify both endpoints recompute the same counts.
    historical = q.Filters(site_id=1,scene='环境类',date_from='2000-01-01',date_to='2000-01-01')
    assert q.point_grid(conn,admin,historical)['sites'][0]['points'][0]['point_alarm_records']==1
    assert q.records_page(conn,admin,historical)['rows'][0]['point_alarm_records']==1


def test_available_date_limit_uses_visible_synced_records_and_orders(conn, dataset, seed):
    limited, admin = dataset
    today=dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date()
    past=today-dt.timedelta(days=2)
    db.execute(conn,'UPDATE dash_record SET src_created_at=%s',(dt.datetime.combine(past,dt.time(12)),))
    # A newer record in another site cannot expose that date to the limited user.
    db.execute(conn,"UPDATE dash_record SET src_created_at=%s WHERE record_id='r2env'",(dt.datetime.combine(today,dt.time()),))
    assert q.available_date_limit(conn,limited)==past
    assert q.available_date_limit(conn,admin)==today
    # A valid linked order advances the same shared date filter.
    yesterday=today-dt.timedelta(days=1)
    seed('dash_order',source_id=11,record_id='recent-order',site_id=1,
         src_created_at=dt.datetime.combine(yesterday,dt.time(16)))
    seed('dash_order_record',source_id=11,order_rec_id='recent-order',rec_source_id=1,insp_rec_id='r1env')
    assert q.available_date_limit(conn,limited)==yesterday
    # Future timestamps, deleted rows and inactive sources must not open later dates.
    for name,changes in [('future',{'src_created_at':dt.datetime.combine(today+dt.timedelta(days=5),dt.time())}),
                         ('deleted',{'is_deleted':1}),('inactive',{'source_id':99})]:
        row=dict(source_id=1,record_id=name,site_id=1,std_scene='环境类',src_created_at=dt.datetime.combine(today,dt.time()))
        row.update(changes);seed('dash_record',**row)
    seed('dash_source',id=99,app_token='inactive',table_id='x',table_kind='record',is_active=0)
    assert q.available_date_limit(conn,limited)==yesterday
    assert q.filter_options(conn,limited)['max_date']==yesterday
    assert q.freshness(conn,limited)['max_date']==yesterday
    db.execute(conn,'UPDATE dash_record SET is_deleted=1')
    db.execute(conn,'UPDATE dash_order SET is_deleted=1')
    assert q.available_date_limit(conn,limited) is None


def test_current_point_scene_reclassifies_history_dates_orders_and_permissions(conn, dataset, seed):
    limited, admin = dataset
    day = dt.datetime(2026, 9, 16, 12)
    db.execute(conn, "UPDATE dash_record SET scene='门岗类',std_scene='门岗类',src_created_at=%s WHERE record_id='r1env'", (day,))
    seed('dash_order', source_id=11, record_id='gate-order', site_id=1,
         std_status='open', src_created_at=day)
    seed('dash_order_record', source_id=11, order_rec_id='gate-order', rec_source_id=1, insp_rec_id='r1env')
    f = q.Filters(date_from='2026-09-16', date_to='2026-09-16')
    for user in (limited, admin):
        options = q.filter_options(conn, user, f)
        result = q.dashboard(conn, user, f)
        assert options['scenes'] == ['环境类']
        assert result['by_scene'] == [{'scene': '环境类', 'n': 1, 'escalated': 1}]
        selected = q.Filters(date_from='2026-09-16', date_to='2026-09-16', scene='环境类')
        assert q.records_page(conn, user, selected)['rows'][0]['scene'] == '环境类'
        assert q.orders_page(conn, user, selected)['rows'][0]['scene'] == '环境类'
        assert q.dashboard(conn, user, selected)['kpi']['records'] == 1
        assert q.records_page(conn, user, q.Filters(scene='门岗类'))['total'] == 0
    assert q.filter_options(conn, admin, q.Filters(date_from='2026-09-15', date_to='2026-09-15'))['scenes'] == []
    assert q.filter_options(conn, admin)['scenes'] == ['环境类', '秩序类']
    # Reclassification must also respect scene-scoped permissions, including order links.
    db.execute(conn, "UPDATE dash_point SET scene='秩序类' WHERE point_code='P1env'")
    assert q.records_page(conn, limited, f)['total'] == 0
    assert q.orders_page(conn, limited, f)['total'] == 0
    assert q.filter_options(conn, limited, f)['scenes'] == []
    assert q.dashboard(conn, admin, f)['by_scene'][0]['scene'] == '秩序类'


def test_duplicate_point_config_never_multiplies_history_or_guesses_conflicting_scene(conn, dataset, seed):
    _, admin = dataset
    seed('dash_point', record_id='duplicate', point_code='P1env', site_id=1, scene='环境类', is_active=0)
    f = q.Filters(site_id=1)
    assert q.dashboard(conn, admin, f)['kpi']['records'] == 2
    assert sum(row['n'] for row in q.dashboard(conn, admin, f)['by_scene']) == 2
    db.execute(conn, "UPDATE dash_point SET scene='秩序类' WHERE record_id='duplicate'")
    result = q.dashboard(conn, admin, f)
    assert result['kpi']['records'] == 2
    assert result['kpi']['scene_unmatched'] == 1
    assert result['by_scene'] == [{'scene': '秩序类', 'n': 1, 'escalated': 1}]
    assert q.records_page(conn, admin, q.Filters(site_id=1, scene='环境类'))['total'] == 0


def test_handling_samples_use_source_positive_first_alarms_before_adjustment(conn, dataset, seed):
    limited, admin = dataset
    date = dt.datetime(2026, 9, 1, 9)
    examples = [('positive', 'first_alarm', 45.5, 'none'),
                ('short', 'first_alarm', 10, 'resolved'),
                ('exact', 'first_alarm', 15, 'escalated'),
                ('zero', 'first_alarm', 0, 'resolved'),
                ('negative', 'first_alarm', -5, 'resolved'),
                ('missing', 'first_alarm', None, 'resolved'),
                ('repeat', 'repeat_alarm', 900, 'resolved')]
    for rid, status, minutes, review in examples:
        seed('dash_record', source_id=1, record_id=rid, site_id=1, point_code='P1env',
             std_status=status, source_alarm_minutes=minutes, std_review=review,
             src_created_at=date)  # 无完成时间仍可用源时长计算。
    seed('dash_record', source_id=2, record_id='unauthorized', site_id=2, point_code='P2env',
         std_status='first_alarm', source_alarm_minutes=1000, src_created_at=date)
    f = q.Filters(date_from='2026-09-01', date_to='2026-09-01')
    k = q.dashboard(conn, limited, f)['kpi']
    assert k['handling_samples'] == 3 and k['avg_handling_minutes'] == 8.5
    assert k['handling_missing'] == 1 and k['handling_invalid'] == 2
    detail = q.records_page(conn, limited, f, handling_only=True)
    assert detail['total'] == 3
    assert {r['record_id']: r['handling_minutes'] for r in detail['rows']} == {
        'positive': 30.5, 'short': -5, 'exact': 0}
    assert q.records_page(conn, limited, f, handling_only=True, page=2, size=2)['total'] == 3
    assert len(q.records_page(conn, limited, f, handling_only=True, page=2, size=2)['rows']) == 1
    assert q.dashboard(conn, limited, q.Filters(scene='秩序类'))['kpi']['handling_samples'] == 0
    assert q.dashboard(conn, limited, q.Filters(date_to='2026-08-31'))['kpi']['avg_handling_minutes'] is None
    assert q.dashboard(conn, admin, f)['kpi']['handling_samples'] == 4
