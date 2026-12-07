"""Admin publishing and status for individually registered clients."""
import re
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field
from pymysql.err import ProgrammingError

from .. import db
from .point_maintenance import _vault

router = APIRouter(prefix="/releases")
LATEST_PACKAGE_KEY = "client_release_latest_package"


class Package(BaseModel):
    version: str = Field(max_length=32)
    url: str = Field(max_length=2048)
    sha256: str = Field(max_length=64)


class Publish(Package):
    client_ids: list[int] = Field(min_length=1, max_length=500)


class Cancel(BaseModel):
    dispatch_id: str = Field(min_length=1, max_length=36)


CLIENTS = ("SELECT m.id AS client_id,m.machine_id,m.plot,m.sub_plot,m.cur_version,m.last_heartbeat_at "
           "FROM ai_inspection_machine m WHERE m.is_enabled=1 AND m.revoked_at IS NULL")


@router.get("/clients")
def clients(request: Request):
    from ai_inspection_server.app import digital_scope
    from ai_inspection_server.app.client_releases import version_tuple

    with db.session(request.app.state.cfg.db, autocommit=True) as conn:
        rows = db.query(conn, CLIENTS + " ORDER BY m.plot,m.sub_plot,m.machine_id")
        rows = digital_scope.filter_plots(rows, digital_scope.plots(conn))
        from ai_inspection_server.app.plot_projects import mapping
        projects = mapping(conn)
        for row in rows:
            row["project"] = projects.get(row["plot"], "")
        try:
            releases = {row["machine_pk"]: row for row in db.query(
                conn, "SELECT machine_pk,plot,sub_plot,dispatch_id,target_version,published_at,sent_at,"
                      "reported_at,cancelled_at,result,error_log FROM ai_inspection_client_release")}
        except ProgrammingError as exc:
            if exc.args[0] != 1146:
                raise
            return {"clients": rows, "ready": False}
    for row in rows:
        release = releases.get(row["client_id"])
        if not release or (release["plot"], release["sub_plot"]) != (row["plot"], row["sub_plot"]):
            continue
        target, current = version_tuple(release["target_version"]), version_tuple(row["cur_version"])
        failed = bool(release["error_log"] or "失败" in (release["result"] or ""))
        if current == target and failed:
            status = "版本与失败回执冲突"
        elif current == target:
            status = "版本已确认" if "成功" in (release["result"] or "") else "目标版本已上报，待升级回执"
        elif current > target:
            status = "已超过目标版本"
        elif release["cancelled_at"]:
            status = "已取消"
        elif failed:
            status = "升级失败"
        elif release["reported_at"]:
            status = "已回报，待确认版本"
        elif release["sent_at"]:
            status = "配置已下发"
        else:
            status = "待客户端领取" if row["last_heartbeat_at"] else "待接入中台"
        row.update({key: release[key] for key in ("dispatch_id", "target_version", "published_at", "sent_at",
                                                   "reported_at", "result", "error_log")})
        row["status"] = status
        row["can_cancel"] = not release["cancelled_at"] and current < target
    return {"clients": rows, "ready": True}


def require_publish(request):
    if (getattr(request.app.state, "point_preview", False)
            or request.headers.get("X-Admin-Intent") != "maintain-config"
            or request.headers.get("Sec-Fetch-Site") == "cross-site"):
        raise HTTPException(403, "请从已启用维护的管理后台发布")


def locked_client(conn, client_id, allowed):
    row = db.one(conn, CLIENTS + " AND m.id=%s FOR UPDATE", (client_id,))
    if not row or (allowed is not None and row["plot"] not in allowed):
        raise HTTPException(404, "客户端已停用、迁移或不在项目范围内，请刷新列表")
    return row


def package_values(body: Package):
    version, url, sha = body.version.strip(), body.url.strip(), body.sha256.strip().lower()
    try:
        parsed = urlsplit(url)
        valid_url = parsed.scheme in ("http", "https") and parsed.hostname and not parsed.username and not parsed.password
        _ = parsed.port
    except ValueError:
        valid_url = False
    if not (re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:\.[0-9]+)?", version)
            and valid_url and not any(ch.isspace() or ord(ch) < 32 for ch in url)
            and re.fullmatch(r"[0-9a-f]{64}", sha)):
        raise HTTPException(422, "请填写有效的目标版本、安装包 HTTP(S) 地址和 64 位 SHA256")
    return dict(version=version, url=url, sha256=sha)


@router.get("/latest-package")
def latest_package(request: Request, response: Response):
    from ai_inspection_server.app.runtime import kv_get

    with db.session(request.app.state.cfg.db, autocommit=True) as conn:
        stored = kv_get(conn, LATEST_PACKAGE_KEY)
    response.headers["Cache-Control"] = "no-store"
    return {"package": _vault().open(stored) if stored else None,
            "writable": not getattr(request.app.state, "point_preview", False)}


@router.put("/latest-package")
def save_latest_package(request: Request, response: Response, body: Package):
    from ai_inspection_server.app import clock
    from ai_inspection_server.app.runtime import kv_set

    require_publish(request)
    values = {**package_values(body), "updated_at": clock.now().isoformat()}
    with db.session(request.app.state.cfg.db) as conn:
        kv_set(conn, LATEST_PACKAGE_KEY, _vault().seal(values))
    response.headers["Cache-Control"] = "no-store"
    return {"package": values}


@router.post("/clients/publish")
def publish(request: Request, body: Publish):
    from ai_inspection_server.app import clock, db as hub, digital_scope
    from ai_inspection_server.app.client_releases import PREFIX, TABLE, version_tuple

    require_publish(request)
    package = package_values(body)
    version, url, sha = package["version"], package["url"], package["sha256"]
    now = clock.now()
    published = unchanged = skipped = 0
    with db.session(request.app.state.cfg.db) as conn:
        allowed = digital_scope.plots(conn)
        for client_id in sorted(set(body.client_ids)):
            machine = locked_client(conn, client_id, allowed)
            if version_tuple(machine["cur_version"]) >= version_tuple(version):
                skipped += 1
                continue
            previous = db.one(conn, "SELECT * FROM ai_inspection_client_release WHERE machine_pk=%s", (client_id,))
            if previous and not previous["cancelled_at"] and (
                previous["plot"], previous["sub_plot"], previous["target_version"], previous["package_url"], previous["sha256"]
            ) == (machine["plot"], machine["sub_plot"], version, url, sha):
                unchanged += 1
                continue
            values = dict(dispatch_id=PREFIX+uuid4().hex, plot=machine["plot"], sub_plot=machine["sub_plot"],
                          target_version=version, package_url=url, sha256=sha, published_at=now, sent_at=None,
                          reported_at=None, cancelled_at=None, result="", error_log="")
            if previous:
                hub.update(conn, TABLE, values, "machine_pk=%s", (client_id,))
            else:
                hub.insert(conn, TABLE, dict(values, machine_pk=client_id))
            published += 1
    return {"published": published, "unchanged": unchanged, "skipped": skipped}


@router.post("/clients/{client_id}/cancel")
def cancel(request: Request, client_id: int, body: Cancel):
    from ai_inspection_server.app import clock, digital_scope

    require_publish(request)
    with db.session(request.app.state.cfg.db) as conn:
        machine = locked_client(conn, client_id, digital_scope.plots(conn))
        changed = db.execute(conn, "UPDATE ai_inspection_client_release SET cancelled_at=%s "
                                   "WHERE machine_pk=%s AND plot=%s AND sub_plot=%s "
                                   "AND dispatch_id=%s AND cancelled_at IS NULL",
                             (clock.now(), client_id, machine["plot"], machine["sub_plot"], body.dispatch_id))
        if not changed:
            raise HTTPException(409, "发布任务已变化，请刷新客户端列表")
    return {"ok": True}
