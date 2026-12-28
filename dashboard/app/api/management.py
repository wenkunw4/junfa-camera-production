"""独立管理台：复用看板管理员会话，运维令牌只在服务端使用。"""
from __future__ import annotations

import logging
import re

import requests
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from .. import db
from ..config import ROOT
from .auth import CurrentUser, load_user, require_admin

router = APIRouter(prefix="/api/manage", tags=["management"])
log = logging.getLogger("management.audit")


def require_management_admin(user: CurrentUser = Depends(require_admin)):
    if user.source not in ("local", "camera_feishu"):
        raise HTTPException(403, "请使用管理端账号登录")
    return user


def require_management_viewer(user: CurrentUser = Depends(load_user)):
    if not ((user.source == "local" and user.is_admin)
            or (user.source == "camera_feishu" and user.role in ("admin", "overview"))):
        raise HTTPException(403, "没有态势大屏查看权限")
    return user


def call_hub(request: Request, path: str, method="GET", params=None):
    reader = getattr(request.app.state, "management_reader", None)
    if reader is not None and path not in ("inspection-execution", "camera-skips") and not path.startswith("preview/") and not path.endswith("/rounds"):
        return reader(path, method=method, params=params)
    cfg = request.app.state.cfg.api
    if not cfg.hub_base or not cfg.hub_admin_token:
        raise HTTPException(503, "管理台尚未连接中台，请配置 DASH_HUB_BASE 和 DASH_HUB_ADMIN_TOKEN")
    try:
        response = requests.request(method, cfg.hub_base.rstrip("/") + "/admin/" + path,
            params=params, headers={"Authorization": "Bearer " + cfg.hub_admin_token},
            timeout=(5, 30), allow_redirects=False)
    except requests.RequestException:
        raise HTTPException(502, "中台暂不可达，请稍后重试") from None
    try:
        if path == "inspection-execution" and response.status_code == 503:
            raise HTTPException(503, "暂无执行快照，请检查中台调度服务，启动后约一分钟再试")
        if response.status_code == 404:
            raise HTTPException(404, "中台接口或摄像头不存在，请检查中台是否已升级")
        if path.startswith("preview/") and response.status_code in (409, 429):
            raise HTTPException(response.status_code, response.json().get("detail", "实时预览暂不可用"))
        if response.status_code == 422:
            raise HTTPException(422, "筛选条件无效")
        if response.status_code != 200:
            raise HTTPException(502, "中台请求未成功，请检查服务和管理台连接配置")
        try:
            return response.json()
        except ValueError:
            raise HTTPException(502, "中台返回格式异常") from None
    finally:
        response.close()


@router.get("/overview")
def overview(request: Request, plot: str = "", sub_plot: str | None = None,
             user: CurrentUser = Depends(load_user)):
    if not ((user.source == "local" and user.is_admin)
            or (user.source == "camera_feishu" and user.role in ("admin", "overview"))):
        raise HTTPException(403, "没有运行总览权限")
    params = dict(plot=plot, size=1, include_stats=True)
    if sub_plot is not None:
        params["sub_plot"] = sub_plot
    data = call_hub(request, "cameras", params=params)
    options = data.get("options", {})
    return JSONResponse(dict(summary=data["summary"], sync=data.get("sync"), brands=data.get("brands", []),
                             options={key:options.get(key, []) for key in ("plots", "sub_plots")},
                             source=data.get("source")), headers={"Cache-Control":"no-store"})


@router.get("/cameras")
def cameras(request: Request, plot: str = "", project: str = "", sub_plot: str | None = None,
            brand: str = "", scene: str = "", status: str = "", incomplete: bool = False, include_stats: bool = True, q: str = Query("", max_length=200),
            page: int = Query(1, ge=1), size: int = Query(25, ge=1, le=500), estate: bool = False,
            user: CurrentUser = Depends(load_user)):
    functional = user.source == "camera_feishu" and user.role == "overview"
    if not functional and not (user.is_admin and user.source in ("local", "camera_feishu")):
        raise HTTPException(403, "没有地块点位明细查看权限")
    params = dict(plot=plot, project=project, brand=brand, scene=scene, status=status, q=q, page=page, size=size, incomplete=incomplete, include_stats=include_stats)
    if (estate and (not plot or include_stats)) or (not estate and size > 100):
        raise HTTPException(422, "请按地块读取沙盘点位")
    if estate:
        params["estate"] = True
    if sub_plot is not None:
        params["sub_plot"] = sub_plot
    data = call_hub(request, "cameras", params=params)
    if functional:
        data.pop("misjudge_analysis", None)
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@router.post("/cameras/{record_id}/credentials")
def credentials(record_id: str, request: Request, user: CurrentUser = Depends(require_management_admin)):
    # 浏览器必须显式发起同源请求；不接受表单、跨域请求或任意路径。
    if request.headers.get("X-Admin-Intent") != "reveal" or request.headers.get("Sec-Fetch-Site") == "cross-site":
        raise HTTPException(403, "请从管理后台查看凭据")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", record_id):
        raise HTTPException(422, "摄像头标识无效")
    data = call_hub(request, f"cameras/{record_id}/credentials", method="POST")
    log.info("camera_credentials_read user_id=%s record_id=%s", user.id, record_id)
    return JSONResponse(data, headers={"Cache-Control": "no-store"})

@router.post("/preview/{point}")
def preview_select(point: str, request: Request, user: CurrentUser = Depends(require_management_admin)):
    if request.headers.get("X-Admin-Intent") != "preview" or request.headers.get("Sec-Fetch-Site") == "cross-site":
        raise HTTPException(403, "请从管理后台打开预览")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", point):
        raise HTTPException(422, "点位编号无效")
    return JSONResponse(call_hub(request, f"preview/{point}", method="POST"), headers={"Cache-Control": "no-store"})


@router.get("/preview/{point}/{session_id}/{part}")
def preview_read(point: str, session_id: str, part: str, request: Request,
                 user: CurrentUser = Depends(require_management_admin)):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", point) or not re.fullmatch(r"[\w-]{24}", session_id, re.ASCII):
        raise HTTPException(422, "预览标识无效")
    if part != "init" and not re.fullmatch(r"[0-9]{1,8}", part):
        raise HTTPException(422, "媒体分片编号无效")
    cfg = request.app.state.cfg.api
    if not cfg.hub_base or not cfg.hub_admin_token:
        raise HTTPException(503, "管理台尚未连接试点中台")
    try:
        with requests.get(f"{cfg.hub_base.rstrip('/')}/admin/preview/{point}/{session_id}/{part}",
                          headers={"Authorization": "Bearer " + cfg.hub_admin_token},
                          timeout=(3, 5), allow_redirects=False) as upstream:
            if upstream.status_code != 200:
                raise HTTPException(404, "预览分片未就绪")
            return Response(upstream.content, media_type="video/mp4", headers={"Cache-Control": "no-store"})
    except requests.RequestException:
        raise HTTPException(502, "试点中台暂不可达") from None

@router.get("/inspection-execution")
def inspection_execution(request: Request, owner: str | None = None,
                         user: CurrentUser = Depends(require_management_admin)):
    data = call_hub(request, "inspection-execution", params={"owner": owner} if owner else None)
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@router.get("/camera-skips")
def camera_skips(request: Request, plot: str, sub_plot: str | None = None,
                 user: CurrentUser = Depends(require_management_admin)):
    params = {"plot": plot}
    if sub_plot is not None:
        params["sub_plot"] = sub_plot
    return JSONResponse(call_hub(request, "camera-skips", params=params), headers={"Cache-Control": "no-store"})


@router.get("/cameras/{record_id}/rounds")
def camera_rounds(record_id: str, request: Request, user: CurrentUser = Depends(require_management_admin)):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", record_id):
        raise HTTPException(422, "点位标识无效")
    return JSONResponse(call_hub(request, f"cameras/{record_id}/rounds"), headers={"Cache-Control": "no-store"})


def hub_jpeg(request, path, params=None):
    cfg = request.app.state.cfg.api
    if not cfg.hub_base or not cfg.hub_admin_token:
        raise HTTPException(503, "中台图片接口未配置")
    try:
        with requests.get(cfg.hub_base.rstrip("/") + "/admin/" + path, params=params,
                          headers={"Authorization": "Bearer " + cfg.hub_admin_token},
                          timeout=(4, 15), allow_redirects=False) as resp:
            if resp.status_code == 404:
                raise HTTPException(404, "图片不存在或已过保留期")
            if resp.status_code != 200 or not resp.content.startswith(b"\xff\xd8"):
                raise HTTPException(502, "图片读取失败")
            return Response(resp.content, media_type="image/jpeg", headers={"Cache-Control":"private, no-store"})
    except requests.RequestException:
        raise HTTPException(502, "中台图片暂不可用") from None


@router.get("/cameras/{record_id}/rounds/{seq}/image")
def round_image(record_id: str, seq: int, at: int, request: Request, marked: bool = True,
                user: CurrentUser = Depends(require_management_admin)):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", record_id):
        raise HTTPException(422, "点位标识无效")
    return hub_jpeg(request, f"cameras/{record_id}/rounds/{seq}/image", dict(at=at, marked=marked))


@router.get("/map-geo")
def map_geo(user: CurrentUser = Depends(require_management_viewer)):
    path = ROOT / "web" / "data" / "kunming.geojson"
    if not path.is_file():
        raise HTTPException(404, "地图底图文件不存在")
    return FileResponse(path, media_type="application/geo+json",
                        headers={"Cache-Control": "private, max-age=3600"})


def _read_map_meta(db_cfg) -> dict:
    coords: dict[str, dict] = {}
    if db_cfg is None or not getattr(db_cfg, "host", ""):
        return {"coords": coords}
    with db.session(db_cfg, autocommit=True) as conn:
        try:
            geo_rows = db.query(
                conn,
                "SELECT std_site, MAX(NULLIF(TRIM(district), '')) AS district, "
                "MAX(NULLIF(TRIM(project), '')) AS project, "
                "AVG(lng) AS lng, AVG(lat) AS lat "
                "FROM dash_site WHERE lng IS NOT NULL AND lat IS NOT NULL "
                "AND TRIM(COALESCE(std_site, '')) <> '' GROUP BY std_site",
            )
        except Exception:  # noqa: BLE001
            geo_rows = []
        for row in geo_rows:
            plot = (row.get("std_site") or "").strip()
            if not plot:
                continue
            coords[plot] = {
                "lng": round(float(row["lng"]), 6),
                "lat": round(float(row["lat"]), 6),
                "district": (row.get("district") or "").strip(),
                "project": (row.get("project") or "").strip(),
            }
        try:
            proj_rows = db.query(conn, "SELECT plot, project FROM ai_inspection_plot_project")
        except Exception:  # noqa: BLE001
            proj_rows = []
        for row in proj_rows:
            plot = (row.get("plot") or "").strip()
            project = (row.get("project") or "").strip()
            if plot and project and plot in coords:
                coords[plot]["project"] = project
    return {"coords": coords}


@router.get("/map-meta")
def map_meta(request: Request, user: CurrentUser = Depends(require_management_viewer)):
    db_cfg = getattr(getattr(request.app.state, "cfg", None), "db", None)
    try:
        payload = _read_map_meta(db_cfg)
    except Exception:  # noqa: BLE001
        log.warning("map_meta_read_failed")
        payload = {"coords": {}}
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})
