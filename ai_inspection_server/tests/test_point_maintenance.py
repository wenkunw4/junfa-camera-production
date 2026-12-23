import csv
from contextlib import contextmanager
from datetime import time
from io import BytesIO, StringIO
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from PIL import Image

from app import clock, configpkg, db, sync
from conftest import jpeg, to_sqlite


def test_point_maintenance_publishes_to_terminal_and_denies_other_plot(monkeypatch, synced, conn, ctx):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root))
    from dashboard.app.api import point_maintenance as maintenance
    from dashboard.app.api.auth import CurrentUser, load_user

    monkeypatch.setenv("AI_INSPECTION_CONFIG_SOURCE", "database_points")
    monkeypatch.setattr(maintenance, "_vault", lambda: ctx.vault)
    for sql in to_sqlite((root / "dashboard/management_migrations/002_point_maintenance.sql").read_text(encoding="utf-8")):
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
    assert inventory["all_plots"] and inventory["plot"] == ""
    assert inventory["plots"] == [site["plot"]]
    assert all(row["plot"] == site["plot"] for row in inventory["rows"])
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
    assert client.post(f"{path}/page-passwords", headers=headers, json={"record_ids":[rid]}).json() == result.json()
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
    photo_path = f"{path}/{rid}/photos"
    assert client.get(photo_path).json() == {"photos": []}
    photo_bytes = jpeg(640, 360)
    assert client.post(photo_path, content=photo_bytes).status_code == 403
    assert client.post(photo_path, headers=headers, content=b"not an image").status_code == 422
    denied_id = db.scalar(conn, "SELECT record_id FROM ai_inspection_point WHERE plot<>%s LIMIT 1", (site["plot"],))
    assert client.get(f"{path}/{denied_id}/photos").status_code == 404
    assert client.post(f"{path}/{denied_id}/photos", headers=headers, content=photo_bytes).status_code == 404
    uploaded = client.post(photo_path, headers=headers, content=photo_bytes)
    assert uploaded.status_code == 201, uploaded.text
    photo_id = uploaded.json()["photo_id"]
    assert client.get(photo_path).json() == {"photos": [{"photo_id": photo_id}]}
    point_row = next(point for point in client.get(path).json()["rows"] if point["record_id"] == rid)
    assert point_row["photo_ids"] == [photo_id]
    image = client.get(f"{photo_path}/{photo_id}")
    assert image.headers["content-type"] == "image/jpeg" and image.content.startswith(b"\xff\xd8")
    preview = client.get(f"{photo_path}/{photo_id}", params={"thumbnail": True})
    assert preview.status_code == 200
    with Image.open(BytesIO(preview.content)) as thumbnail:
        assert thumbnail.size == (160, 90)
    assert client.get(f"{path}/{denied_id}/photos/{photo_id}").status_code == 404
    assert client.delete(f"{photo_path}/{photo_id}", headers=headers).status_code == 200
    assert client.get(photo_path).json() == {"photos": []}
    row = next(row for row in client.get(path).json()["rows"] if row["record_id"] == rid)
    assert client.delete(f"{path}/{rid}", headers=headers, params={"version":row["content_hash"]}).status_code == 200
    assert rid not in config_points()
    assert db.scalar(conn, "SELECT COUNT(*) FROM camera_management_point_audit WHERE record_id=%s", (rid,)) == 10

    db.insert(conn, "ai_inspection_rule", dict(record_id="recRuleNoScene", rule_code="20260624099",
              scene="缺少分类的规则", fs_status="有效", fields_json="{}", content_hash="", synced_at=clock.now()))
    template = client.get(path+"/import-template", params=site)
    assert template.status_code == 200
    assert template.headers["content-type"].endswith("spreadsheetml.sheet")
    book = load_workbook(BytesIO(template.content))
    sheet = book["摄像头点位"]
    template_headers = [cell.value for cell in sheet[1]]
    assert [key for key in template_headers if key.endswith("（必填）")] == [
        "标准地块（必填）", "子地块（必填）", "摄像头名称（必填）", "摄像头 IP（必填）", "摄像头品牌（必填）",
        "摄像头账号（必填）", "摄像头密码（必填）", "AI 巡检规则（必填）",
    ]
    [validation] = sheet.data_validations.dataValidation
    assert validation.type == "list" and validation.showDropDown is False
    assert str(validation.sqref) == "H2:H501" and validation.formula1 == "InspectionRules"
    lookup_name, lookup_range = next(book.defined_names["InspectionRules"].destinations)
    options = [cells[0].value for cells in book[lookup_name][lookup_range]]
    assert all("20260624002" not in option for option in options)
    assert set(options) == {
        f"垃圾满溢 · {code}",
        "缺少分类的规则（未配置场景） · 20260624099",
    }
    assert book[lookup_name].sheet_state == "hidden"
    template_headers[7] = "AI 巡检规则编码（必填）"
    defaults = {key.removesuffix("（必填）"): cell.value for key, cell in zip(template_headers, sheet[2])}
    assert (defaults["标准地块"], defaults["子地块"]) == (site["plot"], site["sub_plot"])
    assert (defaults["摄像头通道"], defaults["开始工作时间"], defaults["工作时长（小时）"]) == ("1", "09:00", "9")
    assert client.get(path+"/import-template", params={**site, "plot": "other"}).status_code == 403

    basic = dict(site, name="新增点位", host="camera.local", username="admin", password="password",
                 brand="海康", rule_code=code)
    assert client.post(path, headers=headers, json=basic).status_code == 422
    assert client.post(path, headers=headers, json={**basic, "host": "192.0.2.12", "password": ""}).status_code == 422

    def csv_bytes(*rows, legacy=False):
        output = StringIO()
        writer = csv.writer(output)
        writer.writerow(list(defaults) if legacy else template_headers)
        writer.writerows([[row[key] for key in defaults] for row in rows])
        return output.getvalue().encode("utf-8-sig")

    first = {**defaults, "摄像头名称": "CSV, 门岗", "摄像头 IP": "192.0.2.10", "摄像头品牌": "海康",
             "摄像头账号": "admin", "摄像头密码": "quoted, password", "AI 巡检规则编码": code}
    second = {**first, "摄像头名称": "CSV 地库", "摄像头 IP": "2001:db8::a", "摄像头通道": "3",
              "开始工作时间": "18:40", "工作时长（小时）": "10"}
    result = client.post(path+"/import", headers=headers,
                         content=csv_bytes(first, {**second, "摄像头账号": "", "摄像头密码": " "}))
    assert result.status_code == 422
    assert result.json()["detail"] == "第 3 行：摄像头账号、摄像头密码不能为空"
    result = client.post(path+"/import", headers=headers, content=csv_bytes(first, {**second, "摄像头 IP":"999.2.3.4"}))
    assert result.status_code == 422 and "第 3 行" in result.json()["detail"]
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_point WHERE name=%s", (first["摄像头名称"],)) == 0
    result = client.post(path+"/import", headers=headers, content=csv_bytes(first, second))
    assert result.json() == {"imported": 2}
    imported = {row["name"]: row for row in config_points().values() if row["name"].startswith("CSV")}
    assert imported["CSV, 门岗"]["fields"]["开始时间"] == "09:00"
    assert imported["CSV 地库"]["fields"]["开始时间"] == "18:40"
    assert imported["CSV 地库"]["link"].endswith("@[2001:db8::a]:554/Streaming/Channels/301")
    assert imported["CSV 地库"]["scene"] == "环境类"
    legacy = {**first, "摄像头名称": "旧模板导入点位", "摄像头 IP": "192.0.2.11"}
    assert client.post(path+"/import", headers=headers, content=csv_bytes(legacy, legacy=True)).json() == {"imported": 1}
    excel = {**first, "摄像头名称": "Excel 点位", "摄像头 IP": "192.0.2.12",
             "AI 巡检规则编码": f"垃圾满溢 · {code}", "开始工作时间": time(8, 15)}
    for column, key in enumerate(defaults, 1):
        sheet.cell(2, column, excel[key])
    output = BytesIO()
    book.save(output)
    assert client.post(path+"/import", headers=headers, content=output.getvalue()).json() == {"imported": 1}
    excel_point = next(point for point in config_points().values() if point["name"] == "Excel 点位")
    assert excel_point["fields"]["开始时间"] == "08:15"
    assert excel_point["fields"]["巡检规则"] == code
    monkeypatch.setenv("AI_INSPECTION_CONFIG_SOURCE", "feishu")
    sync.run_once(conn, ctx, force=True)
    for point in imported.values():
        assert db.scalar(conn, "SELECT is_deleted FROM ai_inspection_point WHERE record_id=%s",
                         (point["record_id"],)) == 0

    monkeypatch.setenv("AI_INSPECTION_CONFIG_SOURCE", "database_points")
    rid = excel_point["record_id"]
    app.dependency_overrides[load_user] = lambda: CurrentUser(
        2, "maintainer", "point_maintainer", False, [], open_id="ou-maintainer", source="camera_feishu"
    )
    all_sites = client.get(path).json()
    assert all_sites["all_plots"] and all_sites["plot"] == ""
    assert len({row["plot"] for row in all_sites["rows"]}) >= 2
    assert client.get(path, params={"plot": "another site"}).status_code == 403
    selected = next(row for row in all_sites["rows"] if row["record_id"] == rid)
    assert client.put(f"{path}/{rid}", headers=headers, json=dict(
        basic, name="智能化组维护", host="192.0.2.12", version=selected["content_hash"]
    )).status_code == 200
    assert client.post(f"{path}/page-passwords", headers=headers, json={"record_ids":[rid]}).json()["passwords"][rid]

    # Batch changes are atomic, including stale forms and removal of the last tag.
    extra = "20260624998"
    db.insert(conn, "ai_inspection_rule", dict(record_id="recRuleExtra", rule_code=extra, tag="消防",
              scene="消防", fs_status="有效", fields_json=json.dumps(fields), content_hash="", synced_at=clock.now()))
    def selections():
        return {r["record_id"]: dict(version=r["content_hash"], codes=r["rule_codes"])
                for r in client.get(path).json()["rows"] if r["record_id"] in targets}
    targets = {rid, imported["CSV 地库"]["record_id"]}
    before = selections()
    assert len(before) == 2
    def modify(points, **kw):
        return client.post(path+"/tags", headers=headers, json=dict(points=points, **kw))
    assert modify(before, add=["invalid"]).status_code == 422
    assert modify({**before, "missing": before[rid]}, add=[extra]).status_code == 404
    response = modify(before, add=[extra])
    assert response.status_code == 200, response.text
    assert response.json()["updated"] == 2
    assert config_points()[rid]["rule_codes"] == [code, extra]
    current = selections()
    assert modify({**current, rid:before[rid]}, remove=[extra]).status_code == 409
    assert selections() == current
    assert modify(current, remove=[code, extra]).status_code == 422
    assert modify(current, remove=[code]).json()["points"][rid] == [extra]
    assert modify(selections(), remove=[extra], allow_empty=True).json()["points"][rid] == []
    assert not selections()[rid]["codes"]
    paused = selections()[rid]
    result = client.put(f"{path}/{rid}", headers=headers, json=dict(
        basic, name="暂停中更名", host="192.0.2.12", version=paused["version"], previous_codes=[], rule_codes=[]))
    assert result.status_code == 200, result.text
    assert selections()[rid]["codes"] == []
