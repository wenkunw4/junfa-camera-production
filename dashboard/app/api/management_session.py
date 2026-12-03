"""独立管理后台登录和密码维护。"""
import time

from fastapi import Depends, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool

from .. import db
from . import auth


def authenticate(cfg, username, password):
    account = auth.management_account(cfg.db, 'username', username)
    if not account or not account['is_active'] or not auth.verify_password(password, account['password_hash']):
        raise HTTPException(401, '用户名或密码错误')
    if account['role'] != 'admin':
        raise HTTPException(403, '需要管理员权限')
    return account


def install_management_session(app, *, local=False):
    async def login(request: Request, response: Response):
        if request.headers.get('Sec-Fetch-Site') == 'cross-site':
            raise HTTPException(403, '请从管理后台登录')
        body = await request.json()
        account = await run_in_threadpool(authenticate, request.app.state.cfg,
                                          (body.get('username') or '').strip(), body.get('password') or '')
        token = auth._sign(dict(uid=account['id'], aud='camera-management', exp=int(time.time())+3600,
                                credential_version=auth.credential_version(account)), request.app.state.cfg.api.secret_key)
        response.delete_cookie(auth.POINT_COOKIE,path='/')
        response.set_cookie(auth.MANAGEMENT_COOKIE, token,
                            httponly=True,samesite='strict',max_age=3600,path='/')
        user = auth.CurrentUser(account['id'], account['username'], account['role'], True, [],
                                display_name=account['display_name'])
        return {'ok':True, **me(user)}  # no last_login write

    def me(user=Depends(auth.load_user)):
        return dict(username=user.username,display_name=user.display_name,role=user.role, can_manage=user.is_admin, can_overview=user.role=="overview",
                    can_change_password=user.source=="local")

    @app.post('/api/manage/password')
    async def change_password(request: Request, response: Response,
                        user=Depends(auth.load_management_user)):
        if request.headers.get('Sec-Fetch-Site') == 'cross-site' or request.headers.get('X-Admin-Intent') != 'change-password':
            raise HTTPException(403, '请从管理后台修改密码')
        try:
            body = await request.json()
            current_password = body['current_password']
            new_password = body['new_password']
        except (ValueError, KeyError, TypeError):
            raise HTTPException(400, '请填写当前密码和新密码') from None
        if not isinstance(current_password, str) or not 1 <= len(current_password) <= 256:
            raise HTTPException(400, '当前密码格式无效')
        if not isinstance(new_password, str) or not 12 <= len(new_password) <= 256:
            raise HTTPException(400, '新密码须为 12 至 256 个字符')
        account = auth.management_account(request.app.state.cfg.db, 'id', user.id)
        if not account or not auth.verify_password(current_password, account['password_hash']):
            raise HTTPException(400, '当前密码错误')
        if current_password == new_password:
            raise HTTPException(400, '新密码必须与当前密码不同')
        conn = db.connect(request.app.state.cfg.db, autocommit=False)
        try:
            changed = db.execute(conn, 'UPDATE camera_management_user SET password_hash=%s '
                                 "WHERE id=%s AND password_hash=%s AND is_active=1 AND role='admin'",
                                 (auth.hash_password(new_password), user.id, account['password_hash']))
            if changed != 1:
                raise HTTPException(409, '账号状态已改变，请重新登录')
            conn.commit()
        finally:
            conn.close()
        response.delete_cookie(auth.MANAGEMENT_COOKIE, path='/')
        return {'ok': True}

    def logout(response: Response):
        response.delete_cookie(auth.MANAGEMENT_COOKIE,path='/')
        response.delete_cookie(auth.POINT_COOKIE,path='/')
        response.delete_cookie(auth.POINT_COOKIE,path=auth.POINT_API)
        return {'ok':True}

    for name, endpoint, method in (("login",login,"POST"), ("me",me,"GET"), ("logout",logout,"POST")):
        app.add_api_route("/api/manage/"+name, endpoint, methods=[method])
        if local:
            app.add_api_route("/api/"+name, endpoint, methods=[method])
