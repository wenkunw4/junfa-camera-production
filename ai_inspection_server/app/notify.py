"""提醒：天问渠道地块由中台用飞书机器人发卡片；飞书渠道地块仍由业务表自动化发，这里不重复发。

每条提醒在排队时就以「事件 ID + 类型 + 次数」去重，发送时再带 uuid，重试不会发出两条。
"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import List, Optional

from . import cells, configpkg, db, events, outbox
from .channels import feishu_biz, tianwen
from .runtime import Ctx

log = logging.getLogger(__name__)

# 次数升级时 @ 谁：沿用业务表里的责任人字段，一级一级往上
ESCALATE_AT = {2: "责任人", 3: "项目责任人", 4: "地块主任", 5: "项目总", 6: "职能负责人"}

TITLES = {
    "first": ("AI 巡检发现问题", "red"),
    "escalate": ("问题持续未处理", "orange"),
    "overdue": ("工单超时未处理", "red"),
    "recovered": ("现场已恢复，请到天问结单", "green"),
    "order_closed": ("工单已结单", "green"),
    "order_failed": ("天问建单失败，需人工处理", "grey"),
    "order_unknown": ("天问建单结果不明，请先到天问查重", "grey"),
}


def _image_key(conn, ctx: Ctx, store, ev: dict, kind_pref: List[str]) -> Optional[str]:
    imgs = store.ready(conn, ev["event_id"])
    for kind in kind_pref:
        img = imgs.get(kind)
        if not img:
            continue
        if img["fs_image_key"]:
            return img["fs_image_key"]
        key = ctx.feishu.upload_image(store.read(img, marked=kind != "recovery"))
        db.update(conn, "ai_inspection_event_image", {"fs_image_key": key}, "id=%s AND sha256=%s",
                  (img["id"], img["sha256"]))
        return key
    return None


def build_card(kind: str, ev: dict, order: Optional[dict], extra: str = "", at_ids: Optional[List[str]] = None,
               image_key: Optional[str] = None) -> dict:
    title, color = TITLES[kind]
    if kind == "escalate":
        title = "%s（第 %s 次报警）" % (title, extra)
    lines = [
        "**地块**：%s%s" % (ev["plot"], ev["sub_plot"]),
        "**位置**：%s" % (ev["point_name"] or ev["point_key"]),
        "**问题**：%s" % (ev["rule_name"] or ev["rule_code"]),
        "**首次发现**：%s　**报警次数**：%s" % (ev["first_alarm_at"].strftime("%m-%d %H:%M"), ev["alarm_count"]),
    ]
    if ev["ai_reason"] and kind in ("first", "escalate"):
        lines.append("**AI 结论**：%s" % ev["ai_reason"].strip()[:200])
    if order and order["tw_order_id"]:
        line = "**天问工单号**：%s" % order["tw_order_id"]
        if order["tw_status"]:
            line += "（%s）" % order["tw_status"]
        lines.append(line)
    if kind == "overdue" and order and order["due_at"]:
        lines.append("**应处理时限**：%s" % order["due_at"].strftime("%m-%d %H:%M"))
    if kind in ("order_failed", "order_unknown") and order:
        lines.append("**原因**：%s" % (order["last_error"] or "未知"))
        lines.append("**事件号**：%s" % tianwen.event_tag(ev["event_id"]))
    if kind == "order_unknown":
        lines.append("天问里按事件号搜内容：查到了执行 `run.sh tw-link <事件号> <工单号>`；"
                     "确认没有执行 `run.sh tw-resend <事件号>`。不要手工另建一张。")
    if at_ids:
        lines.append("".join("<at id=%s></at>" % i for i in at_ids))
    elements: list = [{"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}}]
    if image_key:
        elements.append({"tag": "img", "img_key": image_key,
                         "alt": {"tag": "plain_text", "content": "现场照片"}})
    elements.append({"tag": "note", "elements": [
        {"tag": "plain_text", "content": "AI 视频巡检自动提醒 · 请在天问工单系统中处理"}]})
    return {"config": {"wide_screen_mode": True},
            "header": {"template": color, "title": {"tag": "plain_text", "content": title}},
            "elements": elements}


def send(conn, ctx: Ctx, store, job: dict) -> None:
    p = outbox.payload(job)
    kind, extra = p.get("kind"), str(p.get("extra") or "")
    ev = events.get(conn, job["event_id"])
    if ev is None or kind not in TITLES:
        return
    order = tianwen.get_order(conn, ev["event_id"])
    site = configpkg.site_row(conn, ev["plot"], ev["sub_plot"]) or {}
    ops = ctx.cfg.feishu.ops_chat_id
    if kind in ("order_failed", "order_unknown"):
        chats = [ops] if ops else []
    else:
        chats = cells.id_list(json.loads(site["push_group_json"])) if site.get("push_group_json") else []
    if not chats:
        # 没有群可发：告诉运维一次，这条提醒就此结束，不反复重试
        outbox.ops_alert(conn, "no-group:%s%s" % (ev["plot"], ev["sub_plot"]),
                         "地块 %s%s 没有配置推送群（模型配置表「推送群」），提醒发不出去" % (ev["plot"], ev["sub_plot"]))
        return
    at_ids: List[str] = []
    if kind in ("escalate", "overdue"):
        owners = feishu_biz.owner_fields(conn, ctx, ev, site)
        column = ESCALATE_AT.get(int(extra)) if kind == "escalate" and extra.isdigit() else "地块主任"
        at_ids = [x["id"] for x in owners.get(column or "", [])]
    image_key = None
    if kind not in ("order_failed", "order_unknown"):
        prefer = ["recovery", "latest", "first"] if kind == "recovered" else ["latest", "first"]
        image_key = _image_key(conn, ctx, store, ev, prefer)
    card = build_card(kind, ev, order, extra, at_ids, image_key)
    for chat in chats:
        uuid = hashlib.md5(("%s|%s" % (job["dedup_key"], chat)).encode("utf-8")).hexdigest()
        ctx.feishu.send_card(chat, card, uuid=uuid)


def send_ops(conn, ctx: Ctx, store, job: dict) -> None:
    text = outbox.payload(job).get("text") or ""
    chat = ctx.cfg.feishu.ops_chat_id
    if not chat:
        log.warning("未配置运维群（AI_INSPECTION_OPS_CHAT_ID），告警只进日志：%s", text)
        return
    uuid = hashlib.md5(job["dedup_key"].encode("utf-8")).hexdigest()
    ctx.feishu.send_text(chat, "【巡检中台】" + text, uuid=uuid)
