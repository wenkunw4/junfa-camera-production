"""Database-owned camera point maintenance with a live Feishu department check."""
import ast
import json
import os
import re
from types import SimpleNamespace
from typing import Annotated
from urllib.parse import quote, urlsplit, urlunsplit
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, SecretStr

from .. import db
from .auth import POINT_API, POINT_COOKIE, camera_departments, load_user

class PointRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def validated(request: Request):
            try:
                return await handler(request)
            except RequestValidationError:
                raise HTTPException(422, "点位表单有缺项或格式错误") from None

        return validated


router = APIRouter(prefix="/api/point-maintenance", route_class=PointRoute)
PAGE = "/manage/point-maintenance.html"


def enabled(request=None):
    if request is not None and getattr(request.app.state, "point_live_test", False):
        return True
    if os.getenv("DASH_POINT_MAINTENANCE") == "1":
        return True
    return os.getenv("AI_INSPECTION_CONFIG_SOURCE") in ("database_points", "database")


def departments(request, user):
    if user.is_admin and user.source == "local" and getattr(request.app.state, "point_preview", False):
        return None
    if not enabled(request):
        raise HTTPException(503, "点位维护尚未启用，请联系管理员")
    if user.is_admin and user.source in ("local", "camera_feishu"):
        return None
    if user.role == "overview" or user.source not in ("feishu", "camera_feishu") or not user.open_id:
        raise HTTPException(403, "此账号没有点位维护权限")
    ids = getattr(request.state, "camera_departments", None)
    if ids is None:
        ids = camera_departments(request, user.open_id)
    if not ids:
        raise HTTPException(403, "未读取到可授权的飞书部门")
    return ids


def allowed_plots(conn, department_ids):
    from ai_inspection_server.app import digital_scope
    scope = digital_scope.plots(conn)
    if department_ids is None:
        rows = db.query(conn, "SELECT DISTINCT plot FROM ai_inspection_site")
    else:
        marks = ",".join(["%s"] * len(department_ids))
        rows = db.query(conn, "SELECT DISTINCT plot FROM camera_management_department "
                              f"WHERE department_id IN ({marks})", tuple(department_ids))
        if not rows:
            raise HTTPException(403, "所属飞书部门尚未配置标准地块权限")
    return {row["plot"] for row in digital_scope.filter_plots(rows, scope)}


def access(request: Request, user=Depends(load_user)):
    return departments(request, user)


@router.post("/logout")
def logout(response: Response):
    response.delete_cookie(POINT_COOKIE, path=POINT_API)
    response.delete_cookie(POINT_COOKIE, path="/")
    return {"ok": True}


def active_rules(conn):
    from ai_inspection_server.app import cells
    rows = db.query(conn, "SELECT rule_code,scene,fields_json FROM ai_inspection_rule "
                          "WHERE is_deleted=0 AND fs_status<>'无效' AND rule_code<>'' ORDER BY scene,rule_code")
    return [dict(rule_code=r["rule_code"], name=r["scene"],
                 category=cells.field(json.loads(r["fields_json"]), "摄像头位置分类")) for r in rows]


def crop_text(raw):
    from ai_inspection_server.app import cells
    if isinstance(raw, dict) and "value" in raw:
        raw = raw["value"]
    if isinstance(raw, list) and raw and isinstance(raw[0], list):
        return json.dumps(raw, ensure_ascii=False)
    return cells.text(raw)


def crop_config(text):
    """Store JSON text so the client keeps the coordinate arrays during flattening."""
    if not text.strip():
        return ""
    try:
        regions = ast.literal_eval(text.strip())
        if regions == []:
            return ""
        if not isinstance(regions, list):
            raise ValueError()
        if regions and isinstance(regions[0], (list, tuple)) and regions[0] and type(regions[0][0]) in (int, float):
            regions = [regions]
        normalized = []
        for region in regions:
            if not isinstance(region, (list, tuple)) or len(region) < 2:
                raise ValueError()
            points = []
            for point in region:
                if (not isinstance(point, (list, tuple)) or len(point) != 2
                        or any(type(n) not in (int, float) or not 0 <= n < 2**31 for n in point)):
                    raise ValueError()
                points.append([int(n) for n in point])
            xs, ys = zip(*points)
            if min(xs) == max(xs) or min(ys) == max(ys):
                raise ValueError()
            normalized.append(points)
        return json.dumps(normalized)
    except (SyntaxError, ValueError, RecursionError):
        raise HTTPException(422, "检测点位格式无效。请输入有效的像素坐标，例如 [[[100, 100], [500, 400]]]") from None


@router.get("")
def inventory(request: Request, plot: str = "", member=Depends(access)):
    with db.session(request.app.state.cfg.db) as conn:
        plots = sorted(allowed_plots(conn, member))
        if not plots:
            return dict(plots=[], sites=[], rules=[], scenes=[], rows=[])
        plot = plot or plots[0]
        if plot not in plots:
            raise HTTPException(403, "没有该标准地块的权限")
        sites = db.query(conn, "SELECT sub_plot FROM ai_inspection_site WHERE plot=%s ORDER BY sub_plot", (plot,))
        rules = active_rules(conn)
        scenes = []
        templates = db.query(conn, "SELECT brand,path_prefix,stream_suffix FROM ai_inspection_rtsp_template ORDER BY brand")
        rows = db.query(conn, "SELECT record_id,name,auto_no,sub_plot,scene,rule_code,status,content_hash,"
                              "last_ok_at,last_fail_at,fields_enc FROM ai_inspection_point WHERE plot=%s AND is_deleted=0 "
                              "ORDER BY sub_plot,name,record_id", (plot,))
        from ai_inspection_server.app import camera_inventory, cells, digital_scope
        vault = _vault()
        heartbeat_pairs = digital_scope.reported_pairs(conn) if digital_scope.plots(conn) is not None else None
        for row in rows:
            encrypted = row.pop("fields_enc")
            fields = {}
            try:
                fields = vault.open(encrypted)
                camera = camera_inventory.connection(fields)
            except (RuntimeError, ValueError, KeyError):
                camera = {}
            row.update(brand=camera.get("brand", ""), ip=camera.get("ip", ""), has_stream=bool(camera.get("has_stream")))
            row.update(username=camera.get("username", ""), port=camera.get("port", ""), channel=camera.get("channel", ""),
                       has_password=bool(camera.get("password")))
            row.update(work_start=cells.field(fields, "开始时间"), work_duration=cells.field(fields, "工作时长"))
            row["detect_region"] = crop_text(fields.get("检测点位"))
            missing = not (row["sub_plot"] and all(camera.get(key) for key in ("brand","ip","username","password","has_stream")))
            if heartbeat_pairs is not None and (plot,row["sub_plot"]) not in heartbeat_pairs:
                row["display_status"] = "未上线"
            else:
                row["display_status"] = "信息缺失" if missing else {"有效":"在线","无效":"离线"}.get(row["status"], "信息缺失")
        return dict(plot=plot, plots=plots, sites=sites, rules=rules, scenes=scenes, templates=templates, rows=rows,
                    writable=enabled(request) and not getattr(request.app.state, "point_preview", False),
                    live_test=getattr(request.app.state, "point_live_test", False))


class PointForm(BaseModel):
    plot: str = Field(min_length=1, max_length=64)
    sub_plot: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=255)
    scene: str = Field(default="", max_length=64)
    rule_code: str = Field(min_length=1, max_length=64)
    brand: str = Field(max_length=128)
    link: SecretStr = Field(default=SecretStr(""), repr=False)
    host: str = Field(default="", max_length=253)
    port: int | None = Field(default=None, ge=1, le=65535)
    username: str = Field(default="", max_length=255)
    password: SecretStr = Field(default=SecretStr(""), repr=False)
    channel: str = Field(default="", max_length=16)
    stream_path: str = Field(default="", max_length=1024)
    version: str = Field(default="", max_length=64)
    work_start: str | None = Field(default=None, max_length=16)
    work_duration: str | None = Field(default=None, max_length=16)
    detect_region: str | None = Field(default=None, max_length=16000)


def _vault():
    from ai_inspection_server.app.crypto import Vault
    return Vault(os.environ.get("AI_INSPECTION_DATA_KEY", ""))


@router.post("/{record_id}/connection-password")
def point_password(request: Request, record_id: str, member=Depends(access), user=Depends(load_user)):
    from fastapi.responses import JSONResponse
    from ai_inspection_server.app.camera_inventory import connection
    if (request.headers.get("Sec-Fetch-Site") == "cross-site"
            or request.headers.get("X-Admin-Intent") != "reveal-point-password"):
        raise HTTPException(403, "请从点位详情查看密码")
    if not enabled(request) or getattr(request.app.state, "point_preview", False):
        raise HTTPException(403, "当前环境未开放点位凭据")
    with db.session(request.app.state.cfg.db) as conn:
        plots = allowed_plots(conn, member)
        row = db.one(conn, "SELECT plot,fields_enc FROM ai_inspection_point WHERE record_id=%s AND is_deleted=0", (record_id,))
        if not row or row["plot"] not in plots:
            raise HTTPException(404, "点位不存在或无权访问")
        password = connection(_vault().open(row["fields_enc"]))["password"]
    return JSONResponse({"password":password}, headers={"Cache-Control":"no-store"})


def require_intent(request):
    if not enabled(request) or getattr(request.app.state, "point_preview", False):
        raise HTTPException(403, "此环境只读，未启用点位写入")
    if request.headers.get("Sec-Fetch-Site") == "cross-site" or request.headers.get("X-Admin-Intent") != "maintain-point":
        raise HTTPException(403, "请从点位维护页面提交")


class CredentialPage(BaseModel):
    plot: str = Field(min_length=1, max_length=64)
    record_ids: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(min_length=1, max_length=25)


@router.post("/page-passwords")
def page_passwords(request: Request, body: CredentialPage, member=Depends(access)):
    from fastapi.responses import JSONResponse
    from ai_inspection_server.app.camera_inventory import connection
    require_intent(request)
    passwords = {}
    with db.session(request.app.state.cfg.db) as conn:
        if body.plot not in allowed_plots(conn, member):
            raise HTTPException(403, "没有该标准地块的权限")
        placeholders = ",".join(["%s"] * len(body.record_ids))
        rows = db.query(conn, "SELECT record_id,plot,fields_enc FROM ai_inspection_point "
                              f"WHERE plot=%s AND is_deleted=0 AND record_id IN ({placeholders})",
                        (body.plot, *body.record_ids))
        vault = _vault()
        for row in rows:
            if row["plot"] != body.plot:
                continue
            try:
                passwords[row["record_id"]] = connection(vault.open(row["fields_enc"]))["password"]
            except (RuntimeError, ValueError, KeyError):
                continue
    return JSONResponse({"passwords": passwords}, headers={"Cache-Control":"no-store"})


def locked_point(conn, record_id, plots, version):
    row = db.one(conn, "SELECT * FROM ai_inspection_point WHERE record_id=%s AND is_deleted=0 FOR UPDATE", (record_id,))
    if not row or row["plot"] not in plots:
        raise HTTPException(404, "点位不存在或无权访问")
    if row["content_hash"] != version:
        raise HTTPException(409, "点位已被修改，请刷新后重试")
    return row


def build_stream(body, current, camera, generated_path=""):
    """Use the stored password when the edit form leaves it blank."""
    if not body.host.strip():
        return ""
    host = body.host.strip()
    if not re.fullmatch(r"[A-Za-z0-9.-]+", host):
        raise HTTPException(422, "主机请输入 IPv4 地址或域名")
    try:
        previous = urlsplit(current)
        port = body.port or previous.port or 554
    except ValueError:
        previous = urlsplit("")
        port = body.port or 554
    user = body.username.strip() or camera.get("username", "")
    password = body.password.get_secret_value() or camera.get("password", "")
    path = generated_path or body.stream_path.strip()
    if (current and host == camera.get("ip") and user == camera.get("username")
            and port == (previous.port or 554) and not path and not body.password.get_secret_value()):
        return ""
    if not user or not password or len(password) > 255:
        raise HTTPException(422, "请填写摄像头账号和密码")
    if path and (not path.startswith("/") or path.startswith("//") or "#" in path or any(c.isspace() for c in path)):
        raise HTTPException(422, "取流路径需以 / 开头，且不能包含空格或 #")
    suffix = urlsplit(path) if path else previous
    netloc = f"{quote(user,safe='')}:{quote(password,safe='')}@{host}:{port}"
    return urlunsplit((previous.scheme if previous.scheme in ("rtsp","rtsps") else "rtsp",
                       netloc, suffix.path or "/", suffix.query, ""))


@router.post("")
@router.put("/{record_id}")
def save(request: Request, body: PointForm, record_id: str = "",
         member=Depends(access), user=Depends(load_user)):
    from ai_inspection_server.app import clock, cells, sync, db as hub_db
    require_intent(request)
    values = {key: value.strip() for key, value in body.model_dump(exclude={"link","password","port","work_start","work_duration","detect_region"}).items()}
    values["link"] = body.link.get_secret_value().strip()
    if len(values["link"]) > 2048:
        raise HTTPException(422, "RTSP 地址过长")
    plot, sub = values["plot"], values["sub_plot"]
    if not all(values[key] for key in ("plot","sub_plot","name","rule_code","brand")):
        raise HTTPException(422, "请填写完整的点位信息")
    vault = _vault()
    with db.session(request.app.state.cfg.db) as conn:
        plots = allowed_plots(conn, member)
        if plot not in plots:
            raise HTTPException(403, "没有该标准地块的权限")
        old = locked_point(conn, record_id, plots, values["version"]) if record_id else None
        if old and old["plot"] != plot:
            raise HTTPException(422, "编辑点位时不可更换标准地块")
        if not db.one(conn, "SELECT id FROM ai_inspection_site WHERE plot=%s AND sub_plot=%s", (plot, sub)):
            raise HTTPException(422, "请选择该标准地块下已登记的子地块")
        matches = {r["category"] for r in active_rules(conn) if r["rule_code"] == values["rule_code"]}
        if len(matches) != 1:
            raise HTTPException(422, "请选择分类明确的有效 AI 规则")
        category = matches.pop()
        if not category and old and old["rule_code"] == values["rule_code"]:
            category = old["scene"]
        if not category or len(category) > 64:
            raise HTTPException(422, "该规则缺少有效的摄像头位置分类")
        values["scene"] = category
        rid = record_id or "cam_" + uuid4().hex
        fields = vault.open(old["fields_enc"]) if old else {}
        from ai_inspection_server.app.camera_inventory import connection
        current = cells.field(fields, "link")
        channel = values["channel"]
        generated_path = ""
        if channel:
            if not re.fullmatch(r"[0-9]{1,8}", channel) or int(channel) == 0:
                raise HTTPException(422, "摄像头通道须为正整数")
            template = db.one(conn, "SELECT path_prefix,stream_suffix FROM ai_inspection_rtsp_template WHERE brand=%s", (values["brand"],))
            if not template or not body.host or (body.port is not None and body.port != 554):
                raise HTTPException(422, "请选择已有厂家模板并填写摄像头地址，端口为 554")
            generated_path = template["path_prefix"] + channel + template["stream_suffix"]
            body.port = 554
        if not old and not (channel or values["link"] or body.stream_path.strip()):
            raise HTTPException(422, "新增点位需要填写摄像头通道")
        replacement = build_stream(body, current, connection(fields), generated_path) if channel else (
            values["link"] or build_stream(body, current, connection(fields)))
        link = replacement or current
        if replacement or not old or not link:
            try:
                url = urlsplit(link)
                valid = url.scheme in ("rtsp", "rtsps") and url.hostname and url.username and url.password
                _ = url.port
                valid = valid and not any(ch.isspace() or ord(ch) < 32 for ch in link)
            except ValueError:
                valid = False
            if not valid:
                raise HTTPException(422, "请输入含摄像头账号和密码的有效 RTSP 地址")
            # Drop imported overrides when replacing the stream. Display fields are derived from the new URL.
            for key in ("摄像头ip","摄像头IP","IP地址","ip","IP","摄像头账号","摄像头帐号","账号","用户名","摄像头密码","密码","端口","摄像头端口"):
                fields.pop(key, None)
        code = old["auto_no"] if old else rid
        fields.update({"标准地块":plot, "子地块":sub, "摄像头名称":values["name"], "自动编号":code,
                       "摄像头场景分类":values["scene"], "巡检规则":values["rule_code"],
                       "摄像头厂家":values["brand"], "link":link})
        if channel:
            fields["摄像头通道"] = channel
            fields["各厂家RTSP"] = template["path_prefix"]
            fields["码流"] = template["stream_suffix"]
        if body.work_start is not None:
            start = body.work_start.strip()
            if start and not re.fullmatch(r"(?:[01]?\d|2[0-3]):[0-5]\d", start, flags=re.ASCII):
                raise HTTPException(422, "开始工作时间请输入有效的 HH:MM")
            fields["开始时间"] = start.zfill(5) if start else ""
        if body.work_duration is not None:
            duration = body.work_duration.strip()
            match = re.fullmatch(r"([0-9]{1,2})\s*(?:小时|[hH])?", duration)
            if duration and (not match or not 1 <= int(match[1]) <= 24):
                raise HTTPException(422, "工作时长请输入 1 至 24 小时")
            fields["工作时长"] = str(int(match[1])) if match else ""
        if body.detect_region is not None:
            fields["检测点位"] = crop_config(body.detect_region)
        record_type = old["record_type"] if old else "截图"
        fields["录制类型"] = record_type
        row = dict(plot=plot, sub_plot=sub, name=values["name"], auto_no=code, scene=values["scene"],
                   rule_code=values["rule_code"], record_type=record_type, fields_enc=vault.seal(fields),
                   content_hash=vault.digest(fields), synced_at=clock.now())
        if old:
            hub_db.update(conn, "ai_inspection_point", row, "record_id=%s", (rid,))
            if old["sub_plot"] != sub:
                sync.bump_site(conn, plot, old["sub_plot"])
        else:
            hub_db.insert(conn, "ai_inspection_point", dict(row, record_id=rid, status="有效", fs_status="有效"))
        sync.bump_site(conn, plot, sub)
        audit(conn, user, "update" if old else "create", rid, plot)
    return {"record_id": rid}


@router.delete("/{record_id}")
def remove(request: Request, record_id: str, version: str, member=Depends(access), user=Depends(load_user)):
    from ai_inspection_server.app import sync, db as hub_db
    require_intent(request)
    with db.session(request.app.state.cfg.db) as conn:
        row = locked_point(conn, record_id, allowed_plots(conn, member), version)
        hub_db.update(conn, "ai_inspection_point", {"is_deleted":1, "writeback_pending":0}, "record_id=%s", (record_id,))
        sync.bump_site(conn, row["plot"], row["sub_plot"])
        audit(conn, user, "delete", record_id, row["plot"])
    return {"ok": True}


def audit(conn, user, action, record_id, plot):
    from ai_inspection_server.app import db as hub_db
    hub_db.insert(conn, "camera_management_point_audit", dict(
        actor=user.open_id or f"local:{user.id}", action=action, record_id=record_id, plot=plot))


class BatchUpdate(BaseModel):
    plot: str = Field(min_length=1, max_length=64)
    versions: dict[str, str] = Field(min_length=1, max_length=500)
    sub_plot: str = Field(default="", max_length=64)
    brand: str = Field(default="", max_length=128)
    username: str = Field(default="", max_length=255)
    password: SecretStr = Field(default=SecretStr(""), repr=False)


def batch_brand(fields, camera, template, old_template, link, rid):
    from ai_inspection_server.app import cells
    channel = camera["channel"]
    prefix = cells.field(fields, "各厂家RTSP")
    if prefix:
        old_template = {"path_prefix":prefix, "stream_suffix":cells.field(fields, "码流")}
    if link:
        url = urlsplit(link)
        if not channel and old_template:
            path = urlunsplit(("", "", url.path, url.query, ""))
            match = re.fullmatch(re.escape(old_template["path_prefix"]) + r"([0-9]{1,8})"
                                 + re.escape(old_template["stream_suffix"]), path)
            if match:
                channel = match[1]
        if not re.fullmatch(r"[0-9]{1,8}", channel) or int(channel) == 0:
            raise HTTPException(422, f"点位 {rid} 缺少可识别的摄像头通道，请先补齐通道")
        path = template["path_prefix"] + channel + template["stream_suffix"]
        if not path.startswith("/") or path.startswith("//") or "#" in path or any(c.isspace() for c in path):
            raise HTTPException(422, "厂家模板的取流路径格式无效")
        suffix = urlsplit(path)
        link = url._replace(path=suffix.path, query=suffix.query, fragment="").geturl()
        fields["摄像头通道"] = channel
    fields["摄像头厂家"] = template["brand"]
    fields["各厂家RTSP"] = template["path_prefix"]
    fields["码流"] = template["stream_suffix"]
    return link


@router.post("/batch")
def batch_update(request: Request, body: BatchUpdate, member=Depends(access), user=Depends(load_user)):
    from ai_inspection_server.app import cells, clock, sync, db as hub_db
    from ai_inspection_server.app.camera_inventory import connection
    require_intent(request)
    password = body.password.get_secret_value()
    username = body.username.strip()
    brand = body.brand.strip()
    if bool(password) != bool(username) or len(password) > 255 or not (username or body.sub_plot or brand):
        raise HTTPException(422, "请选择厂家、子地块，或同时填写账号和密码")
    vault = _vault()
    affected = set()
    with db.session(request.app.state.cfg.db) as conn:
        if body.plot not in allowed_plots(conn, member):
            raise HTTPException(403, "没有该标准地块的权限")
        if body.sub_plot and not db.one(conn, "SELECT id FROM ai_inspection_site WHERE plot=%s AND sub_plot=%s",
                                        (body.plot, body.sub_plot)):
            raise HTTPException(422, "请选择当前标准地块的子地块")
        templates = {}
        if brand:
            templates = {row["brand"]:row for row in db.query(
                conn, "SELECT brand,path_prefix,stream_suffix FROM ai_inspection_rtsp_template")}
            if brand not in templates:
                raise HTTPException(422, "请选择已配置模板的摄像头厂家")
        for rid, version in sorted(body.versions.items()):
            row = locked_point(conn, rid, {body.plot}, version)
            fields = vault.open(row["fields_enc"])
            sub = body.sub_plot or row["sub_plot"]
            if body.sub_plot:
                fields["子地块"] = sub
            camera = connection(fields) if brand else None
            change_brand = bool(camera and camera["brand"] != brand)
            if username or change_brand:
                link = next((value for key in ("link", "RTSP地址", "RTSP")
                             if (value := cells.field(fields, key))), "")
                if link:
                    try:
                        url = urlsplit(link)
                        if url.scheme not in ("rtsp", "rtsps") or not url.hostname:
                            raise ValueError()
                        _ = url.port
                    except ValueError:
                        raise HTTPException(422, f"点位 {rid} 的取流地址异常，请先编辑该点位") from None
                    if username:
                        authority = f"{quote(username,safe='')}:{quote(password,safe='')}@{url.netloc.rsplit('@',1)[-1]}"
                        link = url._replace(netloc=authority).geturl()
                if change_brand:
                    link = batch_brand(fields, camera, templates[brand], templates.get(camera["brand"]), link, rid)
                if link:
                    for key in ("link", "RTSP地址", "RTSP"):
                        if key == "link" or key in fields:
                            fields[key] = link
            if username:
                for key in ("摄像头账号","摄像头帐号","账号","用户名"):
                    if key == "摄像头账号" or key in fields:
                        fields[key] = username
                for key in ("摄像头密码","密码"):
                    if key == "摄像头密码" or key in fields:
                        fields[key] = password
            hub_db.update(conn, "ai_inspection_point", dict(sub_plot=sub, fields_enc=vault.seal(fields),
                          content_hash=vault.digest(fields), synced_at=clock.now()), "record_id=%s", (rid,))
            affected.update((row["sub_plot"],sub))
            audit(conn,user,"batch_update",rid,body.plot)
        for sub in sorted(affected):
            sync.bump_site(conn,body.plot,sub)
    return {"updated": len(body.versions)}
