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
def machines(request: Request, audit: bool = False):
    from ai_inspection_server.app import clock, config, digital_scope, runtime_settings
    with db.session(request.app.state.cfg.db, autocommit=True) as conn:
        minutes = runtime_settings.offline_minutes(conn, config.Config().api.heartbeat_offline_min)
        extra = "id,stats_json,config_stale," if audit else ""
        rows = db.query(conn, f"SELECT {extra}machine_id,plot,sub_plot,is_enabled,revoked_at,cur_version,last_heartbeat_at, "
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
                                    "掉线" if now > deadline else "在线")
            row["offline_since"] = deadline if row["online_status"] == "掉线" else None
            row["offline_reason"] = f"超过 {minutes} 分钟未收到心跳" if row["offline_since"] else None
        if not audit:
            return rows

        from ai_inspection_server.app.runtime import kv_get
        from .client_releases import LATEST_PACKAGE_KEY
        from .point_maintenance import _vault
        stored = kv_get(conn, LATEST_PACKAGE_KEY)
        target = _vault().open(stored).get("version", "") if stored else ""
        points = db.query(conn, "SELECT plot,sub_plot,COUNT(*) AS point_count FROM ai_inspection_point "
                                "WHERE is_deleted=0 AND plot<>'' GROUP BY plot,sub_plot")
        points = digital_scope.filter_plots(points, digital_scope.plots(conn))
        return terminal_audit(rows, points, projects, target, now)


def terminal_audit(rows, points, projects, target, now):
    from collections import Counter
    from ai_inspection_server.app import central_frames

    def pair(row):
        return row["plot"], row["sub_plot"]

    def version(value):
        parts = (value or "").split(".")
        if len(parts) in (3, 4) and all(p.isdecimal() for p in parts):
            return tuple(map(int, parts)) + (0,) * (4-len(parts))

    counts = Counter(pair(r) for r in rows if r["access_status"] == "已启用")
    baseline = version(target)
    for row in rows:
        row["owner"] = str(row.pop("id"))
        enabled = row["access_status"] == "已启用"
        online = row["online_status"] == "在线"
        duplicate = enabled and counts[pair(row)] > 1
        eligible = bool(enabled and not duplicate and central_frames.active(row, now))
        try:
            stats = json.loads(row.pop("stats_json", None) or "{}")
        except (ValueError, TypeError):
            stats = {}
        relay = isinstance(stats, dict) and stats.get("relay_only") is True
        unified = relay and stats.get("fleet_relay") is True
        pilot = relay and central_frames.pilot(row)
        fresh = bool(row["last_heartbeat_at"] and
                     -60 <= (now-row["last_heartbeat_at"]).total_seconds() < 900)
        reported = version(row["cur_version"])
        behind = bool(enabled and baseline and reported and reported < baseline)
        stale = row.pop("config_stale")
        row.update(duplicate=duplicate, behind=behind, eligible=eligible,
                   mode=("无法确认" if not online or not fresh else "统一纯转发" if unified else
                         "试点纯转发" if pilot else "仅确认纯转发" if relay else "未确认纯转发"),
                   sync=("未知" if not online or stale is None else "已过期" if stale else "有效"))
    missing = [dict(p, project=projects.get(p["plot"], ""), missing=True)
               for p in points if not counts[pair(p)]]
    return dict(rows=rows, missing=missing, target=target)




@router.post("/machines/{machine_id}/reset-registration")
def reset_machine_registration(machine_id: str, request: Request,
                               actor: CurrentUser = Depends(require_management_admin)):
    from ai_inspection_server.app import clock, crypto, db as hub_db, digital_scope

    require_write(request)
    with db.session(request.app.state.cfg.db) as conn:
        machine = db.one(conn, "SELECT id,plot,sub_plot FROM ai_inspection_machine WHERE machine_id=%s", (machine_id,))
        scope = digital_scope.plots(conn)
        if not machine or (scope is not None and machine["plot"] not in scope):
            raise HTTPException(404, "找不到该项目终端")
        pair = machine["plot"], machine["sub_plot"]
        if not db.one(conn, "SELECT id FROM ai_inspection_site WHERE plot=%s AND sub_plot=%s FOR UPDATE", pair):
            raise HTTPException(409, "请先登记对应子地块")
        machines = db.query(conn, "SELECT id FROM ai_inspection_machine WHERE plot=%s AND sub_plot=%s FOR UPDATE", pair)
        if len(machines) != 1 or machines[0]["id"] != machine["id"]:
            raise HTTPException(409, "该子地块有多条终端记录，请先核对终端归属")
        now = clock.now()
        db.execute(conn, "DELETE FROM ai_inspection_enroll WHERE plot=%s AND sub_plot=%s", pair)
        hub_db.update(conn, "ai_inspection_machine", {
            "token_hash": crypto.token_hash(crypto.new_token()),
            "is_enabled": 1, "revoked_at": None, "last_seen_at": None,
            "last_heartbeat_at": None, "cur_version": "",
        }, "id=%s", (machine["id"],))
    log.info("hub_machine_registration_reset user_id=%s machine_id=%s", actor.id, machine_id)
    return {"ok": True}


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


class AuditModelChoice(BaseModel):
    ref: str = Field(default="", max_length=64)
    secret: str = Field(default="", max_length=1024)


class AuditSettingsUpdate(BaseModel):
    choice: AuditModelChoice | None = None
    values: dict = Field(default_factory=dict)
    previous: dict = Field(default_factory=dict)


class AuditRescueBody(BaseModel):
    note: str = Field(default="", max_length=255)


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


def _audit_models(conn):
    import hashlib
    from . import model_library as lib
    options = {}
    catalog = lib.catalog(conn)
    rows = lib.inventory(conn, catalog) if os.getenv("AI_INSPECTION_DATA_KEY") else lib.public(catalog)
    for row in rows:
        if not row["base"]:
            continue
        identity = [row[k] for k in ("provider", "model", "base")]
        direct = row.get("direct") is True
        if direct:
            identity.append("vllm-local" if row.get("vllm") else "ollama-local")
        ref = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        options[ref] = {k: row[k] for k in ("name", "provider", "model", "base")}
        if direct:
            from ai_inspection_server.app.model_thinking import LOCAL_BASE, VLLM_BASE
            options[ref].update(direct=True, vllm=bool(row.get("vllm")), base=VLLM_BASE if row.get("vllm") else LOCAL_BASE)
    return options


def _visible_settings(values):
    public = dict(values)
    target = public.pop("_target", None)
    if target:
        public["model_revision"] = target["revision"]
    return public


def _audit_target(conn, choice, old):
    from . import model_library as lib
    from .point_maintenance import _vault
    from uuid import uuid4
    if not choice.ref:
        return None
    item = _audit_models(conn).get(choice.ref)
    if not item:
        raise HTTPException(409, "模型已变更，请刷新并重新选择")
    if len(item["model"]) > 64:
        raise HTTPException(422, "审核记录支持的模型 ID 最长为 64 字符")
    if item.get("direct"):
        if choice.secret:
            raise HTTPException(422, "本机直连无需审核密钥")
        return dict(**item, ref=choice.ref, revision=uuid4().hex)
    address = lib.endpoint(item["base"])
    lib.require_allowed(address)
    secret = choice.secret.strip()
    if not secret and old and old["ref"] == choice.ref:
        return old
    if not secret or not secret.isascii() or not secret.isprintable() or any(c in secret for c in " ,;"):
        raise HTTPException(422, "选择新模型时请填写一个独立的审核 API Key")
    token = _vault().seal(dict(secret=secret, base=address, model=item["model"]))
    return dict(**item, ref=choice.ref, token=token, revision=uuid4().hex)


@router.post("/audit/probe")
def probe_audit_model(body: AuditModelChoice, request: Request,
                      actor: CurrentUser = Depends(require_management_admin)):
    from ai_inspection_server.app import ai_audit
    from . import model_library as lib
    from .point_maintenance import _vault
    require_write(request)
    with db.session(request.app.state.cfg.db, autocommit=True) as conn:
        old = ai_audit.read_settings(conn).get("_target")
        target = _audit_target(conn, body, old)
    if not target:
        raise HTTPException(422, "请选择模型库中的视觉模型")
    if target.get("direct"):
        return lib.run_probe(lib.Probe(model=target["model"], base=target["base"]), request,
                             target["base"], local=dict(target, thinking="off"))
    auth = _vault().open(target["token"])
    if auth["base"] != target["base"] or auth["model"] != target["model"]:
        raise HTTPException(409, "凭据与模型不匹配，请重新配置")
    return lib.run_probe(lib.Probe(**auth), request, auth["base"])


@router.get("/audit/settings")
def get_audit_settings(request: Request):
    from ai_inspection_server.app import ai_audit, config as hub_config, runtime as hub_runtime
    from ai_inspection_server.app.config_source import database_owned
    base = hub_config.load().audit
    with db.session(request.app.state.cfg.db, autocommit=True) as conn:
        raw_values = ai_audit.read_settings(conn)
        eff = ai_audit.effective_config(conn, base)
        pending = int(db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_event "
                                      "WHERE audit_state='pending' AND status='open'") or 0)
        hb = ai_audit.heartbeat_at(conn)
        alive = ai_audit.auditor_alive(conn, eff.auditor_stale_sec)
        rule_source_kv = hub_runtime.kv_get(conn, "sync:rule_source") or ""
        live_raw = hub_runtime.kv_get(conn, "ai_audit:runtime_status")
        live = json.loads(live_raw) if live_raw else {}
        if "mode" not in raw_values and live.get("mode"):
            eff.mode = live["mode"]
            eff.enabled = bool(live.get("enabled"))
        options = _audit_models(conn)
        target = raw_values.get("_target")
        if target and target["ref"] not in options:
            options[target["ref"]] = dict(name="已保存快照（模型库已变更）", model=target["model"],
                                          provider=target["provider"], base=target["base"], direct=bool(target.get("direct")), vllm=bool(target.get("vllm")))
    return {
        "values": _visible_settings(raw_values),
        "models": options, "selected": target["ref"] if target else "",
        "reported_model": live.get("model", ""),
        "effective": {
            "enabled": eff.enabled,
            "mode": eff.mode,
            "provider": eff.provider,
            "model": eff.model,
            "timeout_sec": eff.timeout_sec,
            "max_block_wait_sec": eff.max_block_wait_sec,
            "auditor_stale_sec": eff.auditor_stale_sec,
            "dedup_cooldown_min": eff.dedup_cooldown_min,
            "breaker_threshold": eff.breaker_threshold,
            "breaker_pause_sec": eff.breaker_pause_sec,
            "prompt_template": eff.prompt_template or ai_audit.DEFAULT_PROMPT_TMPL,
            "using_custom_template": bool(eff.prompt_template),
        },
        "defaults": {
            **{key: getattr(base, key) for key in ai_audit.INT_SETTING_BOUNDS},
            "prompt_template": ai_audit.DEFAULT_PROMPT_TMPL,
            "recovery_template": ai_audit.RECOVERY_PROMPT_TMPL,
        },
        "bounds": {
            k: {"label": label, "min": lo, "max": hi}
            for k, (label, lo, hi) in ai_audit.INT_SETTING_BOUNDS.items()
        },
        "status": {
            "auditor_alive": alive,
            "auditor_heartbeat": hb.isoformat(" ") if hb else "",
            "pending": pending,
            "rule_source_db": (rule_source_kv == "database") if rule_source_kv else database_owned("rules"),
        },
    }


@router.put("/audit/settings")
def put_audit_settings(body: AuditSettingsUpdate, request: Request,
                       actor: CurrentUser = Depends(require_management_admin)):
    from ai_inspection_server.app import ai_audit, clock, config as hub_config
    from ai_inspection_server.app.runtime import kv_set
    require_write(request)
    try:
        cleaned = ai_audit.validate_settings(body.values)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    base = hub_config.load().audit
    with db.session(request.app.state.cfg.db) as conn:
        k = ai_audit.SETTINGS_KV
        db.execute(conn, "INSERT IGNORE INTO ai_inspection_kv (k,v,updated_at) VALUES (%s,%s,%s)",
                   (k, "{}", clock.now()))
        current = db.one(conn, "SELECT v FROM ai_inspection_kv WHERE k=%s FOR UPDATE", (k,))
        try:
            cur_obj = json.loads(current["v"]) if current and current.get("v") else {}
        except ValueError:
            cur_obj = {}
        if _visible_settings(cur_obj) != body.previous:
            raise HTTPException(409, "二审配置已被他人修改，请刷新后重试")
        target = cur_obj.get("_target")
        if body.choice is not None and (body.choice.secret or body.choice.ref != (target or {}).get("ref", "")):
            target = _audit_target(conn, body.choice, target)
        if target:
            cleaned["_target"] = target
        kv_set(conn, k, json.dumps(cleaned, ensure_ascii=False))
        ai_audit.clear_settings_cache()
        eff = ai_audit.effective_config(conn, base)
        released = 0
        if eff.mode != "block":
            released = ai_audit.release_all_pending(conn, reason="管理后台切换二审模式自动放行", in_tx=True)
    log.info("hub_audit_settings_update user_id=%s mode=%s released=%s", actor.id, eff.mode, released)
    return {"ok": True, "mode": eff.mode, "released_pending": released}


@router.get("/audit/records")
def list_audit_records(request: Request, days: int = 7, verdict: str = "", status: str = "",
                       audit_state: str = "", plot: str = "", rule_code: str = "", limit: int = 200, outcome: str = ""):
    from ai_inspection_server.app import ai_audit, config as hub_config, digital_scope
    base = hub_config.load().audit
    days = max(1, min(int(days), 90))
    limit = max(1, min(int(limit), 500))
    with db.session(request.app.state.cfg.db, autocommit=True) as conn:
        eff = ai_audit.effective_config(conn, base)
        allowed = digital_scope.plots(conn)
        if allowed is not None and plot and plot not in allowed:
            raise HTTPException(404, "该地块不在当前管理范围")
        rows = ai_audit.list_audits(
            conn, verdict=verdict, status=status, audit_state=audit_state,
            plot=plot, rule_code=rule_code, days=days, limit=limit, allowed_plots=allowed, outcome=outcome,
        )
        stats = ai_audit.summary(conn, days=days, allowed_plots=allowed, plot=plot, rule_code=rule_code)
        plots = sorted({r["plot"] for r in db.query(conn, "SELECT DISTINCT plot FROM ai_inspection_site ORDER BY plot")
                        if r.get("plot") and (allowed is None or r["plot"] in allowed)})
        rules = db.query(conn, "SELECT rule_code, scene FROM ai_inspection_rule WHERE is_deleted=0 ORDER BY rule_code")
    return {
        "mode": eff.mode,
        "enabled": eff.enabled,
        "model": eff.model,
        "summary": stats,
        "audits": rows,
        "plots": plots,
        "rules": rules,
    }


@router.post("/audit/records/{event_id}/rescue")
def rescue_audit_record(event_id: str, body: AuditRescueBody, request: Request,
                        actor: CurrentUser = Depends(require_management_admin)):
    from ai_inspection_server.app import digital_scope, events
    require_write(request)
    eid = event_id.strip().lower()
    with db.session(request.app.state.cfg.db) as conn:
        ev = events.get(conn, eid)
        if ev is None:
            raise HTTPException(404, "事件不存在")
        allowed = digital_scope.plots(conn)
        if allowed is not None and ev["plot"] not in allowed:
            raise HTTPException(404, "该事件不在当前管理范围")
        try:
            rescued = events.rescue_blocked(
                conn, eid, actor=actor.username or str(actor.id), note=body.note, in_tx=True,
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
    log.info("hub_audit_rescue user_id=%s event_id=%s", actor.id, eid)
    return {"ok": True, "event_id": rescued["event_id"], "status": rescued["status"],
            "audit_state": rescued["audit_state"]}


@router.get("/audit/records/{event_id}/image")
def audit_record_image(event_id: str, request: Request, marked: int = 1, crop: int | None = None):
    """代理读取中台二审图片（支持带框全景图 marked=1、原图 marked=0、局部放大图 crop=0/1）。"""
    import requests as http_requests
    from ai_inspection_server.app import digital_scope, events
    eid = event_id.strip().lower()
    with db.session(request.app.state.cfg.db, autocommit=True) as conn:
        ev = events.get(conn, eid)
        if ev is None:
            raise HTTPException(404, "事件不存在")
        allowed = digital_scope.plots(conn)
        if allowed is not None and ev["plot"] not in allowed:
            raise HTTPException(404, "该事件不在当前管理范围")
    cfg = request.app.state.cfg
    if not cfg.api.hub_base or not cfg.api.hub_admin_token:
        raise HTTPException(404, "中台图片接口未配置")
    base = cfg.api.hub_base.rstrip("/")
    if crop is not None:
        url = f"{base}/admin/events/{eid}/images/first/crop/{int(crop)}"
    else:
        url = f"{base}/admin/events/{eid}/images/first?marked={1 if marked else 0}"
    r = http_requests.get(url, headers={"Authorization": "Bearer " + cfg.api.hub_admin_token}, timeout=30)
    if r.status_code == 404:
        raise HTTPException(404, "图片不存在或已过保留期")
    if r.status_code != 200:
        raise HTTPException(502, "中台图片读取失败")
    return Response(r.content, media_type=r.headers.get("Content-Type", "image/jpeg"),
                    headers={"Cache-Control": "private, max-age=300"})
