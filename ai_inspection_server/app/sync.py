"""飞书配置同步：整个系统唯一读主 base 的地方。

每轮先用 1 次调用拿各表的 revision，没变的表不读；每隔一段时间不管变没变都整表重读一次。
读失败、分页不完整、行数骤减都保留上一版，不下发半份数据。
"""
from __future__ import annotations

import json
import logging
import time
from typing import Dict, List, Set, Tuple

from . import camera_inventory, cells, clock, db, inspection_tags, outbox, point_photos
from .runtime import Ctx
from .config_source import LOCAL_POINT_PREFIX, database_owned

log = logging.getLogger(__name__)

Site = Tuple[str, str]
ORDER = ("rules", "models", "releases", "roster", "points")
# 这些字段由中台回写，不算配置：变了不触发现场重载
VOLATILE = {
    "points": ("状态", "报错日志", "最后检测时间", point_photos.FIELD),
    "releases": ("当前版本", "上报时间", "升级结果", "报错日志"),
}
ALL_SITES: Site = ("*", "*")


def table_id(ctx: Ctx, key: str) -> str:
    return getattr(ctx.cfg.feishu, f"table_{key}")


def _stable(key: str, fields: dict) -> dict:
    drop = VOLATILE.get(key, ())
    return {k: v for k, v in fields.items() if k not in drop}


def _state(conn, key: str) -> dict:
    row = db.one(conn, "SELECT * FROM ai_inspection_sync_state WHERE table_key=%s", (key,))
    if row:
        return row
    db.insert(conn, "ai_inspection_sync_state", {"table_key": key}, ignore=True)
    return db.one(conn, "SELECT * FROM ai_inspection_sync_state WHERE table_key=%s", (key,))


def run_once(conn, ctx: Ctx, force: bool = False, allow_shrink: bool = False, submit_photos=None) -> dict:
    """同步一轮，返回 {表: 'skip' | 'ok:改动行数' | 'error:原因'}"""
    from .runtime import kv_set
    cfg = ctx.cfg
    kv_set(conn, "sync:rule_source", "database" if database_owned("rules") else "feishu")
    active = [key for key in ORDER if not database_owned(key)]
    if not active:
        return dict.fromkeys(ORDER, "database")
    try:
        revisions = ctx.feishu.table_revisions(cfg.feishu.main_app_token)
    except Exception as e:  # noqa: BLE001 - 拿不到 revision 就按全量读
        log.warning("读取表 revision 失败，本轮按全量读：%s", e)
        revisions = {}
    summary: Dict[str, str] = {}
    touched: Set[Site] = set()
    for key in active:
        state = _state(conn, key)
        now = clock.now()
        rev = revisions.get(table_id(ctx, key))
        due_full = (state["last_full_at"] is None
                    or (now - state["last_full_at"]).total_seconds() >= cfg.sync.full_refresh_sec)
        if not force and not due_full and rev is not None and rev == state["revision"]:
            summary[key] = "skip"
            continue
        try:
            rows = list(ctx.feishu.search_records(cfg.feishu.main_app_token, table_id(ctx, key),
                                                  page_size=cfg.sync.page_size))
            prev = int(state["row_count"] or 0)
            if not allow_shrink and prev >= 20 and len(rows) < prev * cfg.sync.shrink_guard:
                raise RuntimeError(f"行数从 {prev} 骤减到 {len(rows)}，疑似读取不完整，保留上一版")
            with db.transaction(conn):
                sites, changed = _APPLY[key](conn, ctx, rows)
                _bump(conn, sites)
                db.update(conn, "ai_inspection_sync_state", {
                    "revision": rev if rev is not None else -1, "row_count": len(rows),
                    "last_ok_at": now, "last_full_at": now, "last_err": "",
                    "consecutive_err": 0, "alerted": 0}, "table_key=%s", (key,))
            touched |= sites
            summary[key] = f"ok:{changed}"
        except Exception as e:  # noqa: BLE001
            log.exception("同步 %s 失败，保留上一版", key)
            n = int(state["consecutive_err"] or 0) + 1
            db.update(conn, "ai_inspection_sync_state",
                      {"last_err": str(e)[:512], "consecutive_err": n}, "table_key=%s", (key,))
            if n >= 3 and not state["alerted"]:
                outbox.ops_alert(conn, f"sync:{key}:{now:%Y%m%d%H}",
                                 f"飞书配置同步连续 {n} 次失败（{key}），现场继续用上一版配置。\n{str(e)[:200]}")
                db.update(conn, "ai_inspection_sync_state", {"alerted": 1}, "table_key=%s", (key,))
            summary[key] = f"error:{e}"
        if key == "points" and summary[key].startswith("ok:"):
            if submit_photos:
                submit_photos(rows)
            else:
                _sync_photos(conn, rows, ctx.feishu.download_media)
    if touched:
        log.info("配置有变化的地块：%s", "全部" if ALL_SITES in touched else sorted(touched))
    return summary


def _sync_photos(conn, rows, download):
    try:
        updated, failed = point_photos.sync_from_feishu(conn, rows, download)
        if updated or failed:
            log.info("飞书点位照片同步：更新 %d 个点位，失败 %d 个点位", updated, failed)
    except Exception as exc:
        log.warning("飞书点位照片同步未完成，将在下一次读取点位表后重试：%s", type(exc).__name__)


def _bump(conn, sites: Set[Site]) -> None:
    if not sites:
        return
    now = clock.now()
    if ALL_SITES in sites:
        db.execute(conn, "UPDATE ai_inspection_site SET config_gen=config_gen+1, updated_at=%s", (now,))
        return
    for plot, sub in sites:
        if sub == "*":
            db.execute(conn, "UPDATE ai_inspection_site SET config_gen=config_gen+1, updated_at=%s "
                             "WHERE plot=%s", (now, plot))
        else:
            db.execute(conn, "UPDATE ai_inspection_site SET config_gen=config_gen+1, updated_at=%s "
                             "WHERE plot=%s AND sub_plot=%s", (now, plot, sub))


def bump_site(conn, plot: str, sub_plot: str) -> None:
    _bump(conn, {(plot, sub_plot)})


# ── 各表落库 ──

def _apply_points(conn, ctx: Ctx, rows: List[dict]):
    now = clock.now()
    old = {r["record_id"]: r for r in db.query(
        conn, "SELECT record_id, plot, sub_plot, content_hash, is_deleted, fs_status, status, "
              "status_changed_at FROM ai_inspection_point")}
    sites: Set[Site] = set()
    changed = 0
    seen = set()
    fresh: List[dict] = []
    for row in rows:
        rid, fields = row["record_id"], row["fields"]
        seen.add(rid)
        stable = _stable("points", fields)
        digest = ctx.vault.digest(stable)
        plot, sub = cells.field(fields, "标准地块")[:64], cells.field(fields, "子地块")[:64]
        fs_status = cells.field(fields, "状态")[:16]
        cur = old.get(rid)
        if cur is None:
            fresh.append({
                "record_id": rid, "plot": plot, "sub_plot": sub,
                "name": cells.field(fields, "摄像头名称")[:255],
                "auto_no": cells.field(fields, "自动编号")[:64],
                "rule_code": cells.rule_code(fields.get("巡检规则"))[:64],
                "scene": cells.field(fields, "摄像头场景分类")[:64],
                "record_type": cells.field(fields, "录制类型")[:32],
                **camera_inventory.point_payload(ctx.vault, stable), "content_hash": digest,
                "fs_status": fs_status, "status": fs_status, "synced_at": now})
            sites.add((plot, sub))
            changed += 1
            continue
        values: dict = {}
        if cur["content_hash"] != digest or cur["is_deleted"]:
            values.update({
                "plot": plot, "sub_plot": sub, "name": cells.field(fields, "摄像头名称")[:255],
                "auto_no": cells.field(fields, "自动编号")[:64],
                "rule_code": cells.rule_code(fields.get("巡检规则"))[:64],
                "scene": cells.field(fields, "摄像头场景分类")[:64],
                "record_type": cells.field(fields, "录制类型")[:32],
                **camera_inventory.point_payload(ctx.vault, stable), "content_hash": digest, "is_deleted": 0})
            sites.update({(plot, sub), (cur["plot"], cur["sub_plot"])})
            changed += 1
        if fs_status != cur["fs_status"]:
            values["fs_status"] = fs_status[:16]
            if cur["status_changed_at"] is None:
                # 还没有机器上报过这个点位（地块没切到中台）：状态跟着飞书走。
                # 带上条件单独更新：读完之后现场刚好报了状态的，以现场为准，不覆盖
                if cur["status"] != fs_status and db.execute(
                        conn, "UPDATE ai_inspection_point SET status=%s WHERE record_id=%s "
                              "AND status_changed_at IS NULL", (fs_status, rid)):
                    sites.add((plot, sub))
            elif fs_status != cur["status"]:
                values["writeback_pending"] = 1     # 状态以现场上报为准，飞书被人改了就再写回去
        if values:
            values["synced_at"] = now
            db.update(conn, "ai_inspection_point", values, "record_id=%s", (rid,))
    if fresh:       # 新点位攒起来一次插入：数据库在异地，首次同步 3000 多行逐行插要两三分钟
        cols = list(fresh[0].keys())
        db.executemany(conn, "INSERT INTO ai_inspection_point (%s) VALUES (%s)" % (
            ", ".join(cols), db.placeholders(len(cols))), [[r[c] for c in cols] for r in fresh])
    for rid, cur in old.items():
        # 后台创建的点位使用 cam_ ID，飞书源表中没有对应行。
        if rid not in seen and not cur["is_deleted"] and not rid.startswith(LOCAL_POINT_PREFIX):
            db.update(conn, "ai_inspection_point", {"is_deleted": 1, "writeback_pending": 0, "synced_at": now},
                      "record_id=%s", (rid,))
            sites.add((cur["plot"], cur["sub_plot"]))
            changed += 1
    return sites, changed


def _apply_rules(conn, ctx: Ctx, rows: List[dict]):
    now = clock.now()
    old = {r["record_id"]: r for r in db.query(
        conn, "SELECT record_id, content_hash, is_deleted FROM ai_inspection_rule")}
    changed, seen = 0, set()
    for row in rows:
        rid, fields = row["record_id"], row["fields"]
        seen.add(rid)
        digest = ctx.vault.digest(fields)
        cur = old.get(rid)
        values = {
            "rule_code": cells.rule_code(fields.get("规则编码"))[:64],
            "scene": cells.field(fields, "场景")[:128], "fs_status": cells.field(fields, "状态")[:32],
            "fields_json": json.dumps(fields, ensure_ascii=False), "content_hash": digest,
            "is_deleted": 0, "synced_at": now}
        if cur is None:
            db.insert(conn, "ai_inspection_rule", dict(values, record_id=rid))
            changed += 1
        elif cur["content_hash"] != digest or cur["is_deleted"]:
            db.update(conn, "ai_inspection_rule", values, "record_id=%s", (rid,))
            changed += 1
    for rid, cur in old.items():
        # 后台新建和迁移拆分的规则都没有对应的飞书记录。
        if rid not in seen and not cur["is_deleted"] and not rid.startswith(("cfg_", "split_")):
            db.update(conn, "ai_inspection_rule", {"is_deleted": 1, "synced_at": now}, "record_id=%s", (rid,))
            changed += 1
    if changed:
        inspection_tags.backfill(conn, ctx.vault)
    return ({ALL_SITES} if changed else set()), changed


def _apply_config_rows(key: str):
    def apply(conn, ctx: Ctx, rows: List[dict]):
        now = clock.now()
        old = {r["record_id"]: r for r in db.query(
            conn, "SELECT record_id, plot, sub_plot, content_hash, is_deleted FROM ai_inspection_config_row "
                  "WHERE table_key=%s", (key,))}
        sites: Set[Site] = set()
        changed, seen = 0, set()
        for row in rows:
            rid, fields = row["record_id"], row["fields"]
            seen.add(rid)
            stable = _stable(key, fields)
            digest = ctx.vault.digest(stable)
            plot = cells.field(fields, "标准地块")
            sub = "" if key == "roster" else cells.field(fields, "子地块")
            if key == "models" and plot and _ensure_site(conn, plot, sub, fields):
                sites.add((plot, sub))
            cur = old.get(rid)
            if cur is not None and cur["content_hash"] == digest and not cur["is_deleted"]:
                continue
            # 整行都存（含中台回写的列），但指纹只算人维护的列
            values = {"plot": plot[:64], "sub_plot": sub[:64], "fields_enc": ctx.vault.seal(fields),
                      "content_hash": digest, "is_deleted": 0, "synced_at": now}
            if cur is None:
                db.insert(conn, "ai_inspection_config_row", dict(values, table_key=key, record_id=rid))
            else:
                db.update(conn, "ai_inspection_config_row", values,
                          "table_key=%s AND record_id=%s", (key, rid))
                sites.add((cur["plot"], "*" if key == "roster" else cur["sub_plot"]))
            sites.add((plot, "*" if key == "roster" else sub))
            changed += 1
        for rid, cur in old.items():
            if rid not in seen and not cur["is_deleted"]:
                db.update(conn, "ai_inspection_config_row", {"is_deleted": 1, "synced_at": now},
                          "table_key=%s AND record_id=%s", (key, rid))
                sites.add((cur["plot"], "*" if key == "roster" else cur["sub_plot"]))
                changed += 1
        return sites, changed
    return apply


def _ensure_site(conn, plot: str, sub: str, model_fields: dict) -> bool:
    """模型配置表里有这个地块就建地块行，并带上业务表和推送群"""
    from .cutover_sync import DEFAULT_SITE_CHANNEL, inherited_tw_owner_id, sync_dash_cutover
    now = clock.now()
    biz_token = cells.field(model_fields, "业务表token")[:64]
    biz_table = cells.field(model_fields, "业务表id")[:64]
    group = model_fields.get("推送群")
    group_json = json.dumps(group, ensure_ascii=False) if group else None
    cur = db.one(conn, "SELECT id, biz_app_token, biz_table_id, push_group_json FROM ai_inspection_site "
                       "WHERE plot=%s AND sub_plot=%s", (plot, sub))
    if cur is None:
        inserted = bool(db.insert(conn, "ai_inspection_site", {
            "plot": plot, "sub_plot": sub, "channel": DEFAULT_SITE_CHANNEL,
            "tw_owner_id": inherited_tw_owner_id(conn, plot),
            "biz_app_token": biz_token, "biz_table_id": biz_table,
            "push_group_json": group_json, "created_at": now, "updated_at": now}, ignore=True))
        if inserted:
            sync_dash_cutover(conn, plot, sub)
        return inserted
    if (cur["biz_app_token"], cur["biz_table_id"], cur["push_group_json"]) != (biz_token, biz_table, group_json):
        db.update(conn, "ai_inspection_site", {"biz_app_token": biz_token, "biz_table_id": biz_table,
                                               "push_group_json": group_json, "updated_at": now},
                  "id=%s", (cur["id"],))
        return True
    return False


_APPLY = {
    "points": _apply_points,
    "rules": _apply_rules,
    "models": _apply_config_rows("models"),
    "releases": _apply_config_rows("releases"),
    "roster": _apply_config_rows("roster"),
}


def main() -> None:  # pragma: no cover - 进程入口
    import logging as _l
    from dataclasses import replace
    from threading import Thread
    from . import config, runtime, runtime_settings
    from .feishu import Feishu
    _l.basicConfig(level=_l.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    cfg = config.load()
    ctx = runtime.build(cfg)
    defaults = runtime_settings.baseline(cfg, "sync")
    media = Feishu(replace(cfg.feishu, qps=min(cfg.feishu.qps, 2)), on_call=ctx.log_call)
    photo_thread = None

    def import_photos(snapshot):
        try:
            with db.session(cfg.db, autocommit=True) as conn:
                _sync_photos(conn, snapshot, media.download_media)
        except Exception as exc:
            log.warning("飞书点位照片同步无法连接数据库：%s", type(exc).__name__)

    def submit_photos(rows):
        nonlocal photo_thread
        if photo_thread and photo_thread.is_alive():
            return
        field = point_photos.FIELD
        snapshot = [{"record_id": row["record_id"], "fields": {field: row["fields"].get(field)}} for row in rows]
        photo_thread = Thread(target=import_photos, args=(snapshot,), name="point-photos", daemon=True)
        photo_thread.start()

    log.info("飞书同步进程启动，间隔 %ss", cfg.sync.interval_sec)
    while True:
        started = time.monotonic()
        try:
            with db.session(cfg.db, autocommit=True) as conn:
                runtime_settings.refresh(conn, cfg, "sync", defaults)
                log.info("本轮同步：%s", run_once(conn, ctx, submit_photos=submit_photos))
        except Exception:  # noqa: BLE001
            log.exception("同步轮次异常")
        time.sleep(max(5.0, cfg.sync.interval_sec - (time.monotonic() - started)))


if __name__ == "__main__":  # pragma: no cover
    main()
