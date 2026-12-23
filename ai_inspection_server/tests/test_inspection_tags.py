"""多场景从飞书兼容、点位配置到单事件的端到端回归。"""
from __future__ import annotations

import json
import uuid

import pytest

from app import ai_audit, configpkg, db, events, inspection_tags, sync
from app.inspection_tags import LEGACY_CODE, ENVIRONMENT_CODE, LEGACY_CODES, FIRE, PARK, FLOOD
from conftest import API, PLOT_A
from test_events_feishu import new_event, send


@pytest.fixture
def multi(conn, ctx, synced):
    rules = synced.main("rules")
    rules["recRule2"].update({"场景":"违停车,环境卫生,火灾,淹水", "状态":"有效", "Prompts":"复合规则旧提示词"})
    rules["recRule3"] = {"规则编码":ENVIRONMENT_CODE, "场景":"公区环境卫生", "状态":"有效", "Prompts":"检查卫生\n## 输出格式\n示例"}
    rules["recRule4"] = {"规则编码":"repeat", "场景":"公区环境卫生", "状态":"有效"}
    rules["recRule5"] = {"规则编码":"repeat2", "场景":"公区环境卫生", "状态":"有效"}
    synced.main("points")["recP1"]["巡检规则"] = LEGACY_CODE
    for key in ["rules", "points"]:
        synced.touch(key)
    result = sync.run_once(conn, ctx)
    assert all(v.startswith("ok") or v == "skip" for v in result.values()), result
    return synced


def test_inherits_codes_but_explicit_empty_disables():
    f = inspection_tags.effective_codes
    assert f({"rule_code": LEGACY_CODE}) == list(LEGACY_CODES)
    assert f({"rule_code": ENVIRONMENT_CODE, "rule_codes_json":None}) == [ENVIRONMENT_CODE]
    assert f({"rule_code": LEGACY_CODE, "rule_codes_json":json.dumps([FIRE,FIRE,PARK])}) == [FIRE,PARK]
    assert f({"rule_code": LEGACY_CODE, "rule_codes_json":"[]"}) == []
    assert f({"rule_code": LEGACY_CODE, "rule_codes_json":"invalid"}) == []


def test_split_tag_uniqueness_and_sync_protection(conn, ctx, multi):
    table = "ai_inspection_rule"
    tags = [r["tag"] for r in db.query(conn, f"SELECT tag FROM {table} WHERE tag IS NOT NULL")]
    assert len(tags) == len(set(tags)) == 7
    assert set(tags) >= {"违停车","火灾","淹水","环境卫生","垃圾满溢"}
    assert inspection_tags.backfill(conn, ctx.vault) == 0
    version, package = configpkg.get(conn, ctx, PLOT_A, "")
    p = package["points"][0]
    assert p["rule_codes"] == list(LEGACY_CODES)
    assert p["rule_code"] == p["fields"]["巡检规则"] == PARK
    assert set(package["rules"]) == set(LEGACY_CODES)
    assert package["rules"][ENVIRONMENT_CODE]["fields"]["业务判定标准"] == "检查卫生"
    assert "复合规则旧提示词" not in str(package)
    db.update(conn, table, {"tag":"烟火识别"}, "rule_code=%s", (FIRE,))
    db.update(conn, "ai_inspection_point", {"rule_codes_json":json.dumps([FIRE])}, "record_id='recP1'")
    db.update(conn, "ai_inspection_point", {"rule_codes_json":"[]"}, "record_id='recP2'")
    multi.main("points")["recP1"]["摄像头名称"] = "新点位名"
    multi.main("rules")["recRule2"]["Prompts"] = "复合规则已变化"
    sync.run_once(conn,ctx,force=True)
    current, package = configpkg.get(conn, ctx, PLOT_A, "")
    assert current != version
    assert list(package["rules"]) == [FIRE]
    assert package["rules"][FIRE]["tag"] == "烟火识别"
    assert package["points"][0]["name"] == "新点位名"
    assert package["points"][1]["rule_codes"] == []
    assert package["points"][1]["fields"]["巡检规则"] == ""


def test_multi_scene_keeps_one_order_and_checks_all_matched_rules(client, machine, conn, multi):
    eid = new_event(client, machine, rule_code=FIRE, matched_rule_codes=[FIRE,FLOOD],
                    ai_reason="疑似明火、淹水", category="秩序")
    row = events.get(conn, eid)
    assert row["rule_name"] == "火灾、淹水"
    assert inspection_tags.decode_codes(row["matched_rule_codes_json"]) == [FIRE,FLOOD]
    assert db.scalar(conn, "SELECT state FROM ai_inspection_order WHERE event_id=%s", (eid,)) == "pending"
    criteria = ai_audit._rule_criteria_for_event(conn, row)
    assert "火灾" in criteria and "淹水" in criteria and "违停车" not in criteria
    for _ in range(2):
        result = send(client,machine,eid,2,"bump",rule_code=PARK,matched_rule_codes=[PARK,FIRE])
        assert result.status_code == 200, result.text
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_event") == 1
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_order") == 1
    row = events.get(conn, eid)
    assert row["alarm_count"] == 2
    assert row["rule_code"] == FIRE
    assert row["rule_name"] == "火灾、淹水、违停车"
    assert "违停车" in ai_audit.build_recovery_prompt(row, has_orig=False, has_crops=False, conn=conn)
    assert inspection_tags.decode_codes(row["matched_rule_codes_json"]) == [FIRE,FLOOD,PARK]


def test_cannot_report_unassigned_rule(client, machine, conn, multi):
    body = {"event_id":str(uuid.uuid4()), "seq":1, "action":"create", "point_record_id":"recP1",
            "rule_code":FIRE, "matched_rule_codes":[FIRE, "20260624001"]}
    result = client.post(API+"/events", json=body, headers=machine)
    assert result.status_code == 422
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_event") == 0


def test_only_authenticated_fleet_can_use_queued_tag_snapshot(client, machine, conn, multi):
    db.update(conn, "ai_inspection_point", {"rule_codes_json": json.dumps([PARK])}, "record_id=%s", ("recP1",))
    body = dict(event_id=str(uuid.uuid4()), seq=1, action="create", point_record_id="recP1",
                rule_code=FIRE, matched_rule_codes=[FIRE], analyzed_rule_codes=[FIRE, PARK])
    assert client.post(API+"/events", json=body, headers=machine).status_code == 422
    point = db.one(conn, "SELECT * FROM ai_inspection_point WHERE record_id=%s", ("recP1",))
    assert events._matched_rules(conn, point, body, FIRE, central_worker=True) == ([FIRE], "火灾")
    with pytest.raises(events.Rejected):
        events._matched_rules(conn, point, dict(body, analyzed_rule_codes=[PARK]), FIRE, central_worker=True)


def test_split_requires_active_hygiene_and_preserves_local_edits(conn, ctx, multi):
    table = "ai_inspection_rule"
    db.update(conn, table, {"fs_status": "无效"}, "rule_code=%s", (ENVIRONMENT_CODE,))
    with pytest.raises(RuntimeError, match=ENVIRONMENT_CODE):
        inspection_tags.backfill(conn, ctx.vault)
    db.update(conn, table, {"fs_status": "有效"}, "rule_code=%s", (ENVIRONMENT_CODE,))
    db.update(conn, table, {"tag": "疑似明火", "is_deleted": 1}, "rule_code=%s", (FIRE,))
    assert inspection_tags.backfill(conn, ctx.vault) == 1
    assert db.one(conn, "SELECT tag,is_deleted FROM ai_inspection_rule WHERE rule_code=%s", (FIRE,)) == {
        "tag":"疑似明火", "is_deleted":0}
    assert inspection_tags.backfill(conn, ctx.vault) == 0
