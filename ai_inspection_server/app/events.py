"""事件库：现场上报的新建 / 累加 / 恢复，按「事件 ID + 序号」去重。

事件 ID 由现场生成（UUID）。同一个请求重发多少次，结果都一样：不会多建事件，
不会多派单，次数也不会多加。
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import re
from typing import Optional

from . import clock, db, inspection_tags, outbox, sync
from .runtime import Ctx, kv_get, kv_set

log = logging.getLogger(__name__)

# 只收 UUID v4：事件 ID 还要当飞书建记录的 client_token，飞书只认 v4
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
MAX_REASON, MAX_BOXES = 2000, 20
ACTIONS = ("create", "bump", "close")
REASON_AI_RECOVERED = "ai_recovered"
REASON_AI_AUDIT_MISJUDGE = "ai_audit_misjudge"

AUDIT_PENDING = "pending"
AUDIT_PASSED = "passed"
AUDIT_PASSED_UNCERTAIN = "passed_uncertain"
AUDIT_BLOCKED = "blocked"
AUDIT_BLOCKED_UNCERTAIN = "blocked_uncertain"
AUDIT_FALLBACK_PASSED = "fallback_passed"
AUDIT_RESCUED = "rescued"
AUDIT_SKIPPED_CLOSED = "skipped_closed"
AUDIT_HOLD_STATES = (AUDIT_PENDING, AUDIT_BLOCKED)


class Rejected(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def clean_boxes(boxes) -> list:
    """框坐标只留认识的两项，数量和长度都封顶，入库的一定是合法 JSON"""
    out = []
    for b in (boxes if isinstance(boxes, list) else [])[:MAX_BOXES]:
        try:
            xy = [float(v) for v in (b.get("box_2d") or [])[:4]]
        except (TypeError, ValueError, AttributeError):
            continue
        if len(xy) == 4:
            out.append({"label": str(b.get("label") or "")[:32], "box_2d": xy})
    return out


def _loads(text, default):
    try:
        return json.loads(text) if text else default
    except ValueError:
        return default


def event_time(ms, now):
    """现场上报的时间只在合理范围内采信：机器时钟错了，不能让事件落到几个月前"""
    if not ms:
        return now
    try:
        at = clock.from_ms(ms)
    except (ValueError, OverflowError, OSError, TypeError):
        return now
    return min(max(at, now - dt.timedelta(days=3)), now + dt.timedelta(minutes=5))


def get(conn, event_id: str) -> Optional[dict]:
    return db.one(conn, "SELECT * FROM ai_inspection_event WHERE event_id=%s", (event_id,))


def public(ev: dict, duplicate: bool = False) -> dict:
    return {"event_id": ev["event_id"], "status": ev["status"], "close_reason": ev["close_reason"],
            "alarm_count": ev["alarm_count"], "last_seq": ev["last_seq"], "duplicate": duplicate}


def owned(ev: dict, machine: dict) -> bool:
    return ev["plot"] == machine["plot"] and ev["sub_plot"] == machine["sub_plot"]


def ingest(conn, ctx: Ctx, store, machine: dict, site: dict, body: dict) -> dict:
    """处理一条事件上报。conn 必须是 autocommit 连接（这里自己开事务）。"""
    event_id = str(body.get("event_id") or "").lower()
    action = body.get("action")
    seq = int(body.get("seq") or 0)
    if not UUID_RE.match(event_id):
        raise Rejected(422, "bad_event_id", "事件 ID 必须是 UUID")
    if action not in ACTIONS or seq < 1:
        raise Rejected(422, "bad_request", "action 只能是 create/bump/close，seq 从 1 开始")
    now = clock.now()
    at = event_time(body.get("at"), now)
    body = dict(body, boxes=clean_boxes(body.get("boxes")), ai_reason=str(body.get("ai_reason") or "")[:MAX_REASON])
    boxes = body["boxes"]

    with db.transaction(conn):
        ev = get(conn, event_id)
        if ev is not None and not owned(ev, machine):
            raise Rejected(403, "not_your_event", "这个事件不属于本机所在地块")
        if ev is None:
            if action != "create":
                raise Rejected(409, "unknown_event", "中台没有这个事件，请先上报新建")
            from . import ai_audit
            hold = ai_audit.should_hold_new_event(conn, ctx.cfg.audit)
            ev = _create(conn, machine, site, body, event_id, seq, at, now,
                         audit_state=AUDIT_PENDING if hold else "")
            if ev is None:      # 同一个事件的两个请求同时到，另一个先建好了：让现场重发，重发会按重复处理
                raise Rejected(503, "retry", "请稍后重试")
            _record(conn, machine, body, event_id, seq, at, now)
            _dispatch(conn, ctx, site, ev, "create", seq)
            return public(ev)
        if seq <= ev["last_seq"]:
            return public(ev, duplicate=True)
        if ev["status"] == "closed":
            # 已经关了（天问结单 / 飞书改了判定 / 之前已恢复）：只记序号，现场据此停止跟踪
            values = {"last_seq": seq, "updated_at": now}
            if action == "close" and ev["recovered_at"] is None:
                values["recovered_at"] = at
            if db.update(conn, "ai_inspection_event", values, "event_id=%s AND last_seq<%s", (event_id, seq)):
                _record(conn, machine, body, event_id, seq, at, now)
            return public(get(conn, event_id))
        values = {"last_seq": seq, "updated_at": now}
        hold_recovery = False
        order = None
        order_handled = False
        if action in ("create", "bump"):
            if action == "bump":
                if body.get("matched_rule_codes"):
                    prior = inspection_tags.decode_codes(ev.get("matched_rule_codes_json")) or [ev["rule_code"]]
                    if not set(body["matched_rule_codes"]).issubset(prior):
                        point = db.one(conn, "SELECT rule_code, rule_codes_json FROM ai_inspection_point "
                                             "WHERE record_id=%s AND plot=%s AND sub_plot=%s AND is_deleted=0",
                                       (ev["point_record_id"], ev["plot"], ev["sub_plot"])) or {}
                        matches, names = _matched_rules(conn, point, body, body.get("rule_code"),
                                                        central_worker=machine.get("central_worker", False))
                        # Preserve the first dispatch classification but include later hits once in analytics.
                        combined = list(dict.fromkeys(prior + matches))
                        values["rule_name"] = "、".join(dict.fromkeys(
                            n for n in (ev["rule_name"] + "、" + names).split("、") if n))[:128]
                        values["matched_rule_codes_json"] = json.dumps(combined, ensure_ascii=False)
                given = int(body.get("count") or 0)
                values["alarm_count"] = given if given > ev["alarm_count"] else ev["alarm_count"] + 1
                values["last_alarm_at"] = max(at, ev["last_alarm_at"])
                if ev.get("recovery_audit_state") == AUDIT_PENDING:
                    values["recovery_audit_state"] = ""
                    values["recovered_at"] = None
            if body.get("ai_reason"):
                values["ai_reason"] = str(body["ai_reason"])
            if not ev.get("category") and clean_category(body.get("category")):
                values["category"] = clean_category(body.get("category"))
            if boxes:
                values["boxes_json"] = json.dumps(boxes, ensure_ascii=False)
        else:
            from . import ai_audit
            from .channels import tianwen
            order = db.one(conn, "SELECT id, state, is_closed, handling_status FROM ai_inspection_order WHERE event_id=%s",
                           (event_id,)) if ev["channel"] == "tianwen" else None
            order_handled = tianwen.is_order_handled(order)
            if order_handled:
                # 天问工单已回填为已完成或误判：直接静默关单，不进恢复二审、不补发恢复卡片
                void = int(order.get("handling_status") or 0) == 2
                values.update({
                    "status": "closed",
                    "close_reason": "tianwen_void" if void else "tianwen_closed",
                    "is_misjudge": 1 if void else ev["is_misjudge"],
                    "recovered_at": at,
                    "closed_at": now,
                })
                if ev.get("audit_state") == AUDIT_PENDING:
                    values["audit_state"] = AUDIT_SKIPPED_CLOSED
                if ev.get("recovery_audit_state") == AUDIT_PENDING:
                    values["recovery_audit_state"] = AUDIT_SKIPPED_CLOSED
            elif (ev["channel"] == "tianwen"
                    and ev.get("audit_state") not in AUDIT_HOLD_STATES
                    and order and order["state"] == "created" and not order["is_closed"]
                    and ai_audit.should_hold_new_event(conn, ctx.cfg.audit)):
                # 拦截模式下：已建天问单的恢复事件先挂起等待恢复二审，确认真恢复后再关闭并推群提醒
                hold_recovery = True
                values.update({"recovered_at": at, "recovery_audit_state": AUDIT_PENDING})
            else:
                # 恢复时间记现场的，关闭时间记中台的：图片保留期从关闭时间算，不能受现场时钟影响
                values.update({"status": "closed", "close_reason": REASON_AI_RECOVERED,
                               "recovered_at": at, "closed_at": now})
                if ev.get("audit_state") == AUDIT_PENDING:
                    values["audit_state"] = AUDIT_SKIPPED_CLOSED
        prev_rec_state = ev.get("recovery_audit_state") or ""
        # 带上序号条件：两个请求同时到，只有一个能改成功
        if not db.update(conn, "ai_inspection_event", values, "event_id=%s AND last_seq<%s", (event_id, seq)):
            return public(get(conn, event_id), duplicate=True)
        if action == "close" and order_handled and order and not order["is_closed"]:
            db.update(conn, "ai_inspection_order", {"is_closed": 1, "closed_at": now, "updated_at": now},
                      "id=%s AND is_closed=0", (order["id"],))
        if hold_recovery and prev_rec_state in (AUDIT_BLOCKED, AUDIT_BLOCKED_UNCERTAIN):
            # 曾被恢复二审拦截的事件再次上报恢复：先把历史恢复图置为 replaced，
            # 防止新恢复图到达前被拿旧图重审或用旧 created_at 误判超时放行。
            db.update(conn, "ai_inspection_event_image", {"state": "replaced"},
                      "event_id=%s AND kind='recovery' AND state='ready'", (event_id,))
        ev = get(conn, event_id)
        _record(conn, machine, body, event_id, seq, at, now)
        if action == "close" and not hold_recovery:
            store.set_expiry(conn, ev)
        if not hold_recovery:
            _dispatch(conn, ctx, site, ev, action, seq)
        return public(ev)


def _record(conn, machine, body, event_id, seq, at, now):
    db.insert(conn, "ai_inspection_event_record", {
        "event_id": event_id, "seq": seq, "action": body["action"], "machine_id": machine["machine_id"],
        "observed_at": at, "received_at": now, "ai_reason": body["ai_reason"],
    }, ignore=True)


CATEGORIES = ("保洁", "绿化", "秩序")


def clean_category(value) -> str:
    """现场 AI 给的类别：只认保洁 / 绿化 / 秩序，其余当没给（建天问单时按摄像头场景兜底）"""
    v = str(value or "").strip()
    return v if v in CATEGORIES else ""


def mark_tianwen_cutover(conn, site_id: int, now=None) -> str:
    """记录地块切到天问的时间（毫秒时间戳），防止切换前产生的迟到事件补建天问单。"""
    ts = str(clock.to_ms(now or clock.now()))
    kv_set(conn, f"tianwen:cutover:{site_id}", ts)
    return ts


def new_event_channel(conn, site: dict, body: dict, now) -> str:
    """切换前产生但迟到的事件仍走飞书；无可信产生时间也不补建天问单。"""
    channel = site["channel"]
    if channel != "tianwen":
        return channel
    cutoff = kv_get(conn, f"tianwen:cutover:{site['id']}")
    if not cutoff:  # 兼容尚未启用切换时间保护的历史配置
        return channel
    try:
        created_ms = int(body.get("at") or 0)
        cutoff_ms = int(cutoff)
        if created_ms < cutoff_ms or created_ms > clock.to_ms(now + dt.timedelta(minutes=5)):
            return "feishu"
    except (TypeError, ValueError, OverflowError):
        return "feishu"
    return channel


def _matched_rules(conn, point, body, code: str, *, central_worker=False) -> tuple[list[str], str]:
    """编码来自本轮命中项，名称只信任本地规则表。单个事件仍按首个命中规则派单。"""
    supplied = body.get("matched_rule_codes")
    matched = inspection_tags.decode_codes(supplied)
    if supplied is not None:
        assigned = inspection_tags.effective_codes(point)
        # Only the authenticated central scheduler can attest to the bindings of
        # an in-flight round. The point and enabled rule list are still checked.
        if central_worker and point and body.get("analyzed_rule_codes"):
            assigned = inspection_tags.decode_codes(body["analyzed_rule_codes"])
        if (not matched or len(matched) != len(supplied) or matched[0] != code
                or not set(matched).issubset(assigned)):
            raise Rejected(422, "bad_rule_codes", "命中场景与该点位巡检标签不一致")
    lookup = matched or ([code] if code else [])
    if not lookup:
        return [], ""
    rows = db.query(conn, "SELECT rule_code, scene, tag, fs_status FROM ai_inspection_rule "
                          "WHERE is_deleted=0 AND rule_code IN (%s) ORDER BY id" % db.placeholders(len(lookup)),
                    lookup)
    by_code = {}
    for row in rows:
        if not matched or row["fs_status"] != "无效":
            by_code.setdefault(row["rule_code"], row)
    if matched:
        if not set(matched).issubset(by_code):
            raise Rejected(422, "bad_rule_codes", "命中场景包含无效规则")
        names = [by_code[c]["tag"] or by_code[c]["scene"] or c for c in matched]
        return matched, "、".join(names)[:128]
    return [], by_code.get(code, {}).get("scene", "")


def _create(conn, machine: dict, site: dict, body: dict, event_id: str, seq: int, at, now,
            audit_state: str = "") -> dict:
    rid = str(body.get("point_record_id") or "")
    if not rid.isascii():
        raise Rejected(422, "bad_point", "point_record_id 应是飞书的 record_id")
    point = db.one(conn, "SELECT plot, sub_plot, name, auto_no, rule_code, rule_codes_json, scene FROM ai_inspection_point "
                         "WHERE record_id=%s", (rid,)) if rid else None
    if point and (point["plot"], point["sub_plot"]) != (machine["plot"], machine["sub_plot"]):
        raise Rejected(403, "not_your_point", "这个点位不属于本机所在地块")
    point = point or {}
    rule_code = str(body.get("rule_code") or point.get("rule_code") or "")[:64]
    matches, rule_name = _matched_rules(conn, point, body, rule_code, central_worker=machine.get("central_worker", False))
    boxes = body.get("boxes")
    name = str(body.get("point_name") or point.get("name") or "")[:255]
    db.insert(conn, "ai_inspection_event", {
        "event_id": event_id, "plot": machine["plot"], "sub_plot": machine["sub_plot"],
        "machine_id": machine["machine_id"], "point_record_id": rid[:64],
        "point_key": str(point.get("auto_no") or name)[:64], "point_name": name,
        "unit_name": str(body.get("unit_name") or "")[:128],
        "rule_code": rule_code, "rule_name": rule_name,
        "matched_rule_codes_json": json.dumps(matches, ensure_ascii=False) if matches else None,
        "scene": str(body.get("scene") or point.get("scene") or "")[:64],
        "channel": new_event_channel(conn, site, body, now), "status": "open", "alarm_count": max(1, int(body.get("count") or 1)),
        "last_seq": seq, "ai_status": str(body.get("ai_status") or "违规")[:32],
        "ai_reason": str(body.get("ai_reason") or ""),
        "category": clean_category(body.get("category")),
        "boxes_json": json.dumps(boxes, ensure_ascii=False) if boxes else None,
        "duration_ms": int(body.get("duration_ms") or 0),
        "audit_state": audit_state[:24],
        "first_alarm_at": at, "last_alarm_at": at, "created_at": now, "updated_at": now,
    }, ignore=True)
    return get(conn, event_id)


def _dispatch(conn, ctx: Optional[Ctx], site: dict, ev: dict, action: str, seq: int) -> None:
    """按事件所在渠道排后续动作。渠道在建事件时定下，中途切渠道不影响已有事件。"""
    if ev.get("audit_state") in AUDIT_HOLD_STATES:
        return
    from .channels import tianwen
    from .config_source import event_mirror_enabled
    if event_mirror_enabled(site) and (ev["channel"] == "feishu" or (ev["channel"] == "tianwen" and site["mirror_feishu"])):
        outbox.enqueue(conn, "fs_sync", f"fs_sync:{ev['event_id']}:{seq}", {"seq": seq},
                       event_id=ev["event_id"])
    if ev["channel"] == "tianwen":
        tianwen.on_event(conn, ctx, site, ev, action)


def release_after_audit(conn, ctx: Optional[Ctx], event_id: str, new_audit_state: str,
                        *, in_tx: bool = False) -> bool:
    """二审放行或超时/异常降级放行：原子切换状态并触发原派单链路（幂等）。"""
    from . import configpkg
    now = clock.now()
    tx = contextlib.nullcontext(conn) if in_tx else db.transaction(conn)
    with tx:
        n = db.update(conn, "ai_inspection_event",
                      {"audit_state": new_audit_state[:24], "updated_at": now},
                      "event_id=%s AND audit_state=%s", (event_id, AUDIT_PENDING))
        if not n:
            return False
        ev = get(conn, event_id)
        if ev is None or ev["status"] != "open":
            return True
        site = configpkg.site_row(conn, ev["plot"], ev["sub_plot"])
        if site is not None:
            _dispatch(conn, ctx, site, ev, "create", ev["last_seq"])
    return True


def block_after_audit(conn, store, event_id: str, *, in_tx: bool = False) -> bool:
    """二审判定误判：原子标记拦截并关闭事件，不建单、不通知、不写飞书业务表。"""
    now = clock.now()
    tx = contextlib.nullcontext(conn) if in_tx else db.transaction(conn)
    with tx:
        n = db.update(conn, "ai_inspection_event",
                      {"audit_state": AUDIT_BLOCKED, "updated_at": now},
                      "event_id=%s AND audit_state=%s", (event_id, AUDIT_PENDING))
        if not n:
            return False
        ev = get(conn, event_id)
        if ev is None:
            return True
        close(conn, store, ev, REASON_AI_AUDIT_MISJUDGE, misjudge=True)
    return True


def rescue_blocked(conn, event_id: str, *, ctx: Optional[Ctx] = None, store=None,
                   actor: str = "", note: str = "", in_tx: bool = False) -> dict:
    """人工捞回已拦截事件：重开事件、记录人工覆写审计，并立即触发原派单与通知链路。"""
    from . import configpkg
    now = clock.now()
    tx = contextlib.nullcontext(conn) if in_tx else db.transaction(conn)
    with tx:
        ev = db.one(conn, "SELECT * FROM ai_inspection_event WHERE event_id=%s FOR UPDATE", (event_id,))
        if ev is None:
            raise ValueError("事件不存在")
        if ev.get("audit_state") != AUDIT_BLOCKED:
            raise ValueError("仅可捞回处于已拦截状态的事件")
        db.update(conn, "ai_inspection_event", {
            "status": "open", "close_reason": "", "is_misjudge": 0, "closed_at": None,
            "audit_state": AUDIT_RESCUED, "updated_at": now,
        }, "event_id=%s", (event_id,))
        ev = get(conn, event_id)
        if store is not None:
            store.set_expiry(conn, ev)
        else:
            db.update(conn, "ai_inspection_event_image", {"expire_at": None},
                      "event_id=%s AND state='ready'", (event_id,))
        db.update(conn, "ai_inspection_audit", {
            "manual_override": "rescued",
            "override_by": str(actor or "")[:64],
            "override_at": now,
            "override_note": str(note or "")[:255],
            "updated_at": now,
        }, "event_id=%s", (event_id,))
        site = configpkg.site_row(conn, ev["plot"], ev["sub_plot"])
        if site is not None:
            _dispatch(conn, ctx, site, ev, "create", ev["last_seq"])
        sync.bump_site(conn, ev["plot"], ev["sub_plot"])
    log.info("人工捞回拦截事件 %s actor=%s", event_id, actor)
    return ev


def release_recovery_after_audit(conn, ctx: Optional[Ctx], event_id: str, new_state: str,
                                 *, store=None, in_tx: bool = False) -> bool:
    """恢复二审放行或超时/异常降级放行：原子关闭事件并触发「现场已恢复」群提醒（幂等）。
    若对应天问工单已回填为已完成或误判，则改为静默关闭，不再推送群恢复卡片。"""
    from . import configpkg
    from .channels import tianwen
    now = clock.now()
    tx = contextlib.nullcontext(conn) if in_tx else db.transaction(conn)
    with tx:
        ev = get(conn, event_id)
        if ev is None or ev.get("recovery_audit_state") != AUDIT_PENDING:
            return False
        if ev["status"] != "open":
            db.update(conn, "ai_inspection_event",
                      {"recovery_audit_state": AUDIT_SKIPPED_CLOSED, "updated_at": now},
                      "event_id=%s AND recovery_audit_state=%s", (event_id, AUDIT_PENDING))
            return False
        order = db.one(conn, "SELECT id, state, is_closed, handling_status FROM ai_inspection_order WHERE event_id=%s",
                       (event_id,)) if ev["channel"] == "tianwen" else None
        if tianwen.is_order_handled(order):
            void = int(order.get("handling_status") or 0) == 2
            n = db.update(conn, "ai_inspection_event", {
                "status": "closed",
                "close_reason": "tianwen_void" if void else "tianwen_closed",
                "is_misjudge": 1 if void else ev["is_misjudge"],
                "closed_at": now,
                "recovered_at": ev.get("recovered_at") or now,
                "recovery_audit_state": AUDIT_SKIPPED_CLOSED,
                "updated_at": now,
            }, "event_id=%s AND recovery_audit_state=%s AND status='open'", (event_id, AUDIT_PENDING))
            if not n:
                return False
            if not order["is_closed"]:
                db.update(conn, "ai_inspection_order", {"is_closed": 1, "closed_at": now, "updated_at": now},
                          "id=%s AND is_closed=0", (order["id"],))
            ev = get(conn, event_id)
            if store is not None:
                store.set_expiry(conn, ev)
            sync.bump_site(conn, ev["plot"], ev["sub_plot"])
            return True
        n = db.update(conn, "ai_inspection_event", {
            "status": "closed", "close_reason": REASON_AI_RECOVERED,
            "closed_at": now, "recovered_at": ev.get("recovered_at") or now,
            "recovery_audit_state": new_state[:24], "updated_at": now,
        }, "event_id=%s AND recovery_audit_state=%s AND status='open'", (event_id, AUDIT_PENDING))
        if not n:
            return False
        ev = get(conn, event_id)
        if store is not None:
            store.set_expiry(conn, ev)
        site = configpkg.site_row(conn, ev["plot"], ev["sub_plot"])
        if site is not None:
            _dispatch(conn, ctx, site, ev, "close", ev["last_seq"])
        sync.bump_site(conn, ev["plot"], ev["sub_plot"])
    return True


def reject_recovery_after_audit(conn, event_id: str, new_state: str = AUDIT_BLOCKED,
                                *, in_tx: bool = False) -> bool:
    """恢复二审判定未恢复/存疑：拦截群恢复提醒，事件保持 open 与天问未结工单一致（幂等）。"""
    now = clock.now()
    tx = contextlib.nullcontext(conn) if in_tx else db.transaction(conn)
    with tx:
        n = db.update(conn, "ai_inspection_event", {
            "recovery_audit_state": new_state[:24], "recovered_at": None, "updated_at": now,
        }, "event_id=%s AND recovery_audit_state=%s AND status='open'", (event_id, AUDIT_PENDING))
        if not n:
            return False
    log.info("恢复二审拦截事件 %s -> %s（保持 open，不推送群恢复卡片）", event_id, new_state)
    return True


def close(conn, store, ev: dict, reason: str, misjudge: bool = False) -> bool:
    """中台一侧关闭事件（天问结单、飞书判定结果变了、运维手动关）。现场下次取配置时得知。"""
    now = clock.now()
    upd = {
        "status": "closed", "close_reason": reason[:64], "is_misjudge": 1 if misjudge else 0,
        "closed_at": now, "updated_at": now,
    }
    if ev.get("recovery_audit_state") == AUDIT_PENDING:
        upd["recovery_audit_state"] = AUDIT_SKIPPED_CLOSED
    n = db.update(conn, "ai_inspection_event", upd, "event_id=%s AND status='open'", (ev["event_id"],))
    if not n:
        if misjudge and not ev["is_misjudge"]:      # 已经关了，但后来被判成误报：图片多留些日子
            db.update(conn, "ai_inspection_event", {"is_misjudge": 1}, "event_id=%s", (ev["event_id"],))
            store.set_expiry(conn, get(conn, ev["event_id"]))
        return False
    store.set_expiry(conn, get(conn, ev["event_id"]))
    sync.bump_site(conn, ev["plot"], ev["sub_plot"])
    log.info("事件 %s 关闭：%s", ev["event_id"], reason)
    return True


def open_events(conn, plot: str, sub_plot: str) -> list:
    rows = db.query(conn, "SELECT * FROM ai_inspection_event WHERE plot=%s AND sub_plot=%s AND status='open' "
                          "ORDER BY first_alarm_at", (plot, sub_plot))
    return [{
        "event_id": r["event_id"], "point_record_id": r["point_record_id"], "rule_code": r["rule_code"],
        "alarm_count": r["alarm_count"], "last_seq": r["last_seq"], "ai_reason": r["ai_reason"] or "",
        "boxes": _loads(r["boxes_json"], []),
        "first_alarm_at": clock.to_ms(r["first_alarm_at"]), "last_alarm_at": clock.to_ms(r["last_alarm_at"]),
    } for r in rows]
