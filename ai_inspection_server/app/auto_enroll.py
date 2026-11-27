"""把已经能进中台的地块自动接上。

现场程序 3.0.1 起会读版本发布表的「中台接入码」，自己换令牌、重启进中台。
后台每十分钟看一遍发布表，够条件的就生成接入码并写回去。条件和现场程序对齐，
不把码发给接不了的地块：版本太旧、点位是空的、还在升级、或者人已经在中台里只是断了心跳。
"""
from __future__ import annotations

import datetime as dt
import logging
import re
from typing import Optional

from . import cells, clock, crypto, db, enroll, outbox
from .runtime import Ctx

log = logging.getLogger(__name__)


def _label(plot: str, sub: str) -> str:
    plot, sub = (plot or "").strip(), (sub or "").strip()
    return plot if plot == sub else plot + sub

#: 现场从这个版本起才会读接入码
MIN_VERSION = (3, 0, 1)
#: 飞书模式下「上报时间」每 30 分钟写一次。超过这么久没写，当现场不在跑
FRESH_MIN = 45
#: 允许现场时钟快一点点
FUTURE_SLACK_MIN = 10
#: 上报时间比中台最后心跳新这么多，才认为程序已经不在中台模式（重装后掉回飞书）
HEARTBEAT_GAP_MIN = 20
#: 刚换过令牌，等现场重启心跳，不要立刻再发一张码
JUST_USED_MIN = 20
RECORD_TYPE_SCREENSHOT = "截图"
#: 同一个码现场拒绝后不会再试，换码也还是同一台程序
PERMANENT_ERRORS = ("已经有 hub 段", "不是经 deploy/set_env.py 启动")


def parse_version(value: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", value or ""))


def reported_at(fields: dict) -> Optional[dt.datetime]:
    """版本发布表「上报时间」。飞书日期字段是毫秒时间戳。"""
    raw = (fields or {}).get("上报时间")
    if isinstance(raw, dict):
        raw = raw.get("value", raw.get("text"))
    if isinstance(raw, list):
        raw = raw[0] if raw else None
        if isinstance(raw, dict):
            raw = raw.get("text") or raw.get("value")
    if isinstance(raw, str) and raw.strip().isdigit():
        raw = int(raw.strip())
    if isinstance(raw, (int, float)) and raw > 10 ** 11:
        return clock.from_ms(raw)
    return None


def upgrade_in_progress(fields: dict, current: str) -> bool:
    """发布表上还有一个更高的版本等着升，而且材料是齐的。现场会先升级，这时候发的码会被新目录丢掉。"""
    if cells.field(fields, "是否升级") != "是":
        return False
    target = cells.field(fields, "目标版本")
    if parse_version(target) <= parse_version(current):
        return False
    url = cells.field(fields, "安装包URL")
    sha = cells.field(fields, "SHA256")
    if not url.startswith(("http://", "https://")) or not re.fullmatch(r"[0-9a-fA-F]{64}", sha):
        return False
    result = cells.field(fields, "升级结果")
    if target and target in result and "失败" in result:
        return False
    return True


def _fresh(when: dt.datetime, now: dt.datetime) -> bool:
    return now - dt.timedelta(minutes=FRESH_MIN) <= when <= now + dt.timedelta(minutes=FUTURE_SLACK_MIN)


def _points(conn, plot: str, sub: str) -> int:
    return int(db.scalar(
        conn, "SELECT COUNT(*) FROM ai_inspection_point WHERE plot=%s AND sub_plot=%s AND is_deleted=0 "
              "AND (record_type IS NULL OR record_type='' OR record_type=%s)",
        (plot, sub, RECORD_TYPE_SCREENSHOT)) or 0)


def _pending_code(conn, plot: str, sub: str, now: dt.datetime) -> bool:
    return db.one(conn, "SELECT id FROM ai_inspection_enroll WHERE plot=%s AND sub_plot=%s "
                        "AND used_at IS NULL AND expire_at>%s", (plot, sub, now)) is not None


def _just_used(conn, plot: str, sub: str, now: dt.datetime) -> bool:
    return db.one(conn, "SELECT id FROM ai_inspection_enroll WHERE plot=%s AND sub_plot=%s AND used_at>%s",
                  (plot, sub, now - dt.timedelta(minutes=JUST_USED_MIN))) is not None


def decide(conn, fields: dict, now: dt.datetime, offline_min: int) -> dict:
    """一个发布表行该不该发码。action 是 enroll 或 skip。"""
    plot, sub = cells.field(fields, "标准地块"), cells.field(fields, "子地块")
    label = _label(plot, sub)
    current = cells.field(fields, "当前版本")

    def skip(reason: str, machine_id: str = "") -> dict:
        return {"action": "skip", "plot": plot, "sub": sub, "label": label,
                "machine_id": machine_id, "reason": reason}

    if not plot:
        return skip("没有标准地块")
    if parse_version(current) < MIN_VERSION:
        return skip("当前版本 %s，3.0.1 起才能读接入码" % (current or "空"))
    when = reported_at(fields)
    if when is None or not _fresh(when, now):
        return skip("上报时间不在最近 %d 分钟内" % FRESH_MIN)
    err = cells.field(fields, "报错日志")
    for phrase in PERMANENT_ERRORS:
        if phrase in err:
            return skip("上次接入失败后同一个程序不会再成功：%s" % phrase)
    if upgrade_in_progress(fields, current):
        return skip("正在升到 %s，等升级完再接" % cells.field(fields, "目标版本"))
    if _points(conn, plot, sub) <= 0:
        return skip("中台没有这个地块的截图点位，发了码现场也会拒绝")
    site = db.one(conn, "SELECT biz_app_token, biz_table_id FROM ai_inspection_site "
                        "WHERE plot=%s AND sub_plot=%s", (plot, sub))
    if site is None or not site["biz_app_token"] or not site["biz_table_id"]:
        return skip("业务表 token 还没同步到中台")

    rows = db.query(conn, "SELECT machine_id, is_enabled, revoked_at, last_heartbeat_at "
                          "FROM ai_inspection_machine WHERE plot=%s AND sub_plot=%s", (plot, sub))
    cutoff = now - dt.timedelta(minutes=offline_min)
    if any(m["is_enabled"] and not m["revoked_at"] and m["last_heartbeat_at"] and m["last_heartbeat_at"] >= cutoff
           for m in rows):
        return skip("中台心跳还在")
    enabled = [m for m in rows if m["is_enabled"] and not m["revoked_at"]]
    if enabled:
        enabled.sort(key=lambda m: m["last_heartbeat_at"] or dt.datetime.min, reverse=True)
        machine = enabled[0]
        if (machine["last_heartbeat_at"]
                and when <= machine["last_heartbeat_at"] + dt.timedelta(minutes=HEARTBEAT_GAP_MIN)):
            return skip("心跳停了，但上报时间没有新过心跳，程序仍是中台模式", machine["machine_id"])
        machine_id = machine["machine_id"]
    else:
        machine_id = (sub or plot) + "-01"
        if len(machine_id) > 64:
            return skip("机器 ID 超过 64 个字")
        other = db.one(conn, "SELECT plot, sub_plot, is_enabled, revoked_at FROM ai_inspection_machine "
                             "WHERE machine_id=%s", (machine_id,))
        if other is not None:
            if (other["plot"], other["sub_plot"]) != (plot, sub):
                return skip("机器 ID %s 已经属于 %s" % (machine_id, _label(other["plot"], other["sub_plot"])))
            if not other["is_enabled"] or other["revoked_at"]:
                return skip("机器 %s 已吊销" % machine_id, machine_id)
    if _pending_code(conn, plot, sub, now):
        return skip("已经有一张还没用的接入码", machine_id)
    if _just_used(conn, plot, sub, now):
        return skip("刚换过令牌，等心跳", machine_id)
    return {"action": "enroll", "plot": plot, "sub": sub, "label": label, "machine_id": machine_id,
            "reason": "版本 %s，上报 %s" % (current, when.strftime("%m-%d %H:%M"))}


def _issue(conn, ctx: Ctx, record_id: str, decision: dict) -> None:
    """生成接入码并写进版本发布表。飞书写失败就把这张码作废，下一轮能再发。"""
    code = enroll.create(conn, decision["machine_id"], decision["plot"], decision["sub"])
    try:
        ctx.feishu.update_record(ctx.cfg.feishu.main_app_token, ctx.cfg.feishu.table_releases, record_id,
                                 {"中台接入码": code})
    except Exception:
        db.update(conn, "ai_inspection_enroll", {"expire_at": clock.now()},
                  "code_hash=%s AND used_at IS NULL", (crypto.token_hash(enroll.normalize(code)),))
        raise
    outbox.ops_alert(conn, "auto-enroll:%s:%s" % (decision["machine_id"], clock.now().strftime("%Y%m%d%H%M")),
                     "自动接入：%s（%s）已写入接入码，现场约 10 分钟内切换到中台" % (
                         decision["label"], decision["machine_id"]))
    log.info("自动接入 %s 机器 %s", decision["label"], decision["machine_id"])


def scan(conn, ctx: Ctx, dry_run: bool = False) -> list:
    """看一遍版本发布表。返回每行的决定。dry_run 不写码、不改飞书。"""
    cfg = ctx.cfg
    now = clock.now()
    decisions = []
    for row in ctx.feishu.search_records(cfg.feishu.main_app_token, cfg.feishu.table_releases):
        decision = decide(conn, row.get("fields") or {}, now, cfg.api.heartbeat_offline_min)
        if decision["action"] == "enroll" and not dry_run:
            try:
                _issue(conn, ctx, row["record_id"], decision)
            except Exception as e:  # noqa: BLE001 - 一个地块写失败不能挡住后面的
                log.warning("自动接入 %s 失败：%s", decision["label"], e)
                decision = dict(decision, action="skip", reason="写入接入码失败：%s" % e)
        decisions.append(decision)
    return decisions


def run(conn, ctx: Ctx) -> str:
    """给后台定时任务用。没有新接入时返回空串，调度器就不打日志。"""
    done = [d for d in scan(conn, ctx) if d["action"] == "enroll"]
    if not done:
        return ""
    return "、".join("%s（%s）" % (d["label"], d["machine_id"]) for d in done)
