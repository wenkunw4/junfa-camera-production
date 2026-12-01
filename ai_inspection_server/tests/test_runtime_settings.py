from contextlib import contextmanager

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import config, db, runtime_settings


def test_management_parameters_persist_and_apply(monkeypatch, conn):
    from dashboard.app.api import hub_maintenance
    from dashboard.app.api.auth import CurrentUser, load_user

    @contextmanager
    def session(cfg, autocommit=False):
        with db.transaction(conn):
            yield conn

    monkeypatch.setattr(hub_maintenance.db, "session", session)
    monkeypatch.setattr(hub_maintenance.db, "one",
                        lambda c,sql,args: db.one(c,sql.removesuffix(" FOR UPDATE"),args))
    monkeypatch.setattr(hub_maintenance.db, "execute", db.execute)
    app = FastAPI()
    app.state.cfg = config.Config()
    app.include_router(hub_maintenance.router)
    app.dependency_overrides[load_user] = lambda: CurrentUser(1, "admin", "admin", True, [])
    client = TestClient(app)
    path = "/api/manage/hub/settings/alerts"
    cfg = config.Config()
    defaults = runtime_settings.baseline(cfg, "alerts")
    edited = {"heartbeat_offline_min": 25}
    headers = {"X-Admin-Intent": "maintain-hub"}

    assert client.put(path, json={"values": edited, "previous": {}}).status_code == 403
    assert client.get(path).json()["values"] == {}
    assert client.put(path, json={"values": {"api_key": 123}, "previous": {}}, headers=headers).status_code == 422
    assert client.put(path, json={"values": edited, "previous": {}}, headers=headers).status_code == 200
    assert client.put(path, json={"values": {}, "previous": {}}, headers=headers).status_code == 409
    runtime_settings.refresh(conn, cfg, "alerts", defaults)
    assert cfg.api.heartbeat_offline_min == runtime_settings.offline_minutes(conn, 15) == 25
    assert client.put(path, json={"values": {}, "previous": edited}, headers=headers).status_code == 200
    runtime_settings.refresh(conn, cfg, "alerts", defaults)
    assert cfg.api.heartbeat_offline_min == 15

    app.dependency_overrides[load_user] = lambda: CurrentUser(2, "reader", "overview", False, [], source="camera_feishu")
    assert client.get(path).status_code == 403
