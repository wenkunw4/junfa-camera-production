"""现场机器用一次性接入码换机器令牌。

流程：运维 `enroll` 生成接入码 → 填进飞书版本发布表「中台接入码」→ 现场程序 3.0.1 读到后
POST /enroll → 中台先把该地块飞书里「AI跟踪中」的记录导入事件库，再发令牌。
导入放在发令牌之前、而且在同一次请求里做：现场此刻已经暂停写飞书，导入和切换之间不会漏记录。

接入码只用一次。唯一的例外：中台已经发了令牌，但现场没收到回包（网络断在半路），
这时机器还没用新令牌访问过中台，允许在 30 分钟内用同一个码再换一次（旧令牌随之作废）。
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import secrets
from typing import Callable, Optional

from . import clock, crypto, db

log = logging.getLogger(__name__)

# 去掉了容易看错的 0/O、1/I/L
_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
_REUSE_MINUTES = 30
_CLAIM_MINUTES = 15


class EnrollError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status = status
        self.code = code
        super().__init__(message)


def normalize(code: str) -> str:
    return "".join(ch for ch in str(code or "").upper() if ch.isalnum())


def new_code() -> str:
    raw = "".join(secrets.choice(_ALPHABET) for _ in range(12))
    return "-".join(raw[i:i + 4] for i in range(0, 12, 4))


def create(conn, machine_id: str, plot: str, sub_plot: str = "", hours: int = 24, force: bool = False) -> str:
    """生成接入码，返回原文（只显示这一次）。同一地块之前没用掉的码一并作废。"""
    machine_id, plot, sub_plot = machine_id.strip(), plot.strip(), sub_plot.strip()
    if not machine_id or not plot or max(len(machine_id), len(plot), len(sub_plot)) > 64:
        raise ValueError("机器 ID 和标准地块必填，且都不能超过 64 个字")
    if not 1 <= hours <= 168:
        raise ValueError("有效期只能是 1 到 168 小时")
    m = db.one(conn, "SELECT plot, sub_plot, is_enabled, revoked_at FROM ai_inspection_machine WHERE machine_id=%s",
               (machine_id,))
    if m is not None and not force:
        if (m["plot"], m["sub_plot"]) != (plot, sub_plot):
            raise ValueError("机器 %s 已经登记在 %s%s，换个机器 ID；确定要改挂就加 --force" % (
                machine_id, m["plot"], m["sub_plot"]))
        if not m["is_enabled"] or m["revoked_at"] is not None:
            raise ValueError("机器 %s 已吊销，确定要重新启用就加 --force" % machine_id)
    site = db.one(conn, "SELECT biz_app_token, biz_table_id, hub_records_only FROM ai_inspection_site WHERE plot=%s AND sub_plot=%s",
                  (plot, sub_plot))
    from .config_source import database_owned
    if site is None:
        raise ValueError("请先登记该地块与子地块")
    if not site["hub_records_only"] and not database_owned("sites") and (not site["biz_app_token"] or not site["biz_table_id"]):
        raise ValueError("这个地块还没有同步到业务表 token / id，先 sync-once，再检查模型配置表")
    now = clock.now()
    db.update(conn, "ai_inspection_enroll", {"expire_at": now},
              "plot=%s AND sub_plot=%s AND used_at IS NULL AND expire_at>%s", (plot, sub_plot, now))
    code = new_code()
    db.insert(conn, "ai_inspection_enroll", {
        "code_hash": crypto.token_hash(normalize(code)), "machine_id": machine_id, "plot": plot,
        "sub_plot": sub_plot, "expire_at": now + dt.timedelta(hours=hours), "created_at": now,
    })
    return code


def _find(conn, code: str) -> Optional[dict]:
    norm = normalize(code)
    if len(norm) != 12:
        return None
    return db.one(conn, "SELECT * FROM ai_inspection_enroll WHERE code_hash=%s", (crypto.token_hash(norm),))


def _reusable(conn, row: dict, now: dt.datetime) -> bool:
    """令牌发出去了但现场没切过来（没收到回包，或预拉配置时断网）：30 分钟内、机器还没发过心跳。

    看心跳不看任意请求：现场换到令牌后会先用它预拉配置，那时还没切换；真正切过来的
    中台模式进程启动时一定先发心跳。
    """
    if row["used_at"] is None:
        return True
    if now - row["used_at"] > dt.timedelta(minutes=_REUSE_MINUTES):
        return False
    m = db.one(conn, "SELECT last_heartbeat_at FROM ai_inspection_machine WHERE machine_id=%s", (row["machine_id"],))
    return m is not None and (m["last_heartbeat_at"] is None or m["last_heartbeat_at"] < row["used_at"])


def available_code(conn, code: str) -> dict:
    now = clock.now()
    row = _find(conn, code)
    if row is None:
        raise EnrollError(404, "bad_code", "接入码无效")
    if row["expire_at"] <= now and row["used_at"] is None:
        raise EnrollError(410, "expired", "接入码已过期，请运维重新生成")
    if not _reusable(conn, row, now):
        raise EnrollError(409, "used", "接入码已经用过，请运维重新生成")
    return row


def exchange(conn, code: str, plot: str, sub_plot: str, version: str,
             run_import: Callable[[str, str], dict], register: Callable[..., str]) -> dict:
    """换令牌。run_import(plot, sub_plot) 导入飞书跟踪中的记录；register 登记机器并返回令牌。

    同一个码重用（上一次现场没切过来）时会再导入一次：已导入的事件按飞书里的新次数和新图更新。
    """
    now = clock.now()
    row = available_code(conn, code)
    if row["plot"] != (plot or "").strip() or row["sub_plot"] != (sub_plot or "").strip():
        raise EnrollError(403, "wrong_site", "接入码不是发给这个地块的")
    # 抢占：同一个码同时来两次时只让一个去导入
    stale = now - dt.timedelta(minutes=_CLAIM_MINUTES)
    if not db.update(conn, "ai_inspection_enroll", {"claimed_at": now},
                     "id=%s AND (claimed_at IS NULL OR claimed_at<%s)", (row["id"], stale)):
        raise EnrollError(503, "retry", "这个接入码正在接入，稍后再试")
    try:
        stats = run_import(row["plot"], row["sub_plot"])
        # Reset and enrollment finalization serialize on the canonical site row.
        with db.transaction(conn):
            db.one(conn, "SELECT id FROM ai_inspection_site WHERE plot=%s AND sub_plot=%s FOR UPDATE",
                   (row["plot"], row["sub_plot"]))
            claimed = db.one(conn, "SELECT claimed_at FROM ai_inspection_enroll WHERE id=%s FOR UPDATE", (row["id"],))
            if not claimed or claimed["claimed_at"] != now:
                raise EnrollError(409, "reset", "接入登记已重置，请重新打开安装包")
            token = register(conn, row["machine_id"], row["plot"], row["sub_plot"])
            db.update(conn, "ai_inspection_enroll", {
                "used_at": now, "claimed_at": None, "used_version": str(version or "")[:32],
                "import_json": json.dumps(stats, ensure_ascii=False)[:2000],
            }, "id=%s", (row["id"],))
    except EnrollError:
        db.update(conn, "ai_inspection_enroll", {"claimed_at": None}, "id=%s", (row["id"],))
        raise
    except Exception as e:  # noqa: BLE001 - 飞书读不到之类：码不作废，现场稍后再来
        log.exception("接入码换令牌失败（%s%s）", row["plot"], row["sub_plot"])
        db.update(conn, "ai_inspection_enroll", {"claimed_at": None}, "id=%s", (row["id"],))
        raise EnrollError(503, "retry", "导入飞书跟踪中的记录失败，稍后重试: %s" % e) from e
    log.info("机器 %s（%s%s）已用接入码接入，导入 %s", row["machine_id"], row["plot"], row["sub_plot"], stats)
    return {"machine_id": row["machine_id"], "token": token, "imported": stats}


def recent(conn, limit: int = 20) -> list:
    return db.query(conn, "SELECT machine_id, plot, sub_plot, expire_at, used_at, used_version, import_json, "
                          "created_at FROM ai_inspection_enroll ORDER BY id DESC LIMIT %s", (limit,))
