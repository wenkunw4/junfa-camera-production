"""独立管理台：复用看板管理员会话，运维令牌只在服务端使用。"""
from __future__ import annotations

import logging
import re

import requests
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response

from .auth import CurrentUser, load_user, require_admin

router = APIRouter(prefix="/api/manage", tags=["management"])
log = logging.getLogger("management.audit")


def require_management_admin(user: CurrentUser = Depends(require_admin)):
    if user.source not in ("local", "camera_feishu"):
        raise HTTPException(403, "请使用管理端账号登录")
    return user


def call_hub(request: Request, path: str, method="GET", params=None):
    reader = getattr(request.app.state, "management_reader", None)
    if reader is not None and not path.startswith("preview/") and not path.endswith("/rounds"):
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
            page: int = Query(1, ge=1), size: int = Query(25, ge=1, le=100),
            user: CurrentUser = Depends(load_user)):
    functional = user.source == "camera_feishu" and user.role == "overview"
    if not functional and not (user.is_admin and user.source in ("local", "camera_feishu")):
        raise HTTPException(403, "没有地块点位明细查看权限")
    params = dict(plot=plot, project=project, brand=brand, scene=scene, status=status, q=q, page=page, size=size, incomplete=incomplete, include_stats=include_stats)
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

@router.get("/cameras/{record_id}/rounds")
def camera_rounds(record_id: str, request: Request, user: CurrentUser = Depends(require_management_admin)):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", record_id):
        raise HTTPException(422, "点位标识无效")
    return JSONResponse(call_hub(request, f"cameras/{record_id}/rounds"), headers={"Cache-Control": "no-store"})
