"""只读摄像头资产目录。原始字段由飞书同步，不在管理台另建编辑源。"""
from __future__ import annotations

import datetime as dt
import re
from collections import Counter
from urllib.parse import urlsplit, unquote

from . import cells, clock, db, point_runtime

LABELS = {"healthy": "在线", "offline": "离线", "incomplete": "信息缺失"}


def value(fields, *names):
    return next((cells.field(fields, n) for n in names if cells.field(fields, n)), "")


def connection(fields):
    """不猜厂家；保留密码原文，不重复 URL 解码显式单元格。"""
    link = value(fields, "link", "RTSP地址", "RTSP")
    try:
        parsed = urlsplit(link)
        host, port = parsed.hostname or "", parsed.port
        user, password = unquote(parsed.username or ""), unquote(parsed.password or "")
    except (ValueError, TypeError):
        host, port, user, password = "", None, "", ""
    return {"brand": value(fields, "摄像头厂家", "摄像头品牌", "厂家", "品牌"),
            "ip": value(fields, "摄像头ip", "摄像头IP", "IP地址", "ip", "IP") or host,
            "port": value(fields, "端口", "摄像头端口") or str(port or ""),
            "channel": value(fields, "摄像头通道", "通道"),
            "username": value(fields, "摄像头账号", "摄像头帐号", "账号", "用户名") or user,
            "password": secret_value(fields.get("摄像头密码")) or secret_value(fields.get("密码")) or password,
            "has_stream": bool(link)}


def secret_value(cell):
    """密码中的首尾空格也是凭据的一部分。"""
    if cell is None:
        return ""
    if isinstance(cell, list):
        return "".join(secret_value(item) for item in cell)
    if isinstance(cell, dict):
        return secret_value(cell.get("value", cell.get("text", "")))
    return str(cell)


def stamp(t):
    if isinstance(t, str):
        t = dt.datetime.fromisoformat(t)
    return t.isoformat(timespec="seconds") + "+08:00" if t else None


def classify(point, hosts=None, now=None):
    if point.get('missing'):
        return 'incomplete'
    return {'有效':'healthy', '无效':'offline'}.get(point.get('status') or point.get('fs_status'), 'incomplete')


def safe_error(message, credentials):
    text = str(message or '')
    # Historical errors can contain full URLs or explicit camera credentials.
    text = re.sub(r'(?i)(?:rtsp|https?)://[^\s\'"<>]+', '[连接地址已隐藏]', text)
    for key in ('password', 'username'):
        if credentials.get(key):
            text = text.replace(credentials[key], '***')
    text = re.sub(r'(?i)((?:password|passwd|pwd|secret|token|密码)\s*[:=]\s*)[^\s,;]+', r'\1***', text)
    return text[:512]


def snapshot(conn, ctx, *, plot="", sub_plot=None, brand="", scene="", status="", q="", page=1, size=25, incomplete=False, include_stats=True):
    now = clock.now()
    machines = db.query(conn, "SELECT machine_id, plot, sub_plot, cur_version, last_heartbeat_at "
                             "FROM ai_inspection_machine WHERE is_enabled=1 AND revoked_at IS NULL")
    by_site = {}
    for m in machines:
        t = m["last_heartbeat_at"]
        by_site.setdefault((m["plot"], m["sub_plot"]), []).append({
            "id": m["machine_id"], "version": m["cur_version"], "heartbeat": stamp(t),
            "online": bool(t and dt.timedelta(0) <= now - t <= dt.timedelta(minutes=ctx.cfg.api.heartbeat_offline_min))})
    points = db.query(conn, "SELECT record_id, plot, sub_plot, name, auto_no, scene, rule_code, "
                           "record_type, fields_enc, fs_status, status, err_log, last_ok_at, last_fail_at, synced_at "
                           "FROM ai_inspection_point WHERE is_deleted=0 ORDER BY (plot=''), plot, sub_plot, name, record_id")
    runtime_rows, runtime_available = point_runtime.read_all(conn)
    samples = {r['record_id']:r for r in runtime_rows}
    dispatched = {r['point_record_id']:r for r in db.query(conn,
        "SELECT e.point_record_id, MAX(o.sent_at) AS last_dispatch_at, "
        "SUM(CASE WHEN o.handling_status=2 THEN 1 ELSE 0 END) AS ai_misjudged FROM ai_inspection_order o "
        "JOIN ai_inspection_event e ON e.event_id=o.event_id "
        "WHERE o.state='created' AND o.sent_at IS NOT NULL AND e.point_record_id<>'' "
        "GROUP BY e.point_record_id")}
    all_rows = []
    for p in points:
        unreadable = False
        try:
            c = connection(ctx.vault.open(p["fields_enc"]))
        except Exception:
            c, unreadable = connection({}), True
        hosts = by_site.get((p["plot"], p["sub_plot"]), [])
        sample = samples.get(p['record_id'])
        if sample and sample['machine_id'] not in {h['id'] for h in hosts}:
            sample = None
        p['runtime'] = sample
        missing = [k for k in ("brand", "ip", "username", "password") if not c[k]]
        missing += [k for k in ("plot", "sub_plot") if not (p[k] or '').strip()]
        if not c['has_stream']:
            missing.append('stream')
        if (p['status'] or p['fs_status']) not in ('有效', '无效'):
            missing.append('configured_status')
        p['missing'] = missing
        eligible = not missing
        state = classify(p)
        # 不返回原始字段、完整 RTSP 或错误原文（旧日志可能含明文密码）。
        all_rows.append({"id": p["record_id"], "name": p["name"], "code": p["auto_no"],
            "plot": p["plot"], "sub_plot": p["sub_plot"], "scene": p["scene"] or "未分类",
            "rule_code": p["rule_code"], "record_type": p["record_type"],
            "brand": c["brand"] or "未登记", "ip": c["ip"], "port": c["port"], "channel": c["channel"],
            "has_username": bool(c["username"]), "has_password": bool(c["password"]),
            "has_stream": c["has_stream"], "fields_unreadable": unreadable,
            "status": state, "status_label": LABELS[state], "configured_status": p["fs_status"] or "未设置",
            "last_ok": stamp(p["last_ok_at"]), "last_fail": stamp(p["last_fail_at"]),
            "heartbeat_at": stamp(max((t for t in (p["last_ok_at"], p["last_fail_at"]) if t), default=None)),
            "last_dispatch_at": stamp(dispatched.get(p["record_id"], {}).get("last_dispatch_at")),
            "ai_misjudged": int(dispatched.get(p["record_id"], {}).get("ai_misjudged", 0)),
            "last_ai_at": stamp(sample['last_ai_at']) if sample else None,
            "runtime_at": stamp(sample['checked_at']) if sample else None,
            "runtime_error": sample['error_code'] if sample else '',
            "error_log": safe_error(p["err_log"], c) if state == "offline" else "",
            "validity": p['status'] or p['fs_status'] or '未设置',
            "synced_at": stamp(p["synced_at"]), "machines": hosts,
            "eligible": eligible, "missing": missing})
    # q 只搜索非秘密字段，避免用搜索推断账号密码。
    needle = q.strip().casefold()
    rows = [r for r in all_rows if (not plot or r["plot"] == plot)
            and (sub_plot is None or r["sub_plot"] == sub_plot)
            and (not brand or r["brand"] == brand) and (not scene or r["scene"] == scene)
            and (not status or r["status"] == status)
            and (not incomplete or bool(r["missing"]))
            and (not needle or needle in " ".join(str(r[k]) for k in ("name", "code", "id", "ip", "plot", "sub_plot", "brand")).casefold())]
    scope_rows = [r for r in all_rows if (not plot or r['plot']==plot) and (sub_plot is None or r['sub_plot']==sub_plot)]
    selected, sites, misjudge_analysis, terminals = {}, [], {}, []
    if include_stats:
        counts = Counter(r["status"] for r in scope_rows)
        groups = {}
        for r in scope_rows:
            key = r["plot"]
            group = groups.setdefault(key, {"plot": key, "sub_plot": "", "total": 0,
                "healthy": 0, "offline": 0, "incomplete": 0,
                "missing": 0, "machines": [], "sub_plots": []})
            ids = {m["id"] for m in group["machines"]}
            group["machines"].extend(m for m in r["machines"] if m["id"] not in ids)
            if r["sub_plot"] and r["sub_plot"] not in group["sub_plots"]:
                group["sub_plots"].append(r["sub_plot"])
            group["total"] += 1
            group[r["status"]] += 1
            group["missing"] += bool(r["missing"])
        sites = sorted(groups.values(), key=lambda g: (-g["offline"], -g["total"], g["plot"], g["sub_plot"]))
        distinct_hosts = {
            m["id"]: dict(m, plot=site_plot, sub_plot=site_sub_plot)
            for (site_plot, site_sub_plot), hosts in by_site.items()
            if (not plot or site_plot == plot) and (sub_plot is None or site_sub_plot == sub_plot)
            for m in hosts
        }
        terminals = sorted(distinct_hosts.values(), key=lambda m: (m["plot"], m["sub_plot"], m["id"]))
        selected = {k: counts.get(k, 0) for k in LABELS}
        selected.update(total=len(scope_rows), sites=sum(bool(g["plot"]) for g in sites), incomplete=sum(bool(r["missing"]) for r in scope_rows),
                        eligible=sum(r['eligible'] for r in scope_rows),
                        runtime_reported=sum(bool(r['runtime_at']) for r in scope_rows),
                        missing_plot=sum(not r["plot"] for r in scope_rows), machines=len(distinct_hosts), machines_online=sum(m["online"] for m in distinct_hosts.values()))
        conditions = ["o.state='created'", "o.sent_at IS NOT NULL"]
        args = []
        if plot:
            conditions.append('e.plot=%s')
            args.append(plot)
        if sub_plot is not None:
            conditions.append('e.sub_plot=%s')
            args.append(sub_plot)
        orders = db.one(conn, "SELECT COUNT(*) AS dispatched_orders, "
            "SUM(CASE WHEN o.handling_status=1 THEN 1 ELSE 0 END) AS completed_orders, "
            "SUM(CASE WHEN COALESCE(o.handling_status,0)=0 THEN 1 ELSE 0 END) AS in_progress_orders, "
            "SUM(CASE WHEN o.handling_status IN (1,2) THEN 1 ELSE 0 END) AS feedback_orders, "
            "SUM(CASE WHEN o.handling_status=2 THEN 1 ELSE 0 END) AS ai_misjudged "
            "FROM ai_inspection_order o JOIN ai_inspection_event e ON e.event_id=o.event_id "
            "WHERE " + ' AND '.join(conditions), tuple(args))
        selected['dispatched_orders'] = orders['dispatched_orders'] or 0
        selected['completed_orders'] = int(orders['completed_orders'] or 0)
        selected['in_progress_orders'] = int(orders['in_progress_orders'] or 0)
        selected['ai_misjudged'] = orders['ai_misjudged'] or 0
        selected['feedback_available'] = bool(orders['feedback_orders'])
        selected['ai_misjudge_rate'] = selected['ai_misjudged']/selected['dispatched_orders'] if selected['dispatched_orders'] and selected['feedback_available'] else None
        order_scope = (
            " FROM ai_inspection_order o JOIN ai_inspection_event e ON e.event_id=o.event_id WHERE "
            + ' AND '.join(conditions)
        )
        counts_sql = ("COUNT(*) AS dispatched, "
                      "SUM(CASE WHEN o.handling_status=2 THEN 1 ELSE 0 END) AS misjudged")
        ranking = " HAVING SUM(CASE WHEN o.handling_status=2 THEN 1 ELSE 0 END)>0"
        plot_ranking = db.query(conn, "SELECT e.plot, " + counts_sql + order_scope +
            " GROUP BY e.plot" + ranking + " ORDER BY misjudged DESC, e.plot LIMIT 10", tuple(args))
        point_ranking = db.query(conn,
            "SELECT e.plot, e.sub_plot, e.point_record_id, MAX(e.point_name) AS name, "
            "MAX(e.point_key) AS point_key, " + counts_sql + order_scope +
            " AND e.point_record_id<>'' GROUP BY e.plot,e.sub_plot,e.point_record_id" + ranking +
            " ORDER BY misjudged DESC,e.plot,e.sub_plot,e.point_record_id LIMIT 10", tuple(args))
        scene_key = "COALESCE(NULLIF(TRIM(p.scene),''), NULLIF(TRIM(e.scene),''), '')"
        scene_scope = (
            " FROM ai_inspection_order o JOIN ai_inspection_event e ON e.event_id=o.event_id "
            "LEFT JOIN ai_inspection_point p ON p.record_id=e.point_record_id AND p.is_deleted=0 WHERE "
            + ' AND '.join(conditions)
        )
        scene_ranking = db.query(conn, "SELECT " + scene_key + " AS scene, " + counts_sql + scene_scope +
            " GROUP BY " + scene_key + ranking + " ORDER BY misjudged DESC,scene", tuple(args))
        rule_ranking = db.query(conn,
            "SELECT e.rule_code, MAX(NULLIF(e.rule_name,'')) AS name, " + counts_sql + order_scope +
            " GROUP BY e.rule_code" + ranking + " ORDER BY misjudged DESC,e.rule_code", tuple(args))
        feedback = db.query(conn, "SELECT o.ai_misjudge_note" + order_scope +
                            " AND o.handling_status=2", tuple(args))
        reasons = Counter(' '.join((row['ai_misjudge_note'] or '').split()) for row in feedback)
        missing_notes = reasons.pop('', 0)
        start = now.date() - dt.timedelta(days=29)
        end = now.date() + dt.timedelta(days=1)
        daily = db.query(conn, "SELECT DATE(o.sent_at) AS day, " + counts_sql + order_scope +
                         " AND o.sent_at >= %s AND o.sent_at < %s GROUP BY DATE(o.sent_at)",
                         (*args, start.isoformat(), end.isoformat()))
        by_day = {str(row['day']): row for row in daily}
        trend = []
        for offset in range(30):
            day = (start + dt.timedelta(days=offset)).isoformat()
            row = by_day.get(day, {})
            trend.append(dict(day=day, dispatched=int(row.get('dispatched', 0)),
                              misjudged=int(row.get('misjudged', 0))))
        misjudge_analysis = {
            'trend': trend,
            'plots': plot_ranking,
            'points': point_ranking,
            'scenes': scene_ranking,
            'rules': rule_ranking,
            'missing_notes': missing_notes,
            'reasons': [{'note': note, 'count': count} for note, count in
                        sorted(reasons.items(), key=lambda item: (-item[1], item[0]))],
        }
    sync = db.one(conn, "SELECT row_count, last_ok_at, last_full_at, consecutive_err FROM ai_inspection_sync_state WHERE table_key=%s", ("points",))
    sync_info = {"last_ok": stamp(sync["last_ok_at"]), "last_full": stamp(sync["last_full_at"]),
                 "errors": sync["consecutive_err"]} if sync else None
    return {"generated_at": stamp(now), "runtime_available": runtime_available, "summary": selected, "sync": sync_info, "misjudge_analysis": misjudge_analysis,
            "brands": [{"name": name, "count": count} for name, count in (Counter(r["brand"] for r in scope_rows).most_common() if include_stats else [])],
            "scenes": [{"name": name, "count": count} for name, count in (Counter(r["scene"] for r in scope_rows).most_common() if include_stats else [])],
            "sites": sites, "terminals": terminals, "rows": rows[(page - 1) * size:page * size], "total": len(rows), "page": page, "size": size,
            "options": {"plots": sorted({r["plot"] for r in all_rows if r["plot"]}),
                        "sub_plots": sorted({r["sub_plot"] for r in all_rows if not plot or r["plot"] == plot}),
                        "brands": sorted({r["brand"] for r in all_rows}), "scenes": sorted({r["scene"] for r in all_rows})}}


def credentials(conn, ctx, record_id):
    row = db.one(conn, "SELECT fields_enc FROM ai_inspection_point WHERE record_id=%s AND is_deleted=0", (record_id,))
    if row is None:
        return None
    c = connection(ctx.vault.open(row["fields_enc"]))
    return {"username": c["username"], "password": c["password"]}
