"""独立二审消费进程（ai-inspection-auditor）：与主 worker 物理隔离。

职责：
- 每 10 秒写心跳到 ai_inspection_kv（ai_audit:heartbeat），供主 worker 监测是否失联。
- 按当前生效模式（off / shadow / block）串行调用本地 Ollama / 视觉大模型审核。
- block 模式下优先审挂起事件并执行放行/拦截/冷却拦截/降级放行；
  切出 block 模式时立即把剩余 pending 事件全部放行。
- 负责每日 09:00 推送二审日报与每日 03:00 清理过期审核记录。
"""
from __future__ import annotations

import logging
import time
from typing import Optional

from . import ai_audit, config, db, runtime
from .images import make_store
from .worker import Schedule

log = logging.getLogger(__name__)


def _write_heartbeat(conn, cfg: config.AuditConfig) -> None:
    import json
    from . import runtime
    now = ai_audit.touch_heartbeat(conn)
    runtime.kv_set(conn, "ai_audit:runtime_status", json.dumps({
        "enabled": cfg.enabled, "mode": cfg.mode, "provider": cfg.provider,
        "model": cfg.model, "heartbeat": now.isoformat(" "),
    }, ensure_ascii=False))


def tick(conn, ctx: runtime.Ctx, store, sched: Schedule,
         breaker: ai_audit.CircuitBreaker) -> Optional[str]:
    """独立审核进程单轮执行；返回处理摘要（有活干时非空），空闲返回 None。"""
    cfg = ai_audit.effective_config(conn, ctx.cfg.audit)
    sched.every("审核进程心跳", 10, lambda: (_write_heartbeat(conn, cfg), None)[1])
    if cfg.enabled and cfg.daily_report_hour >= 0:
        sched.daily(conn, "影子审核日报", cfg.daily_report_hour,
                    lambda: ai_audit.enqueue_daily_report(conn, ctx))
    sched.daily(conn, "审核记录清理", 3, lambda: ai_audit.purge_old(conn, cfg.keep_days))

    if not cfg.enabled or cfg.mode == "off":
        released = ai_audit.release_all_pending(conn, ctx, reason="审核关闭自动放行", store=store)
        return f"released_pending={released}" if released else None

    if cfg.mode == "block":
        return ai_audit.run_block_step(conn, ctx, store, breaker)

    # shadow 模式：若有历史残留 pending 先放行，再按冷却间隔执行影子审核
    released = ai_audit.release_all_pending(conn, ctx, reason="影子模式自动放行", store=store)
    if released:
        return f"released_pending={released}"
    res: list = []
    sched.every("影子审核", max(1, int(cfg.cooldown_sec)),
                lambda: res.append(ai_audit.run_shadow_step(conn, ctx, store, breaker)) or res[-1])
    return res[-1] if res else None


def main() -> None:  # pragma: no cover - 进程入口
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    cfg = config.load()
    ctx = runtime.build(cfg, with_tianwen=False, with_auditor=True)
    store = make_store(cfg)
    sched = Schedule()
    breaker = ai_audit.CircuitBreaker(cfg.audit.breaker_threshold, cfg.audit.breaker_pause_sec)
    with db.session(cfg.db, autocommit=True) as conn:
        ai_audit.touch_heartbeat(conn)
        eff = ai_audit.effective_config(conn, cfg.audit)
        if eff.enabled:
            since = ai_audit.ensure_since(conn)
            log.info("独立二审进程启动：mode=%s provider=%s model=%s think=%s since=%s",
                     eff.mode, eff.provider, eff.model, eff.think, since)
        else:
            log.info("独立二审进程启动：当前审核处于关闭状态（可随时在管理后台热开启）")
    while True:
        busy = None
        try:
            with db.session(cfg.db, autocommit=True) as conn:
                busy = tick(conn, ctx, store, sched, breaker)
        except Exception:  # noqa: BLE001
            log.exception("独立二审进程轮次异常")
        time.sleep(0.3 if busy else 1.5)


if __name__ == "__main__":  # pragma: no cover
    main()
