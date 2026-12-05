"""飞书渠道（过渡期）：把事件写进地块的飞书业务表，字段和现场程序 2.9 写的一致，
飞书现有的派单、升级、恢复通知自动化照旧工作。

关闭走读回：每隔几分钟看一眼「复核员判定结果」还是不是「AI跟踪中」，不是了就关闭事件。
"""
from __future__ import annotations

import datetime as dt
import json
import logging

from .. import cells, clock, configpkg, db, events, outbox
from ..config_source import event_mirror_enabled
from ..runtime import Ctx

log = logging.getLogger(__name__)

REVIEW_TRACKING = "AI跟踪中"
REVIEW_RECOVERED = "AI判断恢复正常"
REVIEW_FALSE_ALARM = "正常"
STATUS_FIRST, STATUS_MULTI, STATUS_NORMAL = "首次报警", "多次报警", "AI判断正常"
SCENE_ENV = "环境类"


class Wait(Exception):
    """条件还没到（比如图片还在路上），稍后再来，不算失败"""

    def __init__(self, message: str, delay_sec: int = 20):
        super().__init__(message)
        self.delay_sec = delay_sec


def owner_fields(conn, ctx: Ctx, ev: dict, site: dict) -> dict:
    """责任人写进巡检记录：花名册按环境/秩序取列，职能负责人取规则表，推送群取模型配置表"""
    roster = configpkg.roster_fields(conn, ctx, ev["plot"])
    env = ev["scene"] == SCENE_ENV
    rule = db.one(conn, "SELECT fields_json FROM ai_inspection_rule WHERE rule_code=%s AND is_deleted=0 "
                        "ORDER BY id LIMIT 1", (ev["rule_code"],))
    rule_fields = json.loads(rule["fields_json"]) if rule else {}
    wanted = {
        "责任人": roster.get("地块环境主管姓名 (人员 )" if env else "地块秩序主管"),
        "项目责任人": roster.get("项目环境负责人姓名 (人员 )" if env else "项目秩序负责人姓名 (人员 )"),
        "地块主任": roster.get("地块主任姓名 (人员 )"),
        "项目总": roster.get("项目总姓名 (人员 )"),
        "职能负责人": rule_fields.get("职能负责人"),
    }
    out = {name: cells.ids(cell) for name, cell in wanted.items() if cells.ids(cell)}
    group = cells.ids(json.loads(site["push_group_json"])) if site["push_group_json"] else []
    if group:
        out["推送群组"] = group
    return out


def _ensure_token(conn, ctx: Ctx, store, site: dict, img: dict) -> str:
    if img["fs_file_token"]:
        return img["fs_file_token"]
    marked = img["kind"] != "recovery"       # 恢复图给人看原图，报警图带框
    name = "%s_%s.jpg" % ("marked" if marked else "raw", img["event_id"][:8] + "_" + img["kind"])
    token = ctx.feishu.upload_bitable_file(site["biz_app_token"], name, store.read(img, marked=marked))
    db.update(conn, "ai_inspection_event_image", {"fs_file_token": token}, "id=%s AND sha256=%s",
              (img["id"], img["sha256"]))
    img["fs_file_token"] = token
    return token


def sync_event(conn, ctx: Ctx, store, job: dict) -> None:
    """把事件当前的样子写到飞书业务表。重做无害：建记录带 client_token，更新是覆盖写。"""
    if not event_mirror_enabled():
        return
    seq = int(outbox.payload(job).get("seq") or 0)
    ev = events.get(conn, job["event_id"])
    if ev is None:
        return
    force = bool(outbox.payload(job).get("force"))
    if ev["fs_synced_seq"] >= seq and not force:
        return
    site = configpkg.site_row(conn, ev["plot"], ev["sub_plot"]) or {}
    if not event_mirror_enabled(site):
        return
    recovered = ev["status"] == "closed" and ev["close_reason"] == events.REASON_AI_RECOVERED
    if not ev["fs_record_id"] and ev["status"] == "closed" and not recovered:
        return      # 记录还没建事件就被中台关了（运维关闭等）：不建，免得飞书里多一条没人管的「AI跟踪中」
    if ev["fs_record_id"]:
        app, table = ev["fs_app_token"], ev["fs_table_id"]      # 老事件认当初建记录的那张表
    else:
        app, table = site.get("biz_app_token"), site.get("biz_table_id")
    if not app or not table:
        raise RuntimeError("地块 %s%s 没有配置飞书业务表（模型配置表的业务表token/业务表id）"
                           % (ev["plot"], ev["sub_plot"]))
    site = dict(site, biz_app_token=app)                        # 附件要传到记录所在的那个 base
    imgs = store.ready(conn, ev["event_id"])
    if force and (not ev["fs_record_id"] or all(i["fs_file_token"] for i in imgs.values())):
        return      # 图片后到触发的补写：记录还没建（建的时候会带上），或者图都已经写进去了
    age = (clock.now() - ev["created_at"]).total_seconds()
    if not ev["fs_record_id"] and "first" not in imgs and age < ctx.cfg.tianwen.first_image_wait_sec:
        raise Wait("首次报警图还没到")
    photos = []
    for kind in ("latest", "first"):
        if kind in imgs:
            photos.append({"file_token": _ensure_token(conn, ctx, store, site, imgs[kind])})
    owners = owner_fields(conn, ctx, ev, site)
    count = int(ev["alarm_count"])
    synced_seq = ev["last_seq"]

    if not ev["fs_record_id"]:
        fields = {
            "巡检点位": ev["point_key"] or ev["point_name"], "巡检规则": ev["rule_code"],
            "AI 识别结论": ev["ai_reason"] or "", "AI 判定结果": ev["ai_status"] or "违规",
            "状态": STATUS_MULTI if count >= 2 else STATUS_FIRST, "报警时长": int(ev["duration_ms"] or 0),
            "位置": ev["point_name"], "持续报警次数": count, "复核员判定结果": REVIEW_TRACKING,
        }
        if photos:
            fields["照片"] = photos
        if ev["unit_name"]:
            fields["巡检单位"] = ev["unit_name"]
        if ev["scene"]:
            fields["摄像头场景分类"] = ev["scene"]
        fields.update(owners)
        rid = ctx.feishu.create_record(app, table, fields, client_token=ev["event_id"])
        # 先把 record_id 存下来再做别的：后面哪一步失败都只会重试更新，不会重建
        db.update(conn, "ai_inspection_event", {"fs_record_id": rid, "fs_app_token": app, "fs_table_id": table,
                                                "fs_synced_at": clock.now()}, "event_id=%s", (ev["event_id"],))
        ev["fs_record_id"] = rid
        need_update = recovered
    else:
        need_update = True

    if need_update:
        fields = {}
        if ev["status"] == "open":
            fields = {"持续报警次数": count, "状态": STATUS_MULTI if count >= 2 else STATUS_FIRST}
            fields.update(owners)
            if photos:
                fields["照片"] = photos
        elif recovered:
            # 写之前先看一眼：人可能刚在飞书里改了判定结果，这时不能用「AI判断恢复正常」盖掉
            found, absent = ctx.feishu.batch_get(app, table, [ev["fs_record_id"]])
            review = cells.field(found.get(ev["fs_record_id"]) or {}, "复核员判定结果")
            if ev["fs_record_id"] in found and review == REVIEW_TRACKING:
                fields = {"持续报警次数": count, "状态": STATUS_NORMAL, "复核员判定结果": REVIEW_RECOVERED}
                if photos:
                    fields["照片"] = photos
                if "recovery" in imgs:
                    fields["恢复照片"] = [{"file_token": _ensure_token(conn, ctx, store, site, imgs["recovery"])}]
            elif ev["fs_record_id"] in found:
                if review == REVIEW_FALSE_ALARM and not ev["is_misjudge"]:
                    events.close(conn, store, ev, ev["close_reason"], misjudge=True)   # 记成误报，图片多留
        # 其他原因关闭的（人在飞书里改了判定结果）：不再往这条记录写东西，免得把人的判定盖掉
        if fields:
            ctx.feishu.update_record(app, table, ev["fs_record_id"], fields)
    db.update(conn, "ai_inspection_event", {"fs_synced_seq": synced_seq, "fs_synced_at": clock.now()},
              "event_id=%s AND fs_synced_seq<%s", (ev["event_id"], synced_seq))


def readback(conn, ctx: Ctx, store) -> dict:
    """读回「复核员判定结果」。每个有未关闭事件的地块 1 次 search，只取这一列。"""
    if not event_mirror_enabled():
        return {"sites": 0, "closed": 0}
    guard = clock.now() - dt.timedelta(minutes=3)     # 刚建的事件先不查，省一次调用
    rows = db.query(conn, "SELECT * FROM ai_inspection_event WHERE status='open' AND fs_record_id<>'' "
                          "AND NOT EXISTS (SELECT 1 FROM ai_inspection_site s WHERE s.plot=ai_inspection_event.plot "
                          "AND s.sub_plot=ai_inspection_event.sub_plot AND s.hub_records_only=1) "
                          "AND created_at<%s ORDER BY plot, sub_plot", (guard,))
    by_site: dict = {}
    for ev in rows:
        if ev["fs_app_token"] and ev["fs_table_id"]:
            by_site.setdefault((ev["fs_app_token"], ev["fs_table_id"]), []).append(ev)
    closed = 0
    for (app, table), evs in by_site.items():
        plot, sub = evs[0]["plot"], evs[0]["sub_plot"]
        try:
            tracking = {r["record_id"] for r in ctx.feishu.search_records(app, table, body={
                "field_names": ["复核员判定结果"],
                "filter": {"conjunction": "and", "conditions": [
                    {"field_name": "复核员判定结果", "operator": "is", "value": [REVIEW_TRACKING]}]}})}
            gone = [ev for ev in evs if ev["fs_record_id"] not in tracking]
            if not gone:
                continue
            now_fields, absent = ctx.feishu.batch_get(app, table, [ev["fs_record_id"] for ev in gone])
        except Exception as e:  # noqa: BLE001 - 一个地块读不到不影响别的地块，下一轮再读
            log.warning("读回 %s%s 的判定结果失败：%s", plot, sub, e)
            continue
        for ev in gone:
            fields = now_fields.get(ev["fs_record_id"])
            if fields is None:
                if ev["fs_record_id"] not in absent:
                    continue                          # 读不到但也没确认删了（比如权限问题）：不动
                reason, misjudge = "feishu_record_removed", False
            else:
                review = cells.field(fields, "复核员判定结果")
                if review == REVIEW_TRACKING:
                    continue                          # 两次读取之间又被改回来了
                reason, misjudge = "feishu_review:%s" % (review or "空"), review == REVIEW_FALSE_ALARM
            if events.close(conn, store, ev, reason, misjudge):
                closed += 1
    return {"sites": len(by_site), "closed": closed}


def writeback_points(conn, ctx: Ctx) -> int:
    """点位取图状态有变化的，批量回写飞书点位表（一次最多 500 行）"""
    from ..config_source import LOCAL_POINT_PREFIX, database_owned
    if database_owned("points"):
        return 0
    rows = db.query(conn, "SELECT record_id, status, err_log, status_changed_at, last_ok_at, last_fail_at "
                          "FROM ai_inspection_point WHERE writeback_pending=1 AND is_deleted=0 "
                          "AND SUBSTR(record_id,1,%s)<>%s LIMIT 500", (len(LOCAL_POINT_PREFIX), LOCAL_POINT_PREFIX))
    if not rows:
        return 0
    payload = []
    for r in rows:
        checked = r["status_changed_at"] or r["last_ok_at"] or r["last_fail_at"] or clock.now()
        fields = {"状态": r["status"], "最后检测时间": clock.to_ms(checked)}
        if r["status"] == "无效":
            fields["报错日志"] = r["err_log"]     # 恢复有效时保留上一次的报错，方便回看
        payload.append({"record_id": r["record_id"], "fields": fields})
    ctx.feishu.batch_update(ctx.cfg.feishu.main_app_token, ctx.cfg.feishu.table_points, payload)
    for r in rows:
        # 带上状态条件：回写期间现场又报了新状态的，留给下一轮
        db.execute(conn, "UPDATE ai_inspection_point SET writeback_pending=0, fs_status=%s "
                         "WHERE record_id=%s AND status=%s", (r["status"], r["record_id"], r["status"]))
    return len(rows)


def writeback_releases(conn, ctx: Ctx) -> int:
    """心跳和版本回写版本发布表：版本变了立刻写，否则每台机器隔一段时间写一次；升级结果单独写"""
    from ..config_source import database_owned
    if database_owned("releases"):
        return 0
    cfg = ctx.cfg
    app, table = cfg.feishu.main_app_token, cfg.feishu.table_releases
    cutoff = clock.now() - dt.timedelta(minutes=cfg.api.release_writeback_min)
    done = 0
    for m in db.query(conn, "SELECT * FROM ai_inspection_machine WHERE is_enabled=1 AND last_heartbeat_at IS NOT NULL"):
        version_changed = bool(m["cur_version"]) and m["cur_version"] != m["rel_version"]
        beat_due = (m["rel_written_at"] is None or m["rel_written_at"] < cutoff) \
            and (m["rel_written_at"] is None or m["last_heartbeat_at"] > m["rel_written_at"])
        if not (version_changed or beat_due or m["upgrade_pending"]):
            continue
        try:
            row = db.one(conn, "SELECT record_id FROM ai_inspection_config_row WHERE table_key='releases' "
                               "AND plot=%s AND sub_plot=%s AND is_deleted=0 ORDER BY id LIMIT 1",
                         (m["plot"], m["sub_plot"]))
            beat = {"当前版本": m["cur_version"], "上报时间": clock.to_ms(m["last_heartbeat_at"])}
            if row is None:
                # 版本发布表里没有这个地块：机器自己登记一行。不写「是否升级」，那是运维的开关
                fields = dict(beat, 标准地块=m["plot"])
                if m["sub_plot"]:
                    fields["子地块"] = m["sub_plot"]
                rid = ctx.feishu.create_record(app, table, fields, client_token="")
                row = {"record_id": rid}
                db.insert(conn, "ai_inspection_config_row", {
                    "table_key": "releases", "record_id": rid, "plot": m["plot"], "sub_plot": m["sub_plot"],
                    "fields_enc": ctx.vault.seal(fields), "content_hash": "", "synced_at": clock.now()},
                    ignore=True)
            else:
                ctx.feishu.update_record(app, table, row["record_id"], beat)
            db.update(conn, "ai_inspection_machine", {"rel_version": m["cur_version"],
                                                      "rel_written_at": clock.now()}, "id=%s", (m["id"],))
            if m["upgrade_pending"]:
                # 只写本地块自己那一行，不认现场报上来的 record_id。
                # 成功时也写「报错日志」（清空），否则上次失败的原因还留在那一格
                ctx.feishu.update_record(app, table, row["record_id"], {
                    "升级结果": m["upgrade_result"], "报错日志": m["upgrade_err"] or None})
                # 带上内容条件：回写期间又来了新的升级结果，留给下一轮
                db.execute(conn, "UPDATE ai_inspection_machine SET upgrade_pending=0 WHERE id=%s "
                                 "AND upgrade_result=%s AND upgrade_err=%s",
                           (m["id"], m["upgrade_result"], m["upgrade_err"]))
            done += 1
        except Exception as e:  # noqa: BLE001 - 回写是给人看的，失败了下一轮再写
            log.warning("回写版本发布表失败 %s：%s", m["machine_id"], e)
    return done
