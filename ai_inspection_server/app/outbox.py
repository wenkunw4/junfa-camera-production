"""待执行的外部动作。先落库再执行：进程重启、对方超时都不会丢，也不会重复做。"""
from __future__ import annotations

import datetime as dt
import json
from typing import Any, Optional

from . import clock, db

MAX_ATTEMPTS = 12
# 这几类任务丢了就等于事件没派出去，所以不放弃：退避到 30 分钟一次，一直试到成功
NEVER_GIVE_UP = ("fs_sync", "tw_create", "tw_verify")


def enqueue(conn, kind: str, dedup_key: str, payload: Optional[dict] = None, *,
            event_id: str = "", delay_sec: int = 0) -> bool:
    """排一个任务；同一个 dedup_key 只排一次。返回是否真的新排了。"""
    now = clock.now()
    return bool(db.insert(conn, "ai_inspection_outbox", {
        "kind": kind, "dedup_key": dedup_key[:160], "event_id": event_id,
        "payload_json": json.dumps(payload or {}, ensure_ascii=False),
        "state": "pending", "attempts": 0,
        "next_run_at": now + dt.timedelta(seconds=delay_sec), "created_at": now,
    }, ignore=True))


def ops_alert(conn, key: str, text: str) -> bool:
    """给运维群发一条告警；key 相同只发一次（调用方按需把日期拼进 key）。"""
    return enqueue(conn, "ops_alert", f"ops:{key}", {"text": text})


def due(conn, limit: int = 50) -> list:
    return db.query(conn, "SELECT * FROM ai_inspection_outbox WHERE state='pending' AND next_run_at<=%s "
                          "ORDER BY next_run_at, id LIMIT %s", (clock.now(), limit))


def claim(conn, job_id: int) -> bool:
    return bool(db.execute(conn, "UPDATE ai_inspection_outbox SET state='running', attempts=attempts+1 "
                                 "WHERE id=%s AND state='pending'", (job_id,)))


def done(conn, job_id: int) -> None:
    db.update(conn, "ai_inspection_outbox", {"state": "done", "done_at": clock.now(), "last_error": ""},
              "id=%s", (job_id,))


def retry(conn, job: dict, error: str, delay_sec: Optional[int] = None, count: bool = True) -> None:
    """失败重排。count=False 表示只是在等条件（比如图片还没到），不算失败次数。"""
    attempts = int(job["attempts"]) + 1          # claim 里已经加过一，这里取加过之后的值
    if not count:
        db.execute(conn, "UPDATE ai_inspection_outbox SET state='pending', attempts=attempts-1, "
                         "next_run_at=%s, last_error=%s WHERE id=%s",
                   (clock.now() + dt.timedelta(seconds=delay_sec or 20), error[:512], job["id"]))
        return
    if attempts >= MAX_ATTEMPTS and job["kind"] not in NEVER_GIVE_UP:
        db.update(conn, "ai_inspection_outbox", {"state": "dead", "done_at": clock.now(),
                                                 "last_error": error[:512]}, "id=%s", (job["id"],))
        if job["kind"] != "ops_alert":      # 告警自己发不出去就不再告警，免得套娃
            ops_alert(conn, f"dead:{job['kind']}:{clock.now():%Y%m%d%H}",
                      f"后台任务多次失败已停止重试：{job['kind']}（同类问题每小时只提醒一次）\n{error[:200]}")
        return
    if attempts == MAX_ATTEMPTS:            # 不放弃的任务：失败到这个次数时提醒一次，之后继续试
        ops_alert(conn, f"stuck:{job['kind']}:{clock.now():%Y%m%d%H}",
                  f"后台任务已连续失败 {attempts} 次，仍在每 30 分钟重试：{job['kind']}\n{error[:200]}")
    wait = delay_sec if delay_sec is not None else min(30 * 2 ** (attempts - 1), 1800)
    db.update(conn, "ai_inspection_outbox", {"state": "pending", "last_error": error[:512],
                                             "next_run_at": clock.now() + dt.timedelta(seconds=wait)},
              "id=%s", (job["id"],))


def recover_running(conn) -> int:
    """进程启动时：上次执行到一半的任务放回队列。各任务自己保证重做无害。"""
    return db.execute(conn, "UPDATE ai_inspection_outbox SET state='pending' WHERE state='running'")


def requeue_dead(conn) -> int:
    """运维处理完原因后，把已停止重试的任务重新排队"""
    return db.execute(conn, "UPDATE ai_inspection_outbox SET state='pending', attempts=0, next_run_at=%s, "
                            "done_at=NULL WHERE state='dead'", (clock.now(),))


def payload(job: dict) -> dict:
    try:
        return json.loads(job.get("payload_json") or "{}")
    except ValueError:
        return {}


def backlog(conn) -> dict:
    rows = db.query(conn, "SELECT state, COUNT(*) AS n, MIN(created_at) AS oldest FROM ai_inspection_outbox "
                          "WHERE state IN ('pending','running','dead') GROUP BY state")
    return {r["state"]: {"count": r["n"], "oldest": r["oldest"]} for r in rows}
