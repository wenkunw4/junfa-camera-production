"""Authorization regression tests: multi-site scope, group admins and revocation."""
from contextlib import contextmanager
from unittest.mock import Mock
import time

import pytest
from fastapi.testclient import TestClient

from app import db
from app.api import main, feishu_auth
from app.api.auth import make_session, _sign
from app.config import Config
from app.feishu import Feishu
from app.sync import registry


def member(oid):
    return dict(member_id=oid, member_id_type='open_id', name='Test')


@pytest.fixture
def auth_client(conn, monkeypatch):
    @contextmanager
    def session(*args, **kwargs):
        yield conn
    monkeypatch.setattr(db, 'session', session)
    main.app.state.cfg = Config()
    main.app.state.cfg.api.secret_key = 'permission-test-only'
    client = TestClient(main.app)
    try:
        yield client
    finally:
        client.close()


@pytest.mark.parametrize('column', ['owner_ids', 'manager_ids', 'director_ids', 'proj_head_ids', 'func_head_ids'])
def test_business_roles_merge_sites_and_exclude_other_sites(conn, seed, dataset, column):
    seed('dash_user', id=7, username='role', open_id='ou_role', role='viewer')
    for sid in (1, 2):
        source = 20 + sid
        seed('dash_source', id=source, table_kind='owner')
        seed('dash_source_site', source_id=source, site_id=sid)
        for scene in ('环境类', '秩序类'):
            seed('dash_site_owner', source_id=source, site_id=sid, scene=scene,
                 **{column: 'ou_role'})
    # 同项目名称不代表有授权，范围必须来自业务表关联。
    seed('dash_site', id=3, project='A', std_site='C', sub_site='C')
    seed('dash_record', source_id=3, record_id='private', site_id=3, std_scene='环境类')
    seed('dash_grant', user_id=7, site_id=99, scene='manual', origin='manual')
    with db.transaction(conn):
        registry.rebuild_owner_grants(conn)
    expected = db.query(conn, "SELECT site_id,scene,role_label FROM dash_grant WHERE user_id=7 AND origin='owner' ORDER BY site_id")
    assert [r['site_id'] for r in expected] == [1, 2]
    assert all(r['scene'] is None for r in expected)
    registry.grants_for_open_id(conn, 'ou_role', 7)
    registry.grants_for_open_id(conn, 'ou_role', 7)
    assert db.query(conn, "SELECT site_id,scene,role_label FROM dash_grant WHERE user_id=7 AND origin='owner' ORDER BY site_id") == expected
    assert db.scalar(conn, "SELECT COUNT(*) FROM dash_grant WHERE user_id=7 AND origin='manual'") == 1
    from app.api.auth import CurrentUser, site_filter
    sql, args = site_filter(CurrentUser(7, 'role', 'viewer', False, [1, 2], grant_count=3))
    rows = db.query(conn, 'SELECT r.record_id FROM dash_record r WHERE ' + sql, args)
    assert {r['record_id'] for r in rows} == {'r1env', 'r1security', 'r2env', 'r2security'}
    db.execute(conn, 'DELETE FROM dash_site_owner WHERE source_id=22')
    with db.transaction(conn):
        registry.rebuild_owner_grants(conn)
    assert db.query(conn, "SELECT site_id FROM dash_grant WHERE user_id=7 AND origin='owner'") == [{'site_id': 1}]


def test_shared_owner_source_expands_to_active_sites_only(conn, seed):
    for sid in (1, 2, 3):
        seed('dash_site', id=sid, is_active=int(sid != 3))
        seed('dash_source_site', source_id=1, site_id=sid)
    seed('dash_source', id=1, table_kind='owner')
    seed('dash_site_owner', source_id=1, site_id=1, scene='环境类',
         owner_ids='ou_owner', manager_ids='ou_manager', func_head_ids='ou_function', reviewer_ids='ou_reviewer')
    specs = registry.owner_grant_specs(conn)
    assert {r['site_id'] for r in specs['ou_owner']} == {1, 2}
    assert all(r['scene'] is None for r in specs['ou_owner'])
    for oid in ('ou_manager', 'ou_function'):
        assert {(r['site_id'], r['scene']) for r in specs[oid]} == {(1, None), (2, None)}
    assert 'ou_reviewer' not in specs
    db.execute(conn, 'UPDATE dash_source SET is_active=0')
    assert registry.owner_grant_specs(conn) == {}


def test_group_refresh_atomic_and_preserves_manual_admin(conn, seed):
    cfg = Config()
    cfg.feishu.admin_chat_id = 'oc_test'
    seed('dash_admin_group_member', chat_id='oc_old', open_id='ou_old')
    seed('dash_user', username='manual', open_id='ou_old', role='admin')
    fs = Mock()
    fs.chat_members.side_effect = RuntimeError('page failed')
    with pytest.raises(RuntimeError), db.transaction(conn):
        registry.sync_admin_group(conn, fs, cfg)
    assert db.scalar(conn, 'SELECT open_id FROM dash_admin_group_member') == 'ou_old'
    fs.chat_members.side_effect = None
    fs.chat_members.return_value = [member('ou_new')]
    with db.transaction(conn):
        registry.sync_admin_group(conn, fs, cfg)
    assert db.scalar(conn, 'SELECT open_id FROM dash_admin_group_member') == 'ou_new'
    assert db.scalar(conn, 'SELECT role FROM dash_user') == 'admin'
    fs.chat_members.return_value = []
    with db.transaction(conn):
        registry.sync_admin_group(conn, fs, cfg)
    assert db.scalar(conn, 'SELECT COUNT(*) FROM dash_admin_group_member') == 0


def test_group_grant_and_revoke_affect_existing_session(auth_client, conn, seed, dataset):
    uid = seed('dash_user', id=7, username='member', open_id='ou_group', role='viewer', source='feishu')
    user = db.one(conn, 'SELECT * FROM dash_user WHERE id=%s', (uid,))
    headers = {'Authorization': 'Bearer ' + make_session(user, main.app.state.cfg.api.secret_key, 1)}
    assert auth_client.get('/api/dashboard', headers=headers).json()['sites'] == []
    seed('dash_admin_group_member', chat_id='oc_test', open_id='ou_group')
    response = auth_client.get('/api/dashboard', headers=headers)
    assert response.status_code == 200 and len(response.json()['sites']) == 2
    db.execute(conn, 'UPDATE dash_user SET is_active=0 WHERE id=%s', (uid,))
    assert auth_client.get('/api/dashboard', headers=headers).status_code == 401
    db.execute(conn, 'UPDATE dash_user SET is_active=1 WHERE id=%s', (uid,))
    db.execute(conn, 'DELETE FROM dash_admin_group_member')
    assert auth_client.get('/api/dashboard', headers=headers).json()['sites'] == []


def test_group_member_first_feishu_login_without_business_grants(auth_client, conn, seed, monkeypatch):
    seed('dash_admin_group_member', chat_id='oc_test', open_id='ou_first')
    monkeypatch.setattr(feishu_auth.requests, 'post', Mock(return_value=Mock(json=lambda: {'access_token': 'test'})))
    monkeypatch.setattr(feishu_auth.requests, 'get', Mock(return_value=Mock(json=lambda: {'code': 0, 'data': {'open_id': 'ou_first', 'name': 'Test'}})))
    state = _sign({'exp': int(time.time()) + 60}, main.app.state.cfg.api.secret_key)
    auth_client.cookies.set('feishu_oauth_state', state, path='/api/auth/feishu/callback')
    response = auth_client.get('/api/auth/feishu/callback', params={'code': 'test', 'state': state}, follow_redirects=False)
    assert response.status_code == 302
    assert response.headers['location'] == '/?auth=complete'
    assert response.headers['cache-control'] == 'no-store'
    assert 'dash_session' in response.cookies
    assert db.scalar(conn, 'SELECT role FROM dash_user') == 'viewer'
    assert auth_client.get('/api/dashboard').status_code == 200


def test_group_members_fetches_all_pages():
    fs = Feishu(Config().feishu)
    fs.call = Mock(side_effect=[
        {'items': [member('ou_one')], 'has_more': True, 'page_token': 'next', 'member_total': 2},
        {'items': [member('ou_two')], 'has_more': False, 'member_total': 2},
    ])
    assert len(fs.chat_members('oc_test')) == 2
    assert fs.call.call_args.kwargs['params']['page_token'] == 'next'


@pytest.mark.parametrize('pages', [
    [{}],
    [{'items': [], 'has_more': True}],
    [{'items': [member('ou_one')], 'has_more': False, 'member_total': 2}],
    [{'items': [dict(member_id='ou_one', member_id_type='user_id')], 'has_more': False}],
    [{'items': [member('ou_one'), member('ou_one')], 'has_more': False}],
    [{'items': [], 'has_more': True, 'page_token': 'same'}] * 2,
])
def test_group_members_rejects_incomplete_or_ambiguous_pages(pages):
    fs = Feishu(Config().feishu)
    fs.call = Mock(side_effect=pages)
    with pytest.raises(RuntimeError):
        fs.chat_members('oc_test')


def test_me_returns_current_feishu_name_for_existing_session(auth_client, conn, seed):
    uid = seed('dash_user', username='fs_internal', display_name='测试姓名', open_id='ou_name', source='feishu')
    user = db.one(conn, 'SELECT * FROM dash_user WHERE id=%s', (uid,))
    headers = {'Authorization': 'Bearer ' + make_session(user, main.app.state.cfg.api.secret_key, 1)}
    response = auth_client.get('/api/me', headers=headers)
    assert response.json()['display_name'] == '测试姓名'
    assert response.json()['username'] == 'fs_internal'
    assert response.headers['cache-control'] == 'no-store'
    db.execute(conn, 'UPDATE dash_user SET display_name=%s WHERE id=%s', ('更新姓名', uid))
    assert auth_client.get('/api/me', headers=headers).json()['display_name'] == '更新姓名'
