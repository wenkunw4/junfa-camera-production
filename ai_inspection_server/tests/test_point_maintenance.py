from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import configpkg, db, sync
from conftest import to_sqlite


def test_point_maintenance_publishes_to_terminal_and_denies_other_plot(monkeypatch, synced, conn, ctx):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root))
    from dashboard.app.api import point_maintenance as maintenance
    from dashboard.app.api.auth import CurrentUser, load_user

    monkeypatch.setenv("AI_INSPECTION_CONFIG_SOURCE", "database_points")
    monkeypatch.setattr(maintenance, "_vault", lambda: ctx.vault)
    for sql in to_sqlite((root / "dashboard/management_migrations/002_point_maintenance.sql").read_text()):
        if hasattr(conn, "raw"):
            conn.raw.execute(sql)
    site = db.one(conn, "SELECT plot,sub_plot FROM ai_inspection_site WHERE sub_plot<>''")
    assert site
    db.insert(conn, "camera_management_department", dict(department_id="od-test", plot=site["plot"]))

    @contextmanager
    def session(_):
        with db.transaction(conn):
            yield conn

    def one(connection, statement, args=()):
        # SQLite serializes fixture transactions; production locks the edited row.
        return db.one(connection, statement.removesuffix(" FOR UPDATE"), args)

    monkeypatch.setattr(maintenance.db, "session", session)
    monkeypatch.setattr(maintenance.db, "one", one)
    monkeypatch.setattr(maintenance.db, "query", db.query)
    app = FastAPI()
    app.state.cfg = ctx.cfg
    app.state.feishu = SimpleNamespace(call=lambda *args, **kwargs: {"user":{"department_ids":["od-test"]}})
    app.include_router(maintenance.router)
    app.dependency_overrides[load_user] = lambda: CurrentUser(1,"staff","viewer",False,[],open_id="ou-test",source="feishu")
    client = TestClient(app)
    path = "/api/point-maintenance"
    headers = {"X-Admin-Intent":"maintain-point"}
    inventory = client.get(path).json()
    assert inventory["plots"] == [site["plot"]]
    assert client.get(path, params={"plot":"another site"}).status_code == 403
    import json
    code = inventory["rules"][0]["rule_code"]
    fields = json.loads(db.one(conn, "SELECT fields_json FROM ai_inspection_rule WHERE rule_code=%s", (code,))["fields_json"])
    fields["摄像头位置分类"] = "环境类"
    db.execute(conn, "UPDATE ai_inspection_rule SET fields_json=%s WHERE rule_code=%s", (json.dumps(fields), code))
    body = dict(site, name="测试摄像头", scene="园区", brand="测试品牌",
                rule_code=inventory["rules"][0]["rule_code"], work_start="22:30", work_duration="6小时", detect_region="[[(100, 100), (500, 400)]]",
                link="rtsp://camera:sample-secret@192.0.2.1/live")
    result = client.post(path, headers=headers, json=body)
    assert result.status_code == 200, result.text
    rid = result.json()["record_id"]

    def config_points():
        return {row["record_id"]:row for row in configpkg.get(conn,ctx,site["plot"],site["sub_plot"])[1]["points"]}

    assert config_points()[rid]["link"] == body["link"]
    assert config_points()[rid]["fields"]["开始时间"] == "22:30"
    assert config_points()[rid]["fields"]["工作时长"] == "6"
    assert config_points()[rid]["fields"]["检测点位"] == "[[[100, 100], [500, 400]]]"
    result = client.get(path)
    assert "sample-secret" not in result.text
    row = next(row for row in result.json()["rows"] if row["record_id"] == rid)
    assert (row["work_start"], row["work_duration"]) == ("22:30", "6")
    assert client.put(f"{path}/{rid}", headers=headers,
                      json=dict(body,version=row["content_hash"],work_start="24:01")).status_code == 422
    body.pop("work_start")
    body.pop("work_duration")
    body.pop("detect_region")
    assert row["detect_region"] == "[[[100, 100], [500, 400]]]"
    assert client.put(f"{path}/{rid}", headers=headers, json=dict(
        body, version=row["content_hash"], detect_region="[[100, 100], [500, 100]]")).status_code == 422
    assert client.put(f"{path}/{rid}", headers=headers, json=dict(body,version="stale")).status_code == 409
    assert client.put(f"{path}/{rid}", headers=headers, json=dict(body,name="更新名称",link="",version=row["content_hash"])).status_code == 200
    assert config_points()[rid]["name"] == "更新名称"
    assert config_points()[rid]["fields"]["开始时间"] == "22:30"
    assert config_points()[rid]["link"] == body["link"]
    assert "points" not in sync.run_once(conn,ctx,force=True)
    row = next(row for row in client.get(path).json()["rows"] if row["record_id"] == rid)
    assert row["username"] == "camera" and row["has_password"]
    reveal = client.post(f"{path}/{rid}/connection-password", headers={"X-Admin-Intent":"reveal-point-password"})
    assert reveal.json() == {"password":"sample-secret"}
    assert reveal.headers["cache-control"] == "no-store"
    assert client.post(f"{path}/{rid}/connection-password", headers=headers).status_code == 403

    credentials = {"plot": site["plot"], "record_ids":[rid, "other-record"]}
    assert client.post(f"{path}/page-passwords", json=credentials).status_code == 403
    result = client.post(f"{path}/page-passwords", headers=headers, json=credentials)
    assert result.json() == {"passwords": {rid:"sample-secret"}}
    assert result.headers["cache-control"] == "no-store"
    assert client.post(f"{path}/page-passwords", headers=headers,
                       json=dict(credentials, plot="another site")).status_code == 403
    assert client.post(f"{path}/page-passwords", headers={**headers, "Sec-Fetch-Site":"cross-site"},
                       json=credentials).status_code == 403

    updated = dict(body,link="",host="192.0.2.2",username="new@user",port=8554,version=row["content_hash"])
    assert client.put(f"{path}/{rid}", headers=headers, json=updated).status_code == 200
    assert config_points()[rid]["link"] == "rtsp://new%40user:sample-secret@192.0.2.2:8554/live"
    db.insert(conn,"ai_inspection_rtsp_template",dict(brand="大华",path_prefix="/cam/realmonitor?channel=",stream_suffix="&subtype=0"))
    row = next(row for row in client.get(path).json()["rows"] if row["record_id"] == rid)
    assert client.put(f"{path}/{rid}",headers=headers,json=dict(updated,brand="大华",port=554,channel="7",version=row["content_hash"])).status_code==200
    assert config_points()[rid]["link"] == "rtsp://new%40user:sample-secret@192.0.2.2:554/cam/realmonitor?channel=7&subtype=0"
    assert rid in config_points()
    row = next(row for row in client.get(path).json()["rows"] if row["record_id"] == rid)
    assert row["scene"] == "环境类"
    batch = dict(plot=site["plot"], versions={rid:row["content_hash"]}, username="updated", password="a@b")
    assert client.post(path+"/batch", headers=headers, json=dict(batch, versions={rid:row["content_hash"],"zz-missing":"stale"})).status_code == 404
    assert client.post(path+"/batch", headers=headers, json=batch).status_code == 200
    assert config_points()[rid]["link"].endswith("updated:a%40b@192.0.2.2:554/cam/realmonitor?channel=7&subtype=0")
    row = next(row for row in client.get(path).json()["rows"] if row["record_id"] == rid)
    db.insert(conn, "ai_inspection_rtsp_template", dict(
        brand="海康", path_prefix="/Streaming/Channels/", stream_suffix="01"))
    brand_batch = dict(plot=site["plot"], versions={rid:row["content_hash"]})
    assert client.post(path+"/batch", headers=headers, json=dict(brand_batch,brand="不存在")).status_code == 422
    assert client.post(path+"/batch", headers=headers, json=dict(brand_batch,brand="海康")).status_code == 200
    assert config_points()[rid]["link"] == "rtsp://updated:a%40b@192.0.2.2:554/Streaming/Channels/701"
    row = next(row for row in client.get(path).json()["rows"] if row["record_id"] == rid)
    assert row["brand"] == "海康"
    assert row["detect_region"] == "[[[100, 100], [500, 400]]]"
    assert client.put(f"{path}/{rid}", headers=headers, json=dict(
        body, brand="海康", link="", version=row["content_hash"], detect_region="")).status_code == 200
    assert config_points()[rid]["fields"]["检测点位"] == ""
    row = next(row for row in client.get(path).json()["rows"] if row["record_id"] == rid)
    assert client.delete(f"{path}/{rid}", headers=headers, params={"version":row["content_hash"]}).status_code == 200
    assert rid not in config_points()
    assert db.scalar(conn, "SELECT COUNT(*) FROM camera_management_point_audit WHERE record_id=%s", (rid,)) == 8
