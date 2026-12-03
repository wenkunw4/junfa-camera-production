"""各进程共用的上下文：配置、加密、飞书客户端、调用记录。"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Optional

from . import clock, db
from .config import Config
from .crypto import Vault

log = logging.getLogger(__name__)


@dataclass
class Ctx:
    cfg: Config
    vault: Vault
    feishu: Any = None      # app.feishu.Feishu
    tianwen: Any = None     # app.channels.tianwen.TianwenClient
    auditor: Any = None     # app.ai_audit.AuditClient

    def log_call(self, target: str, action: str, ms: int, code: str, error: str = "") -> None:
        """外部调用记账。单独开连接，不混进业务事务。"""
        try:
            with db.session(self.cfg.db, autocommit=True) as conn:
                db.insert(conn, "ai_inspection_call_log", {
                    "target": target, "action": action[:96], "cost_ms": int(ms),
                    "code": str(code)[:32], "error": (error or "")[:255], "created_at": clock.now()})
        except Exception:  # noqa: BLE001
            log.debug("调用记录写入失败", exc_info=True)


def build(cfg: Config, with_feishu: bool = True, with_tianwen: bool = False,
          with_auditor: bool = False) -> Ctx:
    ctx = Ctx(cfg=cfg, vault=Vault(cfg.api.data_key))
    if with_feishu:
        from .feishu import Feishu
        ctx.feishu = Feishu(cfg.feishu, on_call=ctx.log_call)
    if with_tianwen:
        from .channels.tianwen import KVTokenStore, TianwenClient
        ctx.tianwen = TianwenClient(cfg.tianwen, on_call=ctx.log_call, token_store=KVTokenStore(cfg, ctx.vault))
    if with_auditor and cfg.audit.enabled:
        from .ai_audit import AuditClient
        ctx.auditor = AuditClient(cfg.audit, on_call=ctx.log_call)
    return ctx


def kv_get(conn, key: str) -> Optional[str]:
    row = db.one(conn, "SELECT v FROM ai_inspection_kv WHERE k=%s", (key,))
    return row["v"] if row else None


def kv_set(conn, key: str, value: str) -> None:
    now = clock.now()
    if not db.update(conn, "ai_inspection_kv", {"v": value, "updated_at": now}, "k=%s", (key,)):
        if not db.insert(conn, "ai_inspection_kv", {"k": key, "v": value, "updated_at": now}, ignore=True):
            db.update(conn, "ai_inspection_kv", {"v": value, "updated_at": now}, "k=%s", (key,))


def kv_delete(conn, key: str) -> int:
    return db.execute(conn, "DELETE FROM ai_inspection_kv WHERE k=%s", (key,))
