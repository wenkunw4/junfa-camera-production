"""接入码：一次性、绑定地块、换令牌前先导入飞书跟踪中的记录。"""
from __future__ import annotations



from app import db, enroll
from tests.conftest import ADMIN, BIZ_APP, BIZ_TABLE, PLOT_A, PLOT_B, jpeg

URL = "/ai_inspection/v1/enroll"


def _tracking(fs):
    fs.media = {"tokOpen": jpeg()}
    fs.table(BIZ_APP, BIZ_TABLE).update({
        "recOpen1": {"复核员判定结果": "AI跟踪中", "巡检点位": "P0001", "持续报警次数": 3,
                     "AI 识别结论": "满溢", "照片": [{"file_token": "tokOpen", "name": "a__box_01020304.jpg"}]},
        "recDone": {"复核员判定结果": "正常", "巡检点位": "P0001"},
    })


def test_code_is_exchanged_once_and_imports_first(client, conn, synced, now):
    _tracking(synced)
    code = enroll.create(conn, "gyh-01", PLOT_A)
    assert client.post(URL + "/site", json={"code": code}).json() == {"plot": PLOT_A, "sub_plot": ""}
    r = client.post(URL, json={"code": code.lower().replace("-", " "), "plot": PLOT_A, "version": "3.0.1"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["machine_id"] == "gyh-01" and body["imported"]["imported"] == 1
    ev = db.one(conn, "SELECT * FROM ai_inspection_event WHERE fs_record_id='recOpen1'")
    assert ev["status"] == "open" and ev["alarm_count"] == 3
    token = {"Authorization": "Bearer " + body["token"]}
    assert client.get("/ai_inspection/v1/config", headers=token).status_code == 200
    assert client.post("/ai_inspection/v1/heartbeat", json={"version": "3.0.1"}, headers=token).status_code == 200
    now.tick(minutes=1)
    again = client.post(URL, json={"code": code, "plot": PLOT_A})
    assert again.status_code == 409 and again.json()["code"] == "used"
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_event") == 1


def test_lost_reply_can_be_retried_before_the_machine_shows_up(client, conn, synced, now):
    _tracking(synced)
    code = enroll.create(conn, "gyh-01", PLOT_A)
    first = client.post(URL, json={"code": code, "plot": PLOT_A}).json()["token"]
    now.tick(minutes=5)
    r = client.post(URL, json={"code": code, "plot": PLOT_A})
    assert r.status_code == 200
    second = r.json()["token"]
    assert second != first
    assert client.get("/ai_inspection/v1/config", headers={"Authorization": "Bearer " + first}).status_code == 401
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_event") == 1      # 导入不重复
    now.tick(minutes=31)
    assert client.post(URL, json={"code": code, "plot": PLOT_A}).status_code == 409


def test_wrong_site_expired_and_bad_codes(client, conn, synced, now):
    code = enroll.create(conn, "gyh-01", PLOT_A, hours=1)
    assert client.post(URL, json={"code": code, "plot": PLOT_B, "sub_plot": "逸天峰2地块"}).status_code == 403
    assert client.post(URL, json={"code": "AAAA-BBBB-CCCC", "plot": PLOT_A}).status_code == 404
    now.tick(hours=2)
    r = client.post(URL, json={"code": code, "plot": PLOT_A})
    assert r.status_code == 410
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_machine") == 0


def test_new_code_voids_the_old_one(client, conn, synced):
    old = enroll.create(conn, "gyh-01", PLOT_A)
    new = enroll.create(conn, "gyh-01", PLOT_A)
    assert client.post(URL, json={"code": old, "plot": PLOT_A}).status_code == 410
    assert client.post(URL, json={"code": new, "plot": PLOT_A}).status_code == 200


def test_feishu_failure_keeps_the_code(client, conn, synced):
    _tracking(synced)
    code = enroll.create(conn, "gyh-01", PLOT_A)
    synced.fail["search"] = RuntimeError("飞书超时")
    r = client.post(URL, json={"code": code, "plot": PLOT_A})
    assert r.status_code == 503 and r.json()["code"] == "retry"
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_machine") == 0
    del synced.fail["search"]
    assert client.post(URL, json={"code": code, "plot": PLOT_A}).status_code == 200


def test_site_without_business_table_cannot_get_a_code(conn, synced):
    import pytest
    with pytest.raises(ValueError):
        enroll.create(conn, "ytf-02", PLOT_B, "逸天峰2地块")


def test_codes_are_not_reused_and_look_alike_letters_are_excluded():
    codes = {enroll.new_code() for _ in range(200)}
    assert len(codes) == 200
    assert not set("".join(codes)) & set("01OIL")
    assert enroll.normalize(" ab cd-efgh ijkm ") == "ABCDEFGHIJKM"


def test_admin_can_still_list_machines(client, synced, conn):
    code = enroll.create(conn, "gyh-01", PLOT_A)
    client.post(URL, json={"code": code, "plot": PLOT_A})
    rows = client.get("/ai_inspection/v1/admin/machines", headers=ADMIN).json()["machines"]
    assert [r["machine_id"] for r in rows] == ["gyh-01"]


def test_records_not_yet_searchable_are_read_by_id(client, conn, synced):
    _tracking(synced)
    synced.search_hidden = {"recOpen1"}
    code = enroll.create(conn, "gyh-01", PLOT_A)
    r = client.post(URL, json={"code": code, "plot": PLOT_A, "recent_records": ["recOpen1", "recDone", "recGone"]})
    assert r.status_code == 200, r.text
    assert r.json()["imported"]["imported"] == 1          # recDone 不是跟踪中，recGone 不存在
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_event WHERE fs_record_id='recOpen1'") == 1


def test_retry_updates_count_and_photo_written_in_between(client, conn, synced, now, store):
    _tracking(synced)
    code = enroll.create(conn, "gyh-01", PLOT_A)
    client.post(URL, json={"code": code, "plot": PLOT_A})        # 回包丢了，现场继续写飞书
    synced.media["tokNew"] = jpeg(color=(10, 10, 200))
    row = synced.table(BIZ_APP, BIZ_TABLE)["recOpen1"]
    row["持续报警次数"] = 5
    row["照片"] = [{"file_token": "tokNew", "name": "b__box_01020304.jpg"}] + row["照片"]
    now.tick(minutes=10)
    r = client.post(URL, json={"code": code, "plot": PLOT_A})
    assert r.status_code == 200 and r.json()["imported"]["updated"] == 1
    ev = db.one(conn, "SELECT * FROM ai_inspection_event WHERE fs_record_id='recOpen1'")
    assert ev["alarm_count"] == 5
    latest = db.one(conn, "SELECT * FROM ai_inspection_event_image WHERE event_id=%s AND kind='latest'",
                    (ev["event_id"],))
    first = db.one(conn, "SELECT * FROM ai_inspection_event_image WHERE event_id=%s AND kind='first'",
                   (ev["event_id"],))
    assert latest["sha256"] != first["sha256"]


def test_machine_id_of_another_site_or_revoked_needs_force(client, conn, synced):
    from app.api import register_machine
    register_machine(conn, "ytf-01", PLOT_B, "逸天峰2地块")
    import pytest
    with pytest.raises(ValueError, match="已经登记在"):
        enroll.create(conn, "ytf-01", PLOT_A)
    assert enroll.create(conn, "ytf-01", PLOT_A, force=True)
    register_machine(conn, "gyh-09", PLOT_A)
    client.post("/ai_inspection/v1/admin/machines/gyh-09/revoke", headers=ADMIN)
    with pytest.raises(ValueError, match="已吊销"):
        enroll.create(conn, "gyh-09", PLOT_A)
    assert enroll.create(conn, "gyh-01", PLOT_A)                # 同地块新机器、或同一台重装：照常发
