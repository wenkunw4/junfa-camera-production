"""中台接口。现场程序只和这里打交道，不再直接调用飞书。

  现场接口：每台机器一个令牌（Bearer），只拿得到本地块的数据。
  运维接口：/admin 下，用运维令牌。
  图片外链：/img 下，带签名和有效期，给天问和飞书卡片用。
"""
from __future__ import annotations

from .config_source import LOCAL_POINT_PREFIX, database_owned, event_mirror_enabled
from . import dispatch_settings, runtime_settings

import datetime as dt
import json
import logging
import os
from . import central_frames
from typing import Any, List, Optional

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import client_releases, clock, config as config_mod, configpkg, crypto, db, events, images, outbox, runtime, sync
from .channels import tianwen
from .config import API_PREFIX, Config

log = logging.getLogger(__name__)

POINT_ACTIVE, POINT_INACTIVE = "有效", "无效"


# ── 请求体 ──

class Heartbeat(BaseModel):
    version: str = ""
    config_version: str = ""
    config_stale: bool = False
    stats: dict = Field(default_factory=dict)
    upgrade: Optional[dict] = None       # {record_id, result, err_log}


class PointStatus(BaseModel):
    record_id: str
    status: str
    err_log: str = ""
    at: Optional[int] = None             # epoch 毫秒


class PointStatusBatch(BaseModel):
    items: List[PointStatus]


class PointRuntime(BaseModel):
    record_id: str = Field(max_length=64)
    at: int = Field(gt=0)
    run_status: str
    error_code: str = ''
    error_detail: str = Field(default='', max_length=512)
    last_ai_at: Optional[int] = Field(default=None, gt=0)
    heartbeat_at: Optional[int] = Field(default=None, gt=0)


class PointRuntimeBatch(BaseModel):
    items: List[PointRuntime] = Field(max_length=500)


class EventIn(BaseModel):
    event_id: str
    seq: int
    action: str
    at: Optional[int] = None
    point_record_id: str = ""
    point_name: str = ""
    unit_name: str = ""
    rule_code: str = ""
    matched_rule_codes: Optional[List[str]] = Field(default=None, max_length=128)
    analyzed_rule_codes: Optional[List[str]] = Field(default=None, max_length=128)
    scene: str = ""
    count: int = 0
    ai_status: str = ""
    ai_reason: str = ""
    category: str = ""
    boxes: Optional[List[dict]] = None
    duration_ms: int = 0


class MachineIn(BaseModel):
    machine_id: str
    plot: str
    sub_plot: str = ""


class SitePatch(BaseModel):
    plot: str
    sub_plot: str = ""
    channel: Optional[str] = None
    mirror_feishu: Optional[bool] = None
    hub_records_only: Optional[bool] = None
    is_enabled: Optional[bool] = None
    tw_owner_id: Optional[str] = None
    tw_room_id: Optional[str] = None
    tw_cust_id: Optional[str] = None


class RulePatch(BaseModel):
    tw_type_value: Optional[str] = None
    tw_type_path: Optional[str] = None
    order_threshold: Optional[int] = None
    sla_minutes: Optional[int] = None
    tw_enabled: Optional[bool] = None


def tick_sig(stats: dict) -> str:
    """现场 3.0.3+ 心跳里的 started_at:last_tick_at；老版本不报就是空串（不参与停滞检查）"""
    try:
        started, tick = int(stats.get("started_at") or 0), int(stats.get("last_tick_at") or 0)
    except (TypeError, ValueError, AttributeError, OverflowError):
        return ""
    if not (0 < started < 10 ** 14 and 0 <= tick < 10 ** 14):     # 毫秒时间戳，库里列宽 40
        return ""
    return "%d:%d" % (started, tick)


def _dump(model: BaseModel, **kw) -> dict:
    return model.model_dump(**kw) if hasattr(model, "model_dump") else model.dict(**kw)


class EnrollmentCode(BaseModel):
    code: str


class EnrollIn(EnrollmentCode):
    plot: str
    sub_plot: str = ""
    version: str = ""
    recent_records: List[str] = Field(default_factory=list)   # 现场最近自己写过的飞书记录号


class CloseIn(BaseModel):
    reason: str = "ops_closed"
    misjudge: bool = False


def create_app(cfg: Optional[Config] = None, ctx: Optional[runtime.Ctx] = None,
               store: Optional[images.Store] = None, connect=None) -> FastAPI:
    cfg = cfg or config_mod.load()
    if not cfg.api.admin_token:
        raise RuntimeError("未配置 AI_INSPECTION_ADMIN_TOKEN，拒绝启动")
    ctx = ctx or runtime.build(cfg, with_feishu=False, with_tianwen=True)
    store = store or images.make_store(cfg)
    connect = connect or (lambda: db.session(cfg.db, autocommit=True))
    app = FastAPI(title="AI 巡检中台", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(GZipMiddleware, minimum_size=2000)     # 配置包一两百 KB，压一下

    def get_conn():
        with connect() as conn:
            yield conn

    def machine_of(conn=Depends(get_conn), authorization: str = Header(default="")) -> dict:
        token = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
        worker_token = os.getenv("AI_INSPECTION_A15_WORKER_TOKEN")
        fleet_key = os.getenv("JUNFA_FLEET_KEY")
        if fleet_key and token.startswith("fleet."):
            owner = token.split(".")[1]
            if not owner.isdigit() or len(owner)>19 or not crypto.same(token,central_frames.site_token(fleet_key,owner)):
                raise HTTPException(403,"调度凭据无效")
            m = db.one(conn,"SELECT * FROM ai_inspection_machine WHERE id=%s AND is_enabled=1 AND revoked_at IS NULL",(owner,))
            if not m or not central_frames.active(m,clock.now()):
                raise HTTPException(409,"终端未处于转发模式")
            return dict(m,central_worker=True)
        if not fleet_key and worker_token and crypto.same(token, worker_token):
            machines = db.query(conn, "SELECT * FROM ai_inspection_machine WHERE plot=%s AND sub_plot=%s "
                                "AND is_enabled=1 AND revoked_at IS NULL", (central_frames.SITE, central_frames.SITE))
            if (len(machines) != 1 or not central_frames.relay_ready(machines[0])
                    or not machines[0].get("last_heartbeat_at")
                    or clock.now() - machines[0]["last_heartbeat_at"] > dt.timedelta(minutes=15)):
                raise HTTPException(409, "A15 尚未确认独占转发模式")
            return dict(machines[0], central_worker=True)
        m = db.one(conn, "SELECT * FROM ai_inspection_machine WHERE token_hash=%s",
                   (crypto.token_hash(token),)) if token else None
        if m is None or not m["is_enabled"] or m["revoked_at"] is not None:
            raise HTTPException(401, "令牌无效或已吊销")
        now = clock.now()
        if m["last_seen_at"] is None or (now - m["last_seen_at"]).total_seconds() >= 60:
            db.update(conn, "ai_inspection_machine", {"last_seen_at": now}, "id=%s AND token_hash=%s", (m["id"], m["token_hash"]))
        return m

    def admin(authorization: str = Header(default="")) -> None:
        token = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
        if not token or not crypto.same(token, cfg.api.admin_token):
            raise HTTPException(401, "运维令牌无效")

    @app.exception_handler(events.Rejected)
    async def _rejected(_: Request, e: events.Rejected):
        return JSONResponse({"code": e.code, "message": e.message}, status_code=e.status)

    site = APIRouter(prefix=API_PREFIX)

    @site.get("/healthz")
    def healthz(conn=Depends(get_conn)):
        db.scalar(conn, "SELECT 1")
        return {"ok": True, "time": clock.to_ms(clock.now())}

    # ── 接入码换令牌（不需要令牌，接入码本身就是凭证）──
    feishu_holder: dict = {}

    def _import(plot: str, sub_plot: str, conn, extra_ids: list) -> dict:
        if database_owned("sites") or not event_mirror_enabled(configpkg.site_row(conn, plot, sub_plot)):
            return {"imported": 0}
        from .import_tracking import run_for_site
        ictx = ctx
        if ictx.feishu is None:
            # 接口进程平时不碰飞书，只有接入时要读一次业务表
            if "ctx" not in feishu_holder:
                feishu_holder["ctx"] = runtime.build(cfg, with_feishu=True)
            ictx = feishu_holder["ctx"]
        return run_for_site(conn, ictx, store, plot, sub_plot, extra_ids=extra_ids)

    def installer(authorization: str = Header(default="")):
        import hashlib
        import os
        from pathlib import Path
        verifier = os.environ.get("AI_INSPECTION_INSTALLER_SHA256")
        if verifier is None:
            verifier = Path(__file__).with_name("installer_key.sha256").read_text("ascii").strip()
        token = authorization.removeprefix("Bearer ")
        if token == authorization or not crypto.same(hashlib.sha256(token.encode()).hexdigest(), verifier):
            raise HTTPException(403, "安装包授权无效")

    @site.get("/installer/sites", dependencies=[Depends(installer)])
    def installer_sites(conn=Depends(get_conn)):
        from . import digital_scope
        rows = db.query(conn, "SELECT plot,sub_plot FROM ai_inspection_site WHERE is_enabled=1 ORDER BY plot,sub_plot")
        return digital_scope.filter_plots(rows, digital_scope.plots(conn))

    @site.post("/installer/claim", dependencies=[Depends(installer)])
    def installer_claim(body: SitePatch, conn=Depends(get_conn)):
        from . import digital_scope, enroll
        pair = (body.plot, body.sub_plot)
        with db.transaction(conn):
            site_row = db.one(conn, "SELECT id FROM ai_inspection_site WHERE plot=%s AND sub_plot=%s "
                                    "AND is_enabled=1 FOR UPDATE", pair)
            scope = digital_scope.plots(conn)
            if not site_row or (scope is not None and body.plot not in scope):
                raise HTTPException(404, "地块未启用")
            machines = db.query(conn, "SELECT machine_id,last_heartbeat_at,last_seen_at,is_enabled,revoked_at "
                                      "FROM ai_inspection_machine WHERE plot=%s AND sub_plot=%s FOR UPDATE", pair)
            if len(machines) > 1 or any(m["last_seen_at"] or m["last_heartbeat_at"] or m["revoked_at"]
                                       or not m["is_enabled"] for m in machines):
                raise HTTPException(409, "此地块已有终端登记。重装或换机时，请管理员在「终端接入状态」重置登记后再安装")
            if db.one(conn, "SELECT id FROM ai_inspection_enroll WHERE plot=%s AND sub_plot=%s AND "
                            "(used_at IS NOT NULL OR expire_at>%s) LIMIT 1", (*pair, clock.now())):
                raise HTTPException(409, "此地块已有接入申请，请核对终端接入状态")
            from . import cells
            model = configpkg._config_row(conn, ctx, "models", *pair)
            fields = model["fields"] if model else {}
            if (cells.field(fields, "状态") not in ("", "有效")
                    or any(not cells.field(fields, name) for name in ("厂商", "模型版本", "API KEY"))):
                raise HTTPException(409, "请先在「模型与远程维护」为所选子地块配置厂商、模型版本和 API Key")
            machine = machines[0]["machine_id"] if machines else (body.sub_plot or body.plot) + "-01"
            try:
                code = enroll.create(conn, machine, *pair)
            except ValueError as e:
                raise HTTPException(409, str(e)) from None
        return JSONResponse({"code": code}, headers={"Cache-Control": "no-store"})

    @site.post("/enroll/site")
    def enrollment_site(body: EnrollmentCode, conn=Depends(get_conn)):
        from . import enroll
        try:
            row = enroll.available_code(conn, body.code)
        except enroll.EnrollError as e:
            return JSONResponse({"code": e.code, "message": str(e)}, status_code=e.status)
        return {"plot": row["plot"], "sub_plot": row["sub_plot"]}

    @site.post("/enroll")
    def enroll_machine(body: EnrollIn, conn=Depends(get_conn)):
        from . import enroll
        try:
            return enroll.exchange(conn, body.code, body.plot, body.sub_plot, body.version,
                                   lambda p, sp: _import(p, sp, conn, body.recent_records), register_machine)
        except enroll.EnrollError as e:
            return JSONResponse({"code": e.code, "message": str(e)}, status_code=e.status)

    # ── 配置 ──
    @site.get("/config")
    def get_config(version: str = "", relay: bool = False, m: dict = Depends(machine_of), conn=Depends(get_conn)):
        current, package = configpkg.get(conn, ctx, m["plot"], m["sub_plot"])
        if m.get("central_worker"):
            if version and version==current:
                return {"changed":False,"version":current}
            return {"changed": version != current, "version": current, "config": dict(package, release=None)}
        if relay or central_frames.relay_ready(m) and not central_frames.pilot(m):
            points = package["points"]
            package = {k:package[k] for k in ("plot","sub_plot","enabled") if k in package}
            package["points"] = [{k:p.get(k) for k in ("record_id","auto_no","link")} for p in points]
            current = "f-" + ctx.vault.digest(package)[:28]
        current, package, release = client_releases.for_machine(conn, ctx, m, current, package)
        if version and version == current:
            return {"changed": False, "version": current, "server_time": clock.to_ms(clock.now())}
        client_releases.note_delivery(conn, release)
        return {"changed": True, "version": current, "server_time": clock.to_ms(clock.now()), "config": package}

    # ── 心跳 ──
    @site.post("/heartbeat")
    def heartbeat(body: Heartbeat, m: dict = Depends(machine_of), conn=Depends(get_conn)):
        if m.get("central_worker"):
            raise HTTPException(403, "中台不能代替终端发送心跳")
        now = clock.now()
        values: dict = {"last_heartbeat_at": now, "offline_alerted": 0, "config_stale": 1 if body.config_stale else 0,
                        "config_version": body.config_version[:32],
                        "stats_json": json.dumps(body.stats, ensure_ascii=False)[:20000]}
        if body.version:
            values["cur_version"] = body.version[:32]
        sig = tick_sig(body.stats)
        # Only the hub can attest to the preceding heartbeat and its receipt time.
        stats = dict(body.stats)
        stats.pop("_previous_relay_at", None)
        previous = m.get("last_heartbeat_at")
        if (previous and body.version and body.version == m.get("cur_version")
                and not body.config_stale and not m.get("config_stale")
                and central_frames.relay_ready(m) and body.stats.get("fleet_relay") is True
                and body.stats.get("relay_only") is True and sig):
            try:
                before = json.loads(m["stats_json"])
                if (before.get("started_at") == stats["started_at"]
                        and int(before["last_tick_at"]) < int(stats["last_tick_at"])
                        and 60 <= (now-previous).total_seconds() <= 900):
                    stats["_previous_relay_at"] = previous.isoformat()
            except (KeyError, ValueError, TypeError, OverflowError):
                pass
        values["stats_json"] = json.dumps(stats, ensure_ascii=False)[:20000]
        was_offline = (m.get("last_heartbeat_at") is None
                       or (now - m["last_heartbeat_at"]).total_seconds() > runtime_settings.offline_minutes(conn, cfg.api.heartbeat_offline_min) * 60)
        if "tick_sig" in m and (sig != (m.get("tick_sig") or "") or was_offline):
            # 离线（休眠、断网）刚恢复：定时任务要过一会儿才打点，从现在重新计时，不算停滞
            # 只记「这组值什么时候变的」（中台时间），不拿现场时钟和中台时钟比：现场电脑常有几分钟到几小时的偏差
            values.update({"tick_sig": sig, "tick_changed_at": now, "stall_alerted": 0})
        if body.upgrade and body.upgrade.get("result"):
            managed = client_releases.note_result(conn, m, body.upgrade)
            if not managed and not database_owned("releases"):
                values.update({"upgrade_record_id": str(body.upgrade.get("record_id") or "")[:64],
                               "upgrade_result": str(body.upgrade["result"])[:500],
                               "upgrade_err": str(body.upgrade.get("err_log") or "")[:500], "upgrade_pending": 1})
        db.update(conn, "ai_inspection_machine", values, "id=%s AND token_hash=%s", (m["id"], m["token_hash"]))
        current, package = configpkg.get(conn, ctx, m["plot"], m["sub_plot"])
        current, _, _ = client_releases.for_machine(conn, ctx, m, current, package)
        return {"ok": True, "config_version": current, "server_time": clock.to_ms(now)}

    frame_queue = central_frames.FrameQueue(cfg.image.root)

    @site.get("/frames/fleet")
    def fleet_sites(authorization: str = Header(default=""), conn=Depends(get_conn)):
        secret = os.getenv("JUNFA_FLEET_KEY")
        if not secret or not crypto.same(authorization,"Bearer "+secret):
            raise HTTPException(403,"无权读取转发列表")
        machines = db.query(conn,"SELECT id,plot,sub_plot,stats_json,last_heartbeat_at FROM ai_inspection_machine "
                                 "WHERE is_enabled=1 AND revoked_at IS NULL")
        from collections import Counter
        counts = Counter((m["plot"],m["sub_plot"]) for m in machines)
        return {"sites":[{k:m[k] for k in ("id","plot","sub_plot")} for m in machines
                         if counts[m["plot"],m["sub_plot"]]==1
                         and central_frames.active(m,clock.now())]}

    def queue_for(m):
        return central_frames.FrameQueue.fleet(m["id"]) if os.getenv("JUNFA_FLEET_KEY") else frame_queue

    @site.get("/frames/ready")
    def pilot_ready(m: dict = Depends(machine_of), conn=Depends(get_conn)):
        if os.getenv("JUNFA_FLEET_KEY") and not m.get("central_worker"):
            peers = db.query(conn,"SELECT id FROM ai_inspection_machine WHERE plot=%s AND sub_plot=%s "
                                  "AND is_enabled=1 AND revoked_at IS NULL",(m["plot"],m["sub_plot"]))
            from . import cells
            _,pkg=configpkg.get(conn,ctx,m["plot"],m["sub_plot"])
            fields=(pkg.get("model") or {}).get("fields") or {}
            model_ok = (cells.field(fields,"状态") in ("","有效")
                        and cells.field(fields,"接口地址").startswith("https://")
                        and all(cells.field(fields,k) for k in ("厂商","模型版本","API KEY")))
            return {"ready":bool(central_frames.running() and len(peers)==1 and pkg["enabled"] and model_ok),
                    "model_ready":bool(model_ok)}
        if not central_frames.pilot(m) or m.get("central_worker"):
            raise HTTPException(403, "非 A15 现场终端")
        return {"ready": bool(os.environ.get("AI_INSPECTION_A15_WORKER_TOKEN"))}

    @site.get("/frames/jobs")
    def frame_jobs(slots: int = Query(2, ge=1, le=2), m: dict = Depends(machine_of)):
        if not central_frames.relay_ready(m) or m.get("central_worker"):
            raise HTTPException(403, "该终端未启用转发")
        queue = queue_for(m)
        if os.getenv("JUNFA_FLEET_KEY") and not queue.path.exists():
            return {"jobs":[]}
        return {"jobs": queue.claim(m["id"], slots)}

    @site.put("/frames/jobs/{ticket}")
    async def submit_frame(ticket: str, request: Request, error: str = "", m: dict = Depends(machine_of)):
        if not central_frames.relay_ready(m) or m.get("central_worker"):
            raise HTTPException(403, "该终端未启用转发")
        data = bytearray()
        async for chunk in request.stream():
            if len(data)+len(chunk)>central_frames.MAX_BYTES:
                raise HTTPException(413, "视频帧过大")
            data.extend(chunk)
        await run_in_threadpool(queue_for(m).finish, m["id"], ticket, bytes(data), error)
        return {"ok": True}

    @site.post("/frames/capture/{point}")
    def capture_frame(point: str, m: dict = Depends(machine_of), conn=Depends(get_conn)):
        if not m.get("central_worker") or os.getenv("JUNFA_FLEET_KEY"):
            raise HTTPException(403, "仅旧版试点使用该接口")
        if not db.one(conn, "SELECT id FROM ai_inspection_point WHERE record_id=%s AND plot=%s "
                      "AND sub_plot=%s AND is_deleted=0", (point,m["plot"],m["sub_plot"])):
            raise HTTPException(404, "点位不属于 A15")
        return Response(frame_queue.capture(m["id"], point), media_type="video/mp4")

    # ── 点位取图状态 ──
    @site.post('/points/runtime')
    def point_runtime_report(body: PointRuntimeBatch, m: dict = Depends(machine_of), conn=Depends(get_conn)):
        from .point_runtime import ingest
        return ingest(conn,m,body.items)

    @site.post("/points/status")
    def points_status(body: PointStatusBatch, m: dict = Depends(machine_of), conn=Depends(get_conn)):
        changed, ignored = 0, 0
        for item in body.items[:2000]:
            if item.status not in (POINT_ACTIVE, POINT_INACTIVE) or not item.record_id.isascii():
                ignored += 1
                continue
            p = db.one(conn, "SELECT id, status, fs_status, status_changed_at FROM ai_inspection_point "
                             "WHERE record_id=%s AND plot=%s AND sub_plot=%s AND is_deleted=0",
                       (item.record_id, m["plot"], m["sub_plot"]))
            if p is None:
                ignored += 1                 # 不是本地块的点位，或者点位已经删了
                continue
            at = events.event_time(item.at, clock.now())
            values: dict = {"last_ok_at" if item.status == POINT_ACTIVE else "last_fail_at": at}
            current = p["status"] or POINT_ACTIVE      # 飞书里空着的状态按「有效」算
            if item.status != current:
                values.update({"status": item.status, "status_changed_at": at,
                               "writeback_pending": int(not database_owned("points")
                                                        and not item.record_id.startswith(LOCAL_POINT_PREFIX)
                                                        and item.status != (p["fs_status"] or POINT_ACTIVE))})
                if item.status == POINT_INACTIVE:
                    values["err_log"] = item.err_log[:500]
                changed += 1
            elif p["status_changed_at"] is None:
                values["status_changed_at"] = at       # 从此这个点位的状态以现场上报为准
            db.update(conn, "ai_inspection_point", values, "id=%s", (p["id"],))
        return {"ok": True, "changed": changed, "ignored": ignored}

    # ── 事件 ──
    @site.post("/events")
    def post_event(body: EventIn, m: dict = Depends(machine_of), conn=Depends(get_conn)):
        site_row = configpkg.ensure_site(conn, m["plot"], m["sub_plot"])
        return events.ingest(conn, ctx, store, m, site_row, _dump(body))

    @site.get("/events/open")
    def open_events(m: dict = Depends(machine_of), conn=Depends(get_conn)):
        return {"events": events.open_events(conn, m["plot"], m["sub_plot"])}

    def _own_event(conn, m: dict, event_id: str) -> dict:
        ev = events.get(conn, event_id.lower())
        if ev is None:
            raise events.Rejected(409, "unknown_event", "中台没有这个事件，请先上报新建")
        if not events.owned(ev, m):
            raise events.Rejected(403, "not_your_event", "这个事件不属于本机所在地块")
        return ev

    def _save_image(event_id: str, kind: str, raw: bytes, taken_at: Optional[int], boxes: str, m: dict) -> dict:
        with connect() as conn:
            ev = _own_event(conn, m, event_id)
            try:
                parsed = events.clean_boxes(json.loads(boxes)) if boxes else None
            except ValueError:
                raise events.Rejected(422, "bad_boxes", "boxes 不是合法 JSON")
            try:
                row = store.save(conn, ev, kind, raw, boxes=parsed,
                                 taken_at=events.event_time(taken_at, clock.now()))
            except images.StorageFull as e:
                raise events.Rejected(507, "storage_full", "%s，请稍后重传" % e)
            except images.BadImage as e:
                raise events.Rejected(422, "bad_image", str(e))
            site_row = configpkg.site_row(conn, ev["plot"], ev["sub_plot"]) or {}
            if (ev.get("audit_state") not in events.AUDIT_HOLD_STATES
                    and event_mirror_enabled(site_row) and not row["duplicate"]
                    and (ev["channel"] == "feishu" or site_row.get("mirror_feishu"))):
                outbox.enqueue(conn, "fs_sync", "fs_sync:%s:img:%s:%s" % (ev["event_id"], kind, row["sha256"][:12]),
                               {"seq": 0, "force": True}, event_id=ev["event_id"], delay_sec=5)
            return {"ok": True, "duplicate": row["duplicate"], "size": row["size_bytes"],
                    "width": row["width"], "height": row["height"]}

    @site.put("/events/{event_id}/images/{kind}")
    async def put_image(event_id: str, kind: str, request: Request, taken_at: Optional[int] = None,
                        boxes: str = "", m: dict = Depends(machine_of)):
        limit = cfg.image.max_upload_mb * 1024 * 1024
        if int(request.headers.get("content-length") or 0) > limit:
            raise events.Rejected(413, "too_large", "图片超过 %dMB" % cfg.image.max_upload_mb)
        raw = await request.body()
        return await run_in_threadpool(_save_image, event_id, kind, raw, taken_at, boxes, m)

    @site.get("/events/{event_id}/images/{kind}")
    def get_image(event_id: str, kind: str, marked: int = 0, m: dict = Depends(machine_of),
                  conn=Depends(get_conn)):
        _own_event(conn, m, event_id)
        row = store.get_row(conn, event_id.lower(), kind)
        if row is None:
            raise HTTPException(404, "没有这张图")
        return Response(store.read(row, marked=bool(marked)), media_type="image/jpeg")

    # ── 图片外链（签名 + 有效期）──
    @site.get("/img/{event_id}/{name}")
    def public_image(event_id: str, name: str, m: int = Query(1), exp: int = Query(0), sig: str = Query(""),
                     conn=Depends(get_conn)):
        kind = name[:-4] if name.endswith(".jpg") else name
        event_id = event_id.lower()
        if not store.verify(event_id, kind, m, exp, sig):
            raise HTTPException(403, "链接无效或已过期")
        row = store.get_row(conn, event_id, kind)
        if row is None:
            raise HTTPException(404, "图片已过保留期")
        try:
            data = store.read(row, marked=bool(m))
        except FileNotFoundError:
            raise HTTPException(404, "图片已过保留期")
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})

    # ── 运维接口 ──
    ops = APIRouter(prefix=API_PREFIX + "/admin", dependencies=[Depends(admin)])

    @ops.get("/cameras")
    def camera_inventory(plot: str = "", project: str = "", sub_plot: Optional[str] = None, brand: str = "",
                         scene: str = "", status: str = "", incomplete: bool = False, include_stats: bool = True, q: str = Query("", max_length=200),
                         page: int = Query(1, ge=1), size: int = Query(25, ge=1, le=500), estate: bool = False, conn=Depends(get_conn)):
        from . import camera_inventory as inventory
        if (estate and (not plot or include_stats)) or (not estate and size > 100):
            raise HTTPException(422, "沙盘仅支持读取单个地块")
        if status and status not in ("offline_total", "never_online") and status not in inventory.LABELS and not any(status in labels for labels in inventory.RUNTIME_DETAILS.values()):
            raise HTTPException(422, "状态筛选无效")
        data = inventory.snapshot(conn, ctx, plot=plot, project=project, sub_plot=sub_plot, brand=brand,
                                  scene=scene, status=status, q=q, page=page, size=size, incomplete=incomplete, include_stats=include_stats, estate=estate)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @ops.get("/inspection-execution")
    def inspection_execution(owner: str | None = None, conn=Depends(get_conn)):
        from . import digital_scope, execution
        from .central_frames import fleet_root
        allowed = digital_scope.plots(conn)
        try:
            data = execution.read_snapshot(fleet_root(), allowed, owner)
        except (OSError, EOFError, ValueError, KeyError, TypeError):
            raise HTTPException(503, "暂无执行快照，请检查中台调度服务，启动后约一分钟再试") from None
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    def scoped_history(record_id, conn):
        from . import digital_scope
        from pathlib import Path
        point = db.one(conn, "SELECT plot,sub_plot FROM ai_inspection_point WHERE record_id=%s AND is_deleted=0", (record_id,))
        allowed = digital_scope.plots(conn)
        if not point or (allowed is not None and point["plot"] not in allowed):
            raise HTTPException(404, "点位不可用")
        return Path(os.getenv("JUNFA_A15_HISTORY", "/var/lib/junfa-a15/rounds.db")).resolve()

    @ops.get("/camera-skips")
    def camera_skips(plot: str, sub_plot: Optional[str] = None, conn=Depends(get_conn)):
        from . import digital_scope
        from .round_images import latest_skips
        from pathlib import Path
        allowed = digital_scope.plots(conn)
        if allowed is not None and plot not in allowed:
            raise HTTPException(404, "地块不可用")
        sql = "SELECT record_id,name,auto_no,sub_plot FROM ai_inspection_point WHERE is_deleted=0 AND plot=%s"
        args = [plot]
        if sub_plot is not None:
            sql += " AND sub_plot=%s"
            args.append(sub_plot)
        start = clock.to_ms(clock.now().replace(hour=0, minute=0, second=0, microsecond=0))
        path = Path(os.getenv("JUNFA_A15_HISTORY", "/var/lib/junfa-a15/rounds.db")).resolve()
        rows = latest_skips(path, db.query(conn, sql, args), start, start+86400000)
        return JSONResponse({"rows": rows}, headers={"Cache-Control": "no-store"})

    @ops.get("/cameras/{record_id}/rounds")
    def camera_rounds(record_id: str, conn=Depends(get_conn)):
        from .round_images import recent
        return {"rows": recent(scoped_history(record_id, conn), record_id)}

    @ops.get("/cameras/{record_id}/rounds/{seq}/image")
    def camera_round_image(record_id: str, seq: int, at: int, marked: bool = True, conn=Depends(get_conn)):
        from .round_images import load
        raw = load(scoped_history(record_id, conn), record_id, seq, at, marked)
        if not raw:
            raise HTTPException(404, "本轮无图片或已过保留期")
        return Response(raw, media_type="image/jpeg", headers={"Cache-Control": "private, no-store"})

    @ops.post("/cameras/{record_id}/credentials")
    def camera_credentials(record_id: str, conn=Depends(get_conn)):
        from . import camera_inventory as inventory
        try:
            data = inventory.credentials(conn, ctx, record_id)
        except Exception:
            raise HTTPException(503, "凭据暂不可读取，请检查中台数据密钥") from None
        if data is None:
            raise HTTPException(404, "摄像头不存在或已删除")
        log.info("camera_credentials_read record_id=%s", record_id)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @ops.post("/machines")
    def create_machine(body: MachineIn, conn=Depends(get_conn)):
        token = register_machine(conn, body.machine_id, body.plot, body.sub_plot)
        return {"machine_id": body.machine_id, "token": token, "note": "令牌只显示这一次"}

    @ops.post("/machines/{machine_id}/revoke")
    def revoke_machine(machine_id: str, conn=Depends(get_conn)):
        n = db.update(conn, "ai_inspection_machine", {"is_enabled": 0, "revoked_at": clock.now()},
                      "machine_id=%s", (machine_id,))
        if not n:
            raise HTTPException(404, "没有这台机器")
        return {"ok": True}

    @ops.get("/machines")
    def list_machines(conn=Depends(get_conn)):
        return {"machines": db.query(
            conn, "SELECT machine_id, plot, sub_plot, is_enabled, cur_version, config_version, config_stale, "
                  "last_heartbeat_at, last_seen_at, upgrade_result, upgrade_err, revoked_at "
                  "FROM ai_inspection_machine ORDER BY plot, sub_plot")}

    @ops.get("/sites")
    def list_sites(conn=Depends(get_conn)):
        return {"sites": dispatch_settings.list_sites(conn)}

    @ops.patch("/sites")
    def patch_site(body: SitePatch, conn=Depends(get_conn)):
        values = _dump(body, exclude={"plot", "sub_plot"}, exclude_none=True)
        return dispatch_settings.update_site(conn, body.plot, body.sub_plot, values)

    @ops.get("/rules")
    def list_rules(conn=Depends(get_conn)):
        return {"rules": dispatch_settings.list_rules(conn)}

    @ops.patch("/rules/{rule_code}")
    def patch_rule(rule_code: str, body: RulePatch, conn=Depends(get_conn)):
        return dispatch_settings.update_rule(conn, rule_code, _dump(body, exclude_none=True))

    @ops.get("/events")
    def list_events(status: str = "", plot: str = "", limit: int = 200, conn=Depends(get_conn)):
        sql, args = "SELECT * FROM ai_inspection_event WHERE 1=1", []
        if status:
            sql += " AND status=%s"
            args.append(status)
        if plot:
            sql += " AND plot=%s"
            args.append(plot)
        sql += " ORDER BY id DESC LIMIT %s"
        args.append(max(1, min(int(limit), 1000)))
        return {"events": db.query(conn, sql, args)}

    @ops.get("/events/{event_id}/images/{kind}")
    def admin_image(event_id: str, kind: str, marked: int = 0, conn=Depends(get_conn)):
        """看板/审核页拿图。marked=1 时返回带红框标注图，否则返回原图。"""
        row = store.get_row(conn, event_id.lower(), kind)
        if row is None:
            raise HTTPException(404, "没有这张图")
        try:
            data = store.read(row, marked=bool(marked))
        except FileNotFoundError:
            raise HTTPException(404, "图片已过保留期")
        return Response(data, media_type="image/jpeg")

    @ops.get("/events/{event_id}/images/{kind}/crop/{index}")
    def admin_image_crop(event_id: str, kind: str, index: int, conn=Depends(get_conn)):
        """二审详情页读取框内局部放大原图（index 从 0 开始）。"""
        from . import ai_audit
        row = store.get_row(conn, event_id.lower(), kind)
        if row is None:
            raise HTTPException(404, "没有这张图")
        ev = events.get(conn, event_id.lower()) or {}
        boxes = ai_audit._parse_boxes(row.get("boxes_json")) or ai_audit._parse_boxes(ev.get("boxes_json"))
        try:
            raw = store.read(row, marked=False)
        except FileNotFoundError:
            raise HTTPException(404, "图片已过保留期")
        crops = ai_audit.crop_boxes(raw, boxes, max_crops=max(2, index + 1))
        if not (0 <= index < len(crops)):
            raise HTTPException(404, "没有这张局部放大图")
        return Response(crops[index], media_type="image/jpeg")

    @ops.post("/events/{event_id}/close")
    def close_event(event_id: str, body: CloseIn, conn=Depends(get_conn)):
        ev = events.get(conn, event_id.lower())
        if ev is None:
            raise HTTPException(404, "没有这个事件")
        return {"ok": True, "closed": events.close(conn, store, ev, body.reason or "ops_closed", body.misjudge)}

    @ops.get("/orders")
    def list_orders(state: str = "", limit: int = 200, conn=Depends(get_conn)):
        sql = ("SELECT o.*, e.plot, e.sub_plot, e.point_name, e.rule_name, e.alarm_count, e.first_alarm_at "
               "FROM ai_inspection_order o JOIN ai_inspection_event e ON e.event_id=o.event_id WHERE 1=1")
        args: list = []
        if state:
            sql += " AND o.state=%s"
            args.append(state)
        sql += " ORDER BY o.id DESC LIMIT %s"
        args.append(max(1, min(int(limit), 1000)))
        return {"orders": db.query(conn, sql, args)}

    @ops.get("/audits")
    def list_audits(verdict: str = "", status: str = "", audit_state: str = "",
                    plot: str = "", rule_code: str = "",
                    days: int = 7, limit: int = 200, conn=Depends(get_conn)):
        from . import ai_audit
        return {"audits": ai_audit.list_audits(conn, verdict=verdict, status=status,
                                               audit_state=audit_state, plot=plot,
                                               rule_code=rule_code, days=days, limit=limit)}

    @ops.get("/audits/recovery")
    def list_recovery_audits(verdict: str = "", status: str = "", plot: str = "",
                             days: int = 7, limit: int = 200, conn=Depends(get_conn)):
        from . import ai_audit
        return {"audits": ai_audit.list_recovery_audits(
            conn, verdict=verdict, status=status, plot=plot, days=days, limit=limit)}

    @ops.get("/audits/summary")
    def audit_summary(days: int = 7, conn=Depends(get_conn)):
        from . import ai_audit
        eff = ai_audit.effective_config(conn, cfg.audit)
        return dict(ai_audit.summary(conn, days=days),
                    enabled=eff.enabled, mode=eff.mode,
                    provider=eff.provider, model=eff.model)

    @ops.get("/audits/daily")
    def audit_daily(date: str = "", conn=Depends(get_conn)):
        from . import ai_audit
        target = None
        if date:
            try:
                target = dt.date.fromisoformat(date)
            except ValueError:
                raise HTTPException(422, "date 须为 YYYY-MM-DD 格式") from None
        eff = ai_audit.effective_config(conn, cfg.audit)
        return dict(ai_audit.daily_stats(conn, target),
                    enabled=eff.enabled, mode=eff.mode, model=eff.model)

    @ops.get("/audits/settings")
    def get_audit_settings(conn=Depends(get_conn)):
        from . import ai_audit
        eff = ai_audit.effective_config(conn, cfg.audit)
        return {
            "values": ai_audit.read_settings(conn),
            "effective": {
                "enabled": eff.enabled, "mode": eff.mode, "provider": eff.provider, "model": eff.model,
                "timeout_sec": eff.timeout_sec, "max_block_wait_sec": eff.max_block_wait_sec,
                "auditor_stale_sec": eff.auditor_stale_sec, "dedup_cooldown_min": eff.dedup_cooldown_min,
                "breaker_threshold": eff.breaker_threshold, "breaker_pause_sec": eff.breaker_pause_sec,
                "prompt_template": eff.prompt_template or ai_audit.DEFAULT_PROMPT_TMPL,
            },
            "default_template": ai_audit.DEFAULT_PROMPT_TMPL,
        }

    @ops.put("/audits/settings")
    def put_audit_settings(body: dict, conn=Depends(get_conn)):
        from . import ai_audit
        try:
            saved = ai_audit.save_settings(conn, body)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        eff = ai_audit.effective_config(conn, cfg.audit)
        released = 0
        if eff.mode != "block":
            released = ai_audit.release_all_pending(conn, ctx, reason="管理员切换审核模式自动放行", store=store)
        return {"ok": True, "values": saved, "mode": eff.mode, "released_pending": released}

    @ops.post("/audits/{event_id}/rescue")
    def rescue_audit_event(event_id: str, body: dict = None, conn=Depends(get_conn)):
        body = body or {}
        try:
            ev = events.rescue_blocked(
                conn, event_id.lower(), ctx=ctx, store=store,
                actor=str(body.get("actor") or "ops_api"),
                note=str(body.get("note") or ""),
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return {"ok": True, "event_id": ev["event_id"], "status": ev["status"], "audit_state": ev["audit_state"]}

    @ops.post("/outbox/requeue-dead")
    def requeue_dead(conn=Depends(get_conn)):
        return {"ok": True, "requeued": outbox.requeue_dead(conn)}

    @ops.get("/tianwen/types")
    def tianwen_types():
        return {"types": ctx.tianwen.type_tree()}

    @ops.get("/overview")
    def overview(conn=Depends(get_conn)):
        now = clock.now()
        cutoff = now - dt.timedelta(minutes=runtime_settings.offline_minutes(conn, cfg.api.heartbeat_offline_min))
        machines = db.one(conn, "SELECT COUNT(*) AS total, "
                                "SUM(CASE WHEN last_heartbeat_at>=%s THEN 1 ELSE 0 END) AS online, "
                                "SUM(CASE WHEN config_stale=1 THEN 1 ELSE 0 END) AS config_stale "
                                "FROM ai_inspection_machine WHERE is_enabled=1", (cutoff,))
        hour = now - dt.timedelta(hours=1)
        calls = db.query(conn, "SELECT target, COUNT(*) AS calls, SUM(CASE WHEN code='0' THEN 0 ELSE 1 END) AS failed, "
                               "MAX(cost_ms) AS max_ms FROM ai_inspection_call_log WHERE created_at>=%s "
                               "GROUP BY target", (hour,))
        used = store.used_bytes(conn)
        accepting, why = store.accepting(conn)
        from . import ai_audit
        eff_audit = ai_audit.effective_config(conn, cfg.audit)
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        audit_today = db.one(
            conn,
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN (status='done' AND verdict='误判') OR status='dedup_blocked' THEN 1 ELSE 0 END) AS reject, "
            "SUM(CASE WHEN status IN ('error','timeout','circuit_open') THEN 1 ELSE 0 END) AS failed "
            "FROM ai_inspection_audit WHERE created_at>=%s",
            (day_start,),
        ) or {}
        return {
            "time": now, "machines": machines,
            "sync": db.query(conn, "SELECT table_key, row_count, last_ok_at, last_err, consecutive_err "
                                   "FROM ai_inspection_sync_state ORDER BY table_key"),
            "outbox": outbox.backlog(conn), "calls_last_hour": calls,
            "events_open": db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_event WHERE status='open'"),
            "points_inactive": db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_point WHERE is_deleted=0 "
                                               "AND status='无效'"),
            "orders": db.query(conn, "SELECT state, COUNT(*) AS n FROM ai_inspection_order WHERE is_closed=0 "
                                     "GROUP BY state"),
            "images": {"used_gb": round(used / images.GB, 2), "quota_gb": cfg.image.quota_gb,
                       "disk_ratio": round(store.disk_ratio(), 3), "accepting": accepting, "reason": why},
            "audit": {"enabled": eff_audit.enabled, "mode": eff_audit.mode, "model": eff_audit.model,
                      "auditor_alive": ai_audit.auditor_alive(conn, eff_audit.auditor_stale_sec),
                      "pending": int(db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_event "
                                                     "WHERE audit_state='pending' AND status='open'") or 0),
                      "today_total": int(audit_today.get("total") or 0),
                      "today_reject": int(audit_today.get("reject") or 0),
                      "today_failed": int(audit_today.get("failed") or 0)},
        }

    from .preview_relay import MAX_PART, PILOT_POINTS, PILOT_SITE, PreviewRelay
    from .client_releases import version_tuple
    preview = PreviewRelay(cfg.image.root)

    def preview_owner(machine):
        return json.dumps([machine["id"], machine["plot"], machine["sub_plot"]], ensure_ascii=False)

    @site.get("/preview/jobs")
    def preview_jobs(machine: dict = Depends(machine_of)):
        return preview.jobs(preview_owner(machine))

    @site.put("/preview/{point}/{session_id}/{part}")
    async def preview_upload(point: str, session_id: str, part: str, request: Request,
                             machine: dict = Depends(machine_of)):
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_PART:
                raise HTTPException(413, "媒体分片过大")
            data.extend(chunk)
        await run_in_threadpool(preview.upload, point, session_id, part, bytes(data), preview_owner(machine))
        return {"ok": True}

    @ops.post("/preview/{point}")
    def preview_select(point: str, conn=Depends(get_conn)):
        if point in PILOT_POINTS:
            camera = db.one(conn, "SELECT plot,sub_plot FROM ai_inspection_point "
                            "WHERE auto_no=%s AND plot=%s AND sub_plot=%s AND is_deleted=0",
                            (point, PILOT_SITE, PILOT_SITE))
        else:
            camera = db.one(conn, "SELECT plot,sub_plot FROM ai_inspection_point "
                            "WHERE record_id=%s AND is_deleted=0", (point,))
        from . import digital_scope, runtime_settings
        allowed = digital_scope.plots(conn)
        if not camera or (allowed is not None and camera["plot"] not in allowed):
            raise HTTPException(404, "摄像头不存在或不在管理范围内")
        machines = db.query(conn, "SELECT id,cur_version,last_heartbeat_at FROM ai_inspection_machine "
                            "WHERE plot=%s AND sub_plot=%s AND is_enabled=1 AND revoked_at IS NULL "
                            "ORDER BY last_heartbeat_at DESC,id",
                            (camera["plot"], camera["sub_plot"]))
        cutoff = clock.now() - dt.timedelta(minutes=runtime_settings.offline_minutes(conn, cfg.api.heartbeat_offline_min))
        for machine in machines:
            version = version_tuple(machine["cur_version"])
            supported = version >= (3, 0, 17) or (point in PILOT_POINTS and version >= (3, 0, 15))
            if supported and machine["last_heartbeat_at"] and machine["last_heartbeat_at"] >= cutoff:
                return preview.select(point, preview_owner({**machine, **camera}))
        raise HTTPException(409, "该点位暂无在线且支持实时预览的终端")

    @ops.get("/preview/{point}/{session_id}/{part}")
    def preview_read(point: str, session_id: str, part: str):
        return Response(preview.read(point, session_id, part), media_type="video/mp4",
                        headers={"Cache-Control": "no-store"})

    app.include_router(site)
    app.include_router(ops)
    return app


def register_machine(conn, machine_id: str, plot: str, sub_plot: str = "") -> str:
    """登记一台机器，返回令牌原文（只有这一次能看到）。机器已存在则换发新令牌。"""
    machine_id, plot, sub_plot = machine_id.strip(), plot.strip(), sub_plot.strip()
    if not machine_id or not plot or max(len(machine_id), len(plot), len(sub_plot)) > 64:
        raise HTTPException(422, "machine_id 和 plot 必填，且都不能超过 64 个字")
    token = crypto.new_token()
    now = clock.now()
    configpkg.ensure_site(conn, plot, sub_plot)
    values = {"plot": plot, "sub_plot": sub_plot, "token_hash": crypto.token_hash(token),
              "is_enabled": 1, "revoked_at": None}
    if not db.update(conn, "ai_inspection_machine", values, "machine_id=%s", (machine_id,)):
        db.insert(conn, "ai_inspection_machine", dict(values, machine_id=machine_id, created_at=now))
    return token


def app_factory() -> FastAPI:  # pragma: no cover - uvicorn --factory 入口
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return create_app()
