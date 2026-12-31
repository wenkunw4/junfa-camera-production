import contextlib
from pathlib import Path
from unittest.mock import Mock, call

import pytest
from fastapi.testclient import TestClient

from app.api import management_local as local
from app.api import auth
from app.config import Config


def test_connection_always_rolls_back(monkeypatch):
    conn=Mock()
    cursor=Mock()
    conn.cursor.return_value.__enter__=Mock(return_value=cursor)
    conn.cursor.return_value.__exit__=Mock(return_value=False)
    connect = Mock(return_value=conn)
    monkeypatch.setattr(local.db, 'connect', connect)
    monkeypatch.setattr(local.db, 'POOL', local.db._Pool())
    cfg = Config().db
    with local.readonly_connection(cfg) as first:
        assert first is conn
    conn.rollback.assert_called_once()
    conn.close.assert_not_called()

    with pytest.raises(RuntimeError, match='query failed'):
        with local.readonly_connection(cfg) as reused:
            assert reused is first
            raise RuntimeError('query failed')

    connect.assert_called_once_with(cfg, autocommit=True)
    assert cursor.execute.call_args_list == [call('START TRANSACTION READ ONLY')] * 2
    assert conn.rollback.call_count == 2
    conn.close.assert_called_once()
    conn.commit.assert_not_called()


def test_local_login_and_inventory_do_not_start_writer(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from ai_inspection_server.app import camera_inventory
    from ai_inspection_server.app.crypto import new_data_key
    cfg=Config()
    cfg.db.host='test-host'
    cfg.db.password='test-only'
    @contextlib.contextmanager
    def connect(_, autocommit=False):
        yield Mock()
    monkeypatch.setattr(local,'readonly_connection',connect)
    monkeypatch.setattr(local.db,'session',connect)
    cfg.feishu.app_id = "fake"
    cfg.feishu.app_secret = "test-only"
    cfg.api.feishu_redirect = "http://localhost:8765/callback"
    user=dict(id=1,username='fs_user',open_id="ou_test",is_active=1,display_name='测试')
    monkeypatch.setattr(local.db,'one',lambda *args: user if user["is_active"] else None)
    monkeypatch.setattr(auth, "camera_departments", lambda *args, **kw: ["od-info"])
    monkeypatch.setattr(local.db, "query", lambda *args: [{"role":"admin"}])
    write=Mock(side_effect=AssertionError('No database writes allowed'))
    monkeypatch.setattr(local.db,'execute',write)
    snapshot=Mock(return_value=dict(rows=[],total=0))
    monkeypatch.setattr(camera_inventory,'snapshot',snapshot)
    with TestClient(local.create_app(cfg,new_data_key())) as client:
        assert client.get('/api/manage/cameras').status_code==401
        assert client.post('/api/login',json={}).status_code==404
        assert client.post('/api/manage/login',json={}).status_code==404
        assert client.get('/api/auth/options').json()['point_feishu']
        from app.api import feishu_auth
        monkeypatch.setattr(feishu_auth, "camera_departments", auth.camera_departments)
        from urllib.parse import parse_qs, urlsplit
        monkeypatch.setattr(feishu_auth.requests, "post", Mock(return_value=Mock(json=lambda:{"access_token":"fake","code":0})))
        monkeypatch.setattr(feishu_auth.requests, "get", Mock(return_value=Mock(json=lambda:{"code":0,"data":user})))
        begin=client.get('/api/auth/feishu/login', params={"next":feishu_auth.PAGE},follow_redirects=False)
        state=parse_qs(urlsplit(begin.headers["location"]).query)["state"][0]
        callback=client.get('/callback',params={"code":"test","state":state},follow_redirects=False)
        assert callback.headers["location"] == "/manage/"
        assert client.get('/api/manage/me').json()["can_manage"]
        for status in ("offline_total","never_online"):
            r=client.get('/api/manage/cameras',params={"status":status})
            assert r.status_code==200
            assert r.json()['source']=='production_mysql_readonly'
            assert snapshot.call_args.kwargs['status'] == status
            assert r.headers['cache-control']=='no-store'
        assert client.get('/manage/').status_code==200
        user['is_active']=0
        assert client.get('/api/manage/me').status_code==401
        assert client.post('/api/logout').status_code==200
        assert client.get('/api/manage/cameras').status_code==401
        write.assert_not_called()
