"""Operations on existing hub dispatch configuration and pending orders."""
from fastapi import HTTPException

from . import clock, configpkg, db, events, inspection_tags, sync
from .channels import tianwen
from .cutover_sync import sync_dash_cutover


def list_sites(conn):
    return db.query(
            conn, "SELECT plot, sub_plot, channel, mirror_feishu, hub_records_only, is_enabled, biz_app_token, biz_table_id, "
                  "tw_owner_id, tw_room_id, tw_cust_id, config_gen FROM ai_inspection_site ORDER BY plot, sub_plot")


def list_rules(conn):
    return db.query(
            conn, "SELECT rule_code, scene, fs_status, tw_type_value, tw_type_path, order_threshold, sla_minutes, "
                  "tw_enabled FROM ai_inspection_rule WHERE is_deleted=0 AND rule_code<>%s ORDER BY rule_code",
            (inspection_tags.LEGACY_CODE,))


def update_site(conn, plot, sub_plot, values):
    row = configpkg.site_row(conn, plot, sub_plot)
    if row is None:
        raise HTTPException(404, "没有这个地块")
    if "channel" in values and values["channel"] not in ("feishu", "tianwen", "none"):
        raise HTTPException(422, "channel 只能是 feishu / tianwen / none")
    for k in ("mirror_feishu", "hub_records_only", "is_enabled"):
        if k in values:
            values[k] = 1 if values[k] else 0
    if values:
        now = clock.now()
        values["updated_at"] = now
        db.update(conn, "ai_inspection_site", values, "id=%s", (row["id"],))
        if values.get("channel") == "tianwen" and row["channel"] != "tianwen":
            events.mark_tianwen_cutover(conn, row["id"], now)
        sync_dash_cutover(conn, plot, sub_plot)
        sync.bump_site(conn, plot, sub_plot)
    requeued = tianwen.requeue_pending_config(conn, plot=plot)
    return {"ok": True, "requeued": requeued}


def update_rule(conn, rule_code, values):
    if "tw_enabled" in values:
        values["tw_enabled"] = 1 if values["tw_enabled"] else 0
    if not values or not db.update(conn, "ai_inspection_rule", values,
                                   "rule_code=%s AND is_deleted=0", (rule_code,)):
        if not db.one(conn, "SELECT id FROM ai_inspection_rule WHERE rule_code=%s AND is_deleted=0", (rule_code,)):
            raise HTTPException(404, "没有这条规则")
    return {"ok": True, "requeued": tianwen.requeue_pending_config(conn, rule_code=rule_code)}
