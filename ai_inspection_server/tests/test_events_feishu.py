"""事件上报、图片、飞书渠道写业务表与读回、点位状态、心跳"""
from __future__ import annotations

import datetime as dt
import json
import uuid
import pytest

from app import clock, db, outbox, worker
from app.channels import feishu_biz
from conftest import ADMIN, API, BIZ_APP, BIZ_TABLE, PLOT_A, PLOT_B, jpeg

BOXES = [{"label": "垃圾", "box_2d": [100, 200, 400, 600]}]


@pytest.fixture
def machine(client, conn, synced):
    """本文件测试飞书渠道：新地块默认天问，这里显式将测试地块切回飞书。"""
    db.update(conn, "ai_inspection_site", {"channel": "feishu"}, "plot=%s", (PLOT_A,))
    r = client.post("/ai_inspection/v1/admin/machines", json={"machine_id": "gyh-01", "plot": PLOT_A},
                    headers=ADMIN)
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def new_event(client, machine, **over):
    eid = str(uuid.uuid4())
    body = {"event_id": eid, "seq": 1, "action": "create", "at": clock.to_ms(clock.now()),
            "point_record_id": "recP1", "unit_name": "云中苑环境",
            "ai_status": "违规", "ai_reason": "垃圾桶满溢", "boxes": BOXES, "duration_ms": 1200}
    body.update(over)
    r = client.post(API + "/events", json=body, headers=machine)
    assert r.status_code == 200, r.text
    return eid


def send(client, machine, eid, seq, action, **over):
    return client.post(API + "/events", json=dict({"event_id": eid, "seq": seq, "action": action}, **over),
                       headers=machine)


def put_image(client, machine, eid, kind="first", data=None, boxes=BOXES):
    return client.put(API + "/events/%s/images/%s" % (eid, kind), content=data or jpeg(),
                      params={"boxes": json.dumps(boxes)} if boxes else None, headers=machine)


def event(conn, eid):
    return db.one(conn, "SELECT * FROM ai_inspection_event WHERE event_id=%s", (eid,))


def biz(fs):
    return fs.table(BIZ_APP, BIZ_TABLE)


def run(conn, ctx, store):
    return worker.run_jobs(conn, ctx, store)


# ── 事件去重 ──

def test_create_fills_point_info_from_mirror(client, conn, machine):
    ev = event(conn, new_event(client, machine))
    assert (ev["plot"], ev["point_name"], ev["point_key"]) == (PLOT_A, "1 栋垃圾房", "P0001")
    assert (ev["rule_code"], ev["rule_name"], ev["scene"]) == ("20260624001", "垃圾满溢", "环境类")
    assert (ev["status"], ev["alarm_count"], ev["channel"]) == ("open", 1, "feishu")


@pytest.mark.parametrize("scope", ["all", "site"])
def test_points_only_keeps_journal_without_business_table(client, conn, machine, ctx, store, monkeypatch, scope):
    if scope == "all":
        monkeypatch.setenv("AI_INSPECTION_CONFIG_SOURCE", "feishu_points_only")
    else:
        db.execute(conn, "UPDATE ai_inspection_site SET hub_records_only=1 WHERE plot=%s", (PLOT_A,))
    eid = new_event(client, machine)
    assert put_image(client, machine, eid).status_code == 200
    assert send(client, machine, eid, 2, "bump").status_code == 200
    assert send(client, machine, eid, 2, "bump").json()["duplicate"]
    assert send(client, machine, eid, 3, "close").status_code == 200
    records = db.query(conn, "SELECT seq, action FROM ai_inspection_event_record WHERE event_id=%s ORDER BY seq", (eid,))
    assert [(r["seq"], r["action"]) for r in records] == [(1, "create"), (2, "bump"), (3, "close")]
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_outbox WHERE kind='fs_sync'") == 0
    feishu_biz.sync_event(conn, ctx, store, {"event_id": eid, "payload_json": "{}"})
    assert feishu_biz.readback(conn, ctx, store) == {"sites": 0, "closed": 0}


def test_resending_same_request_changes_nothing(client, conn, machine):
    eid = new_event(client, machine)
    for _ in range(3):
        r = send(client, machine, eid, 2, "bump").json()
    assert r["alarm_count"] == 2 and r["duplicate"] is True
    assert send(client, machine, eid, 1, "create", point_record_id="recP1").json()["duplicate"] is True
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_event") == 1
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_outbox WHERE kind='fs_sync'") == 2


def test_bump_and_close(client, conn, machine, now):
    eid = new_event(client, machine)
    assert send(client, machine, eid, 2, "bump").json()["alarm_count"] == 2
    assert send(client, machine, eid, 3, "bump", count=5).json()["alarm_count"] == 5
    r = send(client, machine, eid, 4, "close").json()
    assert (r["status"], r["close_reason"]) == ("closed", "ai_recovered")
    assert event(conn, eid)["recovered_at"] == now.now()
    # 关了以后再来的累加：不改次数，告诉现场已经关了
    r = send(client, machine, eid, 5, "bump").json()
    assert (r["status"], r["alarm_count"], r["duplicate"]) == ("closed", 5, False)


def test_bump_for_unknown_event_is_409(client, machine):
    r = send(client, machine, str(uuid.uuid4()), 2, "bump")
    assert r.status_code == 409 and r.json()["code"] == "unknown_event"


def test_bad_input_is_422(client, machine):
    assert send(client, machine, "not-a-uuid", 1, "create").status_code == 422
    assert send(client, machine, str(uuid.uuid4()), 1, "delete").status_code == 422
    assert send(client, machine, str(uuid.uuid4()), 0, "create").status_code == 422
    assert send(client, machine, str(uuid.uuid4()), 1, "create", point_record_id="点位一").status_code == 422


def test_other_site_cannot_touch_event_or_point(client, conn, machine):
    eid = new_event(client, machine)
    r = client.post(API + "/admin/machines", headers=ADMIN,
                    json={"machine_id": "ytf-02", "plot": PLOT_B, "sub_plot": "逸天峰2地块"})
    other = {"Authorization": "Bearer " + r.json()["token"]}
    assert send(client, other, eid, 2, "bump").status_code == 403
    assert put_image(client, other, eid).status_code == 403
    assert client.get(API + "/events/%s/images/first" % eid, headers=other).status_code == 403
    r = client.post(API + "/events", headers=other, json={
        "event_id": str(uuid.uuid4()), "seq": 1, "action": "create", "point_record_id": "recP1"})
    assert r.status_code == 403 and r.json()["code"] == "not_your_point"
    assert client.get(API + "/events/open", headers=other).json() == {"events": []}


def test_open_events_for_reinstalled_machine(client, machine):
    a, b = new_event(client, machine), new_event(client, machine)
    send(client, machine, b, 2, "close")
    got = client.get(API + "/events/open", headers=machine).json()["events"]
    assert [e["event_id"] for e in got] == [a]
    assert got[0]["boxes"] == BOXES and got[0]["point_record_id"] == "recP1"


# ── 图片 ──

def test_image_is_shrunk_and_stored_once(client, conn, store, machine):
    eid = new_event(client, machine)
    data = jpeg(2560, 1440)
    r = put_image(client, machine, eid, data=data).json()
    assert (r["width"], r["height"], r["duplicate"]) == (1280, 720, False)
    assert put_image(client, machine, eid, data=data).json()["duplicate"] is True
    row = db.one(conn, "SELECT * FROM ai_inspection_event_image WHERE event_id=%s", (eid,))
    assert (store.root / row["rel_path"]).stat().st_size == row["size_bytes"]
    assert row["rel_path"].startswith("2026/11/10/") and json.loads(row["boxes_json"]) == BOXES
    assert row["expire_at"] is None                              # 未关闭的事件不参与清理
    assert not [p for p in store.root.rglob("*.tmp")]
    yesterday = dt.datetime(2020, 1, 1)
    db.update(conn, "ai_inspection_event", {"updated_at": yesterday}, "event_id=%s", (eid,))
    put_image(client, machine, eid, data=data)
    assert db.scalar(conn, "SELECT updated_at FROM ai_inspection_event WHERE event_id=%s", (eid,)) > yesterday


def test_first_image_cannot_be_replaced_but_latest_can(client, conn, machine):
    eid = new_event(client, machine)
    put_image(client, machine, eid, "first", jpeg(color=(1, 2, 3)))
    assert put_image(client, machine, eid, "first", jpeg(color=(200, 0, 0))).json()["duplicate"] is True
    put_image(client, machine, eid, "latest", jpeg(color=(1, 2, 3)))
    assert put_image(client, machine, eid, "latest", jpeg(color=(0, 200, 0))).json()["duplicate"] is False
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_event_image WHERE event_id=%s", (eid,)) == 2


def test_bad_image_rejected(client, machine):
    eid = new_event(client, machine)
    assert put_image(client, machine, eid, data=b"not an image").status_code == 422
    assert put_image(client, machine, eid, kind="other").status_code == 422
    assert put_image(client, machine, str(uuid.uuid4())).status_code == 409


def test_storage_full_pauses_images_but_not_events(client, conn, store, machine):
    store.cfg.quota_gb = 1e-6                                    # 约 1KB 的限额
    first = new_event(client, machine)
    assert put_image(client, machine, first).status_code == 200  # 这张让目录超限
    eid = new_event(client, machine)                             # 事件照常接收
    r = put_image(client, machine, eid)
    assert r.status_code == 507 and r.json()["code"] == "storage_full"
    assert event(conn, eid)["status"] == "open"


def test_disk_nearly_full_also_pauses_images(client, store, machine):
    store.disk_usage = lambda _p: type("U", (), {"used": 86, "total": 100})()
    assert put_image(client, machine, new_event(client, machine)).status_code == 507


def test_signed_link_serves_marked_image_and_rejects_tampering(client, store, machine):
    eid = new_event(client, machine)
    put_image(client, machine, eid)
    url = store.signed_url(eid, "first")
    path = url[url.index(API):]
    r = client.get(path)
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    raw = client.get(API + "/events/%s/images/first" % eid, headers=machine).content
    assert r.content != raw                                       # 外链是带框的
    assert client.get(path.replace("first.jpg", "latest.jpg")).status_code == 403
    assert client.get(path[:-1] + ("0" if path[-1] != "0" else "1")).status_code == 403
    expired = store.signed_url(eid, "first", ttl_sec=-10)
    assert client.get(expired[expired.index(API):]).status_code == 403


def test_closed_event_images_expire_after_90_days(client, conn, store, machine, now):
    eid = new_event(client, machine)
    put_image(client, machine, eid)
    send(client, machine, eid, 2, "close")
    row = db.one(conn, "SELECT * FROM ai_inspection_event_image WHERE event_id=%s", (eid,))
    assert row["expire_at"] == now.now() + dt.timedelta(days=90)
    now.tick(days=89)
    assert store.purge_expired(conn) == 0
    now.tick(days=2)
    assert store.purge_expired(conn) == 1
    row = db.one(conn, "SELECT * FROM ai_inspection_event_image WHERE event_id=%s", (eid,))
    assert row["state"] == "deleted" and not (store.root / row["rel_path"]).exists()


def test_quota_soft_line_removes_oldest_closed_first(client, conn, store, machine, now):
    ids = []
    for _ in range(4):
        eid = new_event(client, machine)
        put_image(client, machine, eid)
        ids.append(eid)
        now.tick(days=1)
    for eid in ids[:3]:
        send(client, machine, eid, 2, "close")
        now.tick(days=1)
    now.tick(days=6)                 # 第 1、2 个关闭超过 7 天，第 3 个刚好在保护期内，第 4 个没关
    size = db.scalar(conn, "SELECT size_bytes FROM ai_inspection_event_image LIMIT 1")
    store.cfg.quota_gb = size * 4 / (1024 ** 3)      # 4 张正好用满；软线 80%，目标 70% → 要删到剩 2 张
    result = store.enforce_quota(conn)
    assert result["removed"] == 2
    left = {r["event_id"] for r in db.query(conn, "SELECT event_id FROM ai_inspection_event_image WHERE state='ready'")}
    assert left == {ids[2], ids[3]}
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_outbox WHERE kind='ops_alert'") == 1


def test_orphan_files_are_removed_but_fresh_ones_kept(client, conn, store, machine):
    import os
    import time
    eid = new_event(client, machine)
    put_image(client, machine, eid)
    old = store.root / "2026/01/01/orphan.jpg"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"x")
    os.utime(old, (time.time() - 7200, time.time() - 7200))
    (store.root / "2026/01/01/fresh.tmp").write_bytes(b"x")
    assert store.purge_orphans(conn) == 1
    assert not old.exists() and (store.root / "2026/01/01/fresh.tmp").exists()
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_event_image WHERE state='ready'") == 1


# ── 飞书渠道：写业务表 ──

def test_record_waits_for_first_image_then_matches_site_program_fields(client, conn, ctx, store, machine):
    eid = new_event(client, machine)
    run(conn, ctx, store)
    assert biz(ctx.feishu) == {}                                  # 图还没到，先不建
    put_image(client, machine, eid)
    for job in db.query(conn, "SELECT id FROM ai_inspection_outbox"):
        db.update(conn, "ai_inspection_outbox", {"next_run_at": clock.now()}, "id=%s", (job["id"],))
    run(conn, ctx, store)
    (rid, rec), = biz(ctx.feishu).items()
    assert rec["__client_token"] == eid                           # 超时重发也只会有一条
    assert rec["巡检点位"] == "P0001" and rec["位置"] == "1 栋垃圾房" and rec["巡检规则"] == "20260624001"
    assert rec["状态"] == "首次报警" and rec["持续报警次数"] == 1 and rec["复核员判定结果"] == "AI跟踪中"
    assert rec["AI 判定结果"] == "违规" and rec["AI 识别结论"] == "垃圾桶满溢" and rec["巡检单位"] == "云中苑环境"
    assert rec["摄像头场景分类"] == "环境类" and len(rec["照片"]) == 1
    assert rec["责任人"] == [{"id": "ou_env"}]                    # 环境类取环境主管
    assert rec["地块主任"] == [{"id": "ou_director"}] and rec["职能负责人"] == [{"id": "ou_func"}]
    assert rec["推送群组"] == [{"id": "oc_groupA"}]
    assert event(conn, eid)["fs_record_id"] == rid
    assert ctx.feishu.count("create_record") == 1 and ctx.feishu.count("update_record") == 0


def test_record_created_without_photo_after_five_minutes(client, conn, ctx, store, machine, now):
    eid = new_event(client, machine)
    now.tick(minutes=6)
    run(conn, ctx, store)
    (rid, rec), = biz(ctx.feishu).items()
    assert "照片" not in rec
    put_image(client, machine, eid)                               # 图后到：补写进去
    now.tick(seconds=10)
    run(conn, ctx, store)
    assert len(biz(ctx.feishu)[rid]["照片"]) == 1


def test_bump_updates_count_status_and_photos(client, conn, ctx, store, machine, now):
    eid = new_event(client, machine)
    put_image(client, machine, eid)
    now.tick(seconds=10)
    run(conn, ctx, store)
    send(client, machine, eid, 2, "bump")
    put_image(client, machine, eid, "latest", jpeg(color=(9, 9, 9)))
    now.tick(seconds=10)
    run(conn, ctx, store)
    (rid, rec), = biz(ctx.feishu).items()
    assert rec["状态"] == "多次报警" and rec["持续报警次数"] == 2
    assert len(rec["照片"]) == 2 and rec["照片"][1] == {"file_token": "file0001"}   # 最新在前，首次在后
    assert ctx.feishu.count("create_record") == 1


def test_ai_recovery_writes_recovery_photo(client, conn, ctx, store, machine, now):
    eid = new_event(client, machine)
    put_image(client, machine, eid)
    now.tick(seconds=10)
    run(conn, ctx, store)
    send(client, machine, eid, 2, "close")
    put_image(client, machine, eid, "recovery", jpeg(color=(0, 0, 0)), boxes=None)
    now.tick(seconds=10)
    run(conn, ctx, store)
    rec = list(biz(ctx.feishu).values())[0]
    assert rec["状态"] == "AI判断正常" and rec["复核员判定结果"] == "AI判断恢复正常" and len(rec["恢复照片"]) == 1


def test_feishu_write_failure_retries_without_duplicate_record(client, conn, ctx, store, machine, now):
    eid = new_event(client, machine)
    put_image(client, machine, eid)
    now.tick(seconds=10)
    ctx.feishu.fail["create_record"] = RuntimeError("Read timed out")
    run(conn, ctx, store)
    job = db.one(conn, "SELECT * FROM ai_inspection_outbox WHERE dedup_key=%s", ("fs_sync:%s:1" % eid,))
    assert job["state"] == "pending" and job["attempts"] == 1 and "timed out" in job["last_error"]
    del ctx.feishu.fail["create_record"]
    now.tick(minutes=2)
    run(conn, ctx, store)
    assert len(biz(ctx.feishu)) == 1 and event(conn, eid)["fs_synced_seq"] == 1


def test_site_without_business_table_keeps_retrying_and_alerts_once(client, conn, ctx, store, synced, now):
    db.update(conn, "ai_inspection_site", {"channel": "feishu"}, "plot=%s AND sub_plot=%s", (PLOT_B, "逸天峰2地块"))
    r = client.post(API + "/admin/machines", headers=ADMIN,
                    json={"machine_id": "ytf-02", "plot": PLOT_B, "sub_plot": "逸天峰2地块"})
    other = {"Authorization": "Bearer " + r.json()["token"]}
    eid = new_event(client, other, point_record_id="recP3")      # 这个地块的模型配置表没填业务表
    put_image(client, other, eid)
    for _ in range(outbox.MAX_ATTEMPTS + 3):
        now.tick(minutes=31)
        run(conn, ctx, store)
    job = db.one(conn, "SELECT * FROM ai_inspection_outbox WHERE dedup_key=%s", ("fs_sync:%s:1" % eid,))
    assert job["state"] == "pending" and "没有配置飞书业务表" in job["last_error"]   # 不放弃，配好就能补上
    assert job["next_run_at"] - now.now() <= dt.timedelta(minutes=30)
    alerts = [s["text"] for s in ctx.feishu.sent if "text" in s]
    assert len(alerts) == 1 and "fs_sync" in alerts[0]
    ctx.feishu.main("models")["recModelB"].update({"业务表token": "bizB", "业务表id": "tblB"})
    ctx.feishu.touch("models")
    from app import sync
    sync.run_once(conn, ctx)
    now.tick(minutes=31)
    run(conn, ctx, store)
    assert len(ctx.feishu.table("bizB", "tblB")) == 1


def test_dead_jobs_can_be_requeued_by_ops(client, conn, ctx, store, now):
    outbox.ops_alert(conn, "k", "x")
    ctx.feishu.fail["send_text"] = RuntimeError("飞书挂了")
    for _ in range(outbox.MAX_ATTEMPTS):
        now.tick(minutes=31)
        run(conn, ctx, store)
    assert db.scalar(conn, "SELECT state FROM ai_inspection_outbox") == "dead"
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_outbox") == 1    # 告警发不出去不再套娃告警
    del ctx.feishu.fail["send_text"]
    assert client.post(API + "/admin/outbox/requeue-dead", headers=ADMIN).json()["requeued"] == 1
    run(conn, ctx, store)
    assert db.scalar(conn, "SELECT state FROM ai_inspection_outbox") == "done" and len(ctx.feishu.sent) == 1


def test_job_left_running_by_a_db_hiccup_is_retried(client, conn, ctx, store, machine, now):
    eid = new_event(client, machine)
    put_image(client, machine, eid)
    db.execute(conn, "UPDATE ai_inspection_outbox SET state='running' WHERE kind='fs_sync'")
    now.tick(seconds=10)
    run(conn, ctx, store)
    assert len(biz(ctx.feishu)) == 1


# ── 飞书渠道：读回判定结果 ──

def _tracked(client, conn, ctx, store, machine, now):
    eid = new_event(client, machine)
    put_image(client, machine, eid)
    now.tick(seconds=10)
    run(conn, ctx, store)
    now.tick(minutes=5)
    return eid, event(conn, eid)["fs_record_id"]


def test_readback_leaves_tracking_events_alone(client, conn, ctx, store, machine, now):
    eid, _ = _tracked(client, conn, ctx, store, machine, now)
    assert feishu_biz.readback(conn, ctx, store) == {"sites": 1, "closed": 0}
    assert event(conn, eid)["status"] == "open"
    assert ctx.feishu.count("batch_get") == 0                      # 都还在跟踪：一个地块只花 1 次调用


def test_review_change_closes_event_and_site_learns_via_config(client, conn, ctx, store, machine, now):
    v = client.get(API + "/config", headers=machine).json()["version"]
    eid, rid = _tracked(client, conn, ctx, store, machine, now)
    biz(ctx.feishu)[rid]["复核员判定结果"] = "工单"
    assert feishu_biz.readback(conn, ctx, store)["closed"] == 1
    ev = event(conn, eid)
    assert (ev["status"], ev["close_reason"], ev["is_misjudge"]) == ("closed", "feishu_review:工单", 0)
    body = client.get(API + "/config", params={"version": v}, headers=machine).json()
    assert body["changed"] is True
    assert [c["event_id"] for c in body["config"]["closed_events"]] == [eid]
    updates = ctx.feishu.count("update_record")
    send(client, machine, eid, 2, "bump")                          # 现场还没来得及知道，又报了一次
    run(conn, ctx, store)
    assert ctx.feishu.count("update_record") == updates            # 不去改人已经判过的记录
    assert biz(ctx.feishu)[rid]["复核员判定结果"] == "工单"


def test_review_normal_marks_misjudge_and_keeps_images_180_days(client, conn, ctx, store, machine, now):
    eid, rid = _tracked(client, conn, ctx, store, machine, now)
    biz(ctx.feishu)[rid]["复核员判定结果"] = "正常"
    feishu_biz.readback(conn, ctx, store)
    assert event(conn, eid)["is_misjudge"] == 1
    assert db.scalar(conn, "SELECT expire_at FROM ai_inspection_event_image WHERE event_id=%s",
                     (eid,)) == now.now() + dt.timedelta(days=180)


def test_deleted_record_closes_event(client, conn, ctx, store, machine, now):
    eid, rid = _tracked(client, conn, ctx, store, machine, now)
    del biz(ctx.feishu)[rid]
    feishu_biz.readback(conn, ctx, store)
    assert event(conn, eid)["close_reason"] == "feishu_record_removed"


def test_readback_failure_does_not_close_anything(client, conn, ctx, store, machine, now):
    eid, _ = _tracked(client, conn, ctx, store, machine, now)
    ctx.feishu.fail["search"] = RuntimeError("timeout")
    assert feishu_biz.readback(conn, ctx, store)["closed"] == 0
    assert event(conn, eid)["status"] == "open"


def test_ops_can_close_event_by_hand(client, conn, machine):
    eid = new_event(client, machine)
    r = client.post(API + "/admin/events/%s/close" % eid, json={"reason": "ops_closed"}, headers=ADMIN)
    assert r.json()["closed"] is True and event(conn, eid)["close_reason"] == "ops_closed"


# ── 点位取图状态 ──

def status(client, machine, *items):
    return client.post(API + "/points/status", headers=machine,
                       json={"items": [{"record_id": r, "status": s, "err_log": e} for r, s, e in items]}).json()


def test_status_change_is_written_back_in_one_batch(client, conn, ctx, machine):
    r = status(client, machine, ("recP1", "无效", "连续3次截图失败"), ("recP2", "无效", "超时"))
    assert r["changed"] == 2
    assert feishu_biz.writeback_points(conn, ctx) == 2
    assert ctx.feishu.count("batch_update") == 1
    p1 = ctx.feishu.main("points")["recP1"]
    assert p1["状态"] == "无效" and p1["报错日志"] == "连续3次截图失败" and p1["最后检测时间"] > 0
    assert feishu_biz.writeback_points(conn, ctx) == 0
    status(client, machine, ("recP1", "有效", ""))
    feishu_biz.writeback_points(conn, ctx)
    assert ctx.feishu.main("points")["recP1"]["状态"] == "有效"
    assert ctx.feishu.main("points")["recP1"]["报错日志"] == "连续3次截图失败"   # 保留上次故障原因


def test_unchanged_or_blank_status_writes_nothing(client, conn, ctx, machine):
    r = status(client, machine, ("recP1", "有效", ""), ("recP2", "有效", ""))    # recP2 在飞书里是空的
    assert r["changed"] == 0
    assert feishu_biz.writeback_points(conn, ctx) == 0 and ctx.feishu.count("batch_update") == 0


def test_status_for_other_sites_point_is_ignored(client, conn, machine):
    r = status(client, machine, ("recP3", "无效", "x"), ("recNope", "无效", "x"), ("recP1", "坏了", ""),
               ("点位一", "无效", "x"))
    assert r == {"ok": True, "changed": 0, "ignored": 4}
    assert db.scalar(conn, "SELECT status FROM ai_inspection_point WHERE record_id='recP3'") == "有效"


def test_status_is_hub_owned_once_reported(client, conn, ctx, synced, machine):
    from app import sync
    status(client, machine, ("recP1", "无效", "黑屏"))
    feishu_biz.writeback_points(conn, ctx)
    synced.main("points")["recP1"]["状态"] = "有效"                 # 有人在飞书里手动改回有效
    synced.touch("points")
    sync.run_once(conn, ctx)
    assert db.scalar(conn, "SELECT status FROM ai_inspection_point WHERE record_id='recP1'") == "无效"
    feishu_biz.writeback_points(conn, ctx)
    assert synced.main("points")["recP1"]["状态"] == "无效"          # 以现场上报为准，再写回去


def test_status_follows_feishu_until_a_machine_reports(conn, ctx, synced):
    from app import sync
    synced.main("points")["recP3"]["状态"] = "无效"                  # 这个地块还没切到中台，老程序自己写的
    synced.touch("points")
    sync.run_once(conn, ctx)
    row = db.one(conn, "SELECT status, writeback_pending FROM ai_inspection_point WHERE record_id='recP3'")
    assert row == {"status": "无效", "writeback_pending": 0}


# ── 心跳与版本发布表 ──

def beat(client, machine, **body):
    return client.post(API + "/heartbeat", json=dict({"version": "3.0.0"}, **body), headers=machine)


def test_heartbeat_writes_release_table_on_version_change_then_every_30_min(client, conn, ctx, machine, now):
    assert beat(client, machine).json()["config_version"]
    assert feishu_biz.writeback_releases(conn, ctx) == 1
    rel = ctx.feishu.main("releases")["recRelA"]
    assert rel["当前版本"] == "3.0.0" and rel["上报时间"] == clock.to_ms(now.now())
    now.tick(minutes=5)
    beat(client, machine)
    assert feishu_biz.writeback_releases(conn, ctx) == 0             # 没到 30 分钟，不写
    now.tick(minutes=26)
    beat(client, machine)
    assert feishu_biz.writeback_releases(conn, ctx) == 1
    beat(client, machine, version="3.0.1")
    assert feishu_biz.writeback_releases(conn, ctx) == 1             # 版本变了立刻写
    assert ctx.feishu.main("releases")["recRelA"]["当前版本"] == "3.0.1"
    assert ctx.feishu.main("releases")["recRelA"]["是否升级"] == "否"   # 运维的开关，中台不碰


def test_upgrade_result_is_written_back_and_clears_old_error(client, conn, ctx, machine):
    ctx.feishu.main("releases")["recRelA"]["报错日志"] = "上次失败的原因"
    beat(client, machine, upgrade={"record_id": "recRelA", "result": "成功 3.0.0", "err_log": ""})
    feishu_biz.writeback_releases(conn, ctx)
    rel = ctx.feishu.main("releases")["recRelA"]
    assert rel["升级结果"] == "成功 3.0.0" and rel["报错日志"] is None
    assert rel["是否升级"] == "否"                                   # 运维的开关，中台不碰


def test_machine_without_release_row_registers_itself(client, conn, ctx, synced):
    r = client.post(API + "/admin/machines", headers=ADMIN,
                    json={"machine_id": "ytf-02", "plot": PLOT_B, "sub_plot": "逸天峰2地块"})
    beat(client, {"Authorization": "Bearer " + r.json()["token"]})
    feishu_biz.writeback_releases(conn, ctx)
    new = [f for rid, f in ctx.feishu.main("releases").items() if rid != "recRelA"]
    assert len(new) == 1 and new[0]["标准地块"] == PLOT_B and new[0]["子地块"] == "逸天峰2地块"
    assert "是否升级" not in new[0]
    feishu_biz.writeback_releases(conn, ctx)
    assert len(ctx.feishu.main("releases")) == 2                     # 不会重复建行


def test_offline_machine_alerts_once_and_resets_on_heartbeat(client, conn, ctx, machine, now):
    beat(client, machine)
    now.tick(minutes=16)
    assert worker.check_offline(conn, ctx) == 1
    assert worker.check_offline(conn, ctx) == 0
    alert = db.one(conn, "SELECT payload_json FROM ai_inspection_outbox WHERE kind='ops_alert'")
    assert "gyh-01" in alert["payload_json"] and PLOT_A in alert["payload_json"]
    beat(client, machine)
    now.tick(minutes=16)
    assert worker.check_offline(conn, ctx) == 1


def test_ops_alert_goes_to_ops_chat_with_stable_uuid(conn, ctx, store, now):
    outbox.ops_alert(conn, "k1", "磁盘快满了")
    outbox.ops_alert(conn, "k1", "磁盘快满了")                       # 同一个 key 只排一次
    assert worker.run_jobs(conn, ctx, store) == 1
    first, = ctx.feishu.sent
    assert (first["chat"], first["text"]) == ("oc_ops", "【巡检中台】磁盘快满了")
    db.execute(conn, "UPDATE ai_inspection_outbox SET state='pending'")       # 发完没来得及记账，又发了一次
    worker.run_jobs(conn, ctx, store)
    assert ctx.feishu.sent[1]["uuid"] == first["uuid"] and len(first["uuid"]) == 32   # 同一个 uuid，飞书侧去重


def test_overview_reports_health(client, machine):
    beat(client, machine)
    o = client.get(API + "/admin/overview", headers=ADMIN).json()
    assert o["machines"] == {"total": 1, "online": 1, "config_stale": 0}
    assert o["images"]["accepting"] is True and len(o["sync"]) == 5


def test_log_cleanup_keeps_recent_rows(conn, ctx, now):
    for days in (40, 31, 5):
        db.insert(conn, "ai_inspection_call_log", {"target": "feishu", "action": "a",
                                                   "created_at": now.now() - dt.timedelta(days=days)})
    assert worker.purge_logs(conn, ctx, batch=1) == 2
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_call_log") == 1


# ── 审查后补的用例 ──

def test_changing_business_table_does_not_mass_close_old_events(client, conn, ctx, store, synced, machine, now):
    from app import sync
    eid, rid = _tracked(client, conn, ctx, store, machine, now)
    synced.main("models")["recModelA"].update({"业务表token": "bizNew", "业务表id": "tblNew"})
    synced.touch("models")
    sync.run_once(conn, ctx)
    assert feishu_biz.readback(conn, ctx, store)["closed"] == 0 and event(conn, eid)["status"] == "open"
    send(client, machine, eid, 2, "bump")
    now.tick(seconds=10)
    run(conn, ctx, store)
    assert biz(ctx.feishu)[rid]["持续报警次数"] == 2 and ctx.feishu.table("bizNew", "tblNew") == {}
    new = new_event(client, machine)                 # 新事件写到新表
    put_image(client, machine, new)
    now.tick(seconds=10)
    run(conn, ctx, store)
    assert len(ctx.feishu.table("bizNew", "tblNew")) == 1


def test_unreadable_record_is_not_treated_as_deleted(client, conn, ctx, store, machine, now):
    eid, rid = _tracked(client, conn, ctx, store, machine, now)
    del biz(ctx.feishu)[rid]
    ctx.feishu.forbidden.add(rid)                    # 读不到，但飞书没说它不存在
    assert feishu_biz.readback(conn, ctx, store)["closed"] == 0 and event(conn, eid)["status"] == "open"


def test_ai_recovery_does_not_overwrite_a_fresh_human_verdict(client, conn, ctx, store, machine, now):
    eid, rid = _tracked(client, conn, ctx, store, machine, now)
    biz(ctx.feishu)[rid]["复核员判定结果"] = "正常"    # 复核员刚判了误报，中台还没来得及读回
    send(client, machine, eid, 2, "close")
    now.tick(seconds=10)
    run(conn, ctx, store)
    rec = biz(ctx.feishu)[rid]
    assert rec["复核员判定结果"] == "正常" and rec["状态"] == "首次报警"
    assert event(conn, eid)["is_misjudge"] == 1


def test_event_closed_by_ops_before_record_exists_creates_no_record(client, conn, ctx, store, machine, now):
    eid = new_event(client, machine)
    client.post(API + "/admin/events/%s/close" % eid, json={}, headers=ADMIN)
    put_image(client, machine, eid)
    now.tick(minutes=6)
    run(conn, ctx, store)
    assert biz(ctx.feishu) == {}


def test_oversized_input_is_trimmed_not_stored_broken(client, conn, machine):
    boxes = [{"label": "垃" * 500, "box_2d": [1, 2, 3, 4], "junk": "x" * 5000}] * 300 + [{"box_2d": "bad"}]
    eid = new_event(client, machine, boxes=boxes, ai_reason="满" * 100000)
    assert send(client, machine, eid, 2, "bump", boxes=boxes, ai_reason="溢" * 100000).status_code == 200
    ev = event(conn, eid)
    stored = json.loads(ev["boxes_json"])
    assert len(stored) == 20 and stored[0] == {"label": "垃" * 32, "box_2d": [1.0, 2.0, 3.0, 4.0]}
    assert len(ev["ai_reason"]) == 2000
    assert len(client.get(API + "/events/open", headers=machine).json()["events"]) == 1


def test_wrong_site_clock_cannot_backdate_events(client, conn, store, machine, now):
    year_ago = clock.to_ms(now.now() - dt.timedelta(days=365))
    eid = new_event(client, machine, at=year_ago)
    put_image(client, machine, eid)
    send(client, machine, eid, 2, "close", at=year_ago)
    ev = event(conn, eid)
    assert ev["first_alarm_at"] == now.now() - dt.timedelta(days=3)    # 最多往前认 3 天（离线补推）
    assert ev["closed_at"] == now.now()                                # 关闭时间用中台的
    assert store.purge_expired(conn) == 0
    assert event(conn, new_event(client, machine, at=clock.to_ms(now.now()) + 86400000))["first_alarm_at"] \
        == now.now() + dt.timedelta(minutes=5)


def test_event_id_must_be_uuid_v4(client, machine):
    assert send(client, machine, "6ba7b810-9dad-11d1-80b4-00c04fd430c8", 1, "create").status_code == 422


def test_upgrade_result_only_goes_to_own_release_row(client, conn, ctx, synced, machine):
    synced.main("releases")["recOther"] = {"标准地块": PLOT_B, "升级结果": "别人的"}
    beat(client, machine, upgrade={"record_id": "recOther", "result": "成功 3.0.0"})
    feishu_biz.writeback_releases(conn, ctx)
    assert synced.main("releases")["recOther"]["升级结果"] == "别人的"
    assert synced.main("releases")["recRelA"]["升级结果"] == "成功 3.0.0"


def test_new_upgrade_result_during_writeback_is_not_lost(client, conn, ctx, machine):
    beat(client, machine, upgrade={"result": "失败", "err_log": "下载超时"})
    original = ctx.feishu.update_record

    def update_then_new_heartbeat(app, table, rid, fields):
        original(app, table, rid, fields)
        if "升级结果" in fields and fields["升级结果"] == "失败":
            beat(client, machine, upgrade={"result": "成功"})          # 回写的同时，现场报了新的结果
    ctx.feishu.update_record = update_then_new_heartbeat
    feishu_biz.writeback_releases(conn, ctx)
    assert db.scalar(conn, "SELECT upgrade_pending FROM ai_inspection_machine") == 1
    feishu_biz.writeback_releases(conn, ctx)
    assert ctx.feishu.main("releases")["recRelA"]["升级结果"] == "成功"


def test_status_reported_during_sync_is_not_overwritten(client, conn, ctx, synced, machine):
    from app import sync
    synced.main("points")["recP1"]["状态"] = "无效"                     # 飞书里被改了
    synced.touch("points")
    original = synced.search_records

    def search_then_report(app, table, **kw):
        rows = list(original(app, table, **kw))
        if table == ctx.cfg.feishu.table_points:
            status(client, machine, ("recP1", "有效", ""))               # 同步读完之后，现场报了「有效」
        return iter(rows)
    synced.search_records = search_then_report
    sync.run_once(conn, ctx)
    assert db.scalar(conn, "SELECT status FROM ai_inspection_point WHERE record_id='recP1'") == "有效"


def _stats(started, tick):
    return {"stats": {"started_at": started, "last_tick_at": tick}}


def _beat_for(client, machine, now, minutes, started, tick):
    """每 5 分钟一次心跳，持续 minutes 分钟（打点不变）"""
    for _ in range(minutes // 5):
        now.tick(minutes=5)
        beat(client, machine, **_stats(started, tick))


def test_stalled_inspection_alerts_once_and_resets_when_ticks_resume(client, conn, ctx, machine, now):
    """3.0.3 起心跳由后台线程发：卡死的机器照样有心跳，要看定时任务的打点有没有在走"""
    beat(client, machine, **_stats(1000, 5000))
    for _ in range(6):                                  # 30 分钟里心跳照常，打点不动
        now.tick(minutes=5)
        beat(client, machine, **_stats(1000, 5000))
    assert worker.check_stalled(conn, ctx) == 1
    assert worker.check_stalled(conn, ctx) == 0          # 同一次停滞只报一次
    alert = db.one(conn, "SELECT payload_json FROM ai_inspection_outbox WHERE kind='ops_alert'")
    assert "gyh-01" in alert["payload_json"] and "定时任务" in alert["payload_json"]
    beat(client, machine, **_stats(9000, 9500))          # 重启后又在走了
    now.tick(minutes=10)
    beat(client, machine, **_stats(9000, 9900))
    assert worker.check_stalled(conn, ctx) == 0


def test_ticking_machine_never_alerts(client, conn, ctx, machine, now):
    """时间戳比中台慢几个小时也不误报：只看值有没有变，不和中台时钟比"""
    t = clock.to_ms(now.now()) - 5 * 3600 * 1000
    for _ in range(12):
        beat(client, machine, **_stats(t - 60000, t))
        t += 300000
        now.tick(minutes=5)
    assert worker.check_stalled(conn, ctx) == 0


def test_first_round_gets_longer_grace(client, conn, ctx, machine, now):
    beat(client, machine, **_stats(1000, 0))             # 刚重启，第一轮还没跑完
    _beat_for(client, machine, now, 45, 1000, 0)
    assert worker.check_stalled(conn, ctx) == 0
    _beat_for(client, machine, now, 15, 1000, 0)
    assert worker.check_stalled(conn, ctx) == 1
    alert = db.one(conn, "SELECT payload_json FROM ai_inspection_outbox WHERE kind='ops_alert'")
    assert "第一轮" in alert["payload_json"]


def test_old_versions_and_offline_machines_are_not_stall_checked(client, conn, ctx, machine, now):
    beat(client, machine)                                # 3.0.2 及以前不报这两个时间
    now.tick(minutes=90)
    beat(client, machine)
    assert worker.check_stalled(conn, ctx) == 0
    beat(client, machine, **_stats(1000, 5000))
    now.tick(minutes=40)                                 # 心跳也停了：算离线，归离线检查管
    assert worker.check_stalled(conn, ctx) == 0


def test_resume_after_sleep_is_not_a_stall(client, conn, ctx, machine, now):
    """电脑休眠两小时后醒来：第一次心跳还带着旧打点，不能马上报卡住"""
    beat(client, machine, **_stats(1000, 5000))
    now.tick(hours=2)
    beat(client, machine, **_stats(1000, 5000))
    assert worker.check_stalled(conn, ctx) == 0
    _beat_for(client, machine, now, 30, 1000, 5000)      # 醒来后半小时还是没打点：这才是卡住
    assert worker.check_stalled(conn, ctx) == 1


def test_second_stall_after_recovery_alerts_again(client, conn, ctx, machine, now):
    beat(client, machine, **_stats(1000, 5000))
    _beat_for(client, machine, now, 30, 1000, 5000)
    assert worker.check_stalled(conn, ctx) == 1
    beat(client, machine, **_stats(1000, 9000))          # 恢复了
    _beat_for(client, machine, now, 30, 1000, 9000)      # 又卡住
    assert worker.check_stalled(conn, ctx) == 1
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_outbox WHERE kind='ops_alert'") == 2


def test_tick_sig_ignores_garbage():
    from app.api import tick_sig
    assert tick_sig({"started_at": 1000, "last_tick_at": 0}) == "1000:0"
    for bad in ({}, {"started_at": "x"}, {"started_at": 10 ** 60, "last_tick_at": 1},
                {"started_at": -5, "last_tick_at": 1}, {"started_at": 1, "last_tick_at": -1},
                {"started_at": float("inf"), "last_tick_at": 1}, {"started_at": float("nan")}):
        assert tick_sig(bad) == ""
