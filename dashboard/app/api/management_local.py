"""Local authenticated management UI; production MySQL is queried in read-only transactions.

Intentionally does not import main.py: no projector, migration, sync or worker startup.
Start through tools/run_management.py with deployment credentials supplied locally.
"""
from __future__ import annotations

import contextlib
import logging
import secrets
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .. import db
from ..config import ROOT
from .hub_maintenance import router as hub_maintenance_router
from .management_session import install_management_session
from .management import router
from .config_maintenance import router as config_maintenance_router
from .department_plots import router as department_plot_router
from .point_maintenance import router as point_maintenance_router

log = logging.getLogger('management.local')


@contextlib.contextmanager
def readonly_connection(cfg):
    with db.session(cfg, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute('START TRANSACTION READ ONLY')
        try:
            yield conn
        finally:
            conn.rollback()


def create_app(cfg, data_key, *, point_live_test=False):
    # Repository namespace keeps hub's app package separate from dashboard.app.
    from ai_inspection_server.app import camera_inventory
    from ai_inspection_server.app.crypto import Vault

    if not cfg.db.host or not cfg.db.password:
        raise RuntimeError('缺少 DASH_DB_HOST / DASH_DB_PASS，请配置本地环境文件')
    vault = Vault(data_key)
    ctx = SimpleNamespace(vault=vault, cfg=SimpleNamespace(api=SimpleNamespace(heartbeat_offline_min=15)))
    session_key = secrets.token_hex(32)
    app = FastAPI(title='摄像头管理台 · 本地生产只读', docs_url=None, redoc_url=None)
    app.state.cfg = cfg
    app.state.point_preview = not point_live_test
    app.state.point_live_test = point_live_test
    cfg.api.secret_key = session_key
    if cfg.feishu.app_id and cfg.feishu.app_secret:
        from ..feishu import Feishu
        from .feishu_auth import feishu_callback, router as feishu_router
        app.state.feishu = Feishu(cfg.feishu)
        app.include_router(feishu_router)
        if cfg.api.feishu_redirect == "http://localhost:8765/callback":
            app.add_api_route("/callback", feishu_callback, methods=["GET"])
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['127.0.0.1','localhost','testserver'])

    @app.middleware('http')
    async def no_cache(request, call_next):
        if (not point_live_test and request.method not in ("GET", "HEAD", "OPTIONS")
                and request.url.path not in ("/api/manage/logout", "/api/logout", "/api/point-maintenance/logout")
                and not (request.url.path.startswith("/api/manage/cameras/")
                         and request.url.path.endswith("/credentials"))
                and request.url.path not in ("/api/login", "/api/manage/login", "/api/manage/password")):
            return Response(status_code=403)
        response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    def read_inventory(path, method='GET', params=None):
        try:
            with readonly_connection(cfg.db) as conn:
                if path == 'cameras' and method == 'GET':
                    params = params or {}
                    status = params.get('status')
                    if (status and status not in ('offline_total', 'never_online')
                            and status not in camera_inventory.LABELS
                            and not any(status in labels for labels in camera_inventory.RUNTIME_DETAILS.values())):
                        raise HTTPException(422, '状态筛选无效')
                    result = camera_inventory.snapshot(conn, ctx, **params)
                    result['source'] = 'production_mysql_readonly'
                    return result
                if method == 'POST' and path.startswith('cameras/') and path.endswith('/credentials'):
                    result = camera_inventory.credentials(conn, ctx, path.split('/')[1])
                    if result is None:
                        raise HTTPException(404, '摄像头不存在或已删除')
                    return result
                raise HTTPException(404, '接口不存在')
        except HTTPException:
            raise
        except Exception:
            # DB exceptions may contain connection details. Do not return or log raw exception.
            log.warning('production_inventory_read_failed')
            raise HTTPException(503, '生产数据读取失败，请检查连接、只读权限及数据密钥') from None

    app.state.management_reader = read_inventory

    install_management_session(app, local=True)
    app.include_router(router)
    app.include_router(hub_maintenance_router)
    app.include_router(config_maintenance_router)
    app.include_router(department_plot_router)
    app.include_router(point_maintenance_router)

    @app.get('/api/auth/options')
    def auth_options():
        return {'feishu':False, 'point_feishu':bool(cfg.api.feishu_login and cfg.feishu.app_id and cfg.feishu.app_secret)}

    @app.get('/')
    def root():
        return RedirectResponse('/manage/')

    app.mount('/manage',StaticFiles(directory=str(ROOT/'management_web'),html=True),name='management-web')
    return app
