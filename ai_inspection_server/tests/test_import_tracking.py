"""存量「AI跟踪中」导入：不新建飞书记录，重复导入不产生第二条。"""
from __future__ import annotations

import json

from app import db
from app.import_tracking import import_records
from tests.conftest import PLOT_A, jpeg


def _record(point="P0001", review="AI跟踪中", record_id="recOpen1"):
    return {
        "record_id": record_id,
        "created_time": 1_700_000_000_000,
        "fields": {
            "复核员判定结果": review,
            "巡检点位": point,
            "持续报警次数": 4,
            "AI 识别结论": "垃圾桶满溢",
            "AI 判定结果": "违规",
            "位置": "1 栋垃圾房",
            "照片": [{"file_token": "tok", "name": "a__box_01020304.jpg"}],
        },
    }


def test_import_keeps_feishu_record_and_is_idempotent(conn, ctx, store, synced):
    fetched = []

    def fetch(token):
        fetched.append(token)
        return jpeg()

    stats = import_records(conn, ctx, store, PLOT_A, "", [_record(), _record(point="没有这点")], fetch)
    assert stats["imported"] == 1 and stats["unmatched"] == 1 and stats["images"] == 2
    row = db.one(conn, "SELECT * FROM ai_inspection_event WHERE fs_record_id='recOpen1'")
    assert row["status"] == "open" and row["alarm_count"] == 4 and row["fs_synced_seq"] == 1
    assert row["point_record_id"] == "recP1"
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_outbox") == 0
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_event_image WHERE event_id=%s",
                     (row["event_id"],)) == 2
    assert fetched == ["tok", "tok"]

    again = import_records(conn, ctx, store, PLOT_A, "", [_record()], fetch)
    assert again["skipped"] == 1 and again["imported"] == 0
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_event") == 1


def test_import_keeps_boxes_from_both_photos_and_does_not_open_tianwen(conn, ctx, store, synced):
    record = _record()
    record["fields"]["照片"] = [
        {"file_token": "new", "name": "b__box_05060708.jpg"},
        {"file_token": "old", "name": "a__box_01020304.jpg"},
    ]
    db.update(conn, "ai_inspection_site", {"channel": "tianwen"}, "plot=%s AND sub_plot=%s", (PLOT_A, ""))
    import_records(conn, ctx, store, PLOT_A, "", [record], lambda token: jpeg())
    row = db.one(conn, "SELECT boxes_json FROM ai_inspection_event WHERE fs_record_id='recOpen1'")
    boxes = json.loads(row["boxes_json"])
    assert {(b["box_2d"][0], b["box_2d"][1]) for b in boxes} == {(1, 2), (5, 6)}
    order = db.one(conn, "SELECT state, last_error FROM ai_inspection_order")
    assert order["state"] == "manual"
    assert "不自动补建" in order["last_error"]
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_outbox") == 0


def test_dry_run_writes_nothing(conn, ctx, store, synced):
    stats = import_records(conn, ctx, store, PLOT_A, "", [_record()], lambda token: jpeg(), dry_run=True)
    assert stats["imported"] == 1
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_event") == 0
