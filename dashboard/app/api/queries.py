"""聚合查询。

工单的派生字段（巡检单位/位置/场景/持续报警次数/升级层级）全部从
dash_order_record 关联回 dash_record 重算，不依赖飞书的公式和查找引用值。
这是 2026-09-18 实测「关联记录变化不刷新工单更新时间」后定下的口径。
"""
from __future__ import annotations

import datetime as dt
from typing import Any

from .. import db
from ..mapping import escalation_label, err_advice, err_kind

# 看板只展示已上线的地块：既建了业务表，又在版本发布表里有上报记录。
# 建了表不等于上线——机器没装、没联网的地块会显示成一个没有任何数据的
# 空壳，看的人会以为是系统漏数，而不是这台机器还没装。
VISIBLE_SITES = ("SELECT s2.id FROM dash_site s2 "
                 "WHERE s2.is_active=1 AND s2.id IN (SELECT ss.site_id FROM dash_source_site ss "
                 "JOIN dash_source src ON src.id=ss.source_id WHERE src.is_active=1) "
                 "AND s2.reported_at IS NOT NULL")

# 按同一地块、点位编码关联当前配置；重复配置只归类一次，冲突/缺失不沿用历史场景。
CURRENT_RECORDS = """(
  SELECT raw_record.*, point_scene.scene AS current_scene
    FROM dash_record raw_record
    LEFT JOIN (
      SELECT site_id, point_code, MIN(scene) AS scene FROM dash_point
       WHERE COALESCE(point_code,'')<>'' AND scene IS NOT NULL AND scene<>'' AND scene<>'unknown'
       GROUP BY site_id, point_code HAVING COUNT(DISTINCT scene)=1
    ) point_scene ON point_scene.site_id=raw_record.site_id AND point_scene.point_code=raw_record.point_code
)"""

# 工单关联的有效巡检记录；聚合去重，明细从符合条件的记录中确定性选取一条。
ORDER_WITH_REC = f"""
  FROM dash_order o
  LEFT JOIN dash_order_record orr
         ON orr.source_id = o.source_id AND orr.order_rec_id = o.record_id
  LEFT JOIN {CURRENT_RECORDS} r
         ON r.source_id = orr.rec_source_id AND r.record_id = orr.insp_rec_id
        AND r.is_deleted = 0 AND r.site_id = o.site_id
"""


class Filters:
    """共用筛选。日期按北京时间，含首尾两端。"""

    def __init__(self, date_from: str | None = None, date_to: str | None = None,
                 project: str | None = None, std_site: str | None = None,
                 sub_site: str | None = None, scene: str | None = None,
                 site_id: int | None = None):
        self.date_from = date_from
        self.date_to = date_to
        self.project = project
        self.std_site = std_site
        self.sub_site = sub_site
        self.scene = scene
        self.site_id = site_id

    def scene_sites(self, site_col: str) -> tuple[str, list]:
        # 场景归属按点位配置判断，包含停用点位，不依赖是否产生过告警。
        return (f"EXISTS (SELECT 1 FROM dash_point scene_point "
                f"WHERE scene_point.site_id={site_col} AND scene_point.scene=%s)", [self.scene])

    def where(self, user, rec_alias: str = "r", *, scene_col: str | None = None,
              date_col: str | None = None) -> tuple[str, list]:
        from .auth import site_filter
        date_col = date_col or f"{rec_alias}.src_created_at"
        scene_col = scene_col or f"{rec_alias}.current_scene"
        clauses, args = [f"{rec_alias}.is_deleted = 0"], []

        perm, perm_args = site_filter(user, rec_alias, scene_col)
        clauses.append(perm)
        args += perm_args
        # 未上线地块的历史数据也不展示，否则总览数字和地图对不上
        clauses.append(f"{rec_alias}.site_id IN ({VISIBLE_SITES})")
        clauses.append(f"{rec_alias}.source_id IN (SELECT id FROM dash_source WHERE is_active=1)")

        if self.date_from:
            clauses.append(f"{date_col} >= %s")
            args.append(f"{self.date_from} 00:00:00")
        if self.date_to:
            clauses.append(f"{date_col} < %s")
            args.append(str(dt.date.fromisoformat(str(self.date_to)) + dt.timedelta(days=1)) + " 00:00:00")
        if self.scene:
            clauses.append(f"{scene_col} = %s")
            args.append(self.scene)
            scene_sites, scene_args = self.scene_sites(f"{rec_alias}.site_id")
            clauses.append(scene_sites)
            args += scene_args
        if self.site_id:
            clauses.append(f"{rec_alias}.site_id = %s")
            args.append(self.site_id)
        if self.project or self.std_site or self.sub_site:
            sub, sub_args = [], []
            if self.project:
                sub.append("s.project = %s")
                sub_args.append(self.project)
            if self.std_site:
                sub.append("s.std_site = %s")
                sub_args.append(self.std_site)
            if self.sub_site:
                sub.append("s.sub_site = %s")
                sub_args.append(self.sub_site)
            clauses.append(f"{rec_alias}.site_id IN "
                           f"(SELECT s.id FROM dash_site s WHERE {' AND '.join(sub)})")
            args += sub_args
        return " AND ".join(clauses), args

    def sites(self, user, alias="s") -> tuple[str, list]:
        """地块维度条件，独立于事实表日期，不让 LEFT JOIN 吞掉筛选。"""
        from .auth import site_filter
        perm, args = site_filter(user, alias, scene_col="", site_col=f"{alias}.id")
        clauses = [f"{alias}.id IN ({VISIBLE_SITES})", perm]
        for key, col in (("project", "project"), ("std_site", "std_site"),
                         ("sub_site", "sub_site"), ("site_id", "id")):
            value = getattr(self, key)
            if value is not None and value != "":
                clauses.append(f"{alias}.{col}=%s")
                args.append(value)
        if self.scene:
            scene_sites, scene_args = self.scene_sites(f"{alias}.id")
            clauses.append(scene_sites)
            args += scene_args
            if not (user.all_sites or user.is_admin):
                clauses.append(f"EXISTS (SELECT 1 FROM dash_grant g WHERE g.user_id=%s "
                               f"AND (g.site_id IS NULL OR g.site_id={alias}.id) "
                               "AND (g.scene IS NULL OR g.scene=%s))")
                args += [user.id, self.scene]
        return " AND ".join(clauses), args


def fill_days(rows: list[dict], f: Filters) -> list[dict]:
    """创建批次趋势补齐自然日，防止空档被压缩。"""
    def date_of(value):
        if isinstance(value, dt.datetime):
            return value.date()
        return value if isinstance(value, dt.date) else dt.date.fromisoformat(str(value)[:10])
    by_date = {date_of(r["d"]): r for r in rows}
    start = date_of(f.date_from) if f.date_from else min(by_date, default=None)
    end = date_of(f.date_to) if f.date_to else max(by_date, default=None)
    if start is None or end is None or start > end:
        return rows
    # 极端异常源日期不允许耗尽内存；常规 API 同时校验了显式日期范围。
    if (end - start).days > 3660:
        return rows
    return [{"d": start + dt.timedelta(days=i), "n": 0, "escalated": 0, "closed": 0,
             **by_date.get(start + dt.timedelta(days=i), {})}
            for i in range((end - start).days + 1)]


def order_metrics(conn, user, f: Filters, *, by_site=False):
    w, a = f.where(user, "o", scene_col="r.current_scene", date_col="o.src_created_at")
    rows = db.query(conn, f"""
        SELECT {"o.site_id," if by_site else ""}
               COUNT(DISTINCT o.id) AS orders,
               COUNT(DISTINCT CASE WHEN o.std_status='done' THEN o.id END) AS order_done,
               COUNT(DISTINCT CASE WHEN o.std_status='rejected' THEN o.id END) AS order_rejected,
               COUNT(DISTINCT CASE WHEN o.std_status IN ('open','reviewing') THEN o.id END) AS order_pending,
               COUNT(DISTINCT CASE WHEN o.std_status='unknown' THEN o.id END) AS order_unknown,
               COUNT(DISTINCT CASE WHEN o.has_order_feedback=1 OR o.has_ai_feedback=1 THEN o.id END) AS feedback_orders,
               COUNT(DISTINCT CASE WHEN o.has_order_feedback=1 THEN o.id END) AS order_feedback_orders,
               COUNT(DISTINCT CASE WHEN o.has_ai_feedback=1 THEN o.id END) AS ai_feedback_orders,
               COUNT(DISTINCT CASE WHEN COALESCE(o.has_order_feedback,0)=0 AND COALESCE(o.has_ai_feedback,0)=0
                 AND (o.has_order_feedback IS NULL OR o.has_ai_feedback IS NULL) THEN o.id END) AS feedback_unknown
        {ORDER_WITH_REC} WHERE {w}
        {"GROUP BY o.site_id" if by_site else ""}
    """, a)
    return rows if by_site else (rows[0] if rows else {})


def misjudge_metrics(conn, user, f: Filters):
    w, args = f.where(user)
    eligible = "COALESCE(r.std_status,'')<>'first_alarm'"
    values = db.one(conn, f"""
        SELECT COUNT(*) AS misjudge_base,
               COALESCE(SUM(CASE WHEN TRIM(r.is_misjudge)='是' THEN 1 ELSE 0 END),0) AS misjudge_records,
               COALESCE(SUM(CASE WHEN r.is_misjudge IS NULL OR TRIM(r.is_misjudge)='' THEN 1 ELSE 0 END),0) AS misjudge_unmarked
          FROM {CURRENT_RECORDS} r WHERE {w} AND {eligible}
    """, args)
    values["misjudge_rate"] = round(100 * values["misjudge_records"] / values["misjudge_base"], 1) if values["misjudge_base"] else None
    return values


# 已恢复/已处理仍保留历史报警；纯正常巡检不计入报警量，连续次数不累加。
def alarm_condition(alias="r"):
    return (f"(COALESCE({alias}.alarm_times,0)>0 "
            f"OR {alias}.std_status IN ('first_alarm','repeat_alarm') "
            f"OR {alias}.std_review IN ('resolved','escalated','auto_cleared','confirmed') "
            f"OR {alias}.std_ai_verdict='violation')")


def point_alarm_totals(user, f: Filters):
    """同一地块、点位编码、场景的报警记录数，受权限及主筛选限制。"""
    w, args = f.where(user)
    return (f"SELECT r.site_id,r.point_code,COALESCE(r.current_scene,'') AS scene,"
            f"COUNT(*) AS point_alarm_records FROM {CURRENT_RECORDS} r "
            f"WHERE {w} AND {alarm_condition()} AND COALESCE(r.point_code,'')<>'' "
            "GROUP BY r.site_id,r.point_code,COALESCE(r.current_scene,'')", args)


def handled_time(row, source_time, eligible=True):
    """业务确认的估算完成时刻；负耗时不作 0 分钟处理。"""
    if isinstance(source_time, str):
        source_time = dt.datetime.fromisoformat(source_time)
    value = source_time - dt.timedelta(minutes=15) if eligible and source_time else None
    row["handled_at"] = value
    start = row.get("src_created_at")
    seconds = (value - start).total_seconds() if value and start else None
    row["handling_minutes"] = round(seconds / 60, 1) if seconds is not None and seconds >= 0 else None


def handling_sample_condition(alias="r"):
    return f"({alias}.std_status='first_alarm' AND {alias}.source_alarm_minutes>0)"


def record_handling_minutes(row):
    """先按源时长 > 0 入样，再减 15 分钟；不额外按复核状态过滤或截断。"""
    value = row.get("source_alarm_minutes")
    return float(value) - 15 if row.get("std_status") == "first_alarm" and value is not None and value > 0 else None


def alarm_metrics(conn, user, f: Filters):
    w, args = f.where(user)
    rows = db.query(conn, f"SELECT r.site_id,r.point_code,r.current_scene,r.std_review,"
                         f"r.std_status,r.source_alarm_minutes FROM {CURRENT_RECORDS} r "
                         f"WHERE {w} AND {alarm_condition()}", args)
    per_site, alarm_points, durations = {}, set(), []
    handled = invalid = missing = 0
    for row in rows:
        sid = row["site_id"]
        per_site[sid] = per_site.get(sid, 0) + 1
        if row["point_code"]:
            alarm_points.add((sid, row["point_code"], row["current_scene"]))
        if row["std_review"] == "resolved":
            handled += 1
        if row["std_status"] == "first_alarm":
            duration = record_handling_minutes(row)
            if duration is not None:
                durations.append(duration)
            elif row["source_alarm_minutes"] is None:
                missing += 1
            else:
                invalid += 1
    return {"alarm_records": len(rows), "handled_records": handled,
            "handled_rate": round(100 * handled / len(rows), 1) if rows else None,
            "avg_handling_minutes": round(sum(durations) / len(durations), 1) if durations else None,
            "handling_samples": len(durations), "handling_invalid": invalid,
            "handling_missing": missing}, per_site, alarm_points


# ───────────────────── 业务总览 ─────────────────────

def overview(conn, user, f: Filters) -> dict[str, Any]:
    w, a = f.where(user)
    kpi = db.one(conn, f"""
        SELECT COUNT(*)                                            AS records,
               SUM(std_status = 'auto_cleared')                    AS auto_cleared,
               SUM(std_status IN ('first_alarm','repeat_alarm'))   AS persisting,
               SUM(std_status = 'first_alarm')                     AS first_alarm,
               SUM(std_status = 'repeat_alarm')                    AS repeat_alarm,
               SUM(std_review = 'escalated')                       AS escalated,
               SUM(escalation_lv >= 4)                             AS high_escalation,
               COUNT(DISTINCT site_id)                             AS sites,
               MIN(src_created_at)                                 AS first_at,
               MAX(src_created_at)                                 AS last_at
          FROM {CURRENT_RECORDS} r WHERE {w}
    """, a) or {}

    ow, oa = f.where(user, "o", scene_col="r.current_scene", date_col="o.src_created_at")
    orders = db.one(conn, f"""
        SELECT COUNT(DISTINCT o.id)                                   AS orders,
               COUNT(DISTINCT CASE WHEN o.std_status='open'      THEN o.id END) AS open_cnt,
               COUNT(DISTINCT CASE WHEN o.std_status='reviewing' THEN o.id END) AS reviewing_cnt,
               COUNT(DISTINCT CASE WHEN o.std_status='done'      THEN o.id END) AS done_cnt,
               COUNT(DISTINCT CASE WHEN o.std_status='rejected'  THEN o.id END) AS rejected_cnt
        {ORDER_WITH_REC} WHERE {ow}
    """, oa) or {}

    by_day = db.query(conn, f"""
        SELECT DATE(src_created_at) AS d, COUNT(*) AS n,
               SUM(std_review='escalated') AS escalated
          FROM {CURRENT_RECORDS} r WHERE {w} AND src_created_at IS NOT NULL
         GROUP BY DATE(src_created_at) ORDER BY d
    """, a)
    by_scene = db.query(conn, f"""
        SELECT current_scene AS scene, COUNT(*) AS n,
               SUM(std_review='escalated') AS escalated
          FROM {CURRENT_RECORDS} r WHERE {w} AND r.current_scene IS NOT NULL
         GROUP BY current_scene ORDER BY n DESC
    """, a)
    top_sites = db.query(conn, f"""
        SELECT s.id AS site_id, s.project, s.std_site, s.sub_site,
               COUNT(*) AS n, SUM(r.std_review='escalated') AS escalated
          FROM {CURRENT_RECORDS} r JOIN dash_site s ON s.id = r.site_id
         WHERE {w} GROUP BY s.id ORDER BY escalated DESC, n DESC LIMIT 10
    """, a)
    by_level = db.query(conn, f"""
        SELECT escalation_lv AS lv, COUNT(*) AS n
          FROM {CURRENT_RECORDS} r WHERE {w} AND escalation_lv > 0
         GROUP BY escalation_lv ORDER BY escalation_lv
    """, a)
    for r in by_level:
        r["label"] = escalation_label(r["lv"])

    return {"kpi": {**kpi, **orders}, "by_day": fill_days(by_day, f), "by_scene": by_scene,
            "top_sites": top_sites, "by_level": by_level}


# ───────────────────── 地块对比 ─────────────────────

def site_compare(conn, user, f: Filters) -> list[dict]:
    w, a = f.where(user)
    # 地块级权限要单独加在 WHERE 上。只把它放在 JOIN 条件里的话，
    # 未授权地块照样会列出来（数据全是 0），等于泄漏了全部地块名单。
    from .auth import site_filter
    sperm, sargs = f.sites(user)
    rows = db.query(conn, f"""
        SELECT s.id AS site_id, s.project, s.std_site, s.sub_site,
               s.onboard_date, s.point_count,
               COUNT(r.id)                         AS records,
               SUM(r.std_status='auto_cleared')    AS auto_cleared,
               SUM(r.std_review='escalated')       AS escalated,
               SUM(r.escalation_lv=1)              AS lv1, SUM(r.escalation_lv=2) AS lv2,
               SUM(r.escalation_lv=3)              AS lv3, SUM(r.escalation_lv=4) AS lv4,
               SUM(r.escalation_lv=5)              AS lv5,
               MAX(r.src_created_at)               AS last_at,
               DATEDIFF(CURDATE(), s.onboard_date) AS observed_days
          FROM dash_site s LEFT JOIN {CURRENT_RECORDS} r ON r.site_id = s.id AND {w}
         WHERE {sperm}
         GROUP BY s.id ORDER BY records DESC, s.std_site
    """, a + sargs)
    operm, oargs = site_filter(user, "ow", scene_col="ow.scene")
    if f.scene:
        operm += " AND ow.scene=%s"
        oargs.append(f.scene)
    owners = {r["site_id"]: r for r in db.query(conn, f"""
        SELECT site_id, COUNT(*) AS scenes, SUM(filled_cnt=5) AS full_scenes,
               SUM(filled_cnt=0) AS empty_scenes
          FROM dash_site_owner ow WHERE site_id IS NOT NULL AND {operm} GROUP BY site_id
    """, oargs)}
    for r in rows:
        o = owners.get(r["site_id"], {})
        r["owner_scenes"] = o.get("scenes", 0)
        r["owner_full"] = o.get("full_scenes", 0)
        r["owner_empty"] = o.get("empty_scenes", 0)
    return rows


# ───────────────────── 地块详情 ─────────────────────

def site_detail(conn, user, site_id: int, f: Filters) -> dict[str, Any]:
    from .auth import assert_site_allowed
    assert_site_allowed(conn, user, site_id)
    f.site_id = site_id
    w, a = f.where(user)
    site = db.one(conn, "SELECT * FROM dash_site WHERE id=%s", (site_id,))
    by_day = db.query(conn, f"""
        SELECT DATE(src_created_at) AS d, COUNT(*) AS n,
               SUM(std_review='escalated') AS escalated
          FROM {CURRENT_RECORDS} r WHERE {w} AND src_created_at IS NOT NULL
         GROUP BY DATE(src_created_at) ORDER BY d
    """, a)
    by_scene = db.query(conn, f"""
        SELECT current_scene AS scene, COUNT(*) AS n FROM {CURRENT_RECORDS} r
         WHERE {w} AND r.current_scene IS NOT NULL GROUP BY current_scene ORDER BY n DESC
    """, a)
    top_points = db.query(conn, f"""
        SELECT COALESCE(NULLIF(r.location,''), r.point_code, '未知') AS location,
               r.current_scene AS scene, COUNT(*) AS n,
               SUM(r.std_review='escalated') AS escalated,
               MAX(r.escalation_lv) AS max_lv
          FROM {CURRENT_RECORDS} r WHERE {w}
         GROUP BY location, r.current_scene ORDER BY n DESC LIMIT 20
    """, a)
    from .auth import site_filter
    operm, oargs = site_filter(user, "ow", scene_col="ow.scene")
    if f.scene:
        operm += " AND ow.scene=%s"
        oargs.append(f.scene)
    owners = db.query(conn, f"""
        SELECT scene, owner, reviewer, manager, director, proj_head, func_head, filled_cnt
          FROM dash_site_owner ow WHERE site_id=%s AND {operm} ORDER BY scene
    """, [site_id, *oargs])
    return {"site": site, "by_day": fill_days(by_day, f), "by_scene": by_scene,
            "top_points": top_points, "owners": owners}


# ───────────────────── 明细 ─────────────────────

def records_page(conn, user, f: Filters, *, std_status: str | None = None,
                 std_review: str | None = None, keyword: str | None = None,
                 min_level: int | None = None, alarm_only: bool = False, misjudge_only: bool = False, handling_only: bool = False, page: int = 1, size: int = 50) -> dict[str, Any]:
    w, a = f.where(user)
    if alarm_only:
        w += " AND " + alarm_condition()
    if handling_only:
        w += " AND " + handling_sample_condition()
    if misjudge_only:
        w += " AND COALESCE(r.std_status,'')<>'first_alarm' AND TRIM(r.is_misjudge)='是'"
    if std_status:
        w += " AND r.std_status = %s"
        a.append(std_status)
    if std_review:
        w += " AND r.std_review = %s"
        a.append(std_review)
    if min_level:
        w += " AND r.escalation_lv >= %s"
        a.append(min_level)
    if keyword:
        w += " AND (r.location LIKE %s OR r.ai_conclusion LIKE %s OR r.point_code LIKE %s)"
        a += [f"%{keyword}%"] * 3
    total = db.scalar(conn, f"SELECT COUNT(*) FROM {CURRENT_RECORDS} r WHERE {w}", a)
    alarm_sql, alarm_args = point_alarm_totals(user, f)
    size = max(1, min(size, 500))
    rows = db.query(conn, f"""
        SELECT r.id, r.record_id, r.source_id, r.site_id, r.auto_no, r.location, r.point_code,
               r.rule_code, r.current_scene AS scene, r.ai_verdict, r.std_ai_verdict,
               r.ai_conclusion, r.review_verdict, r.std_review, r.raw_status,
               r.std_status, r.is_misjudge, r.alarm_times, r.escalation_lv, r.photo_tokens,
               r.src_created_at, r.src_updated_at, r.source_alarm_minutes,
               s.project, s.std_site, s.sub_site,
               COALESCE(pa.point_alarm_records,0) AS point_alarm_records,
               (SELECT GROUP_CONCAT(o.order_no) FROM dash_order_record orr
                  JOIN dash_order o ON o.source_id=orr.source_id AND o.record_id=orr.order_rec_id
                 WHERE orr.rec_source_id=r.source_id AND orr.insp_rec_id=r.record_id AND o.is_deleted=0) AS order_nos
          FROM {CURRENT_RECORDS} r LEFT JOIN dash_site s ON s.id = r.site_id
          LEFT JOIN ({alarm_sql}) pa ON pa.site_id=r.site_id AND pa.point_code=r.point_code
                                   AND pa.scene=COALESCE(r.current_scene,'')
         WHERE {w} ORDER BY point_alarm_records DESC, r.src_created_at DESC, r.id DESC LIMIT %s OFFSET %s
    """, alarm_args + a + [size, (page - 1) * size])
    for r in rows:
        r["escalation_label"] = escalation_label(r["escalation_lv"])
        handled_time(r, r["src_updated_at"], r["std_review"] == "resolved")
        r["handling_minutes"] = record_handling_minutes(r)
    return {"total": total, "page": page, "size": size, "rows": rows}


def orders_page(conn, user, f: Filters, *, std_status: str | None = None,
                min_level: int | None = None, feedback_only: bool = False, page: int = 1,
                size: int = 50) -> dict[str, Any]:
    w, a = f.where(user, "o", scene_col="r.current_scene", date_col="o.src_created_at")
    if feedback_only:
        w += " AND (o.has_order_feedback=1 OR o.has_ai_feedback=1)"
    if std_status:
        w += " AND o.std_status = %s"
        a.append(std_status)
    if min_level:
        w += " AND r.escalation_lv >= %s"
        a.append(min_level)
    total = db.scalar(conn, f"SELECT COUNT(DISTINCT o.id) {ORDER_WITH_REC} WHERE {w}", a)
    size = max(1, min(size, 500))
    rows = db.query(conn, f"""
        SELECT o.id, o.record_id, o.source_id, o.order_no, o.raw_status, o.std_status,
               o.reason, o.reason_detail, o.src_created_at, o.src_updated_at,
               o.src_finished_at, picked.handled_source_at, o.has_order_feedback, o.has_ai_feedback,
               r.location, r.point_code, r.current_scene AS scene, r.ai_conclusion,
               r.alarm_times, r.escalation_lv, r.photo_tokens, r.record_id AS insp_rec_id,
               s.project, s.std_site, s.sub_site,
               ow.owner, ow.director, ow.proj_head, ow.func_head
          FROM (SELECT o.id, MIN(r.id) AS rec_id,
                     CASE WHEN COUNT(r.id)>0 AND COUNT(r.id)=SUM(
                       CASE WHEN r.std_review='resolved' AND r.src_updated_at IS NOT NULL THEN 1 ELSE 0 END)
                     THEN MAX(r.src_updated_at) END AS handled_source_at
                {ORDER_WITH_REC} WHERE {w} GROUP BY o.id) picked
          JOIN dash_order o ON o.id=picked.id
          LEFT JOIN {CURRENT_RECORDS} r ON r.id=picked.rec_id
          LEFT JOIN dash_site s ON s.id=o.site_id
          LEFT JOIN dash_site_owner ow ON ow.id=(
              SELECT MIN(ow2.id) FROM dash_site_owner ow2
               WHERE ow2.site_id=o.site_id AND ow2.scene=r.current_scene)
         ORDER BY r.escalation_lv DESC, o.src_created_at DESC, o.id DESC
         LIMIT %s OFFSET %s
    """, a + [size, (page - 1) * size])
    for r in rows:
        r["escalation_label"] = escalation_label(r["escalation_lv"] or 0)
        handled_time(r, r.pop("handled_source_at"))
    return {"total": total, "page": page, "size": size, "rows": rows}


# ───────────────────── 运维信息 ─────────────────────

def available_date_limit(conn, user) -> dt.date | None:
    """授权范围内最新已同步的业务创建日期，未来异常时间不开放。"""
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date()
    tomorrow = str(today + dt.timedelta(days=1)) + " 00:00:00"
    rw, ra = Filters().where(user)
    ow, oa = Filters().where(user, "o", scene_col="r.current_scene", date_col="o.src_created_at")
    value = db.scalar(conn, f"""
        SELECT MAX(latest) FROM (
          SELECT MAX(r.src_created_at) AS latest FROM {CURRENT_RECORDS} r
           WHERE {rw} AND r.src_created_at < %s
          UNION ALL
          SELECT MAX(o.src_created_at) AS latest {ORDER_WITH_REC}
           WHERE {ow} AND o.src_created_at < %s
        ) available_dates
    """, ra + [tomorrow] + oa + [tomorrow])
    if not value:
        return None
    return value.date() if isinstance(value, dt.datetime) else dt.date.fromisoformat(str(value)[:10])


def freshness(conn, user) -> dict[str, Any]:
    """仅返回授权源的新鲜度，不向普通用户暴露全库日志及未知枚举原文。"""
    perm, args = Filters().sites(user, "d")
    sources = db.query(conn, f"""
        SELECT DISTINCT s.id, s.table_kind, s.last_sync_at, s.last_checked_at,
               s.last_full_sync_at, s.consecutive_err
          FROM dash_source s JOIN dash_source_site ss ON ss.source_id=s.id
          JOIN dash_site d ON d.id=ss.site_id
         WHERE s.is_active=1 AND s.table_kind IN ('record','order') AND {perm}
    """, args)
    now = dt.datetime.now()
    def oldest(key):
        values = [s[key] for s in sources]
        return min(values) if values and all(values) else None
    def stale(value):
        return value is None or now - value > dt.timedelta(hours=26)
    checked, synced = oldest("last_checked_at"), oldest("last_sync_at")
    problems = [{"source_id": s["id"], "table_kind": s["table_kind"],
                 "reason": "同步失败" if s["consecutive_err"] else "检查已过期"}
                for s in sources if s["consecutive_err"] or stale(s["last_checked_at"])]
    # 只发布各任务的时间和状态，detail/error 中可能含未授权地块和业务原文。
    phases = {}
    if sources:
        for kind in ("registry", "incr", "full", "reconcile"):
            phases[kind] = db.one(conn, "SELECT job_type,started_at,finished_at,status "
                                 "FROM dash_sync_job WHERE job_type=%s ORDER BY id DESC LIMIT 1", (kind,))
    registry = phases.get("registry")
    registry_stale = (not registry or registry["status"] != "success" or
                      stale(registry["finished_at"]))
    attempts = [p for k, p in phases.items() if k in ("incr", "full") and p]
    latest = max(attempts, key=lambda p: p["started_at"], default=None)
    reconcile = phases.get("reconcile")
    job_bad = bool(latest and latest["status"] != "success")
    if reconcile and (not latest or reconcile["started_at"] >= latest["started_at"]):
        job_bad = job_bad or reconcile["status"] != "success"
    return {"checked_at": checked, "synced_at": synced,
            "max_date": available_date_limit(conn, user),
            "full_sync_at": oldest("last_full_sync_at"), "phases": phases,
            "problem_sources": problems, "source_count": len(sources),
            "stale": stale(checked) or registry_stale or bool(problems) or job_bad}


def filter_options(conn, user, f: Filters | None = None) -> dict[str, Any]:
    from .auth import site_filter
    # dash_site 的主键叫 id，也没有场景列，所以要显式指明
    perm, args = site_filter(user, "s", scene_col="", site_col="s.id")
    sites = db.query(conn, f"""
        SELECT s.id, s.project, s.std_site, s.sub_site, s.onboard_date
          FROM dash_site s
         WHERE s.id IN ({VISIBLE_SITES}) AND {perm}
         ORDER BY s.std_site, s.sub_site, s.id
    """, args)
    pperm, pargs = site_filter(user, "p", scene_col="p.scene")
    if f and (f.date_from or f.date_to):
        dated = Filters(date_from=f.date_from, date_to=f.date_to)
        rw, ra = dated.where(user)
        pperm += f" AND EXISTS (SELECT 1 FROM {CURRENT_RECORDS} r WHERE {rw} " \
                 "AND r.site_id=p.site_id AND r.point_code=p.point_code AND r.current_scene=p.scene)"
        pargs += ra
    point_scenes = db.query(conn, f"""
        SELECT DISTINCT p.site_id, p.scene FROM dash_point p
         WHERE p.site_id IN ({VISIBLE_SITES}) AND {pperm}
           AND p.scene IS NOT NULL AND p.scene<>'' AND p.scene<>'unknown'
         ORDER BY p.scene
    """, pargs)
    by_site: dict[int, list[str]] = {}
    for row in point_scenes:
        by_site.setdefault(row["site_id"], []).append(row["scene"])
    for site in sites:
        site["scenes"] = by_site.get(site["id"], [])
    scenes = sorted({scene for site in sites for scene in site["scenes"]})
    projects = sorted({s["project"] for s in sites if s["project"]})
    return {"sites": sites, "scenes": scenes, "projects": projects,
            "std_sites": sorted({s["std_site"] for s in sites if s["std_site"]}),
            "max_date": available_date_limit(conn, user)}


# ───────────────────── 点位点亮 ─────────────────────

def point_grid(conn, user, f: Filters, days: int = 7) -> dict[str, Any]:
    """点位配置、最近报错与告警活动；没有告警不能推断设备健康。"""
    from .auth import site_filter
    sperm, sargs = f.sites(user)
    pperm, pargs = site_filter(user, "p", scene_col="p.scene")
    if f.scene:
        pperm += " AND p.scene=%s"
        pargs.append(f.scene)
    since = f"DATE_SUB(NOW(), INTERVAL {int(days)} DAY)"
    alarm_sql, alarm_args = point_alarm_totals(user, f)
    rows = db.query(conn, f"""
        SELECT s.id AS site_id, s.project, s.std_site, s.sub_site,
               p.id, p.point_code, p.point_name, p.scene, p.is_active,
               p.err_log, p.err_at,
               COALESCE(pa.point_alarm_records,0) AS point_alarm_records,
               EXISTS (SELECT 1 FROM {CURRENT_RECORDS} r
                        WHERE r.site_id = p.site_id
                          AND r.point_code = p.point_code
                          AND r.current_scene = p.scene AND r.is_deleted=0
                          AND r.src_created_at >= {since}) AS recent
          FROM dash_point p
          JOIN dash_site s ON s.id = p.site_id
          LEFT JOIN ({alarm_sql}) pa ON pa.site_id=p.site_id AND pa.point_code=p.point_code
                                   AND pa.scene=COALESCE(p.scene,'')
         WHERE {sperm} AND {pperm}
         ORDER BY point_alarm_records DESC, s.project, s.sub_site, p.point_code, p.scene, p.id
    """, alarm_args + sargs + pargs)

    sites: dict[int, dict] = {}
    for r in rows:
        st = sites.setdefault(r["site_id"], {
            "site_id": r["site_id"], "project": r["project"],
            "std_site": r["std_site"], "sub_site": r["sub_site"],
            "points": [], "live": 0, "idle": 0, "fault": 0, "dead": 0})
        # 四态，优先级：停用 > 有报错 > 有告警 > 无告警。
        # 报错排在告警前面是因为它是确凿故障，而「有告警」只说明出过违规。
        if not r["is_active"]:
            state = "dead"
        elif r["err_log"]:
            state = "fault"
        elif r["recent"]:
            state = "live"
        else:
            state = "idle"
        st[state] += 1
        st["points"].append({
            "code": r["point_code"], "name": r["point_name"],
            "scene": r["scene"], "state": state,
            "point_alarm_records": r["point_alarm_records"],
            # 只给修复建议，不给原文——原文里有 RTSP 明文密码
            "err": err_advice(r["err_log"]),
            "err_kind": err_kind(r["err_log"]),
            "err_at": r["err_at"]})
    out = sorted(sites.values(), key=lambda x: -(len(x["points"])))
    total = {"live": sum(s["live"] for s in out), "idle": sum(s["idle"] for s in out),
             "faulty": sum(s["fault"] for s in out), "dead": sum(s["dead"] for s in out)}
    total["points"] = sum(total.values())
    total["sites"] = len(out)
    return {"sites": out, "total": total, "days": days}


def site_map(conn, user, f: Filters, days: int = 7) -> dict[str, Any]:
    data = dashboard(conn, user, f, days)
    rows = [{**r, "dead": r["p_dead"], "active": r["p_total"] - r["p_dead"],
             "alerting": r["p_live"], "faulty": r["p_fault"]} for r in data["sites"]]
    return {"sites": rows, "placed": data["placed"], "total": len(rows), "days": days}


# ───────────────────── 单页总览 ─────────────────────

def dashboard(conn, user, f: Filters, days: int = 7) -> dict[str, Any]:
    """首页聚合。巡检按创建日，工单按工单创建日；AI判断正常按首次报警且已处理统计。"""
    w, a = f.where(user)
    sperm, sargs = f.sites(user)

    kpi = db.one(conn, f"""
        SELECT COUNT(*)                                          AS records,
               SUM(current_scene IS NULL)                       AS scene_unmatched,
               SUM(std_status='first_alarm' AND std_review='resolved') AS closed,
               SUM(std_status IN ('first_alarm','repeat_alarm'))  AS persisting,
               SUM(std_review = 'escalated')                     AS escalated,
               SUM(std_review = 'escalated' AND std_status = 'auto_cleared') AS escalated_recovered,
               SUM(escalation_lv >= 4)                           AS high_escalation,
               COUNT(DISTINCT site_id)                           AS sites
          FROM {CURRENT_RECORDS} r WHERE {w}
    """, a) or {}

    by_day = db.query(conn, f"""
        SELECT DATE(src_created_at) AS d, COUNT(*) AS n,
               SUM(std_review='escalated') AS escalated,
               SUM(std_status='first_alarm' AND std_review='resolved') AS closed
          FROM {CURRENT_RECORDS} r WHERE {w} AND src_created_at IS NOT NULL
         GROUP BY DATE(src_created_at) ORDER BY d
    """, a)
    by_scene = db.query(conn, f"""
        SELECT current_scene AS scene, COUNT(*) AS n,
               SUM(std_review='escalated') AS escalated
          FROM {CURRENT_RECORDS} r WHERE {w} AND r.current_scene IS NOT NULL GROUP BY current_scene ORDER BY n DESC
    """, a)
    by_level = db.query(conn, f"""
        SELECT escalation_lv AS lv, COUNT(*) AS n FROM {CURRENT_RECORDS} r
         WHERE {w} AND escalation_lv > 0 GROUP BY escalation_lv ORDER BY escalation_lv
    """, a)
    for r in by_level:
        r["label"] = escalation_label(r["lv"])

    # 地块业务量按所选条件聚合，点位与真实工单独立聚合，避免一对多放大。
    sites = db.query(conn, f"""
        SELECT s.id AS site_id, s.project, s.std_site, s.sub_site,
               s.lng, s.lat, s.district, s.point_count,
               s.cur_version, s.reported_at,
               COUNT(r.id)                                                   AS records,
               SUM(r.std_review='escalated')                                 AS escalated,
               SUM(r.std_review='escalated' AND r.std_status='auto_cleared') AS escalated_recovered,
               SUM(r.std_status='first_alarm' AND r.std_review='resolved')    AS closed,
               MAX(r.src_created_at)                                         AS last_at
          FROM dash_site s LEFT JOIN {CURRENT_RECORDS} r ON r.site_id = s.id AND {w}
         WHERE {sperm}
         GROUP BY s.id ORDER BY records DESC, s.point_count DESC
    """, a + sargs)
    points = {r["site_id"]: r for r in point_grid(conn, user, f, days)["sites"]}
    orders = {r["site_id"]: r for r in order_metrics(conn, user, f, by_site=True)}
    order_keys = ("orders", "order_done", "order_rejected", "order_pending", "order_unknown",
                  "feedback_orders", "order_feedback_orders", "ai_feedback_orders", "feedback_unknown")
    kpi.update({key: sum(r.get(key) or 0 for r in orders.values()) for key in order_keys})
    for r in sites:
        r["lng"] = float(r["lng"]) if r["lng"] is not None else None
        r["lat"] = float(r["lat"]) if r["lat"] is not None else None
        p = points.get(r["site_id"], {})
        r.update(p_total=len(p.get("points", [])), p_dead=p.get("dead", 0),
                 p_fault=p.get("fault", 0), p_live=p.get("live", 0), p_idle=p.get("idle", 0))
        r.update({key: orders.get(r["site_id"], {}).get(key, 0) for key in
                  ("orders", "order_done", "order_rejected", "order_pending", "order_unknown")})

    # 当前配置点位随权限、地块和场景筛选，不受历史记录日期范围影响。
    kpi["points_total"] = sum(s["p_total"] for s in sites)
    kpi["points_invalid"] = sum(s["p_dead"] for s in sites)
    kpi["points_valid"] = kpi["points_total"] - kpi["points_invalid"]

    kpi.update(misjudge_metrics(conn, user, f))
    kpi["feedback_rate"] = round(100 * kpi["feedback_orders"] / kpi["orders"], 1) if kpi["orders"] and not kpi["feedback_unknown"] else None
    alarm_kpi, alarm_sites, alarm_points = alarm_metrics(conn, user, f)
    kpi.update(alarm_kpi)
    for site in sites:
        site["alarm_records"] = alarm_sites.get(site["site_id"], 0)
    sites.sort(key=lambda site: (-site["alarm_records"], -site["p_total"], site["site_id"]))
    kpi["alarming_points"] = sum(
        p["state"] != "dead" and (sid, p["code"], p["scene"]) in alarm_points
        for sid, site in points.items() for p in site["points"])
    kpi["alarm_point_rate"] = round(100 * kpi["alarming_points"] / kpi["points_valid"], 1) if kpi["points_valid"] else None

    return {"kpi": kpi, "by_day": fill_days(by_day, f), "by_scene": by_scene, "by_level": by_level,
            "sites": sites, "days": days,
            "placed": sum(1 for s in sites if s["lng"] and s["lat"])}
