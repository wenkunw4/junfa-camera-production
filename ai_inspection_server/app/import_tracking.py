"""把飞书业务表里仍是「AI跟踪中」的记录登记进中台事件库。

切换一台机器之前先跑这个：现场程序 v3.0 起来后会把这些事件接着跟，
不会当成新问题再派一次。已经在飞书里的记录不会再建一条，也不会建天问单。
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from typing import Callable

from . import cells, clock, configpkg, db

log = logging.getLogger(__name__)

REVIEW_TRACKING = "AI跟踪中"
_NAME_RE = re.compile(r"__box_([0-9a-z]+)")


def boxes_from_name(name: str) -> list:
    """和现场程序同一套文件名坐标。解析不了就当这条记录没有位置。"""
    matched = _NAME_RE.search(name or "")
    if not matched or len(matched.group(1)) % 8:
        return []
    raw = matched.group(1)
    out = []
    for i in range(0, len(raw), 8):
        try:
            x1, y1, x2, y2 = (int(raw[i + k:i + k + 2], 36) for k in (0, 2, 4, 6))
        except ValueError:
            return []
        if x2 > x1 and y2 > y1 and max(x2, y2) <= 1000:
            out.append({"label": "", "box_2d": [x1, y1, x2, y2]})
    return out


def attachments(cell) -> list:
    if isinstance(cell, dict) and "value" in cell:
        cell = cell["value"]
    if not isinstance(cell, list):
        return []
    return [item for item in cell if isinstance(item, dict) and item.get("file_token")]


def _point(conn, plot: str, sub_plot: str, point_key: str) -> dict:
    if not point_key:
        return {}
    return db.one(conn, "SELECT record_id, name, auto_no, rule_code, scene FROM ai_inspection_point "
                        "WHERE plot=%s AND sub_plot=%s AND is_deleted=0 AND (auto_no=%s OR name=%s) "
                        "ORDER BY id LIMIT 1", (plot, sub_plot, point_key, point_key)) or {}


def import_records(conn, ctx, store, plot: str, sub_plot: str, records: list, fetch_file: Callable[[str], bytes],
                   *, dry_run: bool = False) -> dict:
    """records 是飞书 search 的原始行。同一条飞书记录重复导入不会建第二次。"""
    site = configpkg.ensure_site(conn, plot, sub_plot)
    stats = {"seen": 0, "imported": 0, "updated": 0, "skipped": 0, "images": 0, "unmatched": 0}
    for record in records:
        fields = record.get("fields") or {}
        if cells.field(fields, "复核员判定结果") != REVIEW_TRACKING:
            continue
        point_key = cells.field(fields, "巡检点位")
        point = _point(conn, plot, sub_plot, point_key)
        if not point:
            stats["unmatched"] += 1
            continue
        stats["seen"] += 1
        fs_id = str(record.get("record_id") or "")
        existing = db.one(conn, "SELECT * FROM ai_inspection_event WHERE plot=%s AND sub_plot=%s "
                                "AND fs_record_id=%s", (plot, sub_plot, fs_id)) if fs_id else None
        if existing:
            if dry_run or not _refresh_imported(conn, store, existing, fields, fetch_file):
                stats["skipped"] += 1
            else:
                stats["updated"] += 1
            continue
        if dry_run:
            stats["imported"] += 1
            continue
        event_id = str(uuid.uuid4())
        now = clock.now()
        try:
            created = clock.from_ms(record.get("created_time")) if record.get("created_time") else now
        except (TypeError, ValueError, OSError, OverflowError):
            created = now
        count = 1
        try:
            count = max(1, int(float(cells.field(fields, "持续报警次数") or 1)))
        except ValueError:
            count = 1
        photos = attachments(fields.get("照片"))
        # 第 1 张是最近一次，第 2 张是首次。位置是两张的框合在一起，不能只留其中一张。
        boxes = []
        for photo in photos[:2]:
            for box in boxes_from_name(str(photo.get("name") or "")):
                if box not in boxes:
                    boxes.append(box)
        db.insert(conn, "ai_inspection_event", {
            "event_id": event_id, "plot": plot, "sub_plot": sub_plot, "machine_id": "import",
            "point_record_id": point.get("record_id") or "",
            "point_key": str(point.get("auto_no") or point.get("name") or point_key)[:64],
            "point_name": str(point.get("name") or cells.field(fields, "位置"))[:255],
            "unit_name": cells.field(fields, "巡检单位")[:128],
            "rule_code": (cells.field(fields, "巡检规则") or point.get("rule_code") or "")[:64],
            "rule_name": "", "scene": (cells.field(fields, "摄像头场景分类") or point.get("scene") or "")[:64],
            "channel": site["channel"], "status": "open", "alarm_count": count, "last_seq": 1,
            "ai_status": cells.field(fields, "AI 判定结果") or "违规",
            "ai_reason": cells.field(fields, "AI 识别结论"),
            "boxes_json": json.dumps(boxes, ensure_ascii=False) if boxes else None,
            "duration_ms": 0, "first_alarm_at": created, "last_alarm_at": created,
            "fs_record_id": fs_id, "fs_app_token": site.get("biz_app_token") or "",
            "fs_table_id": site.get("biz_table_id") or "", "fs_synced_seq": 1,
            "created_at": now, "updated_at": now,
        })
        if site.get("channel") == "tianwen":
            # 这些事件在飞书里已经跟踪过。没有这行的话，下一次累加会按阈值再去天问建一张单。
            db.insert(conn, "ai_inspection_order", {
                "event_id": event_id, "channel": "tianwen", "state": "manual",
                "last_error": "切换前已在跟踪，不自动补建天问单",
                "created_at": now, "updated_at": now,
            })
        saved = db.one(conn, "SELECT * FROM ai_inspection_event WHERE event_id=%s", (event_id,))
        kinds = []
        if len(photos) == 1:
            kinds = [("first", photos[0]), ("latest", photos[0])]
        elif len(photos) >= 2:
            kinds = [("latest", photos[0]), ("first", photos[1])]
        for kind, photo in kinds:
            try:
                raw = fetch_file(photo["file_token"])
                store.save(conn, saved, kind, raw, taken_at=created, boxes=boxes or None)
                stats["images"] += 1
            except Exception as e:  # noqa: BLE001 - 一张图失败不放弃整条事件
                log.warning("事件 %s 的%s图没拉下来: %s", event_id, kind, e)
        stats["imported"] += 1
    return stats


def _refresh_imported(conn, store, ev: dict, fields: dict, fetch_file: Callable[[str], bytes]) -> bool:
    """之前导入过、现场还没接管的事件：再次导入时用飞书里的新次数和最新图覆盖。

    接入码换令牌失败重试时会走到这里：两次之间现场仍在写飞书，次数可能已经涨了。
    不覆盖的话，切换后中台从旧次数往上累加，回写飞书时次数会倒退。
    """
    if ev["status"] != "open" or ev["machine_id"] != "import":
        return False
    try:
        count = max(1, int(float(cells.field(fields, "持续报警次数") or 1)))
    except ValueError:
        count = 1
    values = {}
    if count > int(ev["alarm_count"] or 0):
        values["alarm_count"] = count
    reason = cells.field(fields, "AI 识别结论")
    if reason and reason != (ev["ai_reason"] or ""):
        values["ai_reason"] = reason
    changed = bool(values)
    if values:
        values["updated_at"] = clock.now()
        db.update(conn, "ai_inspection_event", values, "event_id=%s", (ev["event_id"],))
    photos = attachments(fields.get("照片"))
    if photos:
        try:
            saved = store.save(conn, db.one(conn, "SELECT * FROM ai_inspection_event WHERE event_id=%s",
                                            (ev["event_id"],)), "latest", fetch_file(photos[0]["file_token"]),
                               taken_at=clock.now(), boxes=boxes_from_name(str(photos[0].get("name") or "")) or None)
            changed = changed or not saved.get("duplicate")
        except Exception as e:  # noqa: BLE001
            log.warning("事件 %s 的最新图没更新: %s", ev["event_id"], e)
    return changed


def fetch_open(ctx, app_token: str, table_id: str) -> list:
    body = {"automatic_fields": True, "filter": {"conjunction": "and", "conditions": [
        {"field_name": "复核员判定结果", "operator": "is", "value": [REVIEW_TRACKING]}]}}
    return list(ctx.feishu.search_records(app_token, table_id, body=body))


def run_for_site(conn, ctx, store, plot: str, sub_plot: str, *, dry_run: bool = False,
                 extra_ids: list | None = None) -> dict:
    """运维命令和接入码换令牌共用：读地块业务表里「AI跟踪中」的记录并导入。

    extra_ids：现场最近 10 分钟自己建过、改过的记录号。飞书检索有延迟，刚建的记录
    可能还搜不到，按记录号逐条补读，避免切换后同一件事再派一次。
    """
    site = db.one(conn, "SELECT * FROM ai_inspection_site WHERE plot=%s AND sub_plot=%s", (plot, sub_plot))
    if site is None or not site["biz_app_token"] or not site["biz_table_id"]:
        raise LookupError("这个地块还没有同步到业务表 token / id，先 sync-once")
    rows = fetch_open(ctx, site["biz_app_token"], site["biz_table_id"])
    seen = {str(r.get("record_id") or "") for r in rows}
    wanted = [str(i) for i in (extra_ids or []) if i and str(i) not in seen][:500]
    if wanted:
        found, _absent = ctx.feishu.batch_get(site["biz_app_token"], site["biz_table_id"], wanted)
        rows.extend({"record_id": rid, "fields": fields} for rid, fields in found.items())
    return import_records(conn, ctx, store, plot, sub_plot, rows, ctx.feishu.download_media, dry_run=dry_run)
