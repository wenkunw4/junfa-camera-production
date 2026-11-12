"""后台任务进程（单进程）：执行发件箱里的外部动作，外加几件定时的事。

RDS 是 MySQL 5.7，没有 SKIP LOCKED，所以只跑一个进程、按顺序做。56 台机器的量足够。
"""
from __future__ import annotations

import datetime as dt
import logging
import time
from typing import Callable, Dict

from . import clock, db, notify, outbox, runtime
from .channels import feishu_biz, tianwen
from .runtime import Ctx

log = logging.getLogger(__name__)

HANDLERS: Dict[str, Callable] = {
    "fs_sync": feishu_biz.sync_event,
    "tw_create": tianwen.create,
    "tw_verify": tianwen.verify,
    "notify": notify.send,
    "ops_alert": notify.send_ops,
}


def run_jobs(conn, ctx: Ctx, store, limit: int = 50) -> int:
    """执行到期的任务，返回处理了多少个"""
    n = 0
    # 只有这一个进程在执行任务，所以这时候还标着「执行中」的，一定是上一轮没收尾的（比如数据库闪断）
    outbox.recover_running(conn)
    for job in outbox.due(conn, limit):
        if not outbox.claim(conn, job["id"]):
            continue
        n += 1
        handler = HANDLERS.get(job["kind"])
        try:
            if handler is None:
                raise RuntimeError("不认识的任务类型 %s" % job["kind"])
            handler(conn, ctx, store, job)
            outbox.done(conn, job["id"])
        except feishu_biz.Wait as e:
            outbox.retry(conn, job, str(e), delay_sec=e.delay_sec, count=False)
        except Exception as e:  # noqa: BLE001 - 单个任务失败不能停下整个队列
            log.warning("任务 %s(%s) 失败：%s", job["kind"], job["dedup_key"], e)
            outbox.retry(conn, job, "%s: %s" % (type(e).__name__, e))
    return n


def check_offline(conn, ctx: Ctx) -> int:
    """心跳断了的机器：告警一次，恢复心跳后复位"""
    cutoff = clock.now() - dt.timedelta(minutes=ctx.cfg.api.heartbeat_offline_min)
    rows = db.query(conn, "SELECT id, machine_id, plot, sub_plot, last_heartbeat_at FROM ai_inspection_machine "
                          "WHERE is_enabled=1 AND offline_alerted=0 AND last_heartbeat_at IS NOT NULL "
                          "AND last_heartbeat_at<%s", (cutoff,))
    for m in rows:
        db.update(conn, "ai_inspection_machine", {"offline_alerted": 1}, "id=%s", (m["id"],))
        outbox.ops_alert(conn, "offline:%s:%s" % (m["machine_id"], m["last_heartbeat_at"].strftime("%Y%m%d%H%M")),
                         "现场电脑离线：%s%s（%s），最后心跳 %s" % (
                             m["plot"], m["sub_plot"], m["machine_id"], m["last_heartbeat_at"].strftime("%m-%d %H:%M")))
    return len(rows)


def check_backlog(conn) -> None:
    oldest = db.scalar(conn, "SELECT MIN(created_at) FROM ai_inspection_outbox WHERE state='pending'")
    if oldest and (clock.now() - oldest).total_seconds() > 1800:
        n = db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_outbox WHERE state='pending'")
        outbox.ops_alert(conn, "backlog:%s" % clock.now().strftime("%Y%m%d%H"),
                         "后台任务积压：%s 个待执行，最早的排了 %d 分钟" % (
                             n, (clock.now() - oldest).total_seconds() // 60))


def purge_logs(conn, ctx: Ctx, batch: int = 5000, max_batches: int = 40) -> int:
    """调用记录和已完成的任务只留一段时间，分批删，不长时间占着表"""
    cutoff = clock.now() - dt.timedelta(days=ctx.cfg.api.log_keep_days)
    total = 0
    for sql in ("DELETE FROM ai_inspection_call_log WHERE created_at<%s LIMIT %s",
                "DELETE FROM ai_inspection_outbox WHERE state IN ('done','dead') AND done_at<%s LIMIT %s"):
        for _ in range(max_batches):
            n = db.execute(conn, sql, (cutoff, batch))
            total += n
            if n < batch:
                break
    return total


class Schedule:
    """进程内的定时：到点就跑，出错只记日志。每日/每周的任务把上次日期记在库里，重启不重跑。"""

    def __init__(self):
        self._next: Dict[str, float] = {}

    def every(self, name: str, seconds: float, fn: Callable) -> None:
        now = time.monotonic()
        if now < self._next.get(name, 0.0):
            return
        self._next[name] = now + seconds
        try:
            result = fn()
            if result:
                log.info("定时任务 %s：%s", name, result)
        except Exception:  # noqa: BLE001
            log.exception("定时任务 %s 失败", name)

    def daily(self, conn, name: str, hour: int, fn: Callable, days: int = 1) -> None:
        now = clock.now()
        if now.hour < hour:
            return
        last = runtime.kv_get(conn, "job:" + name)
        if last and (now.date() - dt.date.fromisoformat(last)).days < days:
            return
        runtime.kv_set(conn, "job:" + name, now.date().isoformat())
        self.every(name, 0, fn)


def refresh_tianwen(conn, ctx: Ctx) -> str:
    """天问 token 30 天过期：快到期就自动登录（识别验证码）。一直登不上就提醒运维。"""
    try:
        exp = ctx.tianwen.refresh_if_due()
    except Exception as e:  # noqa: BLE001
        log.warning("天问登录续期失败：%s", e)
        outbox.ops_alert(conn, f"tw-login:{clock.now():%Y%m%d}",
                         "天问登录失败，建单会停下来：%s。可在服务器上执行 run.sh tw-login 重试" % e)
        return "失败"
    return ""


def tick(conn, ctx: Ctx, store, sched: Schedule) -> int:
    cfg = ctx.cfg
    n = run_jobs(conn, ctx, store)
    sched.every("点位状态回写", 60, lambda: feishu_biz.writeback_points(conn, ctx))
    sched.every("版本发布表回写", 60, lambda: feishu_biz.writeback_releases(conn, ctx))
    sched.every("读回飞书判定结果", cfg.api.feishu_readback_sec, lambda: feishu_biz.readback(conn, ctx, store))
    if cfg.tianwen.password:
        sched.every("天问登录续期", 3600, lambda: refresh_tianwen(conn, ctx))
        if cfg.tianwen.query_enabled:
            sched.every("同步天问工单状态", cfg.tianwen.poll_sec, lambda: tianwen.poll(conn, ctx, store))
    if not cfg.tianwen.query_enabled:
        sched.every("事件关闭后停止跟踪工单", 600, lambda: tianwen.untrack_closed(conn))
    else:
        sched.every("取消事件已关的待配置工单", 600, lambda: tianwen.cancel_stale_pending_config(conn))
    sched.every("工单超时提醒", 300, lambda: tianwen.check_overdue(conn))
    sched.every("补排没人跟进的工单", 600, lambda: tianwen.recover_orphans(conn))
    sched.every("离线检查", 60, lambda: check_offline(conn, ctx))
    sched.every("积压检查", 600, lambda: check_backlog(conn))
    sched.every("图片容量兜底", 3600, lambda: store.enforce_quota(conn).get("removed"))
    sched.daily(conn, "到期图片清理", 3, lambda: store.purge_expired(conn))
    sched.daily(conn, "日志清理", 3, lambda: purge_logs(conn, ctx))
    sched.daily(conn, "孤儿文件清理", 4, lambda: store.purge_orphans(conn), days=7)
    return n


def main() -> None:  # pragma: no cover - 进程入口
    from . import config
    from .images import make_store
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    cfg = config.load()
    ctx = runtime.build(cfg, with_tianwen=True)
    store = make_store(cfg)
    sched = Schedule()
    with db.session(cfg.db, autocommit=True) as conn:
        log.info("后台任务进程启动：放回 %s 个执行到一半的任务，%s 张工单转查证",
                 outbox.recover_running(conn), tianwen.recover_sending(conn))
    while True:
        try:
            with db.session(cfg.db, autocommit=True) as conn:
                busy = tick(conn, ctx, store, sched)
        except Exception:  # noqa: BLE001
            log.exception("后台任务轮次异常")
            busy = 0
        time.sleep(0.2 if busy else 2.0)


if __name__ == "__main__":  # pragma: no cover
    main()
