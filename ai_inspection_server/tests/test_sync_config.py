"""飞书配置同步、配置包、鉴权"""
from __future__ import annotations

from app import db, sync
from conftest import ADMIN, API, PLOT_A, PLOT_B, jpeg


def gen(conn, plot, sub=""):
    return db.scalar(conn, "SELECT config_gen FROM ai_inspection_site WHERE plot=%s AND sub_plot=%s", (plot, sub))


def test_first_sync_loads_all_tables_and_creates_sites(conn, synced):
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_point") == 3
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_rule") == 2
    sites = {(r["plot"], r["sub_plot"]): r for r in db.query(conn, "SELECT * FROM ai_inspection_site")}
    assert set(sites) == {(PLOT_A, ""), (PLOT_B, "逸天峰2地块")}
    assert sites[(PLOT_A, "")]["biz_table_id"] == "tblBizRecords01"
    assert sites[(PLOT_A, "")]["channel"] == "tianwen"
    assert sites[(PLOT_B, "逸天峰2地块")]["channel"] == "tianwen"


def test_camera_password_and_api_key_are_not_stored_in_plaintext(conn, synced):
    dump = "\n".join(str(row) for table in ("ai_inspection_point", "ai_inspection_config_row")
                     for row in db.query(conn, "SELECT * FROM %s" % table))
    assert "Cam-Pass-1" not in dump
    assert "sk-secret-A" not in dump


def test_unchanged_revision_reads_nothing(conn, ctx, synced):
    before = synced.count("search")
    assert set(sync.run_once(conn, ctx).values()) == {"skip"}
    assert synced.count("search") == before


def test_full_refresh_after_interval_even_without_revision_change(conn, ctx, synced, now):
    now.tick(seconds=ctx.cfg.sync.full_refresh_sec + 1)
    before = gen(conn, PLOT_A)
    assert all(v == "ok:0" for v in sync.run_once(conn, ctx).values())
    assert gen(conn, PLOT_A) == before          # 内容没变，现场不用重载


def test_feishu_point_photos_backfill_and_retry_without_reloading_terminals(conn, ctx, synced, now):
    query = "SELECT photo_id,feishu_token,content FROM ai_inspection_point_photo ORDER BY sort_order"
    fields = synced.main("points")["recP1"]
    synced.media["first"] = jpeg(100, 60)
    fields["点位照片"] = [{"file_token": "first", "url": "https://open.feishu.cn/example?extra=%7B%7D"}]
    before = gen(conn, PLOT_A)
    now.tick(seconds=ctx.cfg.sync.full_refresh_sec + 1)
    assert sync.run_once(conn, ctx)["points"] == "ok:0"
    [first] = db.query(conn, query)
    assert first["feishu_token"] == "first"
    assert first["content"].startswith(b"\xff\xd8")
    assert synced.calls[-1][2]["extra"] == "{}"

    fields["点位照片"] = [{"file_token": "second"}]
    synced.touch("points")
    assert sync.run_once(conn, ctx)["points"] == "ok:0"
    assert db.query(conn, query) == [first]
    synced.media["second"] = jpeg(120, 60)
    now.tick(seconds=ctx.cfg.sync.full_refresh_sec + 1)
    sync.run_once(conn, ctx)
    [second] = db.query(conn, query)
    assert second["feishu_token"] == "second"

    db.update(conn, "ai_inspection_point", {"photos_managed": 1}, "record_id=%s", ("recP1",))
    fields.pop("点位照片")
    synced.touch("points")
    sync.run_once(conn, ctx)
    assert db.query(conn, query) == [second]
    assert gen(conn, PLOT_A) == before


def test_point_edit_bumps_only_its_site(conn, ctx, synced):
    a, b = gen(conn, PLOT_A), gen(conn, PLOT_B, "逸天峰2地块")
    synced.main("points")["recP1"]["摄像头名称"] = "1 栋垃圾房（改名）"
    synced.touch("points")
    assert sync.run_once(conn, ctx)["points"] == "ok:1"
    assert gen(conn, PLOT_A) == a + 1
    assert gen(conn, PLOT_B, "逸天峰2地块") == b


def test_status_columns_written_back_by_hub_do_not_count_as_config_change(conn, ctx, synced):
    a = gen(conn, PLOT_A)
    synced.main("points")["recP1"].update({"报错日志": "x", "最后检测时间": 123})
    synced.main("releases")["recRelA"].update({"当前版本": "2.9.4", "上报时间": 999})
    synced.touch("points")
    synced.touch("releases")
    summary = sync.run_once(conn, ctx)
    assert summary["points"] == "ok:0" and summary["releases"] == "ok:0"
    assert gen(conn, PLOT_A) == a


def test_rule_change_bumps_every_site(conn, ctx, synced):
    a, b = gen(conn, PLOT_A), gen(conn, PLOT_B, "逸天峰2地块")
    synced.main("rules")["recRule1"]["Prompts"] = "新提示词"
    synced.touch("rules")
    sync.run_once(conn, ctx)
    assert (gen(conn, PLOT_A), gen(conn, PLOT_B, "逸天峰2地块")) == (a + 1, b + 1)


def test_deleted_point_is_marked_and_leaves_package(client, conn, ctx, synced, machine):
    del synced.main("points")["recP2"]
    synced.touch("points")
    sync.run_once(conn, ctx)
    assert db.scalar(conn, "SELECT is_deleted FROM ai_inspection_point WHERE record_id='recP2'") == 1
    points = client.get(API + "/config", headers=machine).json()["config"]["points"]
    assert [p["record_id"] for p in points] == ["recP1"]


def test_feishu_failure_keeps_previous_data_and_alerts_after_three(conn, ctx, synced):
    synced.touch("points")
    synced.fail["search"] = RuntimeError("1254607 Data not ready")
    for _ in range(3):
        assert sync.run_once(conn, ctx)["points"].startswith("error")
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_point WHERE is_deleted=0") == 3
    alerts = db.query(conn, "SELECT * FROM ai_inspection_outbox WHERE kind='ops_alert'")
    assert len(alerts) == 1 and "points" in alerts[0]["payload_json"]
    del synced.fail["search"]
    assert sync.run_once(conn, ctx)["points"].startswith("ok")
    assert db.scalar(conn, "SELECT consecutive_err FROM ai_inspection_sync_state WHERE table_key='points'") == 0


def test_sudden_shrink_is_refused(conn, ctx, synced):
    points = synced.main("points")
    for i in range(30):
        points["recX%d" % i] = {"摄像头名称": "x%d" % i, "标准地块": PLOT_A}
    synced.touch("points")
    sync.run_once(conn, ctx)
    for i in range(30):
        del points["recX%d" % i]
    synced.touch("points")
    assert "骤减" in sync.run_once(conn, ctx)["points"]
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_point WHERE is_deleted=0") == 33
    assert sync.run_once(conn, ctx, allow_shrink=True)["points"] == "ok:30"


def test_revision_endpoint_down_falls_back_to_full_read(conn, ctx, synced):
    synced.fail["table_revisions"] = RuntimeError("timeout")
    assert all(v.startswith("ok") for v in sync.run_once(conn, ctx).values())


# ── 配置接口 ──

def test_config_requires_valid_token(client, synced):
    assert client.get(API + "/config").status_code == 401
    assert client.get(API + "/config", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_machine_gets_only_its_own_site(client, machine):
    body = client.get(API + "/config", headers=machine).json()
    cfg = body["config"]
    assert body["changed"] is True and cfg["plot"] == PLOT_A
    assert [p["record_id"] for p in cfg["points"]] == ["recP1", "recP2"]
    assert cfg["points"][0]["fields"]["摄像头密码"] == "Cam-Pass-1"      # 下发给本地块时才解密
    assert cfg["points"][0]["link"] == "rtsp://admin:Cam-Pass-1@10.0.0.1/1"   # 公式单元格抹平成字符串
    assert (cfg["points"][0]["rule_code"], cfg["points"][0]["auto_no"], cfg["points"][0]["status"]) == (
        "20260624001", "P0001", "有效")
    assert cfg["model"]["fields"]["API KEY"] == "sk-secret-A"
    assert list(cfg["rules"]) == ["20260624001"]                        # 20260624002 状态无效，不下发
    assert cfg["release"]["record_id"] == "recRelA"
    assert cfg["roster"]["地块秩序主管"] == [{"id": "ou_order"}]
    assert cfg["push_group"] == [{"id": "oc_groupA"}]
    assert "sk-secret-B" not in str(cfg) and "2 地块车库" not in str(cfg)


def test_same_version_returns_no_content(client, machine):
    v = client.get(API + "/config", headers=machine).json()["version"]
    again = client.get(API + "/config", params={"version": v}, headers=machine).json()
    assert again == {"changed": False, "version": v, "server_time": again["server_time"]}


def test_version_changes_after_config_edit(client, conn, ctx, synced, machine):
    v = client.get(API + "/config", headers=machine).json()["version"]
    synced.main("points")["recP1"]["频率"] = 600
    synced.touch("points")
    sync.run_once(conn, ctx)
    body = client.get(API + "/config", params={"version": v}, headers=machine).json()
    assert body["changed"] is True and body["version"] != v
    assert body["config"]["points"][0]["fields"]["频率"] == 600


def test_revoked_machine_is_rejected(client, machine):
    assert client.post(API + "/admin/machines/gyh-01/revoke", headers=ADMIN).status_code == 200
    assert client.get(API + "/config", headers=machine).status_code == 401


def test_admin_requires_admin_token(client, machine):
    assert client.get(API + "/admin/machines").status_code == 401
    assert client.get(API + "/admin/machines", headers=machine).status_code == 401
    assert len(client.get(API + "/admin/machines", headers=ADMIN).json()["machines"]) == 1


def test_reissuing_token_invalidates_old_one(client, machine):
    r = client.post(API + "/admin/machines", json={"machine_id": "gyh-01", "plot": PLOT_A}, headers=ADMIN)
    assert client.get(API + "/config", headers=machine).status_code == 401
    assert client.get(API + "/config", headers={"Authorization": "Bearer " + r.json()["token"]}).status_code == 200


def test_record_ids_differing_only_in_case_are_distinct_points(client, conn, ctx, synced, machine):
    """飞书 record_id 区分大小写；库的默认排序规则不区分（真实 MySQL 上会撞唯一键，见 002 迁移）"""
    synced.main("points")["recp1"] = {"摄像头名称": "另一个点位", "标准地块": PLOT_A, "自动编号": "P0009"}
    synced.touch("points")
    assert sync.run_once(conn, ctx)["points"] == "ok:1"
    names = {p["record_id"]: p["name"] for p in client.get(API + "/config", headers=machine).json()["config"]["points"]}
    assert names["recP1"] == "1 栋垃圾房" and names["recp1"] == "另一个点位"
    r = client.post(API + "/points/status", headers=machine,
                    json={"items": [{"record_id": "recp1", "status": "无效", "err_log": "x"}]}).json()
    assert r["changed"] == 1
    assert db.scalar(conn, "SELECT status FROM ai_inspection_point WHERE record_id='recP1'") == "有效"
