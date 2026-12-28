from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.api import management as m
from app.api.auth import CurrentUser, load_user


@pytest.fixture
def management(monkeypatch):
    app = FastAPI()
    app.include_router(m.router)
    app.state.cfg = SimpleNamespace(api=SimpleNamespace(hub_base='http://hub/ai_inspection/v1',hub_admin_token='private-token'))
    app.dependency_overrides[load_user] = lambda: CurrentUser(1,'admin','admin',True,[])
    response = Mock(status_code=200)
    response.json.return_value = {'rows':[], 'total':0}
    request = Mock(return_value=response)
    monkeypatch.setattr(m.requests,'request',request)
    return app, TestClient(app), request, response


def test_proxy_is_server_authenticated(management):
    app, client, request, response = management
    r = client.get('/api/manage/cameras?sub_plot=&incomplete=true')
    assert r.status_code == 200 and r.headers['cache-control'] == 'no-store'
    assert request.call_args.kwargs['headers']['Authorization'] == 'Bearer private-token'
    assert request.call_args.kwargs['params']['sub_plot'] == ''
    assert request.call_args.kwargs['params']['incomplete'] is True
    assert 'private-token' not in r.text
    response.close.assert_called_once()
    app.dependency_overrides[load_user] = lambda: CurrentUser(2,'viewer','viewer',True,[])
    assert client.get('/api/manage/cameras').status_code == 403


def test_secret_intent_and_errors(management):
    app, client, request, response = management
    path='/api/manage/cameras/recP1/credentials'
    assert client.post(path).status_code == 403
    assert client.post(path,headers={'X-Admin-Intent':'reveal','Sec-Fetch-Site':'cross-site'}).status_code == 403
    request.assert_not_called()
    assert client.post(path,headers={'X-Admin-Intent':'reveal'}).status_code == 200
    response.status_code=500
    response.text='private-token secret upstream traceback'
    r=client.get('/api/manage/cameras')
    assert r.status_code == 502 and 'private-token' not in r.text
    app.state.cfg.api.hub_admin_token=''
    assert client.get('/api/manage/cameras').status_code == 503


def test_static_entry_keeps_existing_dashboard():
    from app.api.main import app
    client = TestClient(app)  # 不进入 lifespan，不读取生产配置。
    page = client.get('/manage/')
    assert page.status_code == 200 and '设备管理中心' in page.text
    assert '<main id="startup" class="startup">' in page.text
    assert '正在验证登录状态…' in page.text
    assert page.headers['cache-control'] == 'no-store'
    assert client.get('/manage/admin.js').status_code == 200
    assert client.get('/manage/overview-3d.js').status_code == 200
    assert client.get('/manage/command-screen.html').status_code == 200
    assert client.get('/manage/command-screen-3d.js').status_code == 200
    root = client.get('/')
    assert root.status_code == 200 and 'id="health-donut"' not in root.text


def test_admin_login_returns_identity_and_establishes_session(monkeypatch):
    from app.api import auth
    from app.api.management_session import install_management_session

    app = FastAPI()
    app.state.cfg = SimpleNamespace(db=None, api=SimpleNamespace(secret_key="test-session-key"))
    install_management_session(app)
    account = dict(id=1, username="admin", role="admin", display_name="管理员",
                   is_active=True, password_hash=auth.hash_password("test-password"))
    lookup = Mock(return_value=account)
    monkeypatch.setattr(auth, "management_account", lookup)
    client = TestClient(app)
    assert client.get("/api/manage/me").status_code == 401
    login = client.post("/api/manage/login", json={"username": "admin", "password": "test-password"})
    assert login.status_code == 200
    lookup.assert_called_once_with(None, "username", "admin")
    identity = client.get("/api/manage/me").json()
    assert login.json() == {"ok": True, **identity}
    assert identity["can_manage"] and identity["can_change_password"]
    assert "password_hash" not in login.json()
    account["is_active"] = False
    assert client.get("/api/manage/me").status_code == 401


def test_functional_department_can_read_details_but_cannot_manage(management):
    from app.api.department_plots import router as department_router
    app, client, request, response = management
    app.include_router(department_router)
    app.dependency_overrides[load_user] = lambda: CurrentUser(
        2, "reader", "overview", False, [], source="camera_feishu")
    response.json.return_value = {"rows": [{"id": "P1"}], "misjudge_analysis": {"private": True}}
    assert client.get("/api/manage/cameras").json() == {"rows": [{"id": "P1"}]}
    assert client.post("/api/manage/cameras/P1/credentials", headers={"X-Admin-Intent": "reveal"}).status_code == 403
    assert client.get("/api/manage/department-plots/roles").status_code == 403
    assert client.post("/api/manage/department-plots/roles", json={"department_id": "od-test", "grant": True}).status_code == 403


def test_map_geo_and_meta_permissions_and_aggregation(management, monkeypatch):
    from contextlib import contextmanager

    app, client, _, _ = management
    geo = client.get("/api/manage/map-geo")
    assert geo.status_code == 200
    payload = geo.json()
    assert payload["type"] == "FeatureCollection"
    names = {f["properties"]["name"] for f in payload["features"]}
    assert "五华区" in names and "官渡区" in names

    # No DB configured -> graceful empty coords
    empty_meta = client.get("/api/manage/map-meta")
    assert empty_meta.status_code == 200
    assert empty_meta.headers["cache-control"] == "no-store"
    assert empty_meta.json() == {"coords": {}}

    # DB configured -> aggregates dash_site coords and prefers ai_inspection_plot_project
    app.state.cfg.db = SimpleNamespace(host="127.0.0.1")

    @contextmanager
    def fake_session(_cfg, autocommit=True):
        yield object()

    def fake_query(_conn, sql, params=None):
        if "FROM dash_site" in sql:
            return [
                {"std_site": "俊发城", "district": "盘龙区", "project": "旧项目", "lng": 102.7523456, "lat": 25.1289123},
                {"std_site": "滨江俊园", "district": "盘龙区", "project": "滨江片区", "lng": 102.731, "lat": 25.069},
            ]
        if "FROM ai_inspection_plot_project" in sql:
            return [{"plot": "俊发城", "project": "俊发城大盘"}]
        return []

    monkeypatch.setattr(m.db, "session", fake_session)
    monkeypatch.setattr(m.db, "query", fake_query)

    meta = client.get("/api/manage/map-meta")
    assert meta.status_code == 200
    coords = meta.json()["coords"]
    assert coords["俊发城"] == {"lng": 102.752346, "lat": 25.128912, "district": "盘龙区", "project": "俊发城大盘"}
    assert coords["滨江俊园"] == {"lng": 102.731, "lat": 25.069, "district": "盘龙区", "project": "滨江片区"}

    # Overview role (camera_feishu) is allowed
    app.dependency_overrides[load_user] = lambda: CurrentUser(
        2, "reader", "overview", False, [], source="camera_feishu")
    assert client.get("/api/manage/map-geo").status_code == 200
    assert client.get("/api/manage/map-meta").status_code == 200

    # Unprivileged viewer role is rejected
    app.dependency_overrides[load_user] = lambda: CurrentUser(3, "viewer", "viewer", False, [])
    assert client.get("/api/manage/map-geo").status_code == 403
    assert client.get("/api/manage/map-meta").status_code == 403


def test_skip_detail_admin_only_and_fresh(management):
    app, client, request, _ = management
    app.state.management_reader = Mock(side_effect=AssertionError("must read live evidence"))
    result = client.get("/api/manage/camera-skips", params={"plot":"甲", "sub_plot":""})
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    assert request.call_args.kwargs["params"] == {"plot":"甲", "sub_plot":""}
    app.dependency_overrides[load_user] = lambda: CurrentUser(
        2, "reader", "overview", False, [], source="camera_feishu")
    assert client.get("/api/manage/camera-skips?plot=x").status_code == 403
