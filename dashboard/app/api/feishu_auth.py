"""飞书免登。

流程：
  用户点开链接 → 没会话 → 跳飞书授权页 → 用户确认
  → 飞书带 code 回调 → 后端换 user_access_token → 取 open_id
  → 查/建 dash_user → 按责任人配置补授权 → 发会话 cookie → 跳回首页

为什么自动建号：责任人有 89 人，逐个录入既慢又会漏。首次登录建号、
立刻按 open_id 匹配责任人配置生成授权，是唯一不需要人工维护的路径。

既不在责任人配置、也没有人工授权的人，登录后会看到「尚未被授权」的提示，
而不是空白页——空白页会被当成系统坏了。
"""
from __future__ import annotations

import datetime as dt
import logging
import secrets
import urllib.parse

import requests
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import db
from ..sync.registry import grants_for_open_id
from .auth import COOKIE, make_session

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/auth/feishu", tags=["feishu"])

AUTHORIZE = "https://open.feishu.cn/open-apis/authen/v1/authorize"
TOKEN_URL = "https://open.feishu.cn/open-apis/authen/v2/oauth/token"
USERINFO = "https://open.feishu.cn/open-apis/authen/v1/user_info"

# state 防 CSRF：授权发起时下发，回调时核对。进程内存够用——
# 会话本身是签名 cookie，state 只需活过一次跳转。
_states: dict[str, float] = {}
STATE_TTL = 600


def _redirect_uri(request: Request) -> str:
    cfg = request.app.state.cfg
    if cfg.api.feishu_redirect:
        return cfg.api.feishu_redirect
    # 没配就按当前请求推断，方便换端口/换机器时不用改配置
    return str(request.url_for("feishu_callback"))


@router.get("/login")
def feishu_login(request: Request, next: str = "/"):
    cfg = request.app.state.cfg
    if not cfg.feishu.app_id:
        raise HTTPException(503, "未配置飞书应用")
    now = dt.datetime.now().timestamp()
    for k, v in list(_states.items()):
        if now - v > STATE_TTL:
            _states.pop(k, None)
    state = secrets.token_urlsafe(16)
    _states[state] = now
    url = AUTHORIZE + "?" + urllib.parse.urlencode({
        "client_id": cfg.feishu.app_id,
        "redirect_uri": _redirect_uri(request),
        "response_type": "code",
        "state": state,
    })
    return RedirectResponse(url, status_code=302)


def _page(title: str, body: str, code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        f"""<meta charset="utf-8"><title>{title}</title>
<div style="font:15px/1.7 'PingFang SC',system-ui,sans-serif;max-width:520px;
  margin:14vh auto;padding:28px;border:1px solid #e3e6eb;border-radius:8px">
<h2 style="margin:0 0 12px;font-size:18px">{title}</h2>{body}</div>""",
        status_code=code)


@router.get("/callback", name="feishu_callback")
def feishu_callback(request: Request, code: str = Query(None),
                    state: str = Query(None), error: str = Query(None)):
    cfg = request.app.state.cfg
    if error:
        return _page("授权未完成", f"<p>飞书返回：{error}</p><p><a href='/'>返回</a></p>", 400)
    if not code:
        return _page("缺少授权码", "<p>请从看板入口重新登录。</p>", 400)
    if state and state in _states:
        _states.pop(state, None)
    elif state:
        # state 对不上就拒绝，防止被诱导登录成别人的账号
        return _page("授权状态校验失败", "<p>请重新发起登录。</p>", 400)

    r = requests.post(TOKEN_URL, json={
        "grant_type": "authorization_code",
        "client_id": cfg.feishu.app_id,
        "client_secret": cfg.feishu.app_secret,
        "code": code,
        "redirect_uri": _redirect_uri(request),
    }, timeout=30).json()
    if r.get("code") not in (0, None) or not r.get("access_token"):
        log.warning("换 token 失败：%s", r)
        return _page("登录失败", f"<p>飞书返回：{r.get('error_description') or r}</p>", 400)
    uat = r["access_token"]

    info = requests.get(USERINFO, headers={"Authorization": f"Bearer {uat}"},
                        timeout=30).json()
    if info.get("code") != 0:
        log.warning("取用户信息失败：%s", info)
        return _page("登录失败", f"<p>取用户信息失败：{info.get('msg')}</p>", 400)
    d = info["data"]
    open_id, name = d.get("open_id"), d.get("name") or d.get("en_name") or "飞书用户"
    if not open_id:
        return _page("登录失败", "<p>飞书未返回 open_id。</p>", 400)

    with db.session(cfg.db, autocommit=True) as conn:
        u = db.one(conn, "SELECT * FROM dash_user WHERE open_id=%s", (open_id,))
        if u and not u["is_active"]:
            return _page("账号已停用", "<p>请联系管理员。</p>", 403)
        if not u:
            uname = f"fs_{open_id[-12:]}"
            db.execute(conn, "INSERT INTO dash_user (username, open_id, display_name, "
                             "pwd_hash, role, source, all_sites) "
                             "VALUES (%s,%s,%s,NULL,'viewer','feishu',0)",
                       (uname, open_id, name[:64]))
            uid = db.scalar(conn, "SELECT LAST_INSERT_ID()")
            n = grants_for_open_id(conn, open_id, uid)
            log.info("免登建号 %s（%s），按责任人配置补 %s 条授权", name, open_id[-8:], n)
            u = db.one(conn, "SELECT * FROM dash_user WHERE id=%s", (uid,))
        else:
            db.execute(conn, "UPDATE dash_user SET display_name=%s, last_login=%s "
                             "WHERE id=%s", (name[:64], dt.datetime.now(), u["id"]))
        grants = db.scalar(conn, "SELECT COUNT(*) FROM dash_grant WHERE user_id=%s",
                           (u["id"],))

    if not grants and not u["all_sites"]:
        return _page("尚未被授权", f"""
<p>{name}，你已经登录成功，但还没有任何地块的查看权限。</p>
<p style="color:#5a6169">权限来自飞书业务表里的「责任人」配置。如果你是某个地块的
责任人、专业经理、地块主任、项目总或职能负责人，次日同步后会自动生效；
如果你不在这些角色里，需要管理员单独授权。</p>""", 200)

    token = make_session(u, cfg.api.secret_key, cfg.api.session_hours)
    resp = RedirectResponse("/", status_code=302)
    resp.set_cookie(COOKIE, token, httponly=True, samesite="lax",
                    max_age=cfg.api.session_hours * 3600, path="/")
    return resp
