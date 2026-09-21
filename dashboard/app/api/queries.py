"""聚合查询。

工单的派生字段（巡检单位/位置/场景/持续报警次数/升级层级）全部从
dash_order_record 关联回 dash_record 重算，不依赖飞书的公式和查找引用值。
这是 2026-09-18 实测「关联记录变化不刷新工单更新时间」后定下的口径。
"""
from __future__ import annotations

import datetime as dt
from typing import Any

from .. import db
from ..mapping import escalation_label

# 看板只展示已上线的地块：既建了业务表，又在版本发布表里有上报记录。
# 建了表不等于上线——机器没装、没联网的地块会显示成一个没有任何数据的
# 空壳，看的人会以为是系统漏数，而不是这台机器还没装。
VISIBLE_SITES = ("SELECT s2.id FROM dash_site s2 "
                 "WHERE s2.id IN (SELECT site_id FROM dash_source_site) "
                 "AND s2.reported_at IS NOT NULL")

# 工单挂回它的首条巡检记录，用于取场景、升级层级等派生值
ORDER_WITH_REC = """
  FROM dash_order o
  LEFT JOIN dash_order_record orr
         ON orr.source_id = o.source_id AND orr.order_rec_id = o.record_id
  LEFT JOIN dash_record r
         ON r.source_id = orr.rec_source_id AND r.record_id = orr.insp_rec_id
        AND r.is_deleted = 0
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

    def where(self, user, rec_alias: str = "r", *, scene_col: str | None = None,
              date_col: str | None = None) -> tuple[str, list]:
        from .auth import site_filter
        date_col = date_col or f"{rec_alias}.src_created_at"
        scene_col = scene_col or f"{rec_alias}.std_scene"
        clauses, args = [f"{rec_alias}.is_deleted = 0"], []

        perm, perm_args = site_filter(user, rec_alias, scene_col)
        clauses.append(perm)
        args += perm_args
        # 未上线地块的历史数据也不展示，否则总览数字和地图对不上
        clauses.append(f"{rec_alias}.site_id IN ({VISIBLE_SITES})")

        if self.date_from:
            clauses.append(f"{date_col} >= %s")
            args.append(f"{self.date_from} 00:00:00")
        if self.date_to:
            clauses.append(f"{date_col} <= %s")
            args.append(f"{self.date_to} 23:59:59")
        if self.scene:
            clauses.append(f"{scene_col} = %s")
            args.append(self.scene)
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
          FROM dash_record r WHERE {w}
    """, a) or {}

    ow, oa = f.where(user, "o", scene_col="r.std_scene", date_col="o.src_created_at")
    orders = db.one(conn, f"""
        SELECT COUNT(DISTINCT o.record_id)                                   AS orders,
               COUNT(DISTINCT CASE WHEN o.std_status='open'      THEN o.record_id END) AS open_cnt,
               COUNT(DISTINCT CASE WHEN o.std_status='reviewing' THEN o.record_id END) AS reviewing_cnt,
               COUNT(DISTINCT CASE WHEN o.std_status='done'      THEN o.record_id END) AS done_cnt,
               COUNT(DISTINCT CASE WHEN o.std_status='rejected'  THEN o.record_id END) AS rejected_cnt
        {ORDER_WITH_REC} WHERE {ow}
    """, oa) or {}

    by_day = db.query(conn, f"""
        SELECT DATE(src_created_at) AS d, COUNT(*) AS n,
               SUM(std_review='escalated') AS escalated
          FROM dash_record r WHERE {w} AND src_created_at IS NOT NULL
         GROUP BY DATE(src_created_at) ORDER BY d
    """, a)
    by_scene = db.query(conn, f"""
        SELECT std_scene AS scene, COUNT(*) AS n,
               SUM(std_review='escalated') AS escalated
          FROM dash_record r WHERE {w}
         GROUP BY std_scene ORDER BY n DESC
    """, a)
    top_sites = db.query(conn, f"""
        SELECT s.id AS site_id, s.project, s.std_site, s.sub_site,
               COUNT(*) AS n, SUM(r.std_review='escalated') AS escalated
          FROM dash_record r JOIN dash_site s ON s.id = r.site_id
         WHERE {w} GROUP BY s.id ORDER BY escalated DESC, n DESC LIMIT 10
    """, a)
    by_level = db.query(conn, f"""
        SELECT escalation_lv AS lv, COUNT(*) AS n
          FROM dash_record r WHERE {w} AND escalation_lv > 0
         GROUP BY escalation_lv ORDER BY escalation_lv
    """, a)
    for r in by_level:
        r["label"] = escalation_label(r["lv"])

    return {"kpi": {**kpi, **orders}, "by_day": by_day, "by_scene": by_scene,
            "top_sites": top_sites, "by_level": by_level}


# ───────────────────── 地块对比 ─────────────────────

def site_compare(conn, user, f: Filters) -> list[dict]:
    w, a = f.where(user)
    # 地块级权限要单独加在 WHERE 上。只把它放在 JOIN 条件里的话，
    # 未授权地块照样会列出来（数据全是 0），等于泄漏了全部地块名单。
    from .auth import site_filter
    sperm, sargs = site_filter(user, "s", scene_col="", site_col="s.id")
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
          FROM dash_site s LEFT JOIN dash_record r ON r.site_id = s.id AND {w}
         WHERE s.id IN ({VISIBLE_SITES}) AND {sperm}
         GROUP BY s.id ORDER BY records DESC, s.std_site
    """, a + sargs)
    owners = {r["site_id"]: r for r in db.query(conn, """
        SELECT site_id, COUNT(*) AS scenes, SUM(filled_cnt=5) AS full_scenes,
               SUM(filled_cnt=0) AS empty_scenes
          FROM dash_site_owner WHERE site_id IS NOT NULL GROUP BY site_id
    """)}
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
          FROM dash_record r WHERE {w} AND src_created_at IS NOT NULL
         GROUP BY DATE(src_created_at) ORDER BY d
    """, a)
    by_scene = db.query(conn, f"""
        SELECT std_scene AS scene, COUNT(*) AS n FROM dash_record r
         WHERE {w} GROUP BY std_scene ORDER BY n DESC
    """, a)
    top_points = db.query(conn, f"""
        SELECT COALESCE(NULLIF(r.location,''), r.point_code, '未知') AS location,
               r.std_scene AS scene, COUNT(*) AS n,
               SUM(r.std_review='escalated') AS escalated,
               MAX(r.escalation_lv) AS max_lv
          FROM dash_record r WHERE {w}
         GROUP BY location, r.std_scene ORDER BY n DESC LIMIT 20
    """, a)
    owners = db.query(conn, """
        SELECT scene, owner, reviewer, manager, director, proj_head, func_head, filled_cnt
          FROM dash_site_owner WHERE site_id=%s ORDER BY scene
    """, (site_id,))
    return {"site": site, "by_day": by_day, "by_scene": by_scene,
            "top_points": top_points, "owners": owners}


# ───────────────────── 明细 ─────────────────────

def records_page(conn, user, f: Filters, *, std_status: str | None = None,
                 std_review: str | None = None, keyword: str | None = None,
                 page: int = 1, size: int = 50) -> dict[str, Any]:
    w, a = f.where(user)
    if std_status:
        w += " AND r.std_status = %s"
        a.append(std_status)
    if std_review:
        w += " AND r.std_review = %s"
        a.append(std_review)
    if keyword:
        w += " AND (r.location LIKE %s OR r.ai_conclusion LIKE %s OR r.point_code LIKE %s)"
        a += [f"%{keyword}%"] * 3
    total = db.scalar(conn, f"SELECT COUNT(*) FROM dash_record r WHERE {w}", a)
    size = max(1, min(size, 500))
    rows = db.query(conn, f"""
        SELECT r.id, r.record_id, r.source_id, r.auto_no, r.location, r.point_code,
               r.rule_code, r.std_scene AS scene, r.ai_verdict, r.std_ai_verdict,
               r.ai_conclusion, r.review_verdict, r.std_review, r.raw_status,
               r.std_status, r.alarm_times, r.escalation_lv, r.photo_tokens,
               r.src_created_at, r.src_updated_at,
               s.project, s.std_site, s.sub_site,
               (SELECT GROUP_CONCAT(o.order_no) FROM dash_order_record orr
                  JOIN dash_order o ON o.source_id=orr.source_id AND o.record_id=orr.order_rec_id
                 WHERE orr.rec_source_id=r.source_id AND orr.insp_rec_id=r.record_id) AS order_nos
          FROM dash_record r LEFT JOIN dash_site s ON s.id = r.site_id
         WHERE {w} ORDER BY r.src_created_at DESC, r.id DESC LIMIT %s OFFSET %s
    """, a + [size, (page - 1) * size])
    for r in rows:
        r["escalation_label"] = escalation_label(r["escalation_lv"])
    return {"total": total, "page": page, "size": size, "rows": rows}


def orders_page(conn, user, f: Filters, *, std_status: str | None = None,
                min_level: int | None = None, page: int = 1,
                size: int = 50) -> dict[str, Any]:
    w, a = f.where(user, "o", scene_col="r.std_scene", date_col="o.src_created_at")
    if std_status:
        w += " AND o.std_status = %s"
        a.append(std_status)
    if min_level:
        w += " AND r.escalation_lv >= %s"
        a.append(min_level)
    total = db.scalar(conn, f"SELECT COUNT(DISTINCT o.record_id) {ORDER_WITH_REC} WHERE {w}", a)
    size = max(1, min(size, 500))
    rows = db.query(conn, f"""
        SELECT o.id, o.record_id, o.source_id, o.order_no, o.raw_status, o.std_status,
               o.reason, o.reason_detail, o.src_created_at, o.src_updated_at,
               o.src_finished_at,
               r.location, r.point_code, r.std_scene AS scene, r.ai_conclusion,
               r.alarm_times, r.escalation_lv, r.photo_tokens, r.record_id AS insp_rec_id,
               s.project, s.std_site, s.sub_site,
               ow.owner, ow.director, ow.proj_head, ow.func_head
        {ORDER_WITH_REC}
          LEFT JOIN dash_site s ON s.id = o.site_id
          LEFT JOIN dash_site_owner ow ON ow.site_id = o.site_id AND ow.scene = r.std_scene
         WHERE {w}
         GROUP BY o.record_id, o.source_id
         ORDER BY r.escalation_lv DESC, o.src_created_at DESC LIMIT %s OFFSET %s
    """, a + [size, (page - 1) * size])
    for r in rows:
        r["escalation_label"] = escalation_label(r["escalation_lv"] or 0)
    return {"total": total, "page": page, "size": size, "rows": rows}


# ───────────────────── 运维信息 ─────────────────────

def freshness(conn) -> dict[str, Any]:
    job = db.one(conn, "SELECT * FROM dash_sync_job ORDER BY id DESC LIMIT 1")
    stale = db.query(conn, """
        SELECT s.app_token, s.table_kind, s.last_sync_at, s.last_error, s.consecutive_err,
               (SELECT CONCAT(d.std_site,'/',d.sub_site) FROM dash_source_site ss
                  JOIN dash_site d ON d.id=ss.site_id
                 WHERE ss.source_id=s.id ORDER BY ss.is_primary DESC LIMIT 1) AS site
          FROM dash_source s
         WHERE s.is_active=1 AND s.table_kind IN ('record','order')
           AND (s.consecutive_err > 0 OR s.last_sync_at IS NULL)
         ORDER BY s.consecutive_err DESC LIMIT 20
    """)
    unknown = db.query(conn, """
        SELECT field, raw_value, hit_count, last_seen FROM dash_unknown_value
         WHERE resolved=0 ORDER BY hit_count DESC LIMIT 20
    """)
    return {"last_job": job, "problem_sources": stale, "unknown_values": unknown}


def filter_options(conn, user) -> dict[str, Any]:
    from .auth import site_filter
    # dash_site 的主键叫 id，也没有场景列，所以要显式指明
    perm, args = site_filter(user, "s", scene_col="", site_col="s.id")
    sites = db.query(conn, f"""
        SELECT s.id, s.project, s.std_site, s.sub_site, s.point_count, s.onboard_date
          FROM dash_site s
         WHERE s.id IN ({VISIBLE_SITES}) AND {perm}
         ORDER BY s.project, s.std_site, s.sub_site
    """, args)
    scenes = [r["std_scene"] for r in db.query(
        conn, "SELECT DISTINCT std_scene FROM dash_record WHERE std_scene<>'unknown' "
              "ORDER BY std_scene")]
    projects = sorted({s["project"] for s in sites if s["project"]})
    return {"sites": sites, "scenes": scenes, "projects": projects}


# ───────────────────── 点位点亮 ─────────────────────

def point_grid(conn, user, f: Filters, days: int = 7) -> dict[str, Any]:
    """点位状态矩阵。

    三态而不是两态：「有效但近期没动静」是最值得看的一类——点位配好了、
    状态是有效，但没产生过任何巡检记录，说明摄像头不通或规则没配。
    只分有效/无效的话这批会被算进「正常」，问题就藏住了。
    """
    from .auth import site_filter
    sperm, sargs = site_filter(user, "s", scene_col="", site_col="s.id")
    since = f"DATE_SUB(NOW(), INTERVAL {int(days)} DAY)"
    # 地块筛选要单独拼：Filters.where 是给事实表用的，带日期和场景条件，
    # 套在点位表上没有对应的列
    narrow, nargs = "1=1", []
    if f.sub_site:
        narrow, nargs = "s.sub_site = %s", [f.sub_site]
    elif f.std_site:
        narrow, nargs = "s.std_site = %s", [f.std_site]
    elif f.project:
        narrow, nargs = "s.project = %s", [f.project]
    rows = db.query(conn, f"""
        SELECT s.id AS site_id, s.project, s.std_site, s.sub_site,
               p.id, p.point_code, p.point_name, p.scene, p.is_active,
               p.err_log, p.err_at,
               EXISTS (SELECT 1 FROM dash_record r
                        WHERE r.site_id = p.site_id
                          AND r.point_code = p.point_code
                          AND r.src_created_at >= {since}) AS recent
          FROM dash_point p
          JOIN dash_site s ON s.id = p.site_id
         WHERE s.id IN ({VISIBLE_SITES}) AND {sperm} AND {narrow}
         ORDER BY s.project, s.sub_site, p.point_code
    """, sargs + nargs)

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
            "err": (r["err_log"] or "")[:120] or None})
    out = sorted(sites.values(), key=lambda x: -(len(x["points"])))
    total = {"live": sum(s["live"] for s in out), "idle": sum(s["idle"] for s in out),
             "faulty": sum(s["fault"] for s in out), "dead": sum(s["dead"] for s in out)}
    total["points"] = sum(total.values())
    total["sites"] = len(out)
    return {"sites": out, "total": total, "days": days}


def site_map(conn, user, f: Filters, days: int = 7) -> dict[str, Any]:
    """地图数据：每个地块一个点，带坐标和点位健康构成。

    没坐标的地块照样返回，前端列在地图旁边提示「待标注」——
    直接过滤掉的话，谁都不知道还有多少没标，这个图就永远补不全。
    """
    from .auth import site_filter
    sperm, sargs = site_filter(user, "s", scene_col="", site_col="s.id")
    since = f"DATE_SUB(NOW(), INTERVAL {int(days)} DAY)"
    rows = db.query(conn, f"""
        SELECT s.id AS site_id, s.project, s.std_site, s.sub_site,
               s.lng, s.lat, s.district, s.point_count,
               SUM(p.is_active = 0)                                  AS dead,
               SUM(p.is_active = 1)                                  AS active,
               SUM(p.is_active = 1 AND EXISTS (
                     SELECT 1 FROM dash_record r
                      WHERE r.site_id = p.site_id AND r.point_code = p.point_code
                        AND r.src_created_at >= {since}))            AS alerting,
               SUM(p.is_active = 1 AND p.err_log IS NOT NULL
                   AND p.err_log <> '')                              AS faulty
          FROM dash_site s LEFT JOIN dash_point p ON p.site_id = s.id
         WHERE s.id IN ({VISIBLE_SITES}) AND {sperm}
         GROUP BY s.id ORDER BY s.point_count DESC
    """, sargs)
    for r in rows:
        r["lng"] = float(r["lng"]) if r["lng"] is not None else None
        r["lat"] = float(r["lat"]) if r["lat"] is not None else None
    placed = [r for r in rows if r["lng"] and r["lat"]]
    return {"sites": rows, "placed": len(placed), "total": len(rows), "days": days}


# ───────────────────── 单页总览 ─────────────────────

def dashboard(conn, user, f: Filters, days: int = 7) -> dict[str, Any]:
    """一次性返回首页要的全部数据，前端只调这一个接口。

    「完结」以 AI 判断为准而不是工单状态：工单表里 632 条全是「待整改」，
    但其中 288 条对应的巡检记录已经被 AI 判为正常。飞书的自动化只负责
    建工单，不负责在问题消失后回写工单状态，所以看工单状态会得出
    闭环率为 0 的错误结论。
    """
    from .auth import site_filter
    w, a = f.where(user)
    sperm, sargs = site_filter(user, "s", scene_col="", site_col="s.id")
    since = f"DATE_SUB(NOW(), INTERVAL {int(days)} DAY)"

    kpi = db.one(conn, f"""
        SELECT COUNT(*)                                          AS records,
               SUM(std_status = 'auto_cleared')                  AS closed,
               SUM(std_status IN ('first_alarm','repeat_alarm'))  AS persisting,
               SUM(std_review = 'escalated')                     AS orders,
               SUM(std_review = 'escalated' AND std_status = 'auto_cleared') AS order_closed,
               SUM(escalation_lv >= 4)                           AS high_escalation,
               COUNT(DISTINCT site_id)                           AS sites
          FROM dash_record r WHERE {w}
    """, a) or {}

    by_day = db.query(conn, f"""
        SELECT DATE(src_created_at) AS d, COUNT(*) AS n,
               SUM(std_review='escalated') AS escalated,
               SUM(std_status='auto_cleared') AS closed
          FROM dash_record r WHERE {w} AND src_created_at IS NOT NULL
         GROUP BY DATE(src_created_at) ORDER BY d
    """, a)
    by_scene = db.query(conn, f"""
        SELECT std_scene AS scene, COUNT(*) AS n,
               SUM(std_review='escalated') AS escalated
          FROM dash_record r WHERE {w} GROUP BY std_scene ORDER BY n DESC
    """, a)
    by_level = db.query(conn, f"""
        SELECT escalation_lv AS lv, COUNT(*) AS n FROM dash_record r
         WHERE {w} AND escalation_lv > 0 GROUP BY escalation_lv ORDER BY escalation_lv
    """, a)
    for r in by_level:
        r["label"] = escalation_label(r["lv"])

    # 地块：坐标 + 点位四态 + 业务量，一次查完
    sites = db.query(conn, f"""
        SELECT s.id AS site_id, s.project, s.std_site, s.sub_site,
               s.lng, s.lat, s.district, s.point_count,
               s.cur_version, s.reported_at,
               (SELECT COUNT(*) FROM dash_point p
                 WHERE p.site_id=s.id AND p.is_active=0)                     AS p_dead,
               (SELECT COUNT(*) FROM dash_point p
                 WHERE p.site_id=s.id AND p.is_active=1
                   AND p.err_log IS NOT NULL AND p.err_log<>'')              AS p_fault,
               (SELECT COUNT(*) FROM dash_point p
                 WHERE p.site_id=s.id AND p.is_active=1
                   AND (p.err_log IS NULL OR p.err_log='')
                   AND EXISTS (SELECT 1 FROM dash_record r2
                                WHERE r2.site_id=p.site_id
                                  AND r2.point_code=p.point_code
                                  AND r2.src_created_at >= {since}))         AS p_live,
               (SELECT COUNT(*) FROM dash_point p WHERE p.site_id=s.id)      AS p_total,
               COUNT(r.id)                                                   AS records,
               SUM(r.std_review='escalated')                                 AS orders,
               SUM(r.std_review='escalated' AND r.std_status='auto_cleared') AS order_closed,
               SUM(r.std_status='auto_cleared')                              AS closed,
               MAX(r.src_created_at)                                         AS last_at
          FROM dash_site s LEFT JOIN dash_record r ON r.site_id = s.id AND {w}
         WHERE s.id IN ({VISIBLE_SITES}) AND {sperm}
         GROUP BY s.id ORDER BY records DESC, s.point_count DESC
    """, a + sargs)
    for r in sites:
        r["lng"] = float(r["lng"]) if r["lng"] is not None else None
        r["lat"] = float(r["lat"]) if r["lat"] is not None else None
        r["p_idle"] = max(0, (r["p_total"] or 0) - (r["p_dead"] or 0)
                          - (r["p_fault"] or 0) - (r["p_live"] or 0))

    return {"kpi": kpi, "by_day": by_day, "by_scene": by_scene, "by_level": by_level,
            "sites": sites, "days": days,
            "placed": sum(1 for s in sites if s["lng"] and s["lat"])}
