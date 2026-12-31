import io
import json

from PIL import Image, ImageDraw

from app import ai_audit, clock, db, events, inspection_tags, parking_fixtures as pf, rule_prompts
from tools.parking_rule import update
from test_ai_audit_intercept import _post_event, _setup_tianwen_site, FakeAuditClient

CODE = inspection_tags.ENVIRONMENT_CODE
BOX = [{"label": "垃圾", "box_2d": [180, 520, 220, 540]}]


def test_rule_edit_idempotent_and_reversible(conn, ctx, synced):
    fields = {"业务判定标准": "原有标准", "客户端输出要求": "输出要求"}
    db.update(conn, "ai_inspection_rule", {"fields_json": json.dumps(fields), "tag": "环境卫生",
              "rule_code": CODE}, "rule_code=%s", ("20260624001",))
    assert update(conn, ctx.vault)
    assert not update(conn, ctx.vault)
    def read():
        return json.loads(db.scalar(conn, "SELECT fields_json FROM ai_inspection_rule WHERE rule_code=%s", (CODE,)))
    assert read()["Prompts"] == pf.CRITERIA + "\n原有标准\n\n输出要求"
    assert "车位锁" in rule_prompts.audit_criteria_for_rule(read())
    ev = {"plot": "测试", "rule_code": CODE}
    assert pf.AUDIT in ai_audit.build_prompt(ev, [], 1, conn=conn)
    ev.update(rule_code="FIRE")
    assert pf.AUDIT not in ai_audit.build_prompt(ev, [], 1, conn=conn)
    ev["matched_rule_codes_json"] = json.dumps(["FIRE", CODE])
    assert pf.AUDIT in ai_audit.build_prompt(ev, [], 1, conn=conn)
    assert update(conn, ctx.vault, rollback=True)
    assert read()["Prompts"] == "原有标准\n\n输出要求"


def frame(trash=False):
    im = Image.new("RGB", (1000, 600), "gray")
    draw = ImageDraw.Draw(im)
    draw.rectangle((180, 312, 220, 324), fill="yellow")
    if trash:
        draw.rectangle((223, 312, 230, 320), fill="white")
    out = io.BytesIO()
    im.save(out, "JPEG", quality=90)
    return out.getvalue()


def test_reuse_only_unchanged_single_target_with_positive_feedback(client, machine, conn, ctx, store, now):
    _setup_tianwen_site(client)
    ai_audit.save_settings(conn, {"mode": "block", "dedup_cooldown_min": 30})
    ctx.auditor = FakeAuditClient([ai_audit.AuditResponse(
        '{"verdict":"确认","what_seen":"包装袋","reason":"黄色包装袋"}', 1500, 40, 1000)])

    def report():
        eid = _post_event(client, machine, rule_code=CODE, boxes=BOX, reason="左侧车位地面发现黄色废弃物。")
        first = store.get_row(conn, eid, "first")
        (store.root / first["rel_path"]).write_bytes(frame())
        return eid, first

    old, _ = report()
    ai_audit.run_block_step(conn, ctx, store)
    db.execute(conn, "UPDATE ai_inspection_order SET state='created',handling_status=2,ai_misjudge_note=%s "
                     "WHERE event_id=%s", ("AI误判，已到现场查看是业主安装的车位锁", old))
    now.tick(minutes=180)
    eid, first = report()
    ev = events.get(conn, eid)
    def match(boxes=BOX, **kwargs):
        return pf.feedback_match(conn, store, dict(ev, **kwargs), boxes, first)
    assert match()["event_id"] == old
    assert not match(BOX * 2)
    assert not match([dict(BOX[0], box_2d=[0, 0, 20, 20])])
    assert not match([dict(BOX[0], label="垃圾桶满溢")])
    assert not match(matched_rule_codes_json=json.dumps([CODE, "FIRE"]))
    assert not match(point_record_id="different")
    assert not match(ai_reason="车位有垃圾桶满溢")
    assert not match(ai_reason="车位旁有废弃的饮料瓶")
    assert not match([dict(BOX[0], box_2d=[1, 2, 3])])
    assert not pf._positive_note("误判，不是车位锁")
    assert not pf._positive_note("可能是地锁")
    path = store.root / first["rel_path"]
    path.write_bytes(frame(True))
    assert not match()
    path.write_bytes(frame())
    assert "dedup_blocked" in ai_audit.run_block_step(conn, ctx, store)
    assert events.get(conn, eid)["audit_state"] == events.AUDIT_BLOCKED
    assert not db.one(conn, "SELECT id FROM ai_inspection_order WHERE event_id=%s", (eid,))
    assert len(ctx.auditor.calls) == 1
    now.tick(minutes=7*24*60)
    assert not match()


def test_nearby_trash_after_model_saw_fixture_is_reviewed(client, machine, conn, ctx, store, now):
    _setup_tianwen_site(client)
    ai_audit.save_settings(conn, {"mode": "block", "dedup_cooldown_min": 30})
    ctx.auditor = FakeAuditClient()
    _post_event(client, machine, rule_code=CODE, boxes=BOX, reason="车位内黄色包装物")
    ai_audit.run_block_step(conn, ctx, store)
    now.tick(minutes=1)
    ctx.auditor.responses.append(ai_audit.AuditResponse(
        '{"verdict":"确认","what_seen":"纸杯","reason":"设施旁有明确丢弃的纸杯"}', 100, 20, 100))
    eid = _post_event(client, machine, rule_code=CODE, boxes=BOX, reason="车位锁旁散落纸杯")
    ai_audit.run_block_step(conn, ctx, store)
    assert len(ctx.auditor.calls) == 2
    assert events.get(conn, eid)["audit_state"] == events.AUDIT_PASSED
