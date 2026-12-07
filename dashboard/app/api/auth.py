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
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from weakref import WeakKeyDictionary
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


POINT_COOKIE = "camera_point_session"
POINT_API = "/api/point-maintenance"


_member_workers = ThreadPoolExecutor(max_workers=6)
_member_locks = [threading.Lock() for _ in range(32)]
_member_cache = WeakKeyDictionary()
_cache_lock = threading.Lock()


def _department_members(client, department_id):
    # Keep snapshots per client/tenant. Never cache partial pages or failed reads.
    with _member_locks[hash(department_id) % len(_member_locks)]:
        with _cache_lock:
            cache = _member_cache.setdefault(client, {})
            cached = cache.get(department_id)
        if cached and time.monotonic() < cached[0]:
            return cached[1]
        params = dict(department_id=department_id, department_id_type="open_department_id",
                      user_id_type="open_id", page_size=50)
        members = set()
        seen = set()
        while True:
            page = client.call("GET", "/contact/v3/users/find_by_department", params=params)
            members.update(item["open_id"] for item in page["items"] if item.get("open_id"))
            if not page.get("has_more"):
                break
            token = page.get("page_token")
            if not token or token in seen:
                raise ValueError("invalid contacts page token")
            seen.add(token)
            params["page_token"] = token
        with _cache_lock:
            cache[department_id] = (time.monotonic() + 60, members)
        return members


def camera_departments(request, open_id, *, roles_only=False):
    from urllib.parse import quote

    try:
        result = request.app.state.feishu.call(
            "GET", "/contact/v3/users/" + quote(open_id, safe=""),
            params={"user_id_type": "open_id", "department_id_type": "open_department_id"},
        )
    except Exception:
        raise HTTPException(503, "暂时无法读取飞书组织架构，请重试") from None
    ids = [key for key in (result.get("user", {}).get("department_ids") or [])
           if isinstance(key, str) and key.startswith("od-") and len(key) <= 64]
    if ids:
        return ids

    # Some app grants omit department_ids from the user resource even though
    # the same tenant can read direct department members.
    with db.session(request.app.state.cfg.db, autocommit=True) as conn:
        sql = "SELECT department_id FROM camera_management_department_role"
        if not roles_only:
            sql += " UNION SELECT department_id FROM camera_management_department"
        ids = [row["department_id"] for row in db.query(conn, sql)]
    try:
        read_members = partial(_department_members, request.app.state.feishu)
        return [key for key, members in zip(ids, _member_workers.map(read_members, ids))
                if open_id in members]
    except Exception:
        raise HTTPException(503, "暂时无法核对飞书部门成员，请重试") from None


def camera_role(conn, department_ids):
    if not department_ids:
        return "viewer"
    marks = ",".join(["%s"] * len(department_ids))
    rows = db.query(conn, "SELECT role FROM camera_management_department_role "
                          f"WHERE department_id IN ({marks})", tuple(department_ids))
    roles = {row["role"] for row in rows}
    if "admin" in roles:
        return "admin"
    if "point_maintainer" in roles:
        return "point_maintainer"
    return "overview" if "overview" in roles else "viewer"


def camera_session_path(path):
    return (path == POINT_API or path.startswith(POINT_API + "/")
            or path == "/api/me" or path.startswith("/api/manage/"))


MANAGEMENT_COOKIE = "camera_management_session"


def credential_version(account):
    return hashlib.sha256(account["password_hash"].encode()).hexdigest()


def management_account(cfg, field, value):
    with db.session(cfg, autocommit=True) as conn:
        return db.one(conn, "SELECT id,username,password_hash,display_name,role,is_active "
                            f"FROM camera_management_user WHERE {field}=%s", (value,))


def load_management_user(request: Request):
    cfg = request.app.state.cfg
    token = request.cookies.get(MANAGEMENT_COOKIE)
    session = _unsign(token, cfg.api.secret_key) if token else None
    if not session or session.get("aud") != "camera-management":
        raise HTTPException(401, "请使用独立管理后台账号登录")
    account = management_account(cfg.db, "id", session.get("uid"))
    if not account or not account["is_active"] or session.get("credential_version") != credential_version(account):
        raise HTTPException(401, "登录会话无效")
    if account["role"] != "admin":
        raise HTTPException(403, "需要管理员权限")
    return CurrentUser(account["id"], account["username"], "admin", True, [], display_name=account["display_name"])


def load_user(request: Request) -> CurrentUser:
    app = request.app
    point_token = request.cookies.get(POINT_COOKIE) if camera_session_path(request.url.path) else None
    if camera_session_path(request.url.path) and request.url.path != "/api/me" and not point_token:
        return load_management_user(request)
    token = point_token or request.cookies.get(COOKIE) or ""
    auth = request.headers.get("Authorization", "")
    if not token and auth.startswith("Bearer "):
        token = auth[7:]
    data = _unsign(token, app.state.cfg.api.secret_key) if token else None
    if not data or bool(point_token) != (data.get("aud") == "camera-points"):
        raise HTTPException(401, "未登录或会话已过期")
    with db.session(app.state.cfg.db, autocommit=True) as conn:
        u = db.one(conn, "SELECT * FROM dash_user WHERE id=%s AND is_active=1",
                   (data["uid"],))
        if not u:
            raise HTTPException(401, "账号不存在或已停用")
        if point_token:
            if not u.get("open_id"):
                raise HTTPException(401, "飞书身份已失效")
            path = request.url.path
            point_route = path == POINT_API or path.startswith(POINT_API + "/")
            ids = camera_departments(request, u["open_id"], roles_only=not point_route)
            role = camera_role(conn, ids)
            request.state.camera_departments = ids
            return CurrentUser(u["id"], u["username"], role, role == "admin", [],
                               open_id=u["open_id"], source="camera_feishu", display_name=u.get("display_name"))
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
