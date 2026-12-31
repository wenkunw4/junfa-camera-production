"""Database-owned camera point maintenance with a live Feishu department check."""
import ast
import csv
import io
import ipaddress
import json
import os
import re
from functools import lru_cache
from types import SimpleNamespace
from typing import Annotated
from urllib.parse import quote, urlsplit, urlunsplit
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pymysql.err import ProgrammingError
from pydantic import BaseModel, Field, SecretStr, ValidationError
from starlette.concurrency import run_in_threadpool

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
POINT_DEFAULTS = {"channel": "1", "work_start": "09:00", "work_duration": "9", "detect_region": ""}
IMPORT_COLUMNS = (
    ("标准地块", "plot"), ("子地块", "sub_plot"), ("摄像头名称", "name"), ("摄像头 IP", "host"),
    ("摄像头品牌", "brand"), ("摄像头账号", "username"), ("摄像头密码", "password"), ("AI 巡检规则编码", "rule_code"),
    ("摄像头通道", "channel"), ("开始工作时间", "work_start"), ("工作时长（小时）", "work_duration"),
    ("检测点位（截图区域）", "detect_region"),
)
REQUIRED_IMPORT_COLUMNS = {label: key for label, key in IMPORT_COLUMNS if key not in POINT_DEFAULTS}
REQUIRED_LABEL = "（必填）"
MAX_IMPORT_BYTES = 900_000
MAX_IMPORT_ROWS = 500


def enabled(request=None):
    if request is not None and (getattr(request.app.state, "point_live_test", False) or getattr(request.app.state, "point_preview", False)):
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
    if user.source == "camera_feishu" and user.role == "point_maintainer":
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


def active_rules(conn, *, include_inactive=False):
    from ai_inspection_server.app import cells, inspection_tags
    state_filter = "" if include_inactive else "AND fs_status<>'无效' "
    rows = db.query(conn, "SELECT rule_code,scene,tag,fields_json,fs_status FROM ai_inspection_rule "
                          "WHERE is_deleted=0 AND rule_code<>'' AND rule_code<>%s " + state_filter +
                          "ORDER BY scene,rule_code", (inspection_tags.LEGACY_CODE,))
    return [dict(rule_code=r["rule_code"], name=r["scene"], tag=r["tag"] or r["scene"] or r["rule_code"],
                 enabled=r["fs_status"] != "无效",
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


@lru_cache(maxsize=16384)
def inventory_fields(vault, encrypted):
    """Cache display fields by ciphertext; an edit invalidates the entry automatically."""
    from ai_inspection_server.app import camera_inventory, cells

    try:
        fields = vault.open(encrypted)
        camera = camera_inventory.connection(fields)
    except (RuntimeError, ValueError, KeyError):
        fields, camera = {}, {}
    return dict(brand=camera.get("brand", ""), ip=camera.get("ip", ""),
                has_stream=bool(camera.get("has_stream")), username=camera.get("username", ""),
                port=camera.get("port", ""), channel=camera.get("channel", ""),
                has_password=bool(camera.get("password")), work_start=cells.field(fields, "开始时间"),
                work_duration=cells.field(fields, "工作时长"), detect_region=crop_text(fields.get("检测点位")))


@router.get("")
def inventory(request: Request, plot: str = "", project: str = "", member=Depends(access)):
    with db.session(request.app.state.cfg.db) as conn:
        plots = sorted(allowed_plots(conn, member))
        if not plots:
            return dict(plots=[], sites=[], rules=[], scenes=[], rows=[])
        if plot and plot not in plots:
            raise HTTPException(403, "没有该标准地块的权限")
        from ai_inspection_server.app.plot_projects import mapping
        plot_projects = {name: value for name, value in mapping(conn).items() if name in plots}
        if project and plot and plot_projects.get(plot) != project:
            raise HTTPException(422, "标准地块不属于所选项目")
        scope = (plot,) if plot else tuple(name for name in plots if not project or plot_projects.get(name) == project)
        if not scope:
            raise HTTPException(422, "所选项目没有可维护的标准地块")
        marks = ",".join(["%s"] * len(scope))
        sites = db.query(conn, f"SELECT plot,sub_plot FROM ai_inspection_site WHERE plot IN ({marks}) ORDER BY plot,sub_plot", scope)
        rules = active_rules(conn)
        scenes = []
        templates = db.query(conn, "SELECT brand,path_prefix,stream_suffix FROM ai_inspection_rtsp_template ORDER BY brand")
        rows = db.query(conn, "SELECT record_id,plot,name,auto_no,sub_plot,scene,rule_code,rule_codes_json,status,fs_status,content_hash,"
                              f"last_ok_at,last_fail_at,fields_enc FROM ai_inspection_point WHERE plot IN ({marks}) AND is_deleted=0 "
                              "ORDER BY plot,sub_plot,name,record_id", scope)
        photos_by_point = {row["record_id"]: [] for row in rows}
        try:
            photos = db.query(conn, "SELECT p.record_id,f.photo_id FROM ai_inspection_point p "
                                    "JOIN ai_inspection_point_photo f ON f.point_record_id=p.record_id "
                                    f"WHERE p.plot IN ({marks}) AND p.is_deleted=0 ORDER BY f.sort_order,f.id", scope)
        except ProgrammingError as exc:
            if exc.args[0] != 1146:
                raise
            photos = []
        for photo in photos:
            photos_by_point[photo["record_id"]].append(photo["photo_id"])
        from ai_inspection_server.app import camera_inventory, digital_scope
        from ai_inspection_server.app import clock, runtime_settings
        from datetime import timedelta
        now = clock.now()
        cutoff = now - timedelta(minutes=runtime_settings.offline_minutes(conn, 15))
        hosts = {}
        for machine in db.query(conn, "SELECT plot,sub_plot,machine_id,last_heartbeat_at FROM ai_inspection_machine "
                                      f"WHERE plot IN ({marks}) AND is_enabled=1 AND revoked_at IS NULL", scope):
            heartbeat = machine["last_heartbeat_at"]
            hosts.setdefault((machine["plot"],machine["sub_plot"]), []).append(dict(id=machine["machine_id"], heartbeat=heartbeat,
                                                                  online=bool(heartbeat and cutoff <= heartbeat <= now)))
        samples = {r["record_id"]: r for r in db.query(conn, "SELECT r.* FROM ai_inspection_point_runtime r "
                   f"JOIN ai_inspection_point p ON p.record_id=r.record_id WHERE p.plot IN ({marks}) AND p.is_deleted=0", scope)}
        vault = _vault()
        heartbeat_pairs = digital_scope.reported_pairs(conn) if digital_scope.plots(conn) is not None else None
        from ai_inspection_server.app.inspection_tags import effective_codes
        for row in rows:
            row["rule_codes"] = effective_codes(row)
            row.pop("rule_codes_json")
            row["photo_ids"] = photos_by_point[row["record_id"]]
            row.update(inventory_fields(vault, row.pop("fields_enc")))
            missing = not all(row[key] for key in ("sub_plot", "brand", "ip", "username", "has_password", "has_stream"))
            base = ("unlaunched" if heartbeat_pairs is not None and (row["plot"],row["sub_plot"]) not in heartbeat_pairs
                    else camera_inventory.classify(dict(row, missing=missing)))
            row.pop("fs_status", None)
            group = hosts.get((row["plot"],row["sub_plot"]), [])
            sample = samples.get(row["record_id"])
            if sample and not any(h["id"] == sample["machine_id"] for h in group):
                sample = None
            state, reason, analysis, error = camera_inventory.runtime_labels(base, sample, group)
            if reason == "客户端离线":
                row["offline_hosts"] = [{"id": h["id"], "heartbeat": h["heartbeat"]} for h in group if h["heartbeat"]]
            link = camera_inventory.connection_status(state, row, samples.get(row["record_id"]))
            row.update(display_status=camera_inventory.CONNECTION_LABELS[link], diagnostic_status=camera_inventory.LABELS[state], offline_reason=reason, analysis_status=analysis,
                       runtime_detail=camera_inventory.runtime_detail(state, reason, analysis), runtime_error=error,
                       runtime_error_detail=camera_inventory.safe_error(sample.get("error_detail"), row) if sample and reason != "客户端离线" else "",
                       runtime_at=sample["checked_at"] if sample else None, last_ai_at=sample["last_ai_at"] if sample else None)
        return dict(plot=plot, plots=plots, all_plots=True, plot_projects=plot_projects, sites=sites, rules=rules, scenes=scenes, templates=templates, rows=rows,
                    runtime_details=camera_inventory.RUNTIME_DETAILS, defaults=POINT_DEFAULTS,
                    writable=enabled(request) and not getattr(request.app.state, "point_preview", False),
                    live_test=getattr(request.app.state, "point_live_test", False))


class PointForm(BaseModel):
    plot: str = Field(min_length=1, max_length=64)
    sub_plot: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=255)
    scene: str = Field(default="", max_length=64)
    rule_code: str = Field(min_length=1, max_length=64)
    rule_codes: list[str] | None = None
    previous_codes: list[str] | None = None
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
    return _configured_vault(os.environ.get("AI_INSPECTION_DATA_KEY", ""))


@lru_cache(maxsize=1)
def _configured_vault(key):
    from ai_inspection_server.app.crypto import Vault
    return Vault(key)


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


def photo_point(conn, record_id, member, *, lock=False):
    plots = allowed_plots(conn, member)
    query = "SELECT plot FROM ai_inspection_point WHERE record_id=%s AND is_deleted=0"
    row = db.one(conn, query + (" FOR UPDATE" if lock else ""), (record_id,))
    if not row or row["plot"] not in plots:
        raise HTTPException(404, "点位不存在或无权访问")
    return row


@router.get("/{record_id}/photos")
def list_photos(request: Request, response: Response, record_id: str, member=Depends(access)):
    try:
        with db.session(request.app.state.cfg.db) as conn:
            photo_point(conn, record_id, member)
            rows = db.query(conn, "SELECT photo_id FROM ai_inspection_point_photo "
                                  "WHERE point_record_id=%s ORDER BY sort_order,id", (record_id,))
    except ProgrammingError as exc:
        if exc.args[0] == 1146:
            raise HTTPException(503, "点位照片尚未完成数据库迁移") from None
        raise
    response.headers["Cache-Control"] = "no-store"
    return {"photos": rows}


@router.get("/{record_id}/photos/{photo_id}")
def get_photo(request: Request, record_id: str, photo_id: str, thumbnail: bool = False, member=Depends(access)):
    with db.session(request.app.state.cfg.db) as conn:
        photo_point(conn, record_id, member)
        row = db.one(conn, "SELECT content FROM ai_inspection_point_photo WHERE point_record_id=%s AND photo_id=%s",
                     (record_id, photo_id))
    if not row:
        raise HTTPException(404, "照片不存在")
    image = row["content"]
    if thumbnail:
        from ai_inspection_server.app.point_photos import thumbnail_photo

        image = thumbnail_photo(image)
    return Response(image, media_type="image/jpeg",
                    headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
                             "Cross-Origin-Resource-Policy": "same-origin"})


def save_photo(request, record_id, member, user, raw):
    from ai_inspection_server.app import point_photos

    with db.session(request.app.state.cfg.db) as conn:
        row = photo_point(conn, record_id, member, lock=True)
        try:
            content = point_photos.encode_photo(raw)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        position = db.scalar(conn, "SELECT COALESCE(MAX(sort_order),-1)+1 FROM ai_inspection_point_photo "
                                   "WHERE point_record_id=%s", (record_id,))
        photo_id = point_photos.insert(conn, record_id, content, position)
        mark_photo_edit(conn, record_id, row["plot"], user, "photo_add")
    return {"photo_id": photo_id}


@router.post("/{record_id}/photos", status_code=201)
async def upload_photo(request: Request, record_id: str, member=Depends(access), user=Depends(load_user)):
    from ai_inspection_server.app.point_photos import MAX_BYTES

    require_intent(request)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_BYTES:
            raise HTTPException(413, "请选择 12 MB 以内的图片")
        raw.extend(chunk)
    return await run_in_threadpool(save_photo, request, record_id, member, user, raw)


@router.delete("/{record_id}/photos/{photo_id}")
def remove_photo(request: Request, record_id: str, photo_id: str,
                 member=Depends(access), user=Depends(load_user)):
    require_intent(request)
    with db.session(request.app.state.cfg.db) as conn:
        row = photo_point(conn, record_id, member, lock=True)
        if not db.execute(conn, "DELETE FROM ai_inspection_point_photo WHERE point_record_id=%s AND photo_id=%s",
                          (record_id, photo_id)):
            raise HTTPException(404, "照片不存在")
        mark_photo_edit(conn, record_id, row["plot"], user, "photo_remove")
    return {"ok": True}


def mark_photo_edit(conn, record_id, plot, user, action):
    db.execute(conn, "UPDATE ai_inspection_point SET photos_managed=1 WHERE record_id=%s", (record_id,))
    audit(conn, user, action, record_id, plot)


class CredentialPage(BaseModel):
    plot: str = Field(default="", max_length=64)
    record_ids: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(min_length=1, max_length=25)


@router.post("/page-passwords")
def page_passwords(request: Request, body: CredentialPage, member=Depends(access)):
    from fastapi.responses import JSONResponse
    from ai_inspection_server.app.camera_inventory import connection
    require_intent(request)
    passwords = {}
    with db.session(request.app.state.cfg.db) as conn:
        plots = allowed_plots(conn, member)
        if body.plot and body.plot not in plots:
            raise HTTPException(403, "没有该标准地块的权限")
        placeholders = ",".join(["%s"] * len(body.record_ids))
        rows = db.query(conn, "SELECT record_id,plot,fields_enc FROM ai_inspection_point "
                              f"WHERE is_deleted=0 AND record_id IN ({placeholders})",
                        tuple(body.record_ids))
        vault = _vault()
        for row in rows:
            if row["plot"] not in plots or (body.plot and row["plot"] != body.plot):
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
    address = camera_ip(host)
    host = f"[{host}]" if address.version == 6 else host
    try:
        previous = urlsplit(current)
        port = body.port or previous.port or 554
    except ValueError:
        previous = urlsplit("")
        port = body.port or 554
    user = body.username.strip() or camera.get("username", "")
    password = body.password.get_secret_value() or camera.get("password", "")
    path = generated_path or body.stream_path.strip()
    if (current and str(address) == camera.get("ip") and user == camera.get("username")
            and port == (previous.port or 554) and not path and not body.password.get_secret_value()):
        return ""
    if not user or not password.strip() or len(password) > 255:
        raise HTTPException(422, "请填写摄像头账号和密码")
    if path and (not path.startswith("/") or path.startswith("//") or "#" in path or any(c.isspace() for c in path)):
        raise HTTPException(422, "取流路径需以 / 开头，且不能包含空格或 #")
    suffix = urlsplit(path) if path else previous
    netloc = f"{quote(user,safe='')}:{quote(password,safe='')}@{host}:{port}"
    return urlunsplit((previous.scheme if previous.scheme in ("rtsp","rtsps") else "rtsp",
                       netloc, suffix.path or "/", suffix.query, ""))


def camera_ip(host):
    try:
        if "%" in host:
            raise ValueError()
        return ipaddress.ip_address(host)
    except ValueError:
        raise HTTPException(422, "摄像头 IP 请填写有效的 IPv4 或 IPv6 地址") from None


@router.post("")
@router.put("/{record_id}")
def save(request: Request, body: PointForm, record_id: str = "",
         member=Depends(access), user=Depends(load_user)):
    require_intent(request)
    with db.session(request.app.state.cfg.db) as conn:
        return save_point(conn, body, allowed_plots(conn, member), user, record_id)


def save_point(conn, body, plots, user, record_id="", *, catalog=None, touched=None):
    from ai_inspection_server.app import camera_inventory, clock, cells, sync, db as hub_db
    from ai_inspection_server.app.config_source import LOCAL_POINT_PREFIX
    values = {key: value.strip() for key, value in body.model_dump(exclude={"rule_codes","previous_codes","link","password","port","work_start","work_duration","detect_region"}).items()}
    values["link"] = body.link.get_secret_value().strip()
    if len(values["link"]) > 2048:
        raise HTTPException(422, "RTSP 地址过长")
    plot, sub = values["plot"], values["sub_plot"]
    for label, key in IMPORT_COLUMNS:
        if key in ("plot", "sub_plot", "name", "rule_code", "brand") and not values[key]:
            raise HTTPException(422, f"请填写{label}")
    vault = _vault()
    if plot not in plots:
        raise HTTPException(403, "没有该标准地块的权限")
    old = locked_point(conn, record_id, plots, values["version"]) if record_id else None
    if old and old["plot"] != plot:
        raise HTTPException(422, "编辑点位时不可更换标准地块")
    site_exists = (plot, sub) in catalog[0] if catalog else db.one(
        conn, "SELECT id FROM ai_inspection_site WHERE plot=%s AND sub_plot=%s", (plot, sub))
    if not site_exists:
        raise HTTPException(422, "请选择该标准地块下已登记的子地块")
    rules = catalog[1] if catalog else active_rules(conn)
    # Saving unrelated camera fields must not remap the original location category,
    # convert inherited tags into overrides, or resume an intentionally paused point.
    unchanged = False
    if old and body.rule_codes is not None:
        unchanged = check_codes(old, body.previous_codes) == body.rule_codes
    if unchanged:
        values["rule_code"] = old["rule_code"]
        values["scene"] = old["scene"]
    else:
        if body.rule_codes is not None:
            if not body.rule_codes or values["rule_code"] not in body.rule_codes:
                raise HTTPException(422, "请选择有效的巡检标签")
            validate_codes(body.rule_codes, rules)
        matches = {r["category"] for r in rules if r["rule_code"] == values["rule_code"]}
        if len(matches) != 1:
            raise HTTPException(422, "请选择分类明确的有效 AI 规则")
        category = matches.pop()
        if not category and old and old["rule_code"] == values["rule_code"]:
            category = old["scene"]
        if not category or len(category) > 64:
            raise HTTPException(422, "该规则缺少有效的摄像头位置分类")
        values["scene"] = category
    rid = record_id or LOCAL_POINT_PREFIX + uuid4().hex
    fields = vault.open(old["fields_enc"]) if old else {}
    from ai_inspection_server.app.camera_inventory import connection
    current = cells.field(fields, "link")
    channel = values["channel"]
    if values["host"]:
        camera_ip(values["host"])
    if not old and not values["link"]:
        if not values["host"] or not values["username"] or not body.password.get_secret_value().strip():
            raise HTTPException(422, "请填写摄像头 IP、账号和密码")
        if not body.stream_path.strip():
            channel = channel or POINT_DEFAULTS["channel"]
    if not old:
        if body.work_start is None:
            body.work_start = POINT_DEFAULTS["work_start"]
        if body.work_duration is None:
            body.work_duration = POINT_DEFAULTS["work_duration"]
    generated_path = ""
    if channel:
        if not re.fullmatch(r"[0-9]{1,8}", channel) or int(channel) == 0:
            raise HTTPException(422, "摄像头通道须为正整数")
        template = catalog[2].get(values["brand"]) if catalog else db.one(
            conn, "SELECT path_prefix,stream_suffix FROM ai_inspection_rtsp_template WHERE brand=%s", (values["brand"],))
        if not template or not body.host or (body.port is not None and body.port != 554):
            raise HTTPException(422, "请选择已有厂家模板并填写摄像头地址，端口为 554")
        generated_path = template["path_prefix"] + channel + template["stream_suffix"]
        body.port = 554
    if not old and not (channel or values["link"] or body.stream_path.strip()):
        raise HTTPException(422, "新增点位需要填写摄像头通道")
    replacement = build_stream(body, current, connection(fields), generated_path) if channel else (
        values["link"] or build_stream(body, current, connection(fields)))
    link = replacement or current
    try:
        url = urlsplit(link)
        valid = (url.scheme in ("rtsp", "rtsps") and url.hostname and url.username and url.password
                 and not any(ch.isspace() or ord(ch) < 32 for ch in link))
        _ = url.port
    except ValueError:
        valid = False
    if not valid:
        raise HTTPException(422, "请输入含摄像头账号和密码的有效 RTSP 地址")
    camera_ip(url.hostname)
    if replacement or not old or not link:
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
               rule_code=values["rule_code"], record_type=record_type, content_hash=vault.digest(fields),
               synced_at=clock.now(), **camera_inventory.point_payload(vault, fields))
    if body.rule_codes is not None and not unchanged:
        row["rule_codes_json"] = json.dumps(body.rule_codes, ensure_ascii=False)
    elif old and values["rule_code"] != old["rule_code"]:
        # A legacy single-rule edit must not silently invalidate explicit bindings.
        if old.get("rule_codes_json") is not None:
            raise HTTPException(409, "点位已有巡检标签，请刷新后重新选择")
    if old:
        hub_db.update(conn, "ai_inspection_point", row, "record_id=%s", (rid,))
        if old["sub_plot"] != sub:
            sync.bump_site(conn, plot, old["sub_plot"])
    else:
        hub_db.insert(conn, "ai_inspection_point", dict(row, record_id=rid, status="有效", fs_status="有效"))
    if touched is None:
        sync.bump_site(conn, plot, sub)
    else:
        touched.add((plot, sub))
    audit(conn, user, "update" if old else "create", rid, plot)
    return {"record_id": rid}


@router.get("/import-template")
def import_template(request: Request, plot: str, sub_plot: str, member=Depends(access)):
    from . import point_import_excel

    with db.session(request.app.state.cfg.db) as conn:
        if plot not in allowed_plots(conn, member):
            raise HTTPException(403, "没有该标准地块的权限")
        if not sub_plot or not db.one(conn, "SELECT id FROM ai_inspection_site WHERE plot=%s AND sub_plot=%s",
                                     (plot, sub_plot)):
            raise HTTPException(422, "请选择模板的默认子地块")
        rules = active_rules(conn, include_inactive=True)
    data = {"plot": plot, "sub_plot": sub_plot, **POINT_DEFAULTS}
    workbook = point_import_excel.template(IMPORT_COLUMNS, REQUIRED_IMPORT_COLUMNS, REQUIRED_LABEL,
                                           data, rules, MAX_IMPORT_ROWS)
    return Response(workbook, media_type=point_import_excel.MIME_TYPE,
                    headers={"Cache-Control": "no-store", "Content-Disposition":
                             "attachment; filename*=UTF-8''" + quote("摄像头点位批导模板.xlsx")})


def import_rows(raw):
    excel = raw.startswith(b"PK\x03\x04")
    if excel:
        from . import point_import_excel

        text = point_import_excel.worksheet_as_csv(raw, MAX_IMPORT_ROWS)
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                text = raw.decode("gb18030")
            except UnicodeDecodeError:
                raise HTTPException(422, "无法读取表格，请上传新版 Excel 模板或 CSV UTF-8 文件") from None
    rows = []
    try:
        reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
        columns = {label: key for label, key in IMPORT_COLUMNS}
        headers = [header.strip().removesuffix(REQUIRED_LABEL).strip() for header in reader.fieldnames or []]
        headers = ["AI 巡检规则编码" if header == "AI 巡检规则" else header for header in headers]
        if not headers or len(headers) != len(set(headers)):
            raise HTTPException(422, "CSV 表头缺失或有重复，请使用批导模板")
        missing = [label for label in REQUIRED_IMPORT_COLUMNS if label not in headers]
        if missing:
            raise HTTPException(422, "CSV 缺少必填列：" + "、".join(missing))
        reader.fieldnames = headers
        for row in reader:
            if None in row or any(value is None for value in row.values()):
                raise HTTPException(422, f"第 {reader.line_num} 行列数与表头不一致")
            if not any(value.strip() for value in row.values()):
                continue
            values = {columns[label]: value if columns[label] == "password" else value.strip()
                      for label, value in row.items() if label in columns}
            empty = [label for label, key in REQUIRED_IMPORT_COLUMNS.items() if not values[key].strip()]
            if empty:
                raise HTTPException(422, f"第 {reader.line_num} 行：{'、'.join(empty)}不能为空")
            for key, default in POINT_DEFAULTS.items():
                if not values.get(key):
                    values[key] = default
            if excel:
                values["rule_code"] = values["rule_code"].rsplit(point_import_excel.RULE_SEPARATOR, 1)[-1].strip()
            try:
                rows.append((reader.line_num, PointForm.model_validate(values)))
            except ValidationError as exc:
                field = exc.errors(include_input=False)[0]["loc"][0]
                label = next((label for label, key in IMPORT_COLUMNS if key == field), "点位资料")
                raise HTTPException(422, f"第 {reader.line_num} 行：{label}格式无效或超长") from None
            if len(rows) > MAX_IMPORT_ROWS:
                raise HTTPException(422, f"单次最多导入 {MAX_IMPORT_ROWS} 个点位")
    except csv.Error:
        raise HTTPException(422, "CSV 格式不正确，请检查引号和列分隔符") from None
    if not rows:
        raise HTTPException(422, "CSV 中没有可以导入的点位")
    return rows


def save_import(request, member, user, raw):
    from ai_inspection_server.app import sync

    rows = import_rows(raw)
    with db.session(request.app.state.cfg.db) as conn:
        plots = allowed_plots(conn, member)
        sites = {(row["plot"], row["sub_plot"]) for row in db.query(conn, "SELECT plot,sub_plot FROM ai_inspection_site")}
        templates = {row["brand"]: row for row in db.query(
            conn, "SELECT brand,path_prefix,stream_suffix FROM ai_inspection_rtsp_template")}
        catalog = sites, active_rules(conn), templates
        touched = set()
        for line, body in rows:
            try:
                save_point(conn, body, plots, user, catalog=catalog, touched=touched)
            except HTTPException as exc:
                raise HTTPException(exc.status_code, f"第 {line} 行：{exc.detail}") from None
        for plot, sub in sorted(touched):
            sync.bump_site(conn, plot, sub)
    return {"imported": len(rows)}


@router.post("/import")
async def import_points(request: Request, member=Depends(access), user=Depends(load_user)):
    require_intent(request)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_IMPORT_BYTES:
            raise HTTPException(413, "文件过大，请拆分后分批导入")
        raw.extend(chunk)
    return await run_in_threadpool(save_import, request, member, user, raw)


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


def validate_codes(codes, rules):
    valid = {r["rule_code"] for r in rules}
    if len(codes) != len(set(codes)) or not set(codes) <= valid:
        raise HTTPException(422, "巡检标签重复、已停用或不存在，请刷新后重试")


def check_codes(row, expected):
    from ai_inspection_server.app.inspection_tags import effective_codes
    current = effective_codes(row)
    if expected != current:
        raise HTTPException(409, "点位标签已变更，请刷新后重试")
    return current


class TagSelection(BaseModel):
    version: str = Field(max_length=64)
    codes: list[str]


class TagEdit(BaseModel):
    points: dict[str, TagSelection] = Field(min_length=1, max_length=500)
    add: list[str] = Field(default_factory=list)
    remove: list[str] = Field(default_factory=list)
    allow_empty: bool = False


@router.post("/tags")
def edit_tags(request: Request, body: TagEdit, member=Depends(access), user=Depends(load_user)):
    """Patch only selected codes. Lock and verify the whole selection before writing."""
    from ai_inspection_server.app import sync, db as hub_db
    require_intent(request)
    ids = tuple(sorted(body.points))
    remove = set(body.remove)
    if not (body.add or remove) or remove.intersection(body.add):
        raise HTTPException(422, "请选择要添加或移除的不同标签")
    with db.session(request.app.state.cfg.db) as conn:
        plots = allowed_plots(conn, member)
        validate_codes(body.add, active_rules(conn))
        rows = db.query(conn, "SELECT record_id,plot,sub_plot,rule_code,rule_codes_json,content_hash "
                        "FROM ai_inspection_point WHERE is_deleted=0 AND record_id IN ("
                        + ",".join(["%s"] * len(ids)) + ") ORDER BY record_id FOR UPDATE", ids)
        if {r["record_id"] for r in rows} != set(ids) or any(r["plot"] not in plots for r in rows):
            raise HTTPException(404, "点位不存在或无权访问")
        changed = {}
        affected = set()
        for row in rows:
            rid = row["record_id"]
            prev = body.points[rid]
            if prev.version != row["content_hash"]:
                raise HTTPException(409, "点位已被修改，请刷新后重试")
            current = check_codes(row, prev.codes)
            updated = [code for code in dict.fromkeys(current + body.add) if code not in remove]
            if current == updated:
                continue
            if not updated and not body.allow_empty:
                raise HTTPException(422, "移除全部标签会暂停点位巡检，请确认后重试")
            changed[rid] = updated
            affected.add((row["plot"], row["sub_plot"]))
        if changed:
            # A whole selection often shares a single new combination.
            grouped = {}
            for rid, codes in changed.items():
                grouped.setdefault(tuple(codes), []).append(rid)
            for codes, group in grouped.items():
                hub_db.execute(conn, "UPDATE ai_inspection_point SET rule_codes_json=%s WHERE record_id IN ("
                               + hub_db.placeholders(len(group)) + ")", (json.dumps(codes, ensure_ascii=False), *group))
            actor = user.open_id or f"local:{user.id}"
            hub_db.executemany(conn, "INSERT INTO camera_management_point_audit(actor,action,record_id,plot) "
                              "VALUES (%s,%s,%s,%s)", [(actor, "tags", r["record_id"], r["plot"])
                                                        for r in rows if r["record_id"] in changed])
        for plot, sub in sorted(affected):
            sync.bump_site(conn, plot, sub)
    return {"updated": len(changed), "points": changed}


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
    from ai_inspection_server.app import camera_inventory, cells, clock, sync, db as hub_db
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
            hub_db.update(conn, "ai_inspection_point", dict(sub_plot=sub,
                          content_hash=vault.digest(fields), synced_at=clock.now(),
                          **camera_inventory.point_payload(vault, fields)), "record_id=%s", (rid,))
            affected.update((row["sub_plot"],sub))
            audit(conn,user,"batch_update",rid,body.plot)
        for sub in sorted(affected):
            sync.bump_site(conn,body.plot,sub)
    return {"updated": len(body.versions)}
