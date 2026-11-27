"""自动接入：版本够、点位有、现场还在报，而且还没在中台里跑的，才发接入码。"""
from __future__ import annotations

import datetime as dt

from app import auto_enroll, clock, crypto, db


PLOT = "俊发城金盏苑"


def _site(conn, now, plot=PLOT, sub=None, token="biz-token", table="tblBiz"):
    sub = plot if sub is None else sub
    db.insert(conn, "ai_inspection_site", {
        "plot": plot, "sub_plot": sub, "biz_app_token": token, "biz_table_id": table,
        "created_at": now.now(), "updated_at": now.now(),
    })


def _point(conn, now, plot=PLOT, sub=None, record_type="截图", record_id="p1"):
    sub = plot if sub is None else sub
    db.insert(conn, "ai_inspection_point", {
        "record_id": record_id, "plot": plot, "sub_plot": sub, "record_type": record_type,
        "fields_enc": "x", "content_hash": "h", "is_deleted": 0, "synced_at": now.now(),
    })


def _release(ctx, now, **fields):
    row = {"标准地块": PLOT, "子地块": PLOT, "当前版本": "3.0.5", "是否升级": "否",
           "上报时间": clock.to_ms(now.now())}
    row.update(fields)
    ctx.feishu.main("releases")["recRel"] = row


def _machine(conn, now, machine_id, plot=PLOT, sub=None, heartbeat=None, enabled=1):
    sub = plot if sub is None else sub
    db.insert(conn, "ai_inspection_machine", {
        "machine_id": machine_id, "plot": plot, "sub_plot": sub,
        "token_hash": crypto.token_hash(machine_id), "is_enabled": enabled,
        "last_heartbeat_at": heartbeat, "created_at": now.now(),
    })


def _enrolled(ctx):
    return [d for d in auto_enroll.scan(conn_of(ctx), ctx) if d["action"] == "enroll"]


def conn_of(ctx):
    return ctx._conn


def test_fresh_site_gets_one_code_and_a_second_scan_waits(conn, ctx, now):
    ctx._conn = conn
    _site(conn, now)
    _point(conn, now)
    _release(ctx, now)
    done = _enrolled(ctx)
    assert [d["machine_id"] for d in done] == [PLOT + "-01"]
    assert ctx.feishu.main("releases")["recRel"]["中台接入码"]
    assert auto_enroll.run(conn, ctx) == ""
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_enroll WHERE used_at IS NULL") == 1
    alerts = db.query(conn, "SELECT payload_json FROM ai_inspection_outbox WHERE kind='ops_alert'")
    assert len(alerts) == 1 and PLOT in alerts[0]["payload_json"] and "中台接入码" not in alerts[0]["payload_json"]


def test_old_version_stale_report_and_empty_points_are_skipped(conn, ctx, now):
    ctx._conn = conn
    _site(conn, now)
    _point(conn, now)
    _release(ctx, now, **{"当前版本": "2.9.2"})
    assert auto_enroll.scan(conn, ctx)[0]["reason"].startswith("当前版本")
    _release(ctx, now, **{"上报时间": clock.to_ms(now.now() - dt.timedelta(hours=3))})
    assert "上报时间" in auto_enroll.scan(conn, ctx)[0]["reason"]
    db.execute(conn, "DELETE FROM ai_inspection_point")
    _release(ctx, now)
    assert "截图点位" in auto_enroll.scan(conn, ctx)[0]["reason"]


def test_video_only_points_do_not_count(conn, ctx, now):
    ctx._conn = conn
    _site(conn, now)
    _point(conn, now, record_type="录像")
    _release(ctx, now)
    assert "截图点位" in auto_enroll.scan(conn, ctx)[0]["reason"]


def test_live_hub_machine_and_merely_offline_hub_machine_are_left_alone(conn, ctx, now):
    ctx._conn = conn
    _site(conn, now)
    _point(conn, now)
    _machine(conn, now, "m-01", heartbeat=now.now() - dt.timedelta(minutes=5))
    _release(ctx, now)
    assert auto_enroll.scan(conn, ctx)[0]["reason"] == "中台心跳还在"

    db.execute(conn, "UPDATE ai_inspection_machine SET last_heartbeat_at=%s",
               (now.now() - dt.timedelta(minutes=30),))
    _release(ctx, now, **{"上报时间": clock.to_ms(now.now() - dt.timedelta(minutes=25))})
    decision = auto_enroll.scan(conn, ctx)[0]
    assert decision["action"] == "skip" and "仍是中台模式" in decision["reason"]


def test_reinstall_that_fell_back_to_feishu_reuses_the_machine_id(conn, ctx, now):
    ctx._conn = conn
    _site(conn, now)
    _point(conn, now)
    _machine(conn, now, "蔷薇-01", heartbeat=now.now() - dt.timedelta(hours=14))
    _release(ctx, now)
    done = _enrolled(ctx)
    assert done[0]["machine_id"] == "蔷薇-01"
    assert ctx.feishu.main("releases")["recRel"]["中台接入码"]


def test_pending_upgrade_and_permanent_client_error_are_skipped(conn, ctx, now):
    ctx._conn = conn
    _site(conn, now)
    _point(conn, now)
    sha = "ab" * 32
    _release(ctx, now, **{"是否升级": "是", "目标版本": "3.0.6", "安装包URL": "https://example.com/a.exe",
                          "SHA256": sha})
    assert "正在升到" in auto_enroll.scan(conn, ctx)[0]["reason"]
    _release(ctx, now, **{"报错日志": "config.yaml 里已经有 hub 段，请人工检查"})
    assert "已经有 hub 段" in auto_enroll.scan(conn, ctx)[0]["reason"]


def test_failed_target_upgrade_does_not_block_enroll(conn, ctx, now):
    ctx._conn = conn
    _site(conn, now)
    _point(conn, now)
    _release(ctx, now, **{
        "是否升级": "是", "目标版本": "3.0.6", "安装包URL": "https://example.com/a.exe",
        "SHA256": "cd" * 32, "升级结果": "2026-11-17 3.0.6 失败",
    })
    assert auto_enroll.scan(conn, ctx)[0]["action"] == "enroll"


def test_machine_id_owned_by_another_plot_is_not_forced(conn, ctx, now):
    ctx._conn = conn
    _site(conn, now)
    _point(conn, now)
    _machine(conn, now, PLOT + "-01", plot="别的地块", sub="别的地块")
    _release(ctx, now)
    decision = auto_enroll.scan(conn, ctx)[0]
    assert decision["action"] == "skip" and "已经属于" in decision["reason"]
    assert ctx.feishu.main("releases")["recRel"].get("中台接入码") in (None, "")


def test_feishu_write_failure_expires_the_code_so_the_next_round_can_retry(conn, ctx, now):
    ctx._conn = conn
    _site(conn, now)
    _point(conn, now)
    _release(ctx, now)
    ctx.feishu.fail["update_record"] = RuntimeError("飞书超时")
    decision = auto_enroll.scan(conn, ctx)[0]
    assert decision["action"] == "skip" and "写入接入码失败" in decision["reason"]
    assert db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_enroll WHERE used_at IS NULL AND expire_at>%s",
                     (now.now(),)) == 0
    ctx.feishu.fail.pop("update_record")
    assert auto_enroll.run(conn, ctx).startswith(PLOT)
