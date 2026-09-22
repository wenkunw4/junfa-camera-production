"""登录、会话、地块级数据权限。

权限是查询层的硬约束，不是前端的显示开关：
每条 SQL 都带 site_id 过滤，四条路径（查询/详情/图片/导出）共用同一个过滤器。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request

from .. import db

ITER = 120_000
COOKIE = "dash_session"


def hash_password(pwd: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pwd.encode(), salt.encode(), ITER)
    return f"pbkdf2_sha256${ITER}${salt}${dk.hex()}"


def verify_password(pwd: str, stored: str) -> bool:
    try:
        algo, iters, salt, digest = stored.split("$")
    except (ValueError, AttributeError, TypeError):
        return False
    if algo != "pbkdf2_sha256":
        return False
    dk = hashlib.pbkdf2_hmac("sha256", pwd.encode(), salt.encode(), int(iters))
    return hmac.compare_digest(dk.hex(), digest)


def _sign(payload: dict, secret: str) -> str:
    raw = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode()).rstrip(b"=")
    sig = hmac.new(secret.encode(), raw, hashlib.sha256).digest()
    return f"{raw.decode()}.{base64.urlsafe_b64encode(sig).rstrip(b'=').decode()}"


def _unsign(token: str, secret: str) -> dict | None:
    try:
        raw, sig = token.rsplit(".", 1)
    except ValueError:
        return None
    pad = "=" * (-len(raw) % 4)
    expect = hmac.new(secret.encode(), raw.encode(), hashlib.sha256).digest()
    got = base64.urlsafe_b64decode(sig + "=" * (-len(sig) % 4))
    if not hmac.compare_digest(expect, got):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(raw + pad))
    except (ValueError, json.JSONDecodeError):
        return None
    if data.get("exp", 0) < time.time():
        return None
    return data


def make_session(user: dict, secret: str, hours: int) -> str:
    return _sign({"uid": user["id"], "u": user["username"], "r": user["role"],
                  "exp": int(time.time() + hours * 3600)}, secret)


@dataclass
class CurrentUser:
    id: int
    username: str
    role: str
    all_sites: bool
    site_ids: list[int]
    open_id: str | None = None
    source: str = "local"
    grant_count: int = 0
    display_name: str | None = None

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def has_any_grant(self) -> bool:
        return self.all_sites or self.is_admin or self.grant_count > 0


def effective_user(conn, user: dict) -> dict:
    """群授权实时读本地快照，不固化到账号，撤销后已有会话也跟随生效。"""
    if user.get("open_id") and db.scalar(conn,
            "SELECT COUNT(*) FROM dash_admin_group_member WHERE open_id=%s", (user["open_id"],)):
        return {**user, "role": "admin", "all_sites": 1}
    return user


def load_user(request: Request) -> CurrentUser:
    app = request.app
    token = request.cookies.get(COOKIE) or ""
    auth = request.headers.get("Authorization", "")
    if not token and auth.startswith("Bearer "):
        token = auth[7:]
    data = _unsign(token, app.state.cfg.api.secret_key) if token else None
    if not data:
        raise HTTPException(401, "未登录或会话已过期")
    with db.session(app.state.cfg.db, autocommit=True) as conn:
        u = db.one(conn, "SELECT * FROM dash_user WHERE id=%s AND is_active=1",
                   (data["uid"],))
        if not u:
            raise HTTPException(401, "账号不存在或已停用")
        u = effective_user(conn, u)
        n = db.scalar(conn, "SELECT COUNT(*) FROM dash_grant WHERE user_id=%s", (u["id"],))
        sites = [r["site_id"] for r in db.query(
            conn, "SELECT DISTINCT site_id FROM dash_grant "
                  "WHERE user_id=%s AND site_id IS NOT NULL", (u["id"],))]
    return CurrentUser(u["id"], u["username"], u["role"], bool(u["all_sites"]), sites,
                       open_id=u.get("open_id"), source=u.get("source") or "local",
                       grant_count=n or 0, display_name=u.get("display_name"))


def require_admin(user: CurrentUser = Depends(load_user)) -> CurrentUser:
    if not user.is_admin:
        raise HTTPException(403, "需要管理员权限")
    return user


def site_filter(user: CurrentUser, alias: str = "r",
                scene_col: str | None = None,
                site_col: str | None = None) -> tuple[str, list]:
    """授权过滤。返回 (SQL 片段, 参数)。

    授权单元是 (地块, 场景)，NULL 当通配符：
      (NULL, NULL)      全部地块全部场景，管理层一行搞定
      (12,   NULL)      某地块全部场景，地块主任
      (NULL, '环境类')   全部地块的环境类，职能负责人
      (12,   '环境类')   某地块的环境类，地块责任人

    没有任何授权时返回恒假条件，而不是放行——权限是查询层的硬约束。

    site_col / scene_col 要按被过滤的表给：
      dash_record / dash_order   site_id + std_scene，用默认值
      dash_site                  主键叫 id，且没有场景列，传 site_col="s.id"
                                 且 scene_col 显式给 "" 表示不按场景限制
    写错列名会让整个接口 500，前端拿不到筛选项就退回登录页，
    看起来像「授权后还是没登录上」，排查方向完全跑偏。
    """
    if user.all_sites or user.is_admin:
        return "1=1", []
    if not user.grant_count:
        return "1=0", []
    site_col = site_col or f"{alias}.site_id"
    if scene_col is None:
        scene_col = f"{alias}.std_scene"
    scene_cond = (f" AND (g.scene IS NULL OR g.scene = {scene_col})"
                  if scene_col else "")
    return (f"EXISTS (SELECT 1 FROM dash_grant g WHERE g.user_id=%s "
            f"AND (g.site_id IS NULL OR g.site_id = {site_col})"
            f"{scene_cond})"), [user.id]


def assert_site_allowed(conn, user: CurrentUser, site_id: int) -> None:
    """地块级判断：该地块下任一场景有授权即放行，具体行仍由 site_filter 过滤。

    连接由调用方传入——调用点都在请求处理里，那里已经有连接了，
    另开一条既浪费又会把这个模块和 app 实例绑死。
    """
    if user.all_sites or user.is_admin:
        return
    ok = user.grant_count and db.scalar(
        conn, "SELECT COUNT(*) FROM dash_grant WHERE user_id=%s "
              "AND (site_id IS NULL OR site_id=%s)", (user.id, site_id))
    if not ok:
        raise HTTPException(403, "无权访问该地块")
