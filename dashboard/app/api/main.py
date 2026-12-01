"""FastAPI 应用。端口 13520，避开已占用的 8000/8001/8326/8521。"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import logging
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .. import db
from ..config import ROOT, load
from ..feishu import Feishu
from . import queries as q
from .feishu_auth import router as feishu_router
from .hub_maintenance import router as hub_maintenance_router
from .management_session import install_management_session
from .management import router as management_router
from .config_maintenance import router as config_maintenance_router
from .department_plots import router as department_plot_router
from .point_maintenance import enabled as point_maintenance_enabled, router as point_maintenance_router
from .auth import (POINT_API, POINT_COOKIE, COOKIE, CurrentUser, load_user, make_session, require_admin,
                   hash_password, verify_password, assert_site_allowed, effective_user)

log = logging.getLogger("api")

app = FastAPI(title="AI 巡检业务看板", docs_url=None, redoc_url=None)
install_management_session(app)
app.include_router(management_router)
app.include_router(hub_maintenance_router)
app.include_router(config_maintenance_router)
app.include_router(department_plot_router)
app.include_router(point_maintenance_router)


@app.middleware("http")
async def browser_cache_policy(request: Request, call_next):
    path = request.url.path
    shell = path in {"/", "/index.html", "/app.js", "/map.js", "/charts.js", "/app.css", "/login.css"}
    if shell:
        # 旧发布包的静态文件 mtime 相同；不能让旧条件请求误命中 304。
        request.scope["headers"] = [(k, v) for k, v in request.scope["headers"]
                                    if k.lower() not in (b"if-none-match", b"if-modified-since")]
    response = await call_next(request)
    if shell or path in {"/api/me", "/api/login", "/api/logout"} or path.startswith(("/api/auth/", "/manage", "/api/manage/", "/api/point-maintenance")):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.on_event("startup")
def _startup() -> None:
    cfg = load()
    if not cfg.api.secret_key:
        cfg.api.secret_key = secrets.token_hex(32)
        log.warning("未设置 DASH_SECRET_KEY，本次使用临时密钥，重启后会话失效")
    app.state.cfg = cfg
    app.state.feishu = Feishu(cfg.feishu)
    log.info("看板 API 启动，库 %s@%s，飞书免登 %s",
             cfg.db.database, cfg.db.host,
             "开" if cfg.api.feishu_login and cfg.feishu.app_id else "关")
    threading.Thread(target=_project_hub, name="hub-projector", daemon=True).start()


def _project_hub() -> None:
    """中台事件投影放在后台。读请求里做的话，每个页面都会写一遍库。"""
    while True:
        try:
            with db.session(app.state.cfg.db, autocommit=True) as c:
                from ..hub_records import refresh
                refresh(c)
        except Exception:  # noqa: BLE001
            log.warning("中台事件投影失败", exc_info=True)
        time.sleep(30)


def conn_dep():
    # 只读查询走连接池，避免每请求一次 0.26s 的远程握手。
    with db.session(app.state.cfg.db, autocommit=True) as c:
        yield c


def _filters(date_from: dt.date | None = Query(None, alias="from"),
             date_to: dt.date | None = Query(None, alias="to"),
             project: str | None = None, std_site: str | None = None,
             sub_site: str | None = None, scene: str | None = None,
             filtered_site_id: int | None = Query(None, alias="site_id", ge=1),
             user: CurrentUser = Depends(load_user), c=Depends(conn_dep)) -> q.Filters:
    if date_to == dt.date.max:
        raise HTTPException(422, "结束日期超出支持范围")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(422, "开始日期不能晚于结束日期")
    if date_from and date_to and (date_to - date_from).days > 3660:
        raise HTTPException(422, "日期范围不能超过十年")
    if date_from or date_to:
        limit = q.available_date_limit(c, user)
        if limit is None:
            raise HTTPException(422, "当前暂无可筛选的已同步日期")
        if any(value and value > limit for value in (date_from, date_to)):
            raise HTTPException(422, f"数据更新至 {limit.isoformat()}，请选择该日或之前的日期")
    return q.Filters(date_from.isoformat() if date_from else None,
                     date_to.isoformat() if date_to else None,
                     project, std_site, sub_site, scene, filtered_site_id)


# ───────────────────── 健康与登录 ─────────────────────

@app.get("/api/health")
def health() -> dict:
    try:
        with db.session(app.state.cfg.db) as c:
            db.scalar(c, "SELECT 1")
        return {"ok": True, "time": dt.datetime.now().isoformat(timespec="seconds")}
    except Exception as e:                        # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(e)[:200]}, status_code=503)


@app.post("/api/login")
async def login(request: Request, response: Response) -> dict:
    body = await request.json()
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""
    cfg = app.state.cfg
    with db.session(cfg.db, autocommit=True) as c:
        u = db.one(c, "SELECT * FROM dash_user WHERE username=%s AND is_active=1",
                   (username,))
        if not u or not verify_password(password, u["pwd_hash"]):
            raise HTTPException(401, "用户名或密码错误")
        db.execute(c, "UPDATE dash_user SET last_login=%s WHERE id=%s",
                   (dt.datetime.now(), u["id"]))
        u = effective_user(c, u)
    token = make_session(u, cfg.api.secret_key, cfg.api.session_hours)
    response.delete_cookie(POINT_COOKIE, path="/")
    response.delete_cookie(POINT_COOKIE, path=POINT_API)
    response.set_cookie(COOKIE, token, httponly=True, samesite="lax",
                        max_age=cfg.api.session_hours * 3600, path="/")
    return {"username": u["username"], "display_name": u["display_name"],
            "role": u["role"], "token": token}


@app.post("/api/logout")
def logout(response: Response) -> dict:
    response.delete_cookie(COOKIE, path="/")
    response.delete_cookie(POINT_COOKIE, path="/")
    response.delete_cookie(POINT_COOKIE, path=POINT_API)
    return {"ok": True}


@app.get("/api/me")
def me(user: CurrentUser = Depends(load_user)) -> dict:
    return {"username": user.username, "display_name": user.display_name,
            "role": user.role, "source": user.source,
            "all_sites": user.all_sites, "site_count": len(user.site_ids),
            "grant_count": user.grant_count, "can_manage": user.is_admin and user.source in ("local", "camera_feishu"),
            "can_overview": user.role == "overview" and user.source == "camera_feishu"}


# ───────────────────── 业务查询 ─────────────────────

@app.get("/api/filters")
def filters(f: q.Filters = Depends(_filters), user: CurrentUser = Depends(load_user), c=Depends(conn_dep)) -> dict:
    return q.filter_options(c, user, f)


@app.get("/api/overview")
def overview(f: q.Filters = Depends(_filters),
             user: CurrentUser = Depends(load_user), c=Depends(conn_dep)) -> dict:
    return q.overview(c, user, f)


@app.get("/api/dashboard")
def dashboard(f: q.Filters = Depends(_filters), days: int = Query(7, ge=1, le=366),
              user: CurrentUser = Depends(load_user), c=Depends(conn_dep)) -> dict:
    return q.dashboard(c, user, f, days=days)


@app.get("/api/sites")
def sites(f: q.Filters = Depends(_filters),
          user: CurrentUser = Depends(load_user), c=Depends(conn_dep)) -> dict:
    return {"rows": q.site_compare(c, user, f)}


@app.get("/api/sites/{site_id}")
def site_detail(site_id: int, f: q.Filters = Depends(_filters),
                user: CurrentUser = Depends(load_user), c=Depends(conn_dep)) -> dict:
    return q.site_detail(c, user, site_id, f)


@app.get("/api/records")
def records(f: q.Filters = Depends(_filters), std_status: str | None = None,
            std_review: str | None = None, keyword: str | None = None, alarm_only: bool = False, misjudge_only: bool = False, handling_only: bool = False,
            min_level: int | None = Query(None, ge=1, le=5), page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=500),
            user: CurrentUser = Depends(load_user), c=Depends(conn_dep)) -> dict:
    return q.records_page(c, user, f, std_status=std_status, std_review=std_review,
                          keyword=keyword, min_level=min_level, alarm_only=alarm_only, misjudge_only=misjudge_only, handling_only=handling_only, page=page, size=size)


@app.get("/api/orders")
def orders(f: q.Filters = Depends(_filters), std_status: str | None = None, feedback_only: bool = False,
           min_level: int | None = Query(None, ge=1, le=5), page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=500),
           user: CurrentUser = Depends(load_user), c=Depends(conn_dep)) -> dict:
    return q.orders_page(c, user, f, std_status=std_status, min_level=min_level, feedback_only=feedback_only,
                         page=page, size=size)


@app.get("/api/points")
def points(f: q.Filters = Depends(_filters), days: int = Query(7, ge=1, le=366),
           user: CurrentUser = Depends(load_user), c=Depends(conn_dep)) -> dict:
    return q.point_grid(c, user, f, days=days)


@app.get("/api/map")
def site_map(f: q.Filters = Depends(_filters), days: int = Query(7, ge=1, le=366),
             user: CurrentUser = Depends(load_user), c=Depends(conn_dep)) -> dict:
    return q.site_map(c, user, f, days=days)


@app.post("/api/admin/site-geo")
async def set_site_geo(request: Request, admin: CurrentUser = Depends(require_admin)) -> dict:
    """标地块坐标。管理员在地图上点一下就调这个，47 个地块一次标完。"""
    body = await request.json()
    items = body if isinstance(body, list) else [body]
    n = 0
    with db.session(app.state.cfg.db, autocommit=True) as c:
        for it in items:
            sid = int(it["site_id"])
            db.execute(c, "UPDATE dash_site SET lng=%s, lat=%s, district=%s, "
                          "geo_source=%s WHERE id=%s",
                       (it.get("lng"), it.get("lat"), it.get("district"),
                        it.get("source") or "manual", sid))
            n += 1
    return {"updated": n}


@app.get("/api/freshness")
def freshness(user: CurrentUser = Depends(load_user), c=Depends(conn_dep)) -> dict:
    return q.freshness(c, user)


@app.get("/api/ops/hub")
def hub_ops(user: CurrentUser = Depends(require_admin), c=Depends(conn_dep)) -> dict:
    """机器心跳、飞书同步、天问工单队列。给信息部看中台是否在干活。"""
    from ..hub_records import ops_snapshot
    return ops_snapshot(c)


def _hub_photo(token: str):
    """token 形如 hub:<事件ID>:<first|latest|recovery>，图在中台，不在飞书。"""
    parts = token.split(":")
    cfg = app.state.cfg
    if len(parts) != 3 or not cfg.api.hub_base or not cfg.api.hub_admin_token:
        raise HTTPException(404, "中台图片未配置")
    _, event_id, kind = parts
    import requests
    url = cfg.api.hub_base.rstrip("/") + f"/admin/events/{event_id}/images/{kind}"
    response = requests.get(url, headers={"Authorization": "Bearer " + cfg.api.hub_admin_token}, timeout=30)
    if response.status_code != 200:
        raise HTTPException(502, "中台图片下载失败")
    return Response(response.content, media_type=response.headers.get("Content-Type", "image/jpeg"),
                    headers={"Cache-Control": "private, max-age=600"})


# ───────────────────── 截图代理 ─────────────────────

@app.get("/api/photo/{record_id}/{index}")
def photo(record_id: str, index: int, source_id: int | None = Query(None, ge=1),
          user: CurrentUser = Depends(load_user), c=Depends(conn_dep)):
    """记录权限与列表完全一致；source_id 消除不同源记录 ID 的歧义。"""
    w, args = q.Filters().where(user)
    w += " AND r.record_id=%s"
    args.append(record_id)
    if source_id is not None:
        w += " AND r.source_id=%s"
        args.append(source_id)
    rows = db.query(c, f"SELECT r.photo_tokens FROM {q.CURRENT_RECORDS} r WHERE {w} LIMIT 2", args)
    if len(rows) != 1 or not rows[0]["photo_tokens"]:
        raise HTTPException(404, "无截图或无权访问")
    row = rows[0]
    try:
        tokens = json.loads(row["photo_tokens"])
    except (ValueError, TypeError):
        raise HTTPException(404, "截图信息损坏")
    if not 0 <= index < len(tokens):
        raise HTTPException(404, "索引越界")
    token = tokens[index]
    if isinstance(token, str) and token.startswith("hub:"):
        return _hub_photo(token)
    url = app.state.feishu.media_download_url(token)
    if not url:
        raise HTTPException(502, "取截图链接失败")
    import requests
    r = requests.get(url, timeout=30, stream=True)
    if r.status_code != 200:
        r.close()
        raise HTTPException(502, "截图下载失败")
    def chunks():
        try:
            yield from r.iter_content(64 * 1024)
        finally:
            r.close()
    return StreamingResponse(chunks(),
                             media_type=r.headers.get("Content-Type", "image/jpeg"),
                             headers={"Cache-Control": "private, max-age=600"})


# ───────────────────── 导出 ─────────────────────

def _csv_stream(rows: list[dict], columns: list[tuple[str, str]]):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([label for _, label in columns])
    yield "﻿" + buf.getvalue()          # BOM，Excel 打开不乱码
    buf.seek(0), buf.truncate(0)
    for r in rows:
        def cell(value):
            if value is None:
                return ""
            if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
                return "'" + value
            return value
        w.writerow([cell(r.get(key)) for key, _ in columns])
        yield buf.getvalue()
        buf.seek(0), buf.truncate(0)


REC_COLS = [("src_created_at", "时间"), ("project", "项目"), ("std_site", "标准地块"),
            ("sub_site", "子地块"), ("location", "位置"), ("point_code", "点位"),
            ("point_alarm_records", "点位报警量"), ("rule_code", "规则"), ("scene", "场景"), ("ai_verdict", "AI判定"),
            ("ai_conclusion", "AI识别结论"), ("review_verdict", "复核结果"),
            ("raw_status", "状态"), ("is_misjudge", "是否属于AI误判"), ("handled_at", "处理完成时间（源时间减15分钟）"), ("handling_minutes", "处理耗时（分钟）"),
            ("alarm_times", "持续报警次数"),
            ("escalation_label", "升级层级"), ("order_nos", "关联工单")]
ORD_COLS = [("order_no", "工单编号"), ("src_created_at", "创建时间"),
            ("raw_status", "工单状态"), ("has_order_feedback", "工单反馈（1有/0无）"),
            ("has_ai_feedback", "AI误判反馈（1有/0无）"), ("project", "项目"), ("std_site", "标准地块"),
            ("sub_site", "子地块"), ("location", "位置"), ("scene", "场景"),
            ("handled_at", "处理完成时间（源时间减15分钟）"), ("handling_minutes", "处理耗时（分钟）"),
            ("alarm_times", "持续报警次数"), ("escalation_label", "升级层级"),
            ("owner", "责任人"), ("director", "地块主任"), ("proj_head", "项目总"),
            ("reason", "问题原因"), ("reason_detail", "原因详情")]


@app.get("/api/export/{kind}")
def export(kind: str, f: q.Filters = Depends(_filters), std_status: str | None = None,
           std_review: str | None = None, keyword: str | None = None, alarm_only: bool = False, misjudge_only: bool = False, handling_only: bool = False,
           feedback_only: bool = False,
           min_level: int | None = Query(None, ge=1, le=5), user: CurrentUser = Depends(load_user), c=Depends(conn_dep)):
    """导出受同一套权限约束，上限 20000 行。"""
    if kind not in ("records", "orders"):
        raise HTTPException(404, "未知导出类型")
    if kind == "records":
        rows, cols = [], REC_COLS
        page = 1
        while page <= 40:
            d = q.records_page(c, user, f, std_status=std_status, std_review=std_review,
                               keyword=keyword, min_level=min_level, alarm_only=alarm_only, misjudge_only=misjudge_only, handling_only=handling_only, page=page, size=500)
            rows += d["rows"]
            if len(rows) >= d["total"]:
                break
            page += 1
    else:
        rows, cols = [], ORD_COLS
        page = 1
        while page <= 40:
            d = q.orders_page(c, user, f, std_status=std_status, min_level=min_level, feedback_only=feedback_only,
                              page=page, size=500)
            rows += d["rows"]
            if len(rows) >= d["total"]:
                break
            page += 1
    name = f"{kind}_{dt.date.today():%Y%m%d}.csv"
    return StreamingResponse(_csv_stream(rows, cols), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


# ───────────────────── 用户管理 ─────────────────────

@app.post("/api/admin/users")
async def create_user(request: Request, admin: CurrentUser = Depends(require_admin)) -> dict:
    body = await request.json()
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""
    if len(username) < 2 or len(password) < 8:
        raise HTTPException(400, "用户名至少 2 位，密码至少 8 位")
    with db.session(app.state.cfg.db) as c:
        if db.one(c, "SELECT id FROM dash_user WHERE username=%s", (username,)):
            raise HTTPException(409, "用户名已存在")
        db.execute(c, "INSERT INTO dash_user (username, display_name, pwd_hash, role, "
                      "all_sites) VALUES (%s,%s,%s,%s,%s)",
                   (username, body.get("display_name") or username,
                    hash_password(password), body.get("role") or "viewer",
                    1 if body.get("all_sites") else 0))
        uid = db.scalar(c, "SELECT LAST_INSERT_ID()")
        for sid in body.get("site_ids") or []:
            db.execute(c, "INSERT INTO dash_grant (user_id,site_id,scene,origin,role_label) "
                          "VALUES (%s,%s,NULL,'manual','人工授权')", (uid, int(sid)))
    return {"id": uid, "username": username}


app.include_router(feishu_router)


@app.get("/api/auth/options")
def auth_options() -> dict:
    """前端据此决定显不显示「飞书登录」按钮。"""
    cfg = app.state.cfg
    return {"feishu": bool(cfg.api.feishu_login and cfg.feishu.app_id),
            "point_feishu": bool(cfg.api.feishu_login and cfg.feishu.app_id and point_maintenance_enabled()),
            "password": True}


# ───────────────────── 静态前端 ─────────────────────

WEB = ROOT / "web"
MANAGEMENT_WEB = ROOT / "management_web"
if MANAGEMENT_WEB.exists():
    app.mount("/manage", StaticFiles(directory=str(MANAGEMENT_WEB), html=True), name="management-web")
if WEB.exists():
    @app.get("/")
    def index():
        return FileResponse(WEB / "index.html")

    app.mount("/", StaticFiles(directory=str(WEB), html=True), name="web")
