"""天问渠道：建单、查证、状态同步。

天问没有幂等接口，防重复建单的规矩：
  1. 先把工单行落库（一个事件最多一行），再调用天问；
  2. 调用前把状态改成 sending 并提交；
  3. 超时、断连、响应解析不了 → 进「待查证」，按事件号去天问查，查到就关联，
     查不到隔 10 分钟再查一次，仍然没有才重发；查到多条转人工。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import logging
import time
from typing import Callable, List, Optional
from urllib.parse import quote
from xml.sax.saxutils import escape

import requests

from .. import clock, configpkg, db, events, outbox
from ..config import TianwenConfig
from ..runtime import Ctx

log = logging.getLogger(__name__)

OPEN_STATES = ("pending_config", "pending", "sending", "failed", "verifying", "manual")
ESCALATE_COUNTS = (2, 3, 4, 5, 6)


class TianwenError(RuntimeError):
    """天问明确回了失败（业务 code 非 0）：可以放心重发"""

    def __init__(self, code, msg: str):
        super().__init__(f"天问返回 {code} {msg}")
        self.code, self.msg = code, msg


class TianwenUncertain(RuntimeError):
    """不知道天问收没收到（超时、断连、响应读不懂）：不能直接重发，要先查证"""


class TooManyPages(TianwenUncertain):
    pass


def event_tag(event_id: str) -> str:
    return "AIX-" + event_id


class TianwenClient:
    def __init__(self, cfg: TianwenConfig, on_call: Optional[Callable] = None):
        self.cfg = cfg
        self._on_call = on_call
        self._sess = requests.Session()

    @staticmethod
    def attribute(params: List[tuple]) -> str:
        return "<Attributes>%s</Attributes>" % "".join(
            "<%s>%s</%s>" % (k, escape(str(v if v is not None else "")), k) for k, v in params)

    def sign(self, attribute: str, day: Optional[str] = None) -> str:
        day = day or clock.now().strftime("%Y%m%d")      # 北京时间；跨午夜重试会重新算
        return hashlib.md5((attribute + day + self.cfg.token).encode("utf-8")).hexdigest()

    def _call(self, command: str, params: List[tuple]) -> dict:
        if not self.cfg.token:
            raise TianwenError("config", "未配置 AI_INSPECTION_TW_TOKEN")
        attribute = self.attribute(params)
        url = "%s/TWInterface/Service/Service.ashx?Class=%s&Command=%s&Attribute=%s&Mac=%s" % (
            self.cfg.base_url.rstrip("/"), self.cfg.class_name, command,
            quote(attribute, safe=""), self.sign(attribute))
        started = time.monotonic()
        code, err = "network", ""
        try:
            r = self._sess.get(url, timeout=self.cfg.timeout_sec)
            status = int(getattr(r, "status_code", 200) or 200)
            if 400 <= status < 500:
                code = "http%d" % status      # 请求被明确拒绝（比如地址过长），天问没有收下
                raise TianwenError(code, "HTTP %d" % status)
            r.raise_for_status()
            j = r.json()
            if not isinstance(j, dict):
                raise ValueError("响应不是 JSON 对象")
            code = str(j.get("code"))
            if code != "0":
                err = str(j.get("msg") or "")[:200]
                raise TianwenError(j.get("code"), err)
            return j
        except TianwenError as e:
            err = err or e.msg
            raise
        except Exception as e:  # noqa: BLE001 - 超时、断连、响应读不懂，一律按「结果不明」处理
            err = type(e).__name__
            raise TianwenUncertain(f"{command}: {err}") from e
        finally:
            if self._on_call:      # 只记动作和结果，不记 Token 和带签名的 URL
                self._on_call("tianwen", command, int((time.monotonic() - started) * 1000), code, err)

    def create_order(self, *, owner_id: str, room_id: str, cust_id: str, content: str,
                     rec_time: dt.datetime, type_value: str, reserve: dt.datetime, image_urls: List[str]) -> str:
        j = self._call("SaveIncidentAccept", [
            ("ownerID", owner_id), ("roomID", room_id), ("custID", cust_id),
            ("workOrderReciver", self.cfg.reporter), ("phone", self.cfg.phone),
            ("workOrderContent", content), ("workOrderRecTime", rec_time.strftime("%Y-%m-%d %H:%M:%S")),
            ("workOrderType", type_value), ("reserveDate", reserve.strftime("%Y-%m-%d %H:%M:%S")),
            ("recordID", ""), ("acceptedPeople", ""), ("incidentImgs", ",".join(image_urls)), ("recordUrl", ""),
        ])
        data = j.get("data")
        first = data[0] if isinstance(data, list) and data else data
        order_id = str(first.get("workOrderID") or "") if isinstance(first, dict) else ""
        if not order_id:
            raise TianwenUncertain("建单返回成功但没有工单号")
        return order_id

    def query(self, owner_id: str, start: dt.datetime, end: dt.datetime, *, content_like: str = "",
              phone: str = "", page_size: int = 100, max_pages: int = 50) -> List[dict]:
        out: List[dict] = []
        for page in range(1, max_pages + 1):
            params = [("pageIndex", page), ("pageSize", page_size), ("ownerID", owner_id),
                      ("serviceTimeB", start.strftime("%Y-%m-%d %H:%M:%S")),
                      ("serviceTimeE", end.strftime("%Y-%m-%d %H:%M:%S"))]
            if content_like:
                params.append(("workOrderContent", content_like))
            if phone:
                params.append(("phone", phone))
            j = self._call("IncidentAccepts", params)
            data = j.get("data") or []
            if not isinstance(data, list):
                raise TianwenUncertain("查询返回的 data 不是列表")
            out.extend(d for d in data if isinstance(d, dict))
            if len(data) < page_size or page >= int(j.get("totalPage") or 0):
                return out
        raise TooManyPages("查询页数超过上限，结果不完整")

    def type_tree(self) -> list:
        return self._call("IncidentTypeTree", []).get("data") or []


# ── 事件进来时 ──

def _rule(conn, code: str) -> Optional[dict]:
    return db.one(conn, "SELECT * FROM ai_inspection_rule WHERE rule_code=%s AND is_deleted=0 ORDER BY id LIMIT 1",
                  (code,))


def get_order(conn, event_id: str) -> Optional[dict]:
    return db.one(conn, "SELECT * FROM ai_inspection_order WHERE event_id=%s", (event_id,))


def notify(conn, ev: dict, kind: str, extra: str = "") -> None:
    outbox.enqueue(conn, "notify", f"notify:{ev['event_id']}:{kind}:{extra}", {"kind": kind, "extra": extra},
                   event_id=ev["event_id"])


def on_event(conn, ctx: Ctx, site: dict, ev: dict, action: str) -> None:
    """事件新建 / 累加 / 恢复之后：该不该建单、该发哪条提醒"""
    order = get_order(conn, ev["event_id"])
    if action == "close":
        if order and not order["is_closed"] and order["state"] == "created":
            notify(conn, ev, "recovered")           # 天问接口不支持关单，提醒人去结
        return
    rule = _rule(conn, ev["rule_code"]) or {}
    threshold = int(rule.get("order_threshold") or 1)
    count = int(ev["alarm_count"])
    if order is None and count >= threshold and rule.get("tw_enabled", 1):
        now = clock.now()
        if db.insert(conn, "ai_inspection_order", {
                "event_id": ev["event_id"], "channel": "tianwen", "state": "pending",
                "tw_owner_id": site["tw_owner_id"], "created_at": now, "updated_at": now}, ignore=True):
            outbox.enqueue(conn, "tw_create", f"tw_create:{ev['event_id']}", event_id=ev["event_id"])
    elif order is None and action == "create":
        notify(conn, ev, "first")                   # 没到建单阈值的规则：事件新建时就提醒
    if action == "bump" and count in ESCALATE_COUNTS:
        notify(conn, ev, "escalate", str(count))


# ── 建单 ──

def _set(conn, order: dict, **values) -> None:
    values["updated_at"] = clock.now()
    db.update(conn, "ai_inspection_order", values, "id=%s", (order["id"],))


def content_for(ev: dict) -> str:
    place = "%s%s·%s" % (ev["plot"], ev["sub_plot"], ev["point_name"] or ev["point_key"])
    reason = (ev["ai_reason"] or "").strip().replace("\n", " ")[:120]
    # 事件号放在最前面：查证靠它在天问里找单，内容被截断也不会丢
    return "【AI巡检 %s】%s·%s：%s。首次发现 %s。AI 视频巡检自动报事，如有疑问请联系信息部。" % (
        event_tag(ev["event_id"]), place, ev["rule_name"] or ev["rule_code"], reason,
        ev["first_alarm_at"].strftime("%Y-%m-%d %H:%M"))


def create(conn, ctx: Ctx, store, job: dict) -> None:
    from .feishu_biz import Wait
    ev = events.get(conn, job["event_id"])
    order = get_order(conn, job["event_id"])
    if ev is None or order is None or order["state"] not in ("pending", "pending_config", "failed"):
        return                                      # 已建单、在查证或转人工的，这里不碰
    if ev["status"] != "open":
        # 排队期间事件已经关了（现场恢复、判了误报、运维关闭）：不再建单
        _set(conn, order, state="cancelled", is_closed=1, closed_at=clock.now(),
             last_error="建单前事件已关闭：" + ev["close_reason"])
        return
    cfg = ctx.cfg.tianwen
    if order["attempts"] >= cfg.max_attempts:
        # 不管是明确失败还是结果不明，发够次数就停，交给人
        _set(conn, order, state="manual", last_error=("已发送 %d 次仍未成功；" % order["attempts"]) + order["last_error"][:400])
        notify(conn, ev, "order_failed")
        return
    site = configpkg.site_row(conn, ev["plot"], ev["sub_plot"])
    rule = _rule(conn, ev["rule_code"]) or {}
    missing = [name for name, val in (("天问项目", site["tw_owner_id"]), ("公区房屋", site["tw_room_id"]),
                                      ("公区客户", site["tw_cust_id"]), ("天问分类", rule.get("tw_type_value")))
               if not val]
    if missing:
        # 映射缺项不建单，不发不完整的请求；运维补齐映射后会重新排队
        if order["state"] != "pending_config":
            _set(conn, order, state="pending_config", last_error="缺：" + "、".join(missing))
            outbox.ops_alert(conn, f"tw-config:{ev['plot']}{ev['sub_plot']}:{ev['rule_code']}:{clock.now():%Y%m%d}",
                             "天问建单缺映射，事件进入「待配置」：%s%s 规则 %s，缺 %s"
                             % (ev["plot"], ev["sub_plot"], ev["rule_name"] or ev["rule_code"], "、".join(missing)))
        return
    since = clock.now().replace(hour=0, minute=0, second=0)
    sent_today = db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_order WHERE sent_at>=%s", (since,)) or 0
    if sent_today >= cfg.daily_limit:
        outbox.ops_alert(conn, f"tw-limit:{clock.now():%Y%m%d}", f"天问今日建单已到上限 {cfg.daily_limit}，后续事件排队等待")
        raise Wait("今日建单已到上限", 600)
    imgs = store.ready(conn, ev["event_id"])
    age = (clock.now() - ev["created_at"]).total_seconds()
    if "first" not in imgs and age < cfg.first_image_wait_sec:
        raise Wait("首次报警图还没到")              # 最多等 5 分钟，等不到先建单
    urls = [store.signed_url(ev["event_id"], "first")] if "first" in imgs else []
    due = ev["first_alarm_at"] + dt.timedelta(minutes=int(rule.get("sla_minutes") or 120))
    _set(conn, order, state="sending", attempts=order["attempts"] + 1, sent_at=clock.now(),
         tw_owner_id=site["tw_owner_id"], due_at=due)
    try:
        order_id = ctx.tianwen.create_order(
            owner_id=site["tw_owner_id"], room_id=site["tw_room_id"], cust_id=site["tw_cust_id"],
            content=content_for(ev), rec_time=ev["first_alarm_at"], type_value=rule["tw_type_value"],
            reserve=due, image_urls=urls)
    except TianwenUncertain as e:
        with db.transaction(conn):                  # 改状态和排查证任务一起成功或一起失败
            _set(conn, order, state="verifying", verify_count=0, last_error=str(e)[:512])
            outbox.enqueue(conn, "tw_verify", f"tw_verify:{ev['event_id']}:{order['attempts'] + 1}:0",
                           event_id=ev["event_id"], delay_sec=30)
        return
    except TianwenError as e:
        _set(conn, order, state="failed", last_error=str(e)[:512])
        raise                                       # 明确失败：按退避重试，次数到了转人工（见上）
    _linked(conn, ev, order, order_id)


def _linked(conn, ev: dict, order: dict, order_id: str, detail_url: str = "", status: str = "") -> None:
    _set(conn, order, state="created", tw_order_id=order_id, last_error="", tw_detail_url=detail_url or None,
         tw_status=status, synced_at=clock.now())
    notify(conn, ev, "first", "order")              # 首次报警提醒在建单成功后发，带工单号


def verify(conn, ctx: Ctx, store, job: dict) -> None:
    ev = events.get(conn, job["event_id"])
    order = get_order(conn, job["event_id"])
    if ev is None or order is None or order["state"] != "verifying":
        return
    start = ev["first_alarm_at"] - dt.timedelta(days=1)
    found = ctx.tianwen.query(order["tw_owner_id"], start, clock.now() + dt.timedelta(days=1),
                              content_like=event_tag(ev["event_id"]))
    found = [f for f in found if event_tag(ev["event_id"]) in str(f.get("workOrderContent") or "")]
    if len(found) == 1:
        _linked(conn, ev, order, str(found[0].get("workOrderID")), str(found[0].get("detailUrl") or ""),
                str(found[0].get("workOrderState") or ""))
        return
    if len(found) > 1:
        _set(conn, order, state="manual", last_error="天问里查到 %d 张同事件号的工单" % len(found))
        notify(conn, ev, "order_failed")
        return
    with db.transaction(conn):
        if order["verify_count"] == 0:
            _set(conn, order, verify_count=1)
            outbox.enqueue(conn, "tw_verify", f"tw_verify:{ev['event_id']}:{order['attempts']}:1",
                           event_id=ev["event_id"], delay_sec=600)
            return
        # 查了两次都没有：天问确实没收到，可以重发
        _set(conn, order, state="pending", verify_count=0)
        outbox.enqueue(conn, "tw_create", f"tw_create:{ev['event_id']}:r{order['attempts']}",
                       event_id=ev["event_id"])


def recover_sending(conn) -> int:
    """进程启动时：上次停在「发送中」的不知道发没发出去，一律转查证"""
    rows = db.query(conn, "SELECT * FROM ai_inspection_order WHERE state='sending'")
    for o in rows:
        _set(conn, o, state="verifying", verify_count=0, last_error="进程重启，发送结果未知")
        outbox.enqueue(conn, "tw_verify", f"tw_verify:{o['event_id']}:{o['attempts']}:restart:{clock.now():%H%M%S}",
                       event_id=o["event_id"])
    return len(rows) + recover_orphans(conn)


def recover_orphans(conn) -> int:
    """没有任务在跟进的工单（进程在「改状态」和「排任务」之间被杀）：补排一个任务"""
    rows = db.query(conn, "SELECT o.event_id, o.state FROM ai_inspection_order o "
                          "WHERE o.state IN ('pending','failed','verifying') AND NOT EXISTS ("
                          "SELECT 1 FROM ai_inspection_outbox j WHERE j.event_id=o.event_id "
                          "AND j.kind IN ('tw_create','tw_verify') AND j.state IN ('pending','running'))")
    stamp = clock.now().strftime("%Y%m%d%H%M%S")
    for o in rows:
        kind = "tw_verify" if o["state"] == "verifying" else "tw_create"
        outbox.enqueue(conn, kind, f"{kind}:{o['event_id']}:orphan{stamp}", event_id=o["event_id"])
    return len(rows)


def requeue_pending_config(conn, plot: str = "", rule_code: str = "") -> int:
    """运维补齐映射后调用：把「待配置」的重新排队"""
    sql = ("SELECT o.event_id FROM ai_inspection_order o JOIN ai_inspection_event e ON e.event_id=o.event_id "
           "WHERE o.state='pending_config' AND e.status='open'")
    args: list = []
    if plot:
        sql += " AND e.plot=%s"
        args.append(plot)
    if rule_code:
        sql += " AND e.rule_code=%s"
        args.append(rule_code)
    rows = db.query(conn, sql, args)
    stamp = clock.now().strftime("%Y%m%d%H%M%S")
    for r in rows:
        outbox.enqueue(conn, "tw_create", f"tw_create:{r['event_id']}:cfg{stamp}", event_id=r["event_id"])
    return len(rows)


# ── 状态同步 ──

def poll(conn, ctx: Ctx, store) -> dict:
    """每个有未结工单的项目查一次天问，按工单号匹配状态"""
    cfg = ctx.cfg.tianwen
    rows = db.query(conn, "SELECT o.*, e.first_alarm_at FROM ai_inspection_order o "
                          "JOIN ai_inspection_event e ON e.event_id=o.event_id "
                          "WHERE o.state='created' AND o.is_closed=0 ORDER BY o.tw_owner_id")
    by_owner: dict = {}
    for o in rows:
        by_owner.setdefault(o["tw_owner_id"], []).append(o)
    result = {"projects": len(by_owner), "closed": 0, "overdue": 0}
    now = clock.now()
    for owner, orders in by_owner.items():
        start = min(o["first_alarm_at"] for o in orders) - dt.timedelta(hours=1)
        try:
            try:
                found = ctx.tianwen.query(owner, start, now + dt.timedelta(days=1), phone=cfg.phone)
            except TooManyPages:
                # 有老单长期不结，时间窗太大翻不完：改成按事件号一张一张查，每轮最多 50 张
                found = []
                for o in orders[:50]:
                    found += ctx.tianwen.query(owner, o["first_alarm_at"] - dt.timedelta(days=1),
                                               o["first_alarm_at"] + dt.timedelta(days=2),
                                               content_like=event_tag(o["event_id"]))
            remote = {str(r.get("workOrderID")): r for r in found}
        except Exception as e:  # noqa: BLE001 - 一个项目查不到不影响别的
            log.warning("同步天问项目 %s 的工单状态失败：%s", owner, e)
            continue
        for o in orders:
            r = remote.get(o["tw_order_id"])
            ev = events.get(conn, o["event_id"])
            if r is not None:
                state = str(r.get("workOrderState") or "")
                values = {"tw_status": state[:64], "synced_at": now}
                if r.get("detailUrl"):
                    values["tw_detail_url"] = r["detailUrl"]
                void = state in cfg.void_states
                if state in cfg.closed_states or void:
                    values.update({"is_closed": 1, "closed_at": now})
                    _set(conn, o, **values)
                    # 结单就停止跟踪：结单后问题还在，现场下一轮会新建事件，也就会开新单
                    events.close(conn, store, ev, "tianwen_void" if void else "tianwen_closed", misjudge=void)
                    if not void:
                        notify(conn, ev, "order_closed")
                    result["closed"] += 1
                    continue
                _set(conn, o, **values)
            if o["due_at"] and now > o["due_at"] and not o["overdue_notified"]:
                _set(conn, o, overdue_notified=1)
                notify(conn, ev, "overdue")
                result["overdue"] += 1
    return result
