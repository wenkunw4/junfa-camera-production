"""只读摄像头资产目录。原始字段由飞书同步，不在管理台另建编辑源。"""
from __future__ import annotations

import datetime as dt
import hashlib
import re
from collections import Counter
from functools import lru_cache

from .inspection_tags import effective_codes, decode_codes
from urllib.parse import urlsplit, unquote

from pymysql import MySQLError

from . import cells, clock, db, digital_scope, point_runtime, runtime_settings

from .capture_status import AUTH, NETWORK, CAPTURE, capture_status

LABELS = {"unknown": "待确认", "healthy": "在线", "offline": "离线", "incomplete": "信息缺失", "unlaunched": "未上线"}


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


def connection_summary(camera):
    return {key: bool(value) if key in ("username", "password") else value
            for key, value in camera.items()}


def point_payload(vault, fields):
    """Keep credentials in the original encrypted fields only."""
    token = vault.seal(fields)
    return {"fields_enc": token, "inventory_enc": seal_summary(vault, token, fields)}


def seal_summary(vault, token, fields):
    return hashlib.sha256(token.encode("ascii")).hexdigest() + vault.seal(connection_summary(connection(fields)))


CURRENT_SUMMARY = "SUBSTR(inventory_enc,1,64)=SHA2(fields_enc,256)"


def backfill(conn, vault, batch_size=100):
    """Fill historical summaries in batches before switching the running services."""
    last_id = count = unreadable = 0
    while True:
        points = db.query(conn, "SELECT id,fields_enc FROM ai_inspection_point "
                          f"WHERE id>%s AND is_deleted=0 AND NOT COALESCE({CURRENT_SUMMARY},0) "
                          "ORDER BY id LIMIT %s", (last_id, batch_size))
        if not points:
            return count, unreadable
        last_id = points[-1]["id"]
        changes = []
        for point in points:
            token = point["fields_enc"]
            try:
                projection = seal_summary(vault, token, vault.open(token))
            except (RuntimeError, ValueError, TypeError, AttributeError):
                unreadable += 1
                continue
            changes.append((point["id"], projection[:64], projection))
        if changes:
            # Skip records that a running sync or editor changed after our read.
            cases = " ".join("WHEN id=%s AND SHA2(fields_enc,256)=%s THEN %s" for _ in changes)
            ids = tuple(row[0] for row in changes)
            count += db.execute(conn, f"UPDATE ai_inspection_point SET inventory_enc=CASE {cases} ELSE inventory_enc END "
                                f"WHERE id IN ({db.placeholders(len(ids))})",
                                (*[value for row in changes for value in row], *ids))


def stamp(t):
    if isinstance(t, str):
        t = dt.datetime.fromisoformat(t)
    return t.isoformat(timespec="seconds") + "+08:00" if t else None


def classify(point, hosts=None, now=None):
    if point.get('missing'):
        return 'incomplete'
    return {'有效':'healthy', '无效':'offline'}.get(point.get('status') or point.get('fs_status'), 'incomplete')


def connection_status(state, point, history):
    """Connectivity is independent of diagnostics and configured validity."""
    if state == "healthy":
        return "healthy"
    if point.get("last_ok_at") or (history and (
        history.get("last_ai_at") or history.get("run_status") == "online"
        or (history.get("error_code") or "").startswith("ai_")
    )):
        return "offline"
    return "unlaunched"


CONNECTION_LABELS = {"healthy": "在线", "offline": "掉线", "unlaunched": "未上线"}


def runtime_labels(state, sample, hosts):
    code = sample["error_code"] if sample else ""
    phase = sample["run_status"] if sample else ""
    if state in ("incomplete", "unlaunched"):
        return state, "", "待上报", code
    if hosts and not any(h["heartbeat"] for h in hosts):
        return "unlaunched", "", "待上报", code
    if hosts and not any(h["online"] for h in hosts):
        return "offline", "客户端离线", "待上报", code
    if not sample:
        return ("unknown" if hosts else "unlaunched"), "", "待上报", ""
    if code.startswith("stream_") or code == "capture_error":
        state, label = capture_status(code, sample.get("error_detail") or "")
        if state == "offline":
            return state, label, "待上报", code
        return state, "", label, code
    if phase == "online" or code.startswith("ai_"):
        analysis = ("画面未变" if code == "ai_unchanged" else
                    "等待分析结果" if code == "ai_pending" else
                    "分析失败" if code else "分析成功" if sample["last_ai_at"] else "等待分析结果")
        return "healthy", "", analysis, code
    return "unknown", "", "等待截图结果" if phase == "checking" else "待上报", code


RUNTIME_DETAILS = {
    "healthy": ("分析成功", "分析失败", "画面未变", "等待分析结果", CAPTURE, "取流路径不存在"),
    "offline": (NETWORK, AUTH, "资料不全", "客户端离线", "客户端未上线"),
    "unknown": ("取帧失败，连接待确认", "中台未收到视频帧", "取流超时，连接待确认", "等待截图结果", "待上报"),
}


def runtime_detail(state, reason, analysis):
    return {"incomplete": "资料不全", "unlaunched": "客户端未上线", "offline": reason}.get(state, analysis)


def safe_error(message, credentials):
    text = str(message or '')
    # Historical errors can contain full URLs or explicit camera credentials.
    text = re.sub(r'(?i)(?:rtsps?|https?)://[^\s\'"<>]+', '[连接地址已隐藏]', text)
    for key in ('password', 'username'):
        if isinstance(credentials.get(key), str) and credentials[key]:
            text = text.replace(credentials[key], '***')
    text = re.sub(r'(?i)((?:password|passwd|pwd|secret|token|密码)\s*[:=]\s*)[^\s,;]+', r'\1***', text)
    return text[:512]


def dispatched_categories(conn, order_scope, args):
    from .channels.tianwen import CATEGORIES, category_of

    # Compatible with the old schema while the local dashboard queries production.
    query = ("SELECT {category_column} e.category, e.scene, COUNT(*) AS count" + order_scope +
             " AND o.channel='tianwen' AND TRIM(o.tw_order_id)<>''"
             " GROUP BY {category_group}e.category,e.scene")
    try:
        rows = db.query(conn, query.format(
            category_column="o.dispatch_category,", category_group="o.dispatch_category,"), args)
    except MySQLError as exc:
        if exc.args[0] != 1054:
            raise
        rows = db.query(conn, query.format(category_column="", category_group=""), args)
    counts = dict.fromkeys(CATEGORIES, 0)
    for row in rows:
        category = row.get("dispatch_category")
        counts[category if category in counts else category_of(row)] += int(row["count"])
    return counts


@lru_cache(maxsize=12288)
def _cached_summary(vault, token):
    # Only the credential-free, write-invalidated inventory projection is cached.
    return vault.open(token)


def event_tags(event, tags):
    codes = decode_codes(event.get("matched_rule_codes_json"))
    if codes:
        return [tags.get(code, code) for code in codes]
    # A historical compound rule does not prove that every constituent was hit.
    return [event["rule_name"] or event["scene"] or "其他"]


def snapshot(conn, ctx, *, plot="", project="", sub_plot=None, brand="", scene="", status="", q="", page=1, size=25, incomplete=False, include_stats=True, estate=False):
    now = clock.now()
    digital_plots = digital_scope.plots(conn)
    track_rollout = digital_plots is not None
    machines = db.query(conn, "SELECT machine_id, plot, sub_plot, cur_version, last_heartbeat_at, is_enabled, revoked_at "
                             "FROM ai_inspection_machine")
    registered_sites = db.query(conn, "SELECT plot,sub_plot FROM ai_inspection_site WHERE plot<>''")
    from .plot_projects import mapping
    projects = mapping(conn)
    project_plots = {name for name, value in projects.items() if value == project} if project else None
    if project_plots is not None:
        digital_plots = project_plots if digital_plots is None else digital_plots & project_plots
    machines = digital_scope.filter_plots(machines, digital_plots)
    registered_sites = digital_scope.filter_plots(registered_sites, digital_plots)
    reported_pairs = {(m["plot"],m["sub_plot"]) for m in machines if m["last_heartbeat_at"]}
    by_site = {}
    offline_minutes = runtime_settings.offline_minutes(conn, ctx.cfg.api.heartbeat_offline_min)
    for m in machines:
        if not m["is_enabled"] or m["revoked_at"]:
            continue
        t = m["last_heartbeat_at"]
        by_site.setdefault((m["plot"], m["sub_plot"]), []).append({
            "id": m["machine_id"], "version": m["cur_version"], "heartbeat": stamp(t),
            "online": bool(t and dt.timedelta(0) <= now - t <= dt.timedelta(minutes=offline_minutes))})
    tags = {r["rule_code"]: r["tag"] or r["scene"] or r["rule_code"] for r in
            db.query(conn, "SELECT rule_code,scene,tag FROM ai_inspection_rule WHERE is_deleted=0")}
    where, point_args = "", ()
    if plot:
        # Keep the plot switcher populated without decrypting the whole fleet.
        if not estate:
            directory = db.query(conn, "SELECT DISTINCT plot,sub_plot FROM ai_inspection_point "
                                        "WHERE is_deleted=0 AND plot<>''")
            registered_sites.extend(digital_scope.filter_plots(directory, digital_plots))
        where, point_args = " AND plot=%s", (plot,)
    elif digital_plots is not None:
        point_args = tuple(sorted(digital_plots))
        where = " AND plot IN (" + db.placeholders(len(point_args)) + ")" if point_args else " AND 0=1"
    points = db.query(conn, "SELECT record_id, plot, sub_plot, name, auto_no, scene, rule_code, rule_codes_json, "
                           "record_type, fs_status, status, last_ok_at, last_fail_at, synced_at, "
                           f"CASE WHEN {CURRENT_SUMMARY} THEN SUBSTR(inventory_enc,65) END AS summary_enc, "
                           f"CASE WHEN NOT COALESCE({CURRENT_SUMMARY},0) THEN fields_enc END AS fields_enc "
                           "FROM ai_inspection_point WHERE is_deleted=0" + where +
                           " ORDER BY (plot=''), plot, sub_plot, name, record_id", point_args)
    points = digital_scope.filter_plots(points, digital_plots)
    runtime_rows, runtime_available = point_runtime.read_all(conn, plot)
    samples = {r['record_id']:r for r in runtime_rows}
    all_rows = []
    for p in points:
        unreadable = False
        try:
            c = (_cached_summary(ctx.vault, p["summary_enc"]) if p["summary_enc"]
                 else connection_summary(connection(ctx.vault.open(p["fields_enc"]))))
        except Exception:
            c, unreadable = connection({}), True
        hosts = by_site.get((p["plot"], p["sub_plot"]), [])
        history = sample = samples.get(p['record_id'])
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
        state = ('unlaunched' if track_rollout and (p['plot'],p['sub_plot']) not in reported_pairs
                 else classify(p))
        state, reason, analysis, runtime_error = runtime_labels(state, sample, hosts)
        # 不返回原始字段、完整 RTSP 或错误原文（旧日志可能含明文密码）。
        link = connection_status(state, p, history)
        codes = effective_codes(p)
        all_rows.append({"rule_codes": codes, "tags": [tags.get(code, code) for code in codes],
            "id": p["record_id"], "name": p["name"], "code": p["auto_no"],
            "plot": p["plot"], "sub_plot": p["sub_plot"], "scene": p["scene"] or "未分类",
            "rule_code": p["rule_code"], "record_type": p["record_type"],
            "brand": c["brand"] or "未登记", "ip": c["ip"], "port": c["port"], "channel": c["channel"],
            "has_username": bool(c["username"]), "has_password": bool(c["password"]),
            "has_stream": c["has_stream"], "fields_unreadable": unreadable,
            "connection_status": link, "connection_label": CONNECTION_LABELS[link],
            "status": state, "status_label": LABELS[state], "configured_status": p["fs_status"] or "未设置",
            "last_ok": stamp(p["last_ok_at"]), "last_fail": stamp(p["last_fail_at"]),
            "heartbeat_at": stamp(max((t for t in (p["last_ok_at"], p["last_fail_at"], sample["heartbeat_at"] if sample else None) if t), default=None)),
            "last_ai_at": stamp(sample['last_ai_at']) if sample else None,
            "runtime_at": stamp(sample['checked_at']) if sample else None,
            "runtime_detail": runtime_detail(state, reason, analysis),
            "runtime_error_detail": safe_error(sample.get("error_detail"), c) if sample else "",
            "runtime_error": runtime_error, "offline_reason": reason, "analysis_status": analysis,
            "validity": p['status'] or p['fs_status'] or '未设置',
            "synced_at": stamp(p["synced_at"]), "machines": hosts,
            "eligible": eligible, "missing": missing})
    # q 只搜索非秘密字段，避免用搜索推断账号密码。
    needle = q.strip().casefold()
    rows = [r for r in all_rows if (not plot or r["plot"] == plot)
            and (sub_plot is None or r["sub_plot"] == sub_plot)
            and (not brand or r["brand"] == brand) and (not scene or (scene[4:] in r["rule_codes"] if scene.startswith("tag:") else r["scene"] == scene))
            and (not status or r["status"] == status or r["runtime_detail"] == status or
                 (status == "offline_total" and r["connection_status"] == "offline")
                 or (status == "never_online" and r["connection_status"] == "unlaunched"))
            and (not incomplete or r["status"] == "incomplete")
            and (not needle or needle in " ".join(str(r[k]) for k in ("name", "code", "id", "ip", "plot", "sub_plot", "brand")).casefold())]
    page_rows = rows[(page - 1) * size:page * size]
    add_page_details(conn, ctx.vault, page_rows)
    if estate:
        return {"rows": page_rows, "total": len(rows), "page": page, "size": size}
    scope_rows = [r for r in all_rows if (not plot or r['plot']==plot) and (sub_plot is None or r['sub_plot']==sub_plot)]
    site_pairs = {(r["plot"], r["sub_plot"]) for r in registered_sites + all_rows if r["plot"]}
    selected, sites, misjudge_analysis, terminals = {}, [], {}, []
    unlaunched_plots, order_sites = [], []
    if include_stats:
        counts = Counter(r["status"] for r in scope_rows)
        links = Counter(r["connection_status"] for r in scope_rows)
        groups = {}
        for r in scope_rows:
            key = r["plot"]
            group = groups.setdefault(key, {"plot": key, "project": projects.get(key, ""), "sub_plot": "", "total": 0,
                "unknown": 0, "healthy": 0, "offline": 0, "incomplete": 0, "unlaunched": 0,
                "offline_total": 0, "never_online": 0, "missing": 0, "machines": [], "sub_plots": []})
            ids = {m["id"] for m in group["machines"]}
            group["machines"].extend(m for m in r["machines"] if m["id"] not in ids)
            if r["sub_plot"] and r["sub_plot"] not in group["sub_plots"]:
                group["sub_plots"].append(r["sub_plot"])
            group["total"] += 1
            group[r["status"]] += 1
            group["offline_total"] += r["connection_status"] == "offline"
            group["never_online"] += r["connection_status"] == "unlaunched"
            group["missing"] += bool(r["missing"])
        # The map counts events once, independently of dispatch attempts and order rows.
        open_events = {}
        if groups:
            query = ("SELECT plot, COUNT(*) AS pending_events, MAX(alarm_count) AS peak_alarms "
                     "FROM ai_inspection_event WHERE status='open' AND is_misjudge=0 "
                     f"AND plot IN ({db.placeholders(len(groups))})")
            params = list(groups)
            if sub_plot is not None:
                query += " AND sub_plot=%s"
                params.append(sub_plot)
            open_events = {r["plot"]: r for r in db.query(conn, query + " GROUP BY plot", tuple(params))}
        day = dict(detected=0, awaiting=0, processing=0, closed=0, types={}, alerts=[])
        if groups:
            scope = f" AND plot IN ({db.placeholders(len(groups))})"
            if sub_plot is not None:
                scope += " AND sub_plot=%s"
            recent = db.query(conn, "SELECT plot, point_name, rule_name, scene, matched_rule_codes_json, alarm_count, last_alarm_at "
                              "FROM ai_inspection_event WHERE status='open' AND is_misjudge=0" + scope +
                              " ORDER BY last_alarm_at DESC LIMIT 50", tuple(params))
            day["alerts"] = [dict(plot=r["plot"], point=r["point_name"], name="、".join(event_tags(r, tags)),
                                  alarms=r["alarm_count"], at=stamp(r["last_alarm_at"])) for r in recent]
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            daily = db.query(conn, "SELECT plot, rule_name, scene, matched_rule_codes_json, status, "
                             "CASE WHEN EXISTS(SELECT 1 FROM ai_inspection_order o WHERE o.event_id=e.event_id "
                             "AND o.state='created' AND o.sent_at IS NOT NULL) THEN 1 ELSE 0 END AS sent, "
                             "COUNT(*) AS amount FROM ai_inspection_event e WHERE is_misjudge=0 "
                             "AND first_alarm_at>=%s AND first_alarm_at<%s" + scope +
                             " GROUP BY plot, rule_name, scene, matched_rule_codes_json, status, sent", (start,start+dt.timedelta(days=1),*params))
            for r in daily:
                key = "closed" if r["status"] == "closed" else "processing" if r["sent"] else "awaiting"
                amount = int(r["amount"])
                site_day = groups[r["plot"]].setdefault("inspection_day", dict(detected=0, awaiting=0, processing=0, closed=0))
                site_day[key] += amount
                site_day["detected"] += amount
                day[key] += amount
                day["detected"] += amount
                for category in event_tags(r, tags):
                    day["types"][category] = day["types"].get(category, 0) + amount
        for group in groups.values():
            group.setdefault("inspection_day", dict(detected=0, awaiting=0, processing=0, closed=0))
            event = open_events.get(group["plot"], {})
            group["pending_events"] = int(event.get("pending_events") or 0)
            group["peak_alarms"] = int(event.get("peak_alarms") or 0)
        sites = sorted(groups.values(), key=lambda g: (-g["offline_total"], -g["total"], g["plot"], g["sub_plot"]))
        distinct_hosts = {
            m["id"]: dict(m, plot=site_plot, sub_plot=site_sub_plot)
            for (site_plot, site_sub_plot), hosts in by_site.items()
            if (not plot or site_plot == plot) and (sub_plot is None or site_sub_plot == sub_plot)
            for m in hosts
        }
        terminals = sorted(distinct_hosts.values(), key=lambda m: (m["plot"], m["sub_plot"], m["id"]))
        rollout_sites = {site_plot for site_plot, site_sub in site_pairs
                         if (not plot or site_plot == plot) and (sub_plot is None or site_sub == sub_plot)}
        reported_sites = {m["plot"] for m in machines if m["last_heartbeat_at"]
                          and (sub_plot is None or m["sub_plot"] == sub_plot)}
        unlaunched_plots = sorted(rollout_sites - reported_sites)
        offline_count = sum(bool(m["heartbeat"]) and not m["online"] for m in terminals)
        selected = {k: counts.get(k, 0) for k in LABELS}
        detail_counts = Counter(r["runtime_detail"] for r in scope_rows)
        from . import daily_analysis
        selected["daily_analysis"] = daily_analysis.summary(scope_rows, now, groups)
        day["analysis"] = {tags.get(code, code): totals for code, totals in
                           (selected["daily_analysis"] or {}).pop("by_rule", {}).items()}
        day["coverage"] = dict(Counter(tag for r in scope_rows for tag in r["tags"]))
        selected["inspection_day"] = day
        selected["runtime_details"] = {parent: {label: detail_counts[label] for label in labels}
                                       for parent, labels in RUNTIME_DETAILS.items()}
        selected.update(total=len(scope_rows), sites=len(rollout_sites) if track_rollout else sum(bool(g['plot']) for g in sites),
                        eligible=counts['healthy']+counts['offline']+counts['unknown'],
                        offline_total=links['offline'], never_online=links['unlaunched'],
                        dropped_reasons=dict(Counter(r['runtime_detail'] for r in scope_rows
                                                     if r['connection_status']=='offline')),
                        runtime_reported=sum(bool(r['runtime_at']) for r in scope_rows),
                        missing_plot=sum(not r["plot"] for r in scope_rows), machines=len(distinct_hosts), machines_online=sum(m["online"] for m in distinct_hosts.values()),
                        machines_offline=offline_count, machines_unlaunched=sum(not m["heartbeat"] for m in terminals),
                        unlaunched_plots=len(unlaunched_plots))
        conditions = ["o.state='created'", "o.sent_at IS NOT NULL"]
        args = []
        if digital_plots is not None:
            names = sorted(digital_plots)
            conditions.append("e.plot IN (" + ",".join(["%s"] * len(names)) + ")" if names else "1=0")
            args.extend(names)
        if plot:
            conditions.append('e.plot=%s')
            args.append(plot)
        if sub_plot is not None:
            conditions.append('e.sub_plot=%s')
            args.append(sub_plot)
        order_scope = (
            " FROM ai_inspection_order o JOIN ai_inspection_event e ON e.event_id=o.event_id WHERE "
            + ' AND '.join(conditions)
        )
        order_sites = db.query(conn, "SELECT e.plot, COUNT(*) AS dispatched_orders, "
            "SUM(CASE WHEN o.handling_status=1 THEN 1 ELSE 0 END) AS completed_orders, "
            "SUM(CASE WHEN COALESCE(o.handling_status,0)=0 THEN 1 ELSE 0 END) AS in_progress_orders, "
            "SUM(CASE WHEN o.handling_status=2 THEN 1 ELSE 0 END) AS ai_misjudged"
            + order_scope + " GROUP BY e.plot", tuple(args))
        for name in ("dispatched_orders", "completed_orders", "in_progress_orders", "ai_misjudged"):
            selected[name] = sum(int(row[name] or 0) for row in order_sites)
        selected['feedback_available'] = bool(selected["completed_orders"] or selected["ai_misjudged"])
        selected['ai_misjudge_rate'] = selected['ai_misjudged']/selected['dispatched_orders'] if selected['dispatched_orders'] and selected['feedback_available'] else None
        selected["dispatched_by_category"] = dispatched_categories(conn, order_scope, tuple(args))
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
            "sites": sites, "order_sites": order_sites, "terminals": terminals, "unlaunched_plots": unlaunched_plots, "rows": page_rows, "total": len(rows), "page": page, "size": size,
            "options": {"projects": sorted(set(projects.values())), "plots": sorted({site_plot for site_plot,_ in site_pairs}),
                        "sub_plots": sorted({site_sub for site_plot,site_sub in site_pairs if not plot or site_plot == plot}),
                        "brands": sorted({r["brand"] for r in all_rows}), "scenes": sorted({r["scene"] for r in all_rows}),
                        "tags": {code: tags.get(code, code) for code in sorted({c for r in all_rows for c in r["rule_codes"]})}}}


def add_page_details(conn, vault, rows):
    if not rows:
        return
    ids = tuple(row["id"] for row in rows)
    dispatched = {row["point_record_id"]: row for row in db.query(conn,
        "SELECT e.point_record_id, MAX(o.sent_at) AS last_dispatch_at, COUNT(*) AS sent_count, "
        "SUM(CASE WHEN o.handling_status=1 THEN 1 ELSE 0 END) AS done_count, "
        "SUM(CASE WHEN COALESCE(o.handling_status,0)=0 THEN 1 ELSE 0 END) AS pending_count, "
        "SUM(CASE WHEN o.handling_status=2 THEN 1 ELSE 0 END) AS ai_misjudged FROM ai_inspection_order o "
        "JOIN ai_inspection_event e ON e.event_id=o.event_id "
        "WHERE o.state='created' AND o.sent_at IS NOT NULL AND e.point_record_id<>'' "
        f"AND e.point_record_id IN ({db.placeholders(len(ids))}) GROUP BY e.point_record_id", ids)}
    offline_ids = tuple(row["id"] for row in rows if row["status"] == "offline")
    errors = {}
    if offline_ids:
        details = db.query(conn, "SELECT record_id,fields_enc,err_log FROM ai_inspection_point "
                           f"WHERE record_id IN ({db.placeholders(len(offline_ids))}) AND is_deleted=0 "
                           "AND err_log<>''", offline_ids)
        for detail in details:
            try:
                camera = connection(vault.open(detail["fields_enc"]))
                errors[detail["record_id"]] = safe_error(detail["err_log"], camera)
            except (RuntimeError, ValueError, TypeError, AttributeError):
                # A legacy raw log may contain credentials whose value we can't verify.
                continue
    for row in rows:
        order = dispatched.get(row["id"], {})
        row.update(last_dispatch_at=stamp(order.get("last_dispatch_at")),
                   sent_count=int(order.get("sent_count",0)), done_count=int(order.get("done_count",0)),
                   pending_count=int(order.get("pending_count",0)),
                   ai_misjudged=int(order.get("ai_misjudged", 0)), error_log=errors.get(row["id"], ""))


def credentials(conn, ctx, record_id):
    row = db.one(conn, "SELECT plot,fields_enc FROM ai_inspection_point WHERE record_id=%s AND is_deleted=0", (record_id,))
    allowed = digital_scope.plots(conn)
    if row is None or (allowed is not None and row["plot"] not in allowed):
        return None
    c = connection(ctx.vault.open(row["fields_enc"]))
    return {"username": c["username"], "password": c["password"]}
