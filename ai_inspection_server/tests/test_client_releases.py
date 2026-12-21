from contextlib import contextmanager

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import clock, db, enroll
from conftest import API, PLOT_A


def test_registered_clients_receive_only_their_release_and_own_result(client, conn, ctx, machine, monkeypatch, now):
    from ai_inspection_server.app import clock as dashboard_clock
    monkeypatch.setattr(dashboard_clock,"now",now.now)
    from app.api import register_machine
    from dashboard.app.api import client_releases, config_maintenance
    from dashboard.app.api.auth import CurrentUser, load_user
    from app import auto_enroll, config_source
    from app.channels import feishu_biz

    monkeypatch.setenv("AI_INSPECTION_CONFIG_SOURCE", "feishu")
    monkeypatch.delenv("AI_INSPECTION_RELEASE_SOURCE")
    assert config_source.database_owned("releases")
    assert not config_source.database_owned("points")

    @contextmanager
    def session(_, autocommit=False):
        with db.transaction(conn):
            yield conn

    monkeypatch.setattr(config_maintenance.db, "session", session)
    monkeypatch.setattr(client_releases, "_vault", lambda: ctx.vault)
    app = FastAPI()
    app.state.cfg = ctx.cfg
    app.include_router(config_maintenance.router)
    app.dependency_overrides[load_user] = lambda: CurrentUser(1, "admin", "admin", True, [])
    dashboard = TestClient(app)
    base = "/api/manage/config/releases/clients"
    intent = {"X-Admin-Intent": "maintain-config"}

    def clients():
        return {row["machine_id"]: row for row in dashboard.get(base).json()["clients"]}

    def heartbeat(token, version, upgrade=None):
        result = client.post(API+"/heartbeat", headers=token, json={"version": version, "upgrade": upgrade})
        assert result.status_code == 200
        return result.json()

    peer = {"Authorization": "Bearer " + register_machine(conn, "peer-01", PLOT_A)}
    assert clients()["peer-01"]["cur_version"] == ""
    heartbeat(peer, "3.0.1")
    heartbeat(machine, "3.0.1")
    legacy = client.get(API+"/config", headers=peer).json()["config"]
    assert legacy["release"] is None
    assert legacy["points"]
    heartbeat(peer, "3.0.1", {"record_id":"legacy", "result":"旧升级回执"})
    calls = list(ctx.feishu.calls)
    assert feishu_biz.writeback_releases(conn, ctx) == 0
    assert auto_enroll.run(conn, ctx) == ""
    assert ctx.feishu.calls == calls
    ids = {name: row["client_id"] for name, row in clients().items()}
    data = dict(client_ids=[ids["gyh-01"]], version="3.0.2",
                url="https://updates.example.com/client.zip", sha256="a"*64)
    package_url = "/api/manage/config/releases/latest-package"
    package = {key: data[key] for key in ("version", "url", "sha256")}
    assert dashboard.get(package_url).json()["package"] is None
    assert dashboard.put(package_url, json=package).status_code == 403
    assert dashboard.put(package_url, headers=intent, json=package).status_code == 200
    saved = dashboard.get(package_url).json()["package"]
    assert {key: saved[key] for key in package} == package
    assert "dispatch_id" not in clients()["gyh-01"]
    assert dashboard.post(base+"/publish", json=data).status_code == 403
    assert dashboard.post(base+"/publish", headers=intent, json={**data, "sha256":"bad"}).status_code == 422
    assert dashboard.post(base+"/publish", headers=intent, json=data).json()["published"] == 1
    pending = clients()["gyh-01"]
    assert pending["cur_version"] == "3.0.1" and pending["status"] == "待客户端领取"
    assert dashboard.put(package_url, headers=intent, json={**package, "version":"3.0.9"}).status_code == 200
    got = client.get(API+"/config", headers=machine).json()
    first = got["config"]["release"]["record_id"]
    assert first == pending["dispatch_id"] and got["config"]["release"]["fields"]["目标版本"] == "3.0.2"
    assert client.get(API+"/config", headers=peer).json()["config"]["release"] is None
    assert clients()["gyh-01"]["status"] == "配置已下发"
    assert client.get(API+"/config", headers=machine, params={"version":got["version"]}).json()["changed"] is False
    assert heartbeat(machine, "3.0.1")["config_version"] == got["version"]
    heartbeat(peer, "3.0.1", {"record_id":first, "result":"失败", "err_log":"other client"})
    assert clients()["gyh-01"]["status"] == "配置已下发"
    heartbeat(machine, "3.0.1", {"record_id":first, "result":"失败", "err_log":"SHA256 校验失败"})
    assert clients()["gyh-01"]["error_log"] == "SHA256 校验失败"
    assert clients()["gyh-01"]["status"] == "升级失败"
    for i,expected in [(1,"目标版本已上报，待心跳复核"),(2,"版本已确认（心跳复核）")]:
        now.tick(minutes=5)
        stats=dict(relay_only=True,fleet_relay=True,started_at=11,last_tick_at=100*i)
        assert client.post(API+"/heartbeat",headers=machine,json=dict(version=data["version"],stats=stats)).status_code==200
        state=clients()["gyh-01"]
        assert state["status"]==expected and state["receipt_history"] and "stats_json" not in state
    heartbeat(machine,"3.0.1")
    assert clients()["gyh-01"]["status"]=="升级失败"
    assert db.scalar(conn, "SELECT SUM(upgrade_pending) FROM ai_inspection_machine") == 0

    next_release = {**data, "client_ids":list(ids.values()), "version":"3.0.3"}
    assert dashboard.post(base+"/publish", headers=intent, json=next_release).json()["published"] == 2
    assert dashboard.post(base+"/publish", headers=intent, json=next_release).json()["unchanged"] == 2
    pending = clients()["gyh-01"]
    heartbeat(machine, "3.0.1", {"record_id":first,"result":"旧任务失败","err_log":"过期"})
    assert clients()["gyh-01"]["status"] == "待客户端领取"
    heartbeat(machine, "3.0.3", {"record_id":pending["dispatch_id"],"result":"成功"})
    finished = clients()["gyh-01"]
    assert (finished["cur_version"], finished["status"], finished["result"]) == ("3.0.3","版本已确认","成功")
    assert dashboard.post(base+"/publish", headers=intent, json=next_release).json()["skipped"] == 1
    current_peer = clients()["peer-01"]
    assert dashboard.post(f'{base}/{ids["peer-01"]}/cancel', headers=intent,
                          json={"dispatch_id":current_peer["dispatch_id"]}).status_code == 200
    assert client.get(API+"/config", headers=peer).json()["config"]["release"]["fields"] == {"是否升级":"否"}


def test_new_database_owned_client_enrolls_without_feishu(client, conn, ctx, monkeypatch):
    monkeypatch.setenv("AI_INSPECTION_CONFIG_SOURCE", "database")
    now = clock.now()
    db.insert(conn, "ai_inspection_site", dict(plot="新地块", sub_plot="一期", created_at=now, updated_at=now))
    code = enroll.create(conn, "new-plot-01", "新地块", "一期")
    result = client.post(API+"/enroll", json={"code":code,"plot":"新地块","sub_plot":"一期","version":"3.0.2"})
    assert result.status_code == 200, result.text
    token = {"Authorization":"Bearer " + result.json()["token"]}
    assert client.post(API+"/heartbeat", headers=token, json={"version":"3.0.2"}).status_code == 200
    assert ctx.feishu.calls == []
    record = db.one(conn, "SELECT plot,sub_plot,cur_version,last_heartbeat_at FROM ai_inspection_machine WHERE machine_id=%s",
                    ("new-plot-01",))
    assert record == dict(plot="新地块", sub_plot="一期", cur_version="3.0.2", last_heartbeat_at=now)


def test_admin_issues_code_for_registered_client_without_heartbeat(client, conn, ctx, machine, monkeypatch):
    from dashboard.app.api import hub_maintenance
    from dashboard.app.api.auth import CurrentUser, load_user

    @contextmanager
    def session(_, autocommit=False):
        with db.transaction(conn):
            yield conn

    monkeypatch.setattr(hub_maintenance.db, "session", session)
    monkeypatch.setenv("AI_INSPECTION_CONFIG_SOURCE", "database")
    app = FastAPI()
    app.state.cfg = ctx.cfg
    app.include_router(hub_maintenance.router)
    app.dependency_overrides[load_user] = lambda: CurrentUser(1, "admin", "admin", True, [])
    dashboard = TestClient(app)
    path = "/api/manage/hub/machines/gyh-01/enroll-code"
    headers = {"X-Admin-Intent": "maintain-hub"}
    assert dashboard.post(path).status_code == 403
    issued = dashboard.post(path, headers=headers)
    assert issued.status_code == 200, issued.text
    assert issued.headers["cache-control"] == "no-store"
    code = issued.json()["code"]
    assert code not in dashboard.get("/api/manage/hub/machines").text
    audit = dashboard.get("/api/manage/hub/machines?audit=true")
    assert audit.status_code == 200 and code not in audit.text
    assert any(r["machine_id"] == "gyh-01" and not r["eligible"] for r in audit.json()["rows"])
    result = client.post(API+"/enroll", json={"code":code,"plot":PLOT_A,"version":"3.0.5"})
    assert result.status_code == 200, result.text
    token = {"Authorization": "Bearer " + result.json()["token"]}
    assert client.post(API+"/heartbeat", headers=token, json={"version":"3.0.5"}).status_code == 200
    assert dashboard.post(path, headers=headers).status_code == 409

    reset = path.replace("/enroll-code", "/reset-registration")
    assert dashboard.post(reset).status_code == 403
    assert dashboard.post(reset, headers=headers).status_code == 200
    assert client.post(API+"/heartbeat", headers=token, json={"version":"3.0.5"}).status_code == 401
    assert client.post(API+"/enroll", json={"code":code,"plot":PLOT_A,"version":"3.0.5"}).status_code == 404
    import hashlib
    monkeypatch.setenv("AI_INSPECTION_INSTALLER_SHA256", hashlib.sha256(b"fixture").hexdigest())
    db.update(conn, "ai_inspection_config_row", {
        "fields_enc": ctx.vault.seal({"厂商":"zhipu","模型版本":"test-model","API KEY":"test-key"}),
    }, "record_id=%s", ("recModelA",))
    new_code = client.post(API+"/installer/claim", headers={"Authorization":"Bearer fixture"}, json={"plot":PLOT_A})
    assert new_code.status_code == 200, new_code.text
    replacement = client.post(API+"/enroll", json={"code":new_code.json()["code"],"plot":PLOT_A,"version":"3.0.10"})
    assert replacement.status_code == 200, replacement.text
    assert replacement.json()["machine_id"] == "gyh-01"
    assert client.post(API+"/heartbeat", headers={"Authorization":"Bearer "+replacement.json()["token"]},
                       json={"version":"3.0.10"}).status_code == 200


def test_universal_installer_claims_only_once(client, synced, conn, ctx, monkeypatch):
    import hashlib
    monkeypatch.setenv("AI_INSPECTION_INSTALLER_SHA256", hashlib.sha256(b"fixture").hexdigest())
    monkeypatch.setenv("AI_INSPECTION_CONFIG_SOURCE", "feishu_points_only")
    url = API + "/installer"
    headers = {"Authorization": "Bearer fixture"}
    assert client.get(url + "/sites").status_code == 403
    sites = client.get(url + "/sites", headers=headers).json()
    site = next(s for s in sites if s["plot"] == PLOT_A)
    db.execute(conn, "UPDATE ai_inspection_point SET is_deleted=1 WHERE plot=%s", (PLOT_A,))
    assert client.post(url + "/claim", headers=headers, json=site).status_code == 409
    row = db.one(conn, "SELECT fields_enc FROM ai_inspection_config_row WHERE record_id=%s", ("recModelA",))
    fields = ctx.vault.open(row["fields_enc"])
    fields["模型版本"] = "test-model"
    db.update(conn, "ai_inspection_config_row", {"fields_enc": ctx.vault.seal(fields)},
              "record_id=%s", ("recModelA",))
    result = client.post(url + "/claim", headers=headers, json=site)
    assert result.status_code == 200, result.text
    assert enroll.available_code(conn, result.json()["code"])["plot"] == PLOT_A
    assert client.post(url + "/claim", headers=headers, json=site).status_code == 409


def test_fleet_publish_idempotent_and_manual_site(client, conn, ctx, machine):
    from deploy import publish_fleet as batch
    url="https://example.org/ai_inspection_3.0.19.zip"
    assert batch.publish(conn,ctx.vault,url)==(1,0,0)
    assert batch.publish(conn,ctx.vault,url)==(0,1,0)
    relay=client.get(API+"/config?relay=1",headers=machine).json()["config"]
    assert relay["release"]["fields"]["SHA256"]==batch.SHA
    assert "model" not in relay
    conn.raw.execute("UPDATE ai_inspection_machine SET plot='伊顿庄园A15',sub_plot='伊顿庄园A15'")
    assert batch.publish(conn,ctx.vault,url)==(0,0,1)
