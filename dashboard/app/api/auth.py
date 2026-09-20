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
    except ValueError:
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

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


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
        sites = [r["site_id"] for r in db.query(
            conn, "SELECT site_id FROM dash_user_site WHERE user_id=%s", (u["id"],))]
    return CurrentUser(u["id"], u["username"], u["role"], bool(u["all_sites"]), sites)


def require_admin(user: CurrentUser = Depends(load_user)) -> CurrentUser:
    if not user.is_admin:
        raise HTTPException(403, "需要管理员权限")
    return user


def site_filter(user: CurrentUser, alias: str = "r") -> tuple[str, list]:
    """返回 (SQL 片段, 参数)。无权限时返回恒假条件，而不是放行。"""
    if user.all_sites or user.is_admin:
        return "1=1", []
    if not user.site_ids:
        return "1=0", []
    marks = ",".join(["%s"] * len(user.site_ids))
    return f"{alias}.site_id IN ({marks})", list(user.site_ids)


def assert_site_allowed(user: CurrentUser, site_id: int) -> None:
    if user.all_sites or user.is_admin:
        return
    if site_id not in user.site_ids:
        raise HTTPException(403, "无权访问该地块")
