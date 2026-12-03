import contextlib
from pathlib import Path
from unittest.mock import Mock, call

import pytest
from fastapi.testclient import TestClient

from app.api import management_local as local
from app.api.auth import hash_password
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
    user=dict(id=1,username='admin',role='admin',all_sites=1,is_active=1,
              password_hash=hash_password('test-password'),display_name='测试')
    def lookup(conn, sql, args):
        assert 'FROM camera_management_user WHERE' in sql
        assert 'dash_user' not in sql
        return user if args[0] in (1, 'admin') else None
    monkeypatch.setattr(local.db,'one',lookup)
    write=Mock(side_effect=AssertionError('No database writes allowed'))
    monkeypatch.setattr(local.db,'execute',write)
    snapshot=Mock(return_value=dict(rows=[],total=0))
    monkeypatch.setattr(camera_inventory,'snapshot',snapshot)
    with TestClient(local.create_app(cfg,new_data_key())) as client:
        assert client.get('/api/manage/cameras').status_code==401
        assert client.post('/api/login',json={'username':'admin','password':'wrong'}).status_code==401
        assert client.post('/api/login',json={'username':'admin','password':'test-password'}).status_code==200
        r=client.get('/api/manage/cameras?incomplete=true')
        assert r.status_code==200
        assert r.json()['source']=='production_mysql_readonly'
        assert snapshot.call_args.kwargs['incomplete'] is True
        assert r.headers['cache-control']=='no-store'
        assert client.get('/manage/').status_code==200
        assert client.get('/api/auth/options').json()['feishu'] is False
        user['is_active']=0
        assert client.get('/api/me').status_code==401
        user['is_active']=1
        user['password_hash']=hash_password('changed-password')
        assert client.get('/api/me').status_code==401
        assert client.post('/api/logout').status_code==200
        assert client.get('/api/manage/cameras').status_code==401
        write.assert_not_called()
        assert client.post('/api/login', json={'username':'admin','password':'changed-password'}).status_code == 200
        conn = Mock()
        monkeypatch.setattr(local.db, 'connect', Mock(return_value=conn))

        def update(_, sql, args):
            assert 'UPDATE camera_management_user' in sql
            assert args[1:] == (user['id'], user['password_hash'])
            user['password_hash'] = args[0]
            return 1

        monkeypatch.setattr(local.db, 'execute', update)
        headers = {'X-Admin-Intent':'change-password'}
        body = {'current_password':'wrong','new_password':'new-test-password'}
        assert client.post('/api/manage/password', headers=headers, json=body).status_code == 400
        conn.commit.assert_not_called()
        body['current_password'] = 'changed-password'
        assert client.post('/api/manage/password', headers=headers, json=body).status_code == 200
        conn.commit.assert_called_once()
        assert client.get('/api/me').status_code == 401
        assert client.post('/api/login', json={'username':'admin','password':'changed-password'}).status_code == 401
        assert client.post('/api/login', json={'username':'admin','password':'new-test-password'}).status_code == 200
