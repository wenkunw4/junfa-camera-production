"""Management UI for hub settings backed by the existing hub tables."""
import json
import os
from pathlib import Path
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pymysql.err import IntegrityError
from pydantic import BaseModel, Field, StrictInt

from .. import db
from .management import CurrentUser, log, require_management_admin

router = APIRouter(prefix="/api/manage/hub", dependencies=[Depends(require_management_admin)])


class ParameterUpdate(BaseModel):
    values: dict[str, StrictInt] = Field(max_length=10)
    previous: dict[str, StrictInt] = Field(max_length=10)


class SiteDispatch(BaseModel):
    plot: str = Field(min_length=1, max_length=64)
    sub_plot: str = Field(max_length=64)
    channel: str | None = Field(default=None, max_length=16)
    mirror_feishu: bool | None = None
    hub_records_only: bool | None = None
    tw_owner_id: str | None = Field(default=None, max_length=64)
    tw_room_id: str | None = Field(default=None, max_length=64)
    tw_cust_id: str | None = Field(default=None, max_length=64)


class RuleDispatch(BaseModel):
    tw_enabled: bool | None = None
    order_threshold: int | None = Field(default=None, ge=1, le=10000)
    sla_minutes: int | None = Field(default=None, ge=1, le=10080)


def require_write(request):
    if (getattr(request.app.state, "point_preview", False)
            or request.headers.get("X-Admin-Intent") != "maintain-hub"
            or request.headers.get("Sec-Fetch-Site") == "cross-site"):
        raise HTTPException(403, "请从中台维护页面提交")


@router.get("/settings/{group}")
def get_settings(group: str, request: Request):
    from ai_inspection_server.app import config, runtime_settings as settings
    if group not in settings.SETTINGS:
        raise HTTPException(404, "配置栏目不存在")
    defaults = settings.baseline(config.Config(), group)
    with db.session(request.app.state.cfg.db, autocommit=True) as conn:
        try:
            values = settings.read(conn, group)
        except ValueError:
            raise HTTPException(503, "已保存的中台参数格式异常") from None
    fields = [
        dict(name=name, label=label, minimum=lower, maximum=upper, default=defaults[name])
        for name, (_, label, lower, upper) in settings.SETTINGS[group].items()
    ]
    return {"fields": fields, "values": values}


@router.put("/settings/{group}")
def set_settings(group: str, body: ParameterUpdate, request: Request,
                 actor: CurrentUser = Depends(require_management_admin)):
    from ai_inspection_server.app import clock, runtime_settings as settings
    from ai_inspection_server.app.runtime import kv_set
    require_write(request)
    if group not in settings.SETTINGS:
        raise HTTPException(404, "配置栏目不存在")
    try:
        settings.validate(group, body.values)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    with db.session(request.app.state.cfg.db) as conn:
        k = settings.key(group)
        db.execute(conn, "INSERT IGNORE INTO ai_inspection_kv (k,v,updated_at) VALUES (%s,%s,%s)",
                   (k, "{}", clock.now()))
        current = db.one(conn, "SELECT v FROM ai_inspection_kv WHERE k=%s FOR UPDATE", (k,))
        if json.loads(current["v"]) != body.previous:
            raise HTTPException(409, "参数已被修改，请刷新后重试")
        kv_set(conn, k, json.dumps(body.values))
    log.info("hub_parameters_update user_id=%s group=%s", actor.id, group)
    return {"ok": True}


@router.get("/sites")
def sites(request: Request):
    from ai_inspection_server.app import digital_scope
    from ai_inspection_server.app.dispatch_settings import list_sites
    columns = ("plot", "sub_plot", "is_enabled", "channel", "mirror_feishu", "hub_records_only", "tw_owner_id", "tw_room_id", "tw_cust_id")
    with db.session(request.app.state.cfg.db, autocommit=True) as conn:
        rows = digital_scope.filter_plots(list_sites(conn), digital_scope.plots(conn))
        from ai_inspection_server.app.plot_projects import mapping
        projects = mapping(conn)
        return [dict({name: row[name] for name in columns}, project=projects.get(row["plot"], "")) for row in rows]


@router.patch("/sites")
def edit_site(body: SiteDispatch, request: Request, actor: CurrentUser = Depends(require_management_admin)):
    from ai_inspection_server.app import digital_scope
    from ai_inspection_server.app.dispatch_settings import update_site
    require_write(request)
    values = body.model_dump(exclude={"plot", "sub_plot"}, exclude_none=True)
    with db.session(request.app.state.cfg.db) as conn:
        selected = digital_scope.plots(conn)
        if selected is not None and body.plot not in selected:
            raise HTTPException(404, "该地块不在数字摄像头项目范围")
        result = update_site(conn, body.plot, body.sub_plot, values)
        if body.hub_records_only:
            from ..hub_records import mark_cutover
            if not db.one(conn, "SELECT id FROM dash_hub_cutover WHERE plot=%s AND sub_plot=%s",
                          (body.plot, body.sub_plot)):
                channel = db.scalar(conn, "SELECT channel FROM ai_inspection_site WHERE plot=%s AND sub_plot=%s",
                                    (body.plot, body.sub_plot))
                mark_cutover(conn, body.plot, body.sub_plot, "tianwen" if channel == "tianwen" else "feishu")
    log.info("hub_site_dispatch_update user_id=%s", actor.id)
    return result


@router.get("/rules")
def rules(request: Request):
    from ai_inspection_server.app.dispatch_settings import list_rules
    with db.session(request.app.state.cfg.db, autocommit=True) as conn:
        return [row for row in list_rules(conn) if row["rule_code"]]


@router.patch("/rules/{rule_code}")
def edit_rule(rule_code: str, body: RuleDispatch, request: Request,
              actor: CurrentUser = Depends(require_management_admin)):
    from ai_inspection_server.app.dispatch_settings import update_rule
    require_write(request)
    with db.session(request.app.state.cfg.db) as conn:
        result = update_rule(conn, rule_code, body.model_dump(exclude_none=True))
    log.info("hub_rule_dispatch_update user_id=%s", actor.id)
    return result


class PendingMachine(BaseModel):
    plot: str = Field(min_length=1, max_length=64)
    sub_plot: str = Field(max_length=64)
    machine_id: str = Field(min_length=1, max_length=64, pattern=r"^[^/\\\x00-\x1f]+$")


@router.post("/machines", status_code=201)
def add_pending_machine(body: PendingMachine, request: Request, actor: CurrentUser = Depends(require_management_admin)):
    from ai_inspection_server.app import clock, crypto, digital_scope
    require_write(request)
    plot, sub, machine = body.plot.strip(), body.sub_plot.strip(), body.machine_id.strip()
    if not machine or machine in (".", ".."):
        raise HTTPException(422, "请填写有效的终端标识")
    with db.session(request.app.state.cfg.db) as conn:
        scope = digital_scope.plots(conn)
        if (scope is not None and plot not in scope) or not db.one(
            conn, "SELECT id FROM ai_inspection_site WHERE plot=%s AND sub_plot=%s AND is_enabled=1 FOR UPDATE",
            (plot, sub)
        ):
            raise HTTPException(422, "请先在基础数据中登记并启用对应的标准地块和子地块")
        try:
            db.execute(conn, "INSERT INTO ai_inspection_machine (machine_id,plot,sub_plot,token_hash,created_at) "
                             "VALUES (%s,%s,%s,%s,%s)", (machine, plot, sub, crypto.token_hash(crypto.new_token()), clock.now()))
        except IntegrityError as exc:
            if exc.args[0] == 1062:
                raise HTTPException(409, "该终端标识已登记，请查看已有终端或更换标识") from None
            raise
    log.info("hub_pending_machine_added user_id=%s machine_id=%s", actor.id, machine)
    return {"machine_id": machine}


@router.get("/machines")
def machines(request: Request):
    from ai_inspection_server.app import clock, config, digital_scope, runtime_settings
    with db.session(request.app.state.cfg.db, autocommit=True) as conn:
        minutes = runtime_settings.offline_minutes(conn, config.Config().api.heartbeat_offline_min)
        rows = db.query(conn, "SELECT machine_id,plot,sub_plot,is_enabled,revoked_at,cur_version,last_heartbeat_at, "
                              "CASE WHEN is_enabled=1 AND revoked_at IS NULL AND last_heartbeat_at IS NULL "
                              "THEN 1 ELSE 0 END AS can_issue_code "
                              "FROM ai_inspection_machine ORDER BY plot,sub_plot,machine_id")
        rows = digital_scope.filter_plots(rows, digital_scope.plots(conn))
        from ai_inspection_server.app.plot_projects import mapping
        projects = mapping(conn)
        now = clock.now()
        for row in rows:
            row["project"] = projects.get(row["plot"], "")
            heartbeat = row["last_heartbeat_at"]
            deadline = heartbeat + timedelta(minutes=minutes) if heartbeat else None
            enabled = row["is_enabled"] and not row["revoked_at"]
            row["access_status"] = "已撤销" if row["revoked_at"] else "已启用" if enabled else "已停用"
            row["online_status"] = ("不监测" if not enabled else "未上线" if deadline is None else
                                    "离线" if now > deadline else "在线")
            row["offline_since"] = deadline if row["online_status"] == "离线" else None
            row["offline_reason"] = f"超过 {minutes} 分钟未收到心跳" if row["offline_since"] else None
        return rows



@router.post("/machines/{machine_id}/enroll-code")
def issue_enroll_code(machine_id: str, request: Request, response: Response,
                      actor: CurrentUser = Depends(require_management_admin)):
    from ai_inspection_server.app import digital_scope
    require_write(request)
    with db.session(request.app.state.cfg.db) as conn:
        ticket = _installation_ticket(conn, machine_id, digital_scope.plots(conn))
    code = ticket["code"]
    log.info("hub_enrollment_code_issued user_id=%s machine_id=%s", actor.id, machine_id)
    response.headers["Cache-Control"] = "no-store"
    return {"code": code, "expires_in_hours": 24}


def _installation_ticket(conn, machine_id, selected):
    from ai_inspection_server.app import enroll
    machine = db.one(conn, "SELECT plot,sub_plot,is_enabled,revoked_at,last_heartbeat_at "
                           "FROM ai_inspection_machine WHERE machine_id=%s FOR UPDATE", (machine_id,))
    if not machine or (selected is not None and machine["plot"] not in selected):
        raise HTTPException(404, "找不到该项目终端")
    if not machine["is_enabled"] or machine["revoked_at"] or machine["last_heartbeat_at"]:
        raise HTTPException(409, "仅可为已启用且从未上报心跳的终端生成接入码")
    plot, sub = machine["plot"], machine["sub_plot"]
    if not db.one(conn, "SELECT id FROM ai_inspection_point WHERE plot=%s AND sub_plot=%s "
                        "AND is_deleted=0 AND record_type IN ('','截图') LIMIT 1", (plot, sub)):
        raise HTTPException(409, "该地块没有已同步的截图点位")
    try:
        code = enroll.create(conn, machine_id, plot, sub)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"machine_id": machine_id, "plot": plot, "sub_plot": sub, "code": code}


class InstallationSelection(BaseModel):
    machines: list[str] = Field(min_length=1, max_length=100)


@router.get("/installer-template")
def installer_template():
    path = Path(os.environ.get("DASH_INSTALLER_TEMPLATE", "/opt/ai-dashboard/installers/JunfaInspection_Setup_3.0.10_x64.exe"))
    if not path.is_file():
        raise HTTPException(404, "服务器尚未配置完整安装模板，请选择本地模板。")
    return FileResponse(path, media_type="application/octet-stream", filename=path.name)


@router.post("/installation-tickets")
def installation_tickets(body: InstallationSelection, request: Request, response: Response,
                         actor: CurrentUser = Depends(require_management_admin)):
    from ai_inspection_server.app import digital_scope
    require_write(request)
    with db.session(request.app.state.cfg.db) as conn:
        scope = digital_scope.plots(conn)
        tickets = [_installation_ticket(conn, machine, scope) for machine in sorted(set(body.machines))]
        if len({(t["plot"], t["sub_plot"]) for t in tickets}) != len(tickets):
            raise HTTPException(409, "同一子地块一次请选择一台终端")
    response.headers["Cache-Control"] = "no-store"
    log.info("hub_installation_tickets user_id=%s count=%s", actor.id, len(tickets))
    return {"tickets": tickets}
