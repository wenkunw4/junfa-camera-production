"""把中台事件投影进看板现有的巡检记录和工单。

只处理 dash_hub_cutover 里登记过的地块。没登记的地块仍完全走飞书同步，
避免飞书渠道「中台写飞书、看板再同步飞书」被算成两条。

同一条飞书记录如果已经在 dash_record 里，就地更新那一行（工单关联不用改）；
中台才有的新事件写到单独的 hub 数据源，再把工单关联指过来。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
from typing import Any

from . import db
from .mapping import escalation_level

log = logging.getLogger(__name__)

HUB_TOKEN = "ai_inspection"


def should_deactivate_source(app_token: str, table_id: str, live_sources: set) -> bool:
    """模型配置里没有的飞书业务表要停用。中台投影用的源不在飞书上，不能停。"""
    if app_token == HUB_TOKEN:
        return False
    return (app_token, table_id) not in live_sources


def _table_exists(conn, name: str) -> bool:
    try:
        db.scalar(conn, f"SELECT 1 FROM {name} LIMIT 1")
        return True
    except Exception:  # noqa: BLE001 - 迁移还没跑，或这台库没有中台表
        return False


def sync_cutover_from_sites(conn) -> set[tuple[str, str]]:
    """把 ai_inspection_site 的派单渠道配置自动同步到 dash_hub_cutover，避免两边配置漂移。

    返回本次新增或渠道/site_id 发生变化的 (plot, sub_plot) 集合。
    """
    if not _table_exists(conn, "dash_hub_cutover") or not _table_exists(conn, "ai_inspection_site"):
        return set()
    points_only = os.environ.get("AI_INSPECTION_CONFIG_SOURCE") == "feishu_points_only"
    sites = db.query(conn, "SELECT plot, sub_plot, channel, hub_records_only FROM ai_inspection_site")
    if not sites:
        return set()
    dash_sites: dict[tuple[str, str], int] = {}
    if _table_exists(conn, "dash_site"):
        for row in db.query(conn, "SELECT id, std_site, COALESCE(sub_site, '') AS sub_site FROM dash_site ORDER BY id"):
            dash_sites.setdefault((row["std_site"], row["sub_site"]), int(row["id"]))
    existing = {
        (row["plot"], row["sub_plot"]): row
        for row in db.query(conn, "SELECT id, plot, sub_plot, site_id, channel FROM dash_hub_cutover")
    }
    now = dt.datetime.now().replace(microsecond=0)
    changed: set[tuple[str, str]] = set()
    for site in sites:
        plot, sub_plot = site["plot"], site["sub_plot"] or ""
        desired_channel = "tianwen" if site.get("channel") == "tianwen" else "feishu"
        matched_site_id = dash_sites.get((plot, sub_plot))
        cur = existing.get((plot, sub_plot))
        if cur is not None:
            new_site_id = matched_site_id if matched_site_id is not None else cur.get("site_id")
            if cur.get("channel") != desired_channel or cur.get("site_id") != new_site_id:
                db.execute(
                    conn,
                    "UPDATE dash_hub_cutover SET channel=%s, site_id=%s WHERE id=%s",
                    (desired_channel, new_site_id, cur["id"]),
                )
                changed.add((plot, sub_plot))
        elif points_only or desired_channel == "tianwen" or int(site.get("hub_records_only") or 0) == 1:
            try:
                db.execute(
                    conn,
                    "INSERT INTO dash_hub_cutover (plot, sub_plot, site_id, channel, cutover_at, created_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s)",
                    (plot, sub_plot, matched_site_id, desired_channel, now, now),
                )
            except Exception as exc:
                if not _duplicate_key(exc):
                    raise
                db.execute(
                    conn,
                    "UPDATE dash_hub_cutover SET channel=%s, site_id=COALESCE(%s, site_id) "
                    "WHERE plot=%s AND sub_plot=%s",
                    (desired_channel, matched_site_id, plot, sub_plot),
                )
            changed.add((plot, sub_plot))
    return changed


def mark_cutover(conn, plot: str, sub_plot: str, channel: str | None = None,
                 at: dt.datetime | None = None) -> dict:
    if channel is None:
        if _table_exists(conn, "ai_inspection_site"):
            site_channel = db.scalar(
                conn,
                "SELECT channel FROM ai_inspection_site WHERE plot=%s AND sub_plot=%s",
                (plot, sub_plot),
            )
            channel = "feishu" if site_channel is not None and site_channel != "tianwen" else "tianwen"
        else:
            channel = "tianwen"
    if channel not in ("feishu", "tianwen"):
        raise ValueError("channel 只能是 feishu 或 tianwen")
    if not _table_exists(conn, "dash_hub_cutover"):
        raise RuntimeError("还没有 dash_hub_cutover，先执行 python -m app.migrate")
    site = db.one(conn, "SELECT id FROM dash_site WHERE std_site=%s AND COALESCE(sub_site,'')=%s",
                  (plot, sub_plot))
    now = dt.datetime.now().replace(microsecond=0)
    at = at or now
    existing = db.one(conn, "SELECT id FROM dash_hub_cutover WHERE plot=%s AND sub_plot=%s", (plot, sub_plot))
    values = {"site_id": site["id"] if site else None, "channel": channel, "cutover_at": at}
    if existing:
        db.execute(conn, "UPDATE dash_hub_cutover SET site_id=%s, channel=%s, cutover_at=%s WHERE id=%s",
                   (values["site_id"], channel, at, existing["id"]))
    else:
        db.execute(conn, "INSERT INTO dash_hub_cutover (plot, sub_plot, site_id, channel, cutover_at, created_at) "
                         "VALUES (%s,%s,%s,%s,%s,%s)",
                   (plot, sub_plot, values["site_id"], channel, at, now))
    stats = refresh(conn)
    stats["site_id"] = values["site_id"]
    if site is None:
        log.warning("地块 %s/%s 在看板里还没有 dash_site，事件暂时对不上权限范围", plot, sub_plot)
    return stats


def skipped_source_ids(conn) -> set[int]:
    """已切换地块的巡检记录不再从飞书拉。天问渠道的工单表也不拉。"""
    if not _table_exists(conn, "dash_hub_cutover"):
        return set()
    rows = db.query(conn, """
        SELECT s.id
          FROM dash_source s
         WHERE s.is_active=1 AND s.table_kind='record'
           AND EXISTS (
             SELECT 1 FROM dash_source_site ss
             JOIN dash_site site ON site.id=ss.site_id
             JOIN dash_hub_cutover c ON c.plot=site.std_site AND c.sub_plot=COALESCE(site.sub_site,'')
            WHERE ss.source_id=s.id)
           AND NOT EXISTS (
             SELECT 1 FROM dash_source_site ss
             JOIN dash_site site ON site.id=ss.site_id
            WHERE ss.source_id=s.id
              AND NOT EXISTS (
                SELECT 1 FROM dash_hub_cutover c
                 WHERE c.plot=site.std_site AND c.sub_plot=COALESCE(site.sub_site,'')))
        UNION
        SELECT s.id
          FROM dash_source s
         WHERE s.is_active=1 AND s.table_kind='order'
           AND EXISTS (
             SELECT 1 FROM dash_source_site ss
             JOIN dash_site site ON site.id=ss.site_id
             JOIN dash_hub_cutover c ON c.plot=site.std_site AND c.sub_plot=COALESCE(site.sub_site,'')
              AND c.channel='tianwen'
            WHERE ss.source_id=s.id)
           AND NOT EXISTS (
             SELECT 1 FROM dash_source_site ss
             JOIN dash_site site ON site.id=ss.site_id
            WHERE ss.source_id=s.id
              AND NOT EXISTS (
                SELECT 1 FROM dash_hub_cutover c
                 WHERE c.plot=site.std_site AND c.sub_plot=COALESCE(site.sub_site,'')
                   AND c.channel='tianwen'))
    """)
    return {int(row["id"]) for row in rows}


def _source_id(conn, kind: str) -> int:
    row = db.one(conn, "SELECT id, is_active FROM dash_source WHERE app_token=%s AND table_id=%s", (HUB_TOKEN, kind))
    if row:
        if not row["is_active"]:
            db.execute(conn, "UPDATE dash_source SET is_active=1, last_error=NULL WHERE id=%s", (row["id"],))
        return int(row["id"])
    now = dt.datetime.now().replace(microsecond=0)
    db.execute(conn, "INSERT INTO dash_source (app_token, table_id, table_kind, base_name, is_active, "
                     "created_at, updated_at) VALUES (%s,%s,%s,%s,1,%s,%s)",
               (HUB_TOKEN, kind, kind, "巡检中台", now, now))
    return int(db.scalar(conn, "SELECT id FROM dash_source WHERE app_token=%s AND table_id=%s", (HUB_TOKEN, kind)))


def _status(event: dict) -> tuple[str, str, str, str, str]:
    """raw_status, std_status, review, std_review, is_misjudge"""
    count = int(event.get("alarm_count") or 1)
    raw = "多次报警" if count >= 2 else "首次报警"
    std = "repeat_alarm" if count >= 2 else "first_alarm"
    reason = event.get("close_reason") or ""
    if event.get("status") != "closed":
        return raw, std, "AI跟踪中", "none", ""
    if reason == "ai_recovered":
        return "AI判断正常", "auto_cleared", "AI判断恢复正常", "auto_cleared", ""
    if event.get("is_misjudge") or reason == "tianwen_void":
        return raw, std, "正常", "false_positive", "是"
    if reason == "tianwen_closed":
        return raw, std, "已处理", "resolved", ""
    if reason.startswith("feishu_review:"):
        review = reason.split(":", 1)[1] or "空"
        mapped = {"正常": "false_positive", "违规": "confirmed", "已处理": "resolved",
                  "工单": "escalated", "AI判断恢复正常": "auto_cleared"}.get(review, "unknown")
        mis = "是" if review == "正常" else ""
        return raw, std, review, mapped, mis
    return raw, std, reason or "已关闭", "unknown", "是" if event.get("is_misjudge") else ""


def _hash(values: dict) -> str:
    raw = json.dumps({k: str(values.get(k) or "") for k in sorted(values)}, ensure_ascii=False)
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def _write_record(conn, hub_source: int, site_id: int | None, record_id: str, event_id: str,
                  values: dict) -> int:
    """同一个事件只留一行。飞书记录号后到时，改原来那一行的 record_id，不另插一条。"""
    rows = db.query(conn, """
        SELECT id, source_id, record_id, content_hash FROM dash_record
         WHERE is_deleted=0 AND COALESCE(site_id,0)=COALESCE(%s,0)
           AND (record_id=%s OR record_id=%s OR auto_no=%s)
    """, (site_id, record_id, event_id[:40], event_id))

    def rank(row: dict) -> int:
        if row["record_id"] == record_id and int(row["source_id"]) != hub_source:
            return 0
        if row["record_id"] == record_id:
            return 1
        return 2

    primary = sorted(rows, key=rank)[0] if rows else None
    digest = _hash(values)
    if (primary and primary["record_id"] == record_id and primary.get("content_hash") == digest
            and len(rows) == 1):
        return int(primary["source_id"])
    cols = dict(values, content_hash=digest, synced_at=dt.datetime.now().replace(microsecond=0), is_deleted=0)
    if primary:
        if primary["record_id"] != record_id:
            cols["record_id"] = record_id
        assignments = ", ".join(f"{key}=%s" for key in cols)
        db.execute(conn, f"UPDATE dash_record SET {assignments} WHERE id=%s", [*cols.values(), primary["id"]])
        source_id = int(primary["source_id"])
        for row in rows:
            if row["id"] != primary["id"]:
                db.execute(conn, "UPDATE dash_record SET is_deleted=1 WHERE id=%s", (row["id"],))
        for old in {row["record_id"] for row in rows if row["record_id"] != record_id}:
            db.execute(conn, "UPDATE dash_order_record SET insp_rec_id=%s WHERE insp_rec_id=%s",
                       (record_id, old))
        return source_id
    cols.update(source_id=hub_source, record_id=record_id, site_id=site_id)
    try:
        _insert_row(conn, "dash_record", cols)
    except Exception as exc:
        if not _duplicate_key(exc):
            raise
    row = db.one(conn, "SELECT source_id FROM dash_record WHERE source_id=%s AND record_id=%s",
                 (hub_source, record_id))
    return int(row["source_id"]) if row else hub_source


def _insert_row(conn, table: str, cols: dict) -> None:
    names = ", ".join(cols)
    db.execute(conn, f"INSERT INTO {table} ({names}) VALUES ({', '.join(['%s'] * len(cols))})", list(cols.values()))


def _duplicate_key(exc: Exception) -> bool:
    if type(exc).__name__ != "IntegrityError":
        return False
    text = str(exc).lower()
    return "unique" in text or "duplicate" in text


def _project_events(conn, hub_source: int, since: dt.datetime | None,
                    full_sites: set[tuple[str, str]] | None = None) -> int:
    sql = """
        SELECT e.*, c.site_id
          FROM ai_inspection_event e
          JOIN dash_hub_cutover c ON c.plot=e.plot AND c.sub_plot=e.sub_plot
         WHERE c.site_id IS NOT NULL
    """
    args: list = []
    if since is not None:
        # 存图不改事件更新时间。图比事件晚到时，靠图片自己的创建时间再扫一次。
        cond = ("(e.updated_at >= %s OR EXISTS (SELECT 1 FROM ai_inspection_event_image i "
                "WHERE i.event_id=e.event_id AND i.state='ready' AND i.created_at >= %s))")
        args.extend((since, since))
        if full_sites:
            site_conds = " OR ".join("(e.plot=%s AND e.sub_plot=%s)" for _ in full_sites)
            sql += f" AND ({cond} OR {site_conds})"
            for plot, sub_plot in sorted(full_sites):
                args.extend((plot, sub_plot))
        else:
            sql += f" AND {cond}"
    events = db.query(conn, sql, args)
    if not events:
        return 0
    ids = [event["event_id"] for event in events]
    images: dict[str, list[str]] = {}
    for start in range(0, len(ids), 300):
        batch = ids[start:start + 300]
        marks = ",".join(["%s"] * len(batch))
        for row in db.query(conn, f"SELECT event_id, kind FROM ai_inspection_event_image "
                                  f"WHERE state='ready' AND event_id IN ({marks})", batch):
            images.setdefault(row["event_id"], []).append(row["kind"])
    n = 0
    for event in events:
        if event.get("audit_state") in ("pending", "blocked"):
            continue
        record_id = (event.get("fs_record_id") or event["event_id"])[:40]
        raw, std, review, std_review, mis = _status(event)
        scene = (event.get("scene") or "")[:32]
        kinds = images.get(event["event_id"]) or []
        ordered = [kind for kind in ("first", "latest", "recovery") if kind in kinds]
        tokens = [f"hub:{event['event_id']}:{kind}" for kind in ordered]
        source_id = _write_record(conn, hub_source, event["site_id"], record_id, event["event_id"], {
            "auto_no": event["event_id"],
            "unit_name": event.get("unit_name") or "",
            "point_code": event.get("point_key") or "",
            "rule_code": event.get("rule_code") or "",
            "location": (event.get("point_name") or "")[:255],
            "scene": scene,
            "std_scene": scene or "unknown",
            "ai_verdict": event.get("ai_status") or "",
            "std_ai_verdict": "violation" if event.get("ai_status") == "违规" else (
                "normal" if event.get("ai_status") == "正常" else "unknown"),
            "ai_conclusion": event.get("ai_reason") or "",
            "review_verdict": review,
            "std_review": std_review,
            "raw_status": raw,
            "std_status": std,
            "alarm_times": int(event.get("alarm_count") or 0),
            "escalation_lv": escalation_level(int(event.get("alarm_count") or 0)),
            "is_misjudge": mis,
            "photo_tokens": json.dumps(tokens, ensure_ascii=False) if tokens else None,
            "src_created_at": event.get("first_alarm_at"),
            "src_updated_at": event.get("closed_at") or event.get("updated_at") or event.get("first_alarm_at"),
        })
        if source_id:
            db.execute(conn, "UPDATE dash_order_record SET rec_source_id=%s WHERE insp_rec_id=%s AND "
                             "(rec_source_id IS NULL OR rec_source_id<>%s)", (source_id, record_id, source_id))
        n += 1
    return n


def _order_status(order: dict) -> tuple[str, str]:
    if order.get("is_closed") and order.get("state") != "cancelled":
        if order.get("tw_status") and "误" in str(order.get("tw_status")):
            return str(order.get("tw_status")), "rejected"
        return str(order.get("tw_status") or "已完成"), "done"
    if order.get("state") in ("cancelled",):
        return "已作废", "rejected"
    return str(order.get("tw_status") or order.get("state") or "待整改"), "open"


def _project_orders(conn, order_source: int, record_source: int, since: dt.datetime | None,
                    full_sites: set[tuple[str, str]] | None = None) -> int:
    sql = """
        SELECT o.*, e.fs_record_id, e.event_id, e.plot, e.sub_plot, e.scene, e.ai_reason, c.site_id, c.channel
          FROM ai_inspection_order o
          JOIN ai_inspection_event e ON e.event_id=o.event_id
          JOIN dash_hub_cutover c ON c.plot=e.plot AND c.sub_plot=e.sub_plot
         WHERE c.channel='tianwen' AND c.site_id IS NOT NULL AND o.state<>'cancelled'
    """
    args: list = []
    if since is not None:
        if full_sites:
            site_conds = " OR ".join("(e.plot=%s AND e.sub_plot=%s)" for _ in full_sites)
            sql += f" AND (o.updated_at >= %s OR {site_conds})"
            args.append(since)
            for plot, sub_plot in sorted(full_sites):
                args.extend((plot, sub_plot))
        else:
            sql += " AND o.updated_at >= %s"
            args.append(since)
    orders = db.query(conn, sql, args)
    n = 0
    for order in orders:
        record_id = order["event_id"][:40]
        insp_id = (order.get("fs_record_id") or order["event_id"])[:40]
        raw, std = _order_status(order)
        existing = db.one(conn, "SELECT id, content_hash FROM dash_order WHERE source_id=%s AND record_id=%s",
                          (order_source, record_id))
        values = {
            "site_id": order["site_id"], "order_no": (order.get("tw_order_id") or "")[:64],
            "raw_status": raw[:64], "std_status": std, "reason": (order.get("ai_reason") or "")[:128],
            "src_created_at": order.get("created_at"), "src_updated_at": order.get("updated_at"),
            "synced_at": dt.datetime.now().replace(microsecond=0), "is_deleted": 0,
            "content_hash": _hash({"raw": raw, "std": std, "no": order.get("tw_order_id") or ""}),
        }
        if existing and existing.get("content_hash") == values["content_hash"]:
            pass
        elif existing:
            assignments = ", ".join(f"{key}=%s" for key in values)
            db.execute(conn, f"UPDATE dash_order SET {assignments} WHERE id=%s", [*values.values(), existing["id"]])
        else:
            values.update(source_id=order_source, record_id=record_id)
            try:
                _insert_row(conn, "dash_order", values)
            except Exception as exc:
                if not _duplicate_key(exc):
                    raise
        link = db.one(conn, "SELECT source_id FROM dash_order_record WHERE source_id=%s AND order_rec_id=%s "
                            "AND insp_rec_id=%s", (order_source, record_id, insp_id))
        if link is None:
            insp = db.one(conn, "SELECT source_id FROM dash_record WHERE record_id=%s AND site_id=%s AND is_deleted=0 "
                                "ORDER BY source_id=%s DESC LIMIT 1", (insp_id, order["site_id"], record_source))
            try:
                db.execute(conn, "INSERT INTO dash_order_record (source_id, order_rec_id, insp_rec_id, rec_source_id) "
                                 "VALUES (%s,%s,%s,%s)",
                           (order_source, record_id, insp_id, (insp or {}).get("source_id") or record_source))
            except Exception as exc:
                if not _duplicate_key(exc):
                    raise
        n += 1
    return n


def _project_runtime(conn) -> None:
    """点位有效/无效和机器心跳用中台的，不跟飞书点位表的日同步抢。"""
    if not _table_exists(conn, "ai_inspection_point"):
        return
    now = dt.datetime.now().replace(microsecond=0)
    points = db.query(conn, """
        SELECT p.record_id, p.status, p.err_log
          FROM ai_inspection_point p
          JOIN dash_hub_cutover c ON c.plot=p.plot AND c.sub_plot=p.sub_plot
         WHERE p.is_deleted=0
    """)
    for point in points:
        active = 0 if point.get("status") == "无效" else 1
        err = (point.get("err_log") or "")[:500]
        db.execute(conn, """
            UPDATE dash_point
               SET is_active=%s, err_log=%s,
                   err_at=CASE WHEN %s=0 AND err_at IS NULL THEN %s ELSE err_at END
             WHERE record_id=%s
               AND (is_active<>%s OR COALESCE(err_log,'')<>COALESCE(%s,''))
        """, (active, err, active, now, point["record_id"], active, err))
    if not _table_exists(conn, "ai_inspection_machine"):
        return
    machines = db.query(conn, """
        SELECT c.site_id, m.cur_version, m.last_heartbeat_at
          FROM ai_inspection_machine m
          JOIN dash_hub_cutover c ON c.plot=m.plot AND c.sub_plot=m.sub_plot
         WHERE m.is_enabled=1 AND c.site_id IS NOT NULL AND m.last_heartbeat_at IS NOT NULL
    """)
    for machine in machines:
        db.execute(conn, "UPDATE dash_site SET cur_version=%s, reported_at=%s "
                         "WHERE id=%s AND (reported_at IS NULL OR reported_at<%s)",
                   (machine.get("cur_version") or "", machine["last_heartbeat_at"],
                    machine["site_id"], machine["last_heartbeat_at"]))


def _projection_since(conn) -> dt.datetime | None:
    """上次投影完成的时间。往前重叠 2 秒，避免卡在同一秒的更新被漏掉。"""
    db.execute(conn, "CREATE TABLE IF NOT EXISTS dash_hub_state (k VARCHAR(64) PRIMARY KEY, v VARCHAR(64))")
    row = db.one(conn, "SELECT v FROM dash_hub_state WHERE k='projected_at'")
    if not row or not row["v"]:
        return None
    try:
        return dt.datetime.fromisoformat(str(row["v"])) - dt.timedelta(seconds=2)
    except ValueError:
        return None


def _mark_projected(conn, started: dt.datetime) -> None:
    db.execute(conn, "INSERT INTO dash_hub_state (k, v) VALUES ('projected_at', %s) "
                     "ON DUPLICATE KEY UPDATE v=VALUES(v)", (started.isoformat(sep=" "),))


def _pending_sync_sites(conn) -> tuple[list[str], set[tuple[str, str]]]:
    """读取中台写透时标记的待补投影地块，避免清全局水位引发全库扫描。"""
    if not _table_exists(conn, "dash_hub_state") or not _table_exists(conn, "ai_inspection_site"):
        return [], set()
    rows = db.query(conn, "SELECT k FROM dash_hub_state WHERE k LIKE %s", ("cutover_sync:%",))
    if not rows:
        return [], set()
    keys = [row["k"] for row in rows]
    site_ids = []
    for k in keys:
        tail = k.split(":", 1)[1]
        if tail.isdigit():
            site_ids.append(int(tail))
    sites: set[tuple[str, str]] = set()
    if site_ids:
        marks = ",".join(["%s"] * len(site_ids))
        for row in db.query(conn, f"SELECT plot, sub_plot FROM ai_inspection_site WHERE id IN ({marks})", site_ids):
            sites.add((row["plot"], row["sub_plot"] or ""))
    return keys, sites


def _clear_pending_sync_keys(conn, keys: list[str]) -> None:
    if not keys:
        return
    marks = ",".join(["%s"] * len(keys))
    db.execute(conn, f"DELETE FROM dash_hub_state WHERE k IN ({marks})", keys)


def _acquire_project_lock(conn) -> bool:
    """看板接口有两个进程，各有一个投影线程。拿不到锁就让另一边做这一轮。"""
    try:
        got = db.scalar(conn, "SELECT GET_LOCK('dash_hub_project', 0)")
    except Exception:  # noqa: BLE001 - SQLite 没有这个函数，测试里直接做
        return True
    if got is None:
        return True
    return int(got) == 1


def _release_project_lock(conn) -> None:
    try:
        db.scalar(conn, "SELECT RELEASE_LOCK('dash_hub_project')")
    except Exception:  # noqa: BLE001
        pass


def refresh(conn) -> dict[str, Any]:
    """把已切换地块的中台数据投影进 dash_record / dash_order。

    没有切换地块时只查一次就返回。有切换时只拉水位之后有变化的事件，
    不在看板的读请求里调用。
    """
    if not _table_exists(conn, "dash_hub_cutover") or not _table_exists(conn, "ai_inspection_event"):
        return {"events": 0, "orders": 0}
    if not _acquire_project_lock(conn):
        return {"events": 0, "orders": 0, "skipped": "busy"}
    try:
        changed = sync_cutover_from_sites(conn)
        pending_keys, pending_sites = _pending_sync_sites(conn)
        backfill = changed | pending_sites
        if not db.scalar(conn, "SELECT COUNT(*) FROM dash_hub_cutover"):
            return {"events": 0, "orders": 0}
        started = dt.datetime.now().replace(microsecond=0)
        since = None if len(backfill) > 20 else _projection_since(conn)
        full_sites = None if since is None else (backfill or None)
        record_source = _source_id(conn, "record")
        order_source = _source_id(conn, "order")
        events = _project_events(conn, record_source, since, full_sites=full_sites)
        orders = _project_orders(conn, order_source, record_source, since, full_sites=full_sites)
        _project_runtime(conn)
        _mark_projected(conn, started)
        _clear_pending_sync_keys(conn, pending_keys)
        return {"events": events, "orders": orders}
    except Exception:  # noqa: BLE001 - 投影失败不能把看板接口一起打挂
        log.exception("投影中台事件失败")
        return {"events": 0, "orders": 0, "error": True}
    finally:
        _release_project_lock(conn)


def ops_snapshot(conn) -> dict[str, Any]:
    if not _table_exists(conn, "ai_inspection_machine"):
        return {"available": False}
    machines = db.query(conn, "SELECT machine_id, plot, sub_plot, is_enabled, cur_version, config_version, "
                               "config_stale, last_heartbeat_at, upgrade_result FROM ai_inspection_machine "
                               "ORDER BY plot, sub_plot")
    orders = db.query(conn, "SELECT state, COUNT(*) AS n FROM ai_inspection_order GROUP BY state") if _table_exists(
        conn, "ai_inspection_order") else []
    outbox = db.query(conn, "SELECT state, COUNT(*) AS n FROM ai_inspection_outbox GROUP BY state") if _table_exists(
        conn, "ai_inspection_outbox") else []
    sync = db.query(conn, "SELECT table_key, row_count, last_ok_at, consecutive_err FROM ai_inspection_sync_state"
                    ) if _table_exists(conn, "ai_inspection_sync_state") else []
    return {"available": True, "machines": machines, "orders": orders, "outbox": outbox, "sync": sync}
