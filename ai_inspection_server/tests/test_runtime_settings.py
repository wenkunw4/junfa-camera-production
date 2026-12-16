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


def test_hub_maintenance_edit_site_syncs_dash_hub_cutover(monkeypatch, conn, synced):
    import datetime as dt
    from conftest import PLOT_A
    from dashboard.app.api import hub_maintenance
    from dashboard.app.api.auth import CurrentUser, load_user
    from dashboard.app import hub_records

    conn.raw.executescript("""
        CREATE TABLE dash_site (id INTEGER PRIMARY KEY, std_site TEXT, sub_site TEXT);
        CREATE TABLE dash_hub_cutover (
            id INTEGER PRIMARY KEY AUTOINCREMENT, plot TEXT, sub_plot TEXT, site_id INTEGER,
            channel TEXT, cutover_at DATETIME, created_at DATETIME, UNIQUE (plot, sub_plot));
        CREATE TABLE dash_hub_state (k TEXT PRIMARY KEY, v TEXT);
    """)
    conn.raw.execute("INSERT INTO dash_site VALUES (19, ?, '')", (PLOT_A,))
    old_at = dt.datetime(2026, 12, 11, 1, 8, 0)
    db.update(conn, "ai_inspection_site", {"channel": "feishu"}, "plot=%s AND sub_plot=''", (PLOT_A,))
    conn.raw.execute(
        "INSERT INTO dash_hub_cutover (plot, sub_plot, site_id, channel, cutover_at, created_at) "
        "VALUES (?, '', 19, 'feishu', ?, ?)",
        (PLOT_A, old_at, old_at),
    )

    @contextmanager
    def session(cfg, autocommit=False):
        if autocommit:
            yield conn
        else:
            with db.transaction(conn):
                yield conn

    refreshed = []
    monkeypatch.setattr(hub_maintenance.db, "session", session)
    monkeypatch.setattr(hub_records, "refresh", lambda c: refreshed.append(True) or {"events": 0, "orders": 0})
    app = FastAPI()
    app.state.cfg = config.Config()
    app.include_router(hub_maintenance.router)
    app.dependency_overrides[load_user] = lambda: CurrentUser(1, "admin", "admin", True, [])
    client = TestClient(app)
    headers = {"X-Admin-Intent": "maintain-hub"}

    resp = client.patch("/api/manage/hub/sites", headers=headers, json={
        "plot": PLOT_A, "sub_plot": "", "channel": "tianwen",
    })
    assert resp.status_code == 200, resp.text
    row = db.one(conn, "SELECT site_id, channel, cutover_at FROM dash_hub_cutover WHERE plot=%s AND sub_plot=''", (PLOT_A,))
    assert row == {"site_id": 19, "channel": "tianwen", "cutover_at": old_at}
    assert len(refreshed) == 1

    resp2 = client.patch("/api/manage/hub/sites", headers=headers, json={
        "plot": PLOT_A, "sub_plot": "", "channel": "feishu",
    })
    assert resp2.status_code == 200, resp2.text
    assert db.scalar(conn, "SELECT channel FROM dash_hub_cutover WHERE plot=%s AND sub_plot=''", (PLOT_A,)) == "feishu"
    assert len(refreshed) == 2
