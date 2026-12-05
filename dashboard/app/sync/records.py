"""巡检记录与工单同步。

revision 未变化时跳过记录读取，定期完整核对绕过闸门。
巡检记录的更新时间不覆盖所有字段，因此 revision 变化即完整读取；
工单通常按创建/更新时间增量读取，差额异常时转全量。
完整分页后软删除缺失记录；数据、关联和同步水位由调用方原子提交。
"""
from __future__ import annotations

import datetime as dt
import json
import logging
from typing import Any

from .. import db
from ..feishu import Feishu, FeishuError, updated_after_filter
from ..mapping import (Mapper, as_dt, as_file_tokens, as_float, as_number, as_text,
                       content_hash, escalation_level, link_ids)

log = logging.getLogger(__name__)

REC_UPDATE_COLS = [
    "site_id", "auto_no", "unit_name", "point_code", "rule_code", "location",
    "scene", "std_scene", "ai_verdict", "std_ai_verdict", "ai_conclusion",
    "review_verdict", "std_review", "raw_status", "std_status", "alarm_times", "source_alarm_minutes",
    "escalation_lv", "is_misjudge", "misjudge_note", "photo_tokens",
    "src_created_at", "src_updated_at", "synced_at", "content_hash", "is_deleted",
]
ORD_UPDATE_COLS = [
    "site_id", "order_no", "raw_status", "std_status", "reason", "reason_detail",
    "is_misjudge", "misjudge_note", "has_order_feedback", "has_ai_feedback", "src_created_at", "src_updated_at",
    "synced_at", "content_hash", "is_deleted",
]


# ───────────────────── 行转换 ─────────────────────

def build_record_row(source_id: int, site_id: int | None, it: dict,
                     mapper: Mapper, now: dt.datetime) -> dict:
    f = it["fields"]
    alarm = as_number(f.get("持续报警次数"))
    scene_raw = as_text(f.get("摄像头场景分类"))
    ai_raw = as_text(f.get("AI 判定结果"))
    review_raw = as_text(f.get("复核员判定结果"))
    status_raw = as_text(f.get("状态"))
    row = {
        "source_id": source_id,
        "record_id": it["record_id"],
        "site_id": site_id,
        "auto_no": (as_text(f.get("记录编号")) or "")[:64] or None,
        "unit_name": (as_text(f.get("巡检单位")) or "")[:128] or None,
        "point_code": (as_text(f.get("巡检点位")) or "")[:64] or None,
        "rule_code": (as_text(f.get("巡检规则")) or "")[:64] or None,
        "location": (as_text(f.get("位置")) or "")[:255] or None,
        "scene": (scene_raw or "")[:32] or None,
        "std_scene": mapper.map("scene", scene_raw),
        "ai_verdict": (ai_raw or "")[:255] or None,
        "std_ai_verdict": mapper.map("ai_verdict", ai_raw),
        "ai_conclusion": as_text(f.get("AI 识别结论")),
        "review_verdict": (review_raw or "")[:64] or None,
        "std_review": mapper.map("review", review_raw, default="unknown"),
        "raw_status": (status_raw or "")[:64] or None,
        "std_status": mapper.map("status", status_raw),
        "alarm_times": alarm,
        "source_alarm_minutes": as_float(f.get("报警时长")),
        "escalation_lv": escalation_level(alarm),
        "is_misjudge": (as_text(f.get("是否属于AI误判")) or "")[:16] or None,
        "misjudge_note": as_text(f.get("AI误判说明")),
        "photo_tokens": as_file_tokens(f.get("照片")),
        "src_created_at": as_dt(f.get("创建时间")),
        "src_updated_at": as_dt(f.get("完成状态更新时间")),
        "synced_at": now,
        "is_deleted": 0,
    }
    row["content_hash"] = content_hash(row)
    return row


def feedback_flags(fields: dict) -> dict:
    progress = as_text(fields.get("AI误判反馈进度"))
    ai = {"已反馈": 1, "未反馈": 0}.get(progress)
    if ai is None and "AI误判反馈" in fields:
        ai = int(bool(as_text(fields["AI误判反馈"])))
    return {"has_order_feedback": int(bool(as_text(fields.get("工单反馈")))),
            "has_ai_feedback": ai}


def build_order_row(source_id: int, site_id: int | None, it: dict,
                    mapper: Mapper, now: dt.datetime) -> dict:
    f = it["fields"]
    status_raw = as_text(f.get("工单状态"))
    row = {
        "source_id": source_id,
        "record_id": it["record_id"],
        "site_id": site_id,
        "order_no": (as_text(f.get("工单编号")) or "")[:64] or None,
        "raw_status": (status_raw or "")[:64] or None,
        "std_status": mapper.map("order_status", status_raw),
        **feedback_flags(f),
        "reason": (as_text(f.get("问题原因")) or "")[:128] or None,
        "reason_detail": as_text(f.get("原因详情")),
        "is_misjudge": (as_text(f.get("是否属于AI误判")) or "")[:16] or None,
        "misjudge_note": as_text(f.get("AI误判说明")),
        "src_created_at": as_dt(f.get("创建时间")),
        "src_updated_at": as_dt(f.get("更新时间")),
        "synced_at": now,
        "is_deleted": 0,
    }
    row["content_hash"] = content_hash(row)
    return row


# ───────────────────── 单源同步 ─────────────────────

def _site_for_source(conn, source_id: int) -> int | None:
    r = db.one(conn, "SELECT site_id FROM dash_source_site "
                     "WHERE source_id=%s ORDER BY is_primary DESC LIMIT 1", (source_id,))
    return r["site_id"] if r else None


def _existing_hashes(conn, table: str, source_id: int) -> dict[str, str]:
    rows = db.query(conn, f"SELECT record_id, content_hash FROM {table} WHERE source_id=%s AND is_deleted=0",
                    (source_id,))
    return {r["record_id"]: r["content_hash"] for r in rows}


def _status_changes(conn, entity: str, source_id: int, table: str,
                    new_rows: list[dict], now: dt.datetime) -> int:
    """比对标准状态，写变更历史。源时间与发现时间分开记。"""
    if not new_rows:
        return 0
    old = {r["record_id"]: r["std_status"] for r in db.query(
        conn, f"SELECT record_id, std_status FROM {table} WHERE source_id=%s", (source_id,))}
    changes = []
    for r in new_rows:
        prev = old.get(r["record_id"])
        if prev is not None and prev != r["std_status"]:
            changes.append((entity, source_id, r["record_id"], prev, r["std_status"],
                            r.get("src_updated_at"), now))
    if changes:
        db.executemany(conn,
                       "INSERT INTO dash_status_history "
                       "(entity, source_id, record_id, from_status, to_status, src_time, found_at) "
                       "VALUES (%s,%s,%s,%s,%s,%s,%s)", changes)
    return len(changes)


def sync_one_source(conn, fs: Feishu, cfg, mapper: Mapper, src: dict,
                    revision: int, full: bool) -> dict:
    """同步一张业务表（巡检记录或工单）。返回本源统计。"""
    now = dt.datetime.now()
    kind = src["table_kind"]
    table = "dash_record" if kind == "record" else "dash_order"
    time_field = "创建时间"
    upd_field = "完成状态更新时间" if kind == "record" else "更新时间"
    site_id = _site_for_source(conn, src["id"])

    watermark = src["watermark"]
    # 巡检更新时间不能覆盖手工编辑；revision 有变化时完整核对该表。
    # 工单继续增量，周期性全量负责删除及不更新时间的关联变化。
    use_full = (full or watermark is None or src["last_revision"] < 0
                or revision < 0 or revision < src["last_revision"]
                or (kind == "record" and revision != src["last_revision"]))
    fetched: dict[str, dict] = {}

    if use_full:
        for it in fs.search_records(src["app_token"], src["table_id"],
                                    page_size=cfg.sync.page_size):
            fetched[it["record_id"]] = it
        mode = "full"
    else:
        since = watermark - dt.timedelta(hours=cfg.sync.overlap_hours)
        since_ms = int(since.timestamp() * 1000)
        for field in (time_field, upd_field):
            for it in fs.search_records(src["app_token"], src["table_id"],
                                        filter_body=updated_after_filter(field, since_ms),
                                        page_size=cfg.sync.page_size):
                fetched[it["record_id"]] = it
        mode = "incr"

        # 差额兜底：revision 涨了很多，但增量没拉回相应的行，说明有改动
        # 没被水位线覆盖（巡检记录的更新时间只监听复核员判定结果）
        rev_gap = revision - src["last_revision"]
        if ((rev_gap > 0 and not fetched) or
                (rev_gap >= cfg.sync.fallback_min_gap
                 and rev_gap > len(fetched) * cfg.sync.fallback_ratio)):
            log.info("  差额兜底：revision +%s 但只拉回 %s 行，转全量", rev_gap, len(fetched))
            fetched.clear()
            for it in fs.search_records(src["app_token"], src["table_id"],
                                        page_size=cfg.sync.page_size):
                fetched[it["record_id"]] = it
            mode = "incr→full"

    builder = build_record_row if kind == "record" else build_order_row
    rows = [builder(src["id"], site_id, it, mapper, now) for it in fetched.values()]

    # 跳过内容无变化的行
    known = _existing_hashes(conn, table, src["id"])
    changed = [r for r in rows if known.get(r["record_id"]) != r["content_hash"]]

    n_hist = _status_changes(conn, kind, src["id"], table, changed, now)
    # db.upsert 返回的是 affected_rows，MySQL 把 ON DUPLICATE KEY 的更新算 2 行，
    # 直接报出去会比实际写入行数大。统计口径用实际处理的行数。
    db.upsert(conn, table, changed,
              update_cols=REC_UPDATE_COLS if kind == "record" else ORD_UPDATE_COLS)
    n = len(changed)

    # 只有完整分页成功后才会到这里。缺失记录软删除；恢复的记录因 known
    # 不包含已删除行而必定重新写入。事务由 sync_all 持有。
    deleted = 0
    if mode != "incr":
        missing = sorted(set(known) - set(fetched))
        for start in range(0, len(missing), 500):
            ids = missing[start:start + 500]
            marks = ",".join(["%s"] * len(ids))
            deleted += db.execute(conn, f"UPDATE {table} SET is_deleted=1, synced_at=%s "
                                  f"WHERE source_id=%s AND record_id IN ({marks})",
                                  [now, src["id"], *ids])
            if kind == "order":
                db.execute(conn, "DELETE FROM dash_order_record WHERE source_id=%s "
                           f"AND order_rec_id IN ({marks})", [src["id"], *ids])

    # 工单 ↔ 巡检记录 关联：派生字段全靠它重算
    n_link = 0
    if kind == "order" and fetched:
        # 巡检记录在同一个 base 的另一个数据源下，source_id 与工单不同，
        # 必须显式带上，否则 join 不上（派生字段会全空）
        rec_src = db.one(conn, "SELECT id FROM dash_source WHERE app_token=%s "
                               "AND table_kind='record'", (src["app_token"],))
        rec_source_id = rec_src["id"] if rec_src else None
        # 替换本批工单的完整关联集合，包含取消全部关联的情况。
        ids = list(fetched)
        for start in range(0, len(ids), 500):
            batch = ids[start:start + 500]
            marks = ",".join(["%s"] * len(batch))
            db.execute(conn, "DELETE FROM dash_order_record WHERE source_id=%s "
                       f"AND order_rec_id IN ({marks})", [src["id"], *batch])
        links = []
        for rid, it in fetched.items():
            for insp in link_ids(it["fields"].get("违规记录")):
                links.append({"source_id": src["id"], "rec_source_id": rec_source_id,
                              "order_rec_id": rid, "insp_rec_id": insp})
        if links:
            n_link = db.upsert(conn, "dash_order_record", links,
                               update_cols=["rec_source_id", "insp_rec_id"])

    # 水位只前进不回退；首次同步没有源时间时使用当前时间
    times = [r["src_updated_at"] or r["src_created_at"] for r in rows]
    times = [t for t in times if t]
    new_watermark = max([t for t in [watermark, *times] if t] or [now])

    return {"mode": mode, "fetched": len(fetched), "changed": len(changed),
            "upserted": n, "deleted": deleted, "links": n_link, "history": n_hist,
            "watermark": new_watermark}


# ───────────────────── 全量调度 ─────────────────────

def sync_all(conn, fs: Feishu, cfg, mapper: Mapper, full: bool = False,
             only_token: str | None = None) -> dict:
    sources = db.query(conn, """
        SELECT * FROM dash_source
         WHERE is_active=1 AND table_kind IN ('record','order')
         ORDER BY app_token, table_kind
    """)
    if only_token:
        sources = [s for s in sources if s["app_token"] == only_token]
    from ..hub_records import HUB_TOKEN, skipped_source_ids
    sources = [s for s in sources if s.get("app_token") != HUB_TOKEN]
    on_hub = skipped_source_ids(conn)
    by_base: dict[str, list[dict]] = {}
    for s in sources:
        by_base.setdefault(s["app_token"], []).append(s)

    stats = {"src_total": len(sources), "src_skipped": 0, "src_ok": 0,
             "src_failed": 0, "rows_upsert": 0}
    detail: dict[str, Any] = {}

    for app_token, group in by_base.items():
        stayed = []
        for source in group:
            if source["id"] in on_hub:
                stats["src_skipped"] += 1
                detail[f"{app_token}:{source['table_kind']}"] = {"skipped": "hub_cutover"}
                log.info("  %s/%s 已切中台，停止飞书同步", app_token[:8], source["table_kind"])
                continue
            stayed.append(source)
        group = stayed
        if not group:
            continue
        # 闸门：一次调用拿到整个 base 所有表的 revision
        try:
            revs = fs.table_revisions(app_token)
        except Exception as e:                    # noqa: BLE001
            log.warning("base %s 读 revision 失败：%s", app_token, e)
            for s in group:
                stats["src_failed"] += 1
                _mark_error(conn, s["id"], f"revision: {e}")
            detail[app_token] = {"error": str(e)[:200]}
            continue

        todo = []
        for s in group:
            rev = revs.get(s["table_id"], -1)
            checked_at = dt.datetime.now()
            last_full = s.get("last_full_sync_at")
            force_full = (full or last_full is None or
                          checked_at - last_full >= dt.timedelta(
                              hours=cfg.sync.full_refresh_hours))
            if not force_full and rev >= 0 and rev == s["last_revision"]:
                db.execute(conn, "UPDATE dash_source SET last_checked_at=%s, "
                           "last_error=NULL, consecutive_err=0 WHERE id=%s",
                           (checked_at, s["id"]))
                stats["src_skipped"] += 1
                continue
            todo.append((s, rev, force_full))
        if not todo:
            continue

        for s, rev, force_full in todo:
            label = f"{app_token[:8]}/{s['table_kind']}"
            try:
                with db.transaction(conn):
                    r = sync_one_source(conn, fs, cfg, mapper, s, rev, force_full)
                    now = dt.datetime.now()
                    db.execute(conn, """
                        UPDATE dash_source SET last_revision=%s, watermark=%s,
                               last_sync_at=%s, last_checked_at=%s,
                               last_full_sync_at=COALESCE(%s,last_full_sync_at),
                               last_error=NULL, consecutive_err=0 WHERE id=%s
                    """, (rev, r["watermark"], now, now,
                          now if r["mode"] != "incr" else None, s["id"]))
                stats["src_ok"] += 1
                stats["rows_upsert"] += r["upserted"]
                detail[f"{app_token}:{s['table_kind']}"] = r
                if r["changed"]:
                    log.info("  %s %s 拉回 %s 变更 %s 写入 %s",
                             label, r["mode"], r["fetched"], r["changed"], r["upserted"])
            except FeishuError as e:
                stats["src_failed"] += 1
                _mark_error(conn, s["id"], str(e))
                log.warning("  %s 飞书错误：%s", label, e)
                detail[f"{app_token}:{s['table_kind']}"] = {"error": str(e)[:200]}
            except Exception as e:                # noqa: BLE001
                stats["src_failed"] += 1
                _mark_error(conn, s["id"], repr(e))
                log.exception("  %s 同步异常", label)
                detail[f"{app_token}:{s['table_kind']}"] = {"error": repr(e)[:200]}

    with db.transaction(conn):
        _backfill_site_ids(conn)
        _backfill_finished_at(conn)
    stats["detail"] = detail
    return stats


def _mark_error(conn, source_id: int, err: str) -> None:
    db.execute(conn, "UPDATE dash_source SET last_error=%s, "
                     "consecutive_err=consecutive_err+1 WHERE id=%s",
               (err[:512], source_id))


def _backfill_site_ids(conn) -> None:
    """共享表按记录内容归属：用巡检单位/位置匹配子地块名。

    匹配不上的保持主归属（dash_source_site.is_primary），不丢数据。
    """
    db.execute(conn, """
        UPDATE dash_record r
          JOIN dash_source_site ss ON ss.source_id = r.source_id AND ss.is_primary = 1
           SET r.site_id = ss.site_id
         WHERE r.site_id IS NULL
    """)
    # 共享表：单位名里出现子地块名的，改挂到那个子地块
    db.execute(conn, """
        UPDATE dash_record r
          JOIN dash_source_site ss ON ss.source_id = r.source_id
          JOIN dash_site s ON s.id = ss.site_id
           SET r.site_id = s.id
         WHERE r.unit_name IS NOT NULL
           AND s.sub_site <> '' AND LOCATE(s.sub_site, r.unit_name) > 0
           AND (SELECT COUNT(*) FROM dash_source_site x WHERE x.source_id = r.source_id) > 1
    """)
    # 工单跟着它关联的巡检记录走
    db.execute(conn, """
        UPDATE dash_order o
          JOIN dash_order_record orr
            ON orr.source_id = o.source_id AND orr.order_rec_id = o.record_id
          JOIN dash_record r
            ON r.source_id = orr.rec_source_id AND r.record_id = orr.insp_rec_id
           SET o.site_id = r.site_id
         WHERE r.site_id IS NOT NULL AND r.is_deleted=0 AND o.is_deleted=0
    """)
    db.execute(conn, """
        UPDATE dash_order o
          JOIN dash_source_site ss ON ss.source_id = o.source_id AND ss.is_primary = 1
           SET o.site_id = ss.site_id
         WHERE o.site_id IS NULL
    """)


def _backfill_finished_at(conn) -> None:
    """完成时间取状态历史里首次变为 done 的时刻。"""
    db.execute(conn, """
        UPDATE dash_order o
          JOIN (SELECT source_id, record_id, MIN(COALESCE(src_time, found_at)) AS t
                  FROM dash_status_history
                 WHERE entity='order' AND to_status='done'
                 GROUP BY source_id, record_id) h
            ON h.source_id = o.source_id AND h.record_id = o.record_id
           SET o.src_finished_at = h.t
         WHERE o.src_finished_at IS NULL
    """)


# ───────────────────── 对账 ─────────────────────

def reconcile(conn, fs: Feishu, cfg) -> dict:
    """每日总数对账：page_size=1 取 total，1 次调用/表。差异触发下轮全量。"""
    sources = db.query(conn, "SELECT * FROM dash_source WHERE is_active=1 "
                             "AND table_kind IN ('record','order')")
    from ..hub_records import HUB_TOKEN, skipped_source_ids
    skipped = skipped_source_ids(conn)
    sources = [s for s in sources if s["app_token"] != HUB_TOKEN and s["id"] not in skipped]
    stats = {"src_total": len(sources), "src_ok": 0, "src_failed": 0, "mismatch": 0}
    detail = {}
    for s in sources:
        table = "dash_record" if s["table_kind"] == "record" else "dash_order"
        try:
            remote = fs.count_records(s["app_token"], s["table_id"])
        except Exception as e:                    # noqa: BLE001
            stats["src_failed"] += 1
            detail[f"{s['app_token']}:{s['table_kind']}"] = {"error": str(e)[:150]}
            continue
        local = db.scalar(conn, f"SELECT COUNT(*) FROM {table} "
                                f"WHERE source_id=%s AND is_deleted=0", (s["id"],))
        stats["src_ok"] += 1
        if remote != local:
            stats["mismatch"] += 1
            # 下轮强制全量：把 revision 置回未知
            db.execute(conn, "UPDATE dash_source SET last_revision=-1 WHERE id=%s", (s["id"],))
            log.warning("对账不符 %s %s：飞书 %s / 本地 %s，下轮转全量",
                        s["app_token"][:8], s["table_kind"], remote, local)
            detail[f"{s['app_token']}:{s['table_kind']}"] = {"remote": remote, "local": local}
    stats["detail"] = detail
    return stats
