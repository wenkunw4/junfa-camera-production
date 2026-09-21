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
