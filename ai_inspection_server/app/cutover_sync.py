"""将中台地块派单渠道配置实时同步到看板 dash_hub_cutover。

ai_inspection_site 为派单渠道单一真源；看板 dash_hub_cutover 为派生表：
- 任一入口新建地块或修改 channel / hub_records_only 时调用 sync_dash_cutover，同事务立即对齐。
- 若当前库未建看板表（如独立中台测试库），静默跳过，不影响中台核心流程。
"""
from __future__ import annotations

import os

from . import clock, db

DEFAULT_SITE_CHANNEL = "tianwen"


def cutover_channel(site_channel: str | None) -> str:
    return "tianwen" if site_channel == "tianwen" else "feishu"


def inherited_tw_owner_id(conn, plot: str) -> str:
    """同标准地块下若已有唯一非空 tw_owner_id，新建子地块时自动继承，避免拆合子地块漏填。"""
    if not plot:
        return ""
    rows = db.query(
        conn,
        "SELECT DISTINCT TRIM(tw_owner_id) AS oid FROM ai_inspection_site "
        "WHERE plot=%s AND TRIM(tw_owner_id)<>''",
        (plot,),
    )
    return rows[0]["oid"] if len(rows) == 1 else ""


def _table_exists(conn, name: str) -> bool:
    try:
        db.scalar(conn, f"SELECT 1 FROM {name} LIMIT 1")
        return True
    except Exception:  # noqa: BLE001 - 独立部署的中台库或离线测试可能没有看板表
        return False


def sync_dash_cutover(conn, plot: str, sub_plot: str = "") -> bool:
    """将单个地块的派单渠道配置同步到 dash_hub_cutover。返回是否产生新增或变更。"""
    if not _table_exists(conn, "dash_hub_cutover"):
        return False
    site = db.one(
        conn,
        "SELECT id, channel, hub_records_only FROM ai_inspection_site WHERE plot=%s AND sub_plot=%s",
        (plot, sub_plot),
    )
    if site is None:
        return False
    desired_channel = cutover_channel(site.get("channel"))
    points_only = os.environ.get("AI_INSPECTION_CONFIG_SOURCE") == "feishu_points_only"
    matched_site_id = None
    if _table_exists(conn, "dash_site"):
        row = db.one(
            conn,
            "SELECT id FROM dash_site WHERE std_site=%s AND COALESCE(sub_site, '')=%s ORDER BY id LIMIT 1",
            (plot, sub_plot),
        )
        if row is not None:
            matched_site_id = int(row["id"])
    cur = db.one(
        conn,
        "SELECT id, site_id, channel FROM dash_hub_cutover WHERE plot=%s AND sub_plot=%s",
        (plot, sub_plot),
    )
    changed = False
    if cur is not None:
        new_site_id = matched_site_id if matched_site_id is not None else cur.get("site_id")
        if cur.get("channel") != desired_channel or cur.get("site_id") != new_site_id:
            db.execute(
                conn,
                "UPDATE dash_hub_cutover SET channel=%s, site_id=%s WHERE id=%s",
                (desired_channel, new_site_id, cur["id"]),
            )
            changed = True
    elif points_only or desired_channel == "tianwen" or int(site.get("hub_records_only") or 0) == 1:
        now = clock.now()
        db.execute(
            conn,
            "INSERT IGNORE INTO dash_hub_cutover (plot, sub_plot, site_id, channel, cutover_at, created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s)",
            (plot, sub_plot, matched_site_id, desired_channel, now, now),
        )
        db.execute(
            conn,
            "UPDATE dash_hub_cutover SET channel=%s, site_id=COALESCE(%s, site_id) "
            "WHERE plot=%s AND sub_plot=%s",
            (desired_channel, matched_site_id, plot, sub_plot),
        )
        changed = True
    if changed and _table_exists(conn, "dash_hub_state"):
        db.execute(
            conn,
            "INSERT IGNORE INTO dash_hub_state (k, v) VALUES (%s, %s)",
            (f"cutover_sync:{site['id']}", "1"),
        )
    return changed
