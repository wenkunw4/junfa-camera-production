"""Site-scoped one-shot encoded frame handoff, shared by API workers."""
import json
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import hashlib
import hmac
import os


def HTTPException(status, detail):
    from fastapi import HTTPException as Error
    return Error(status, detail)


def fleet_root():
    return Path(os.getenv("JUNFA_FLEET_ROOT", "/var/lib/junfa-a15/fleet"))


def site_token(secret, owner):
    return f"fleet.{owner}." + hmac.new(secret.encode(), str(owner).encode(), hashlib.sha256).hexdigest()


def running():
    try:
        return 0 <= time.time() - (fleet_root() / "ready").stat().st_mtime < 60
    except OSError:
        return False


def active(m, now):
    return (relay_ready(m) and m.get("last_heartbeat_at") and
            -60 <= (now-m["last_heartbeat_at"]).total_seconds() < 900)


SITE = "伊顿庄园A15"
MAX_BYTES = 5 * 1024 * 1024


def pilot(machine):
    return (machine["plot"], machine["sub_plot"]) == (SITE, SITE)


def relay_ready(machine):
    try:
        stats = json.loads(machine.get("stats_json") or "{}")
        return stats.get("relay_only") is True and (pilot(machine) or stats.get("fleet_relay") is True)
    except (ValueError, TypeError, AttributeError):
        return False


class FrameWaitError(Exception):
    """Timeout evidence for the local fleet worker only."""


class FrameQueue:
    def __init__(self, root):
        self.path = Path(root) / "_a15_frames" / "jobs.db"

    @classmethod
    def fleet(cls, owner):
        queue = cls(fleet_root())
        queue.path = fleet_root() / str(int(owner)) / "jobs.db"
        return queue

    def connect(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=4, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, owner INTEGER, point TEXT,"
                     "expires REAL, claimed INTEGER DEFAULT 0, result BLOB, error TEXT)")
        return conn

    def wait_error(self, error_type, claimed):
        return error_type(504, "终端未及时返回视频帧")

    def capture(self, owner, point, error_type=HTTPException):
        ticket = secrets.token_hex(16)
        with closing(self.connect()) as conn:
            conn.execute("DELETE FROM jobs WHERE expires<=?", (time.time(),))
            conn.execute("INSERT INTO jobs(id,owner,point,expires) VALUES(?,?,?,?)",
                         (ticket, owner, point, time.time()+20))
            try:
                claimed = None
                deadline = time.monotonic()+20
                while time.monotonic()<deadline:
                    row = conn.execute("SELECT result,error,claimed FROM jobs WHERE id=?", (ticket,)).fetchone()
                    if not row:
                        break
                    claimed = row["claimed"]
                    if row["error"]:
                        raise error_type(502, row["error"])
                    if row["result"]:
                        return row["result"]
                    time.sleep(0.15)
                # A concurrent cleanup may have removed this expired job.
                # Never infer non-claim from a missing row.
                if not claimed:
                    last = conn.execute("SELECT claimed FROM jobs WHERE id=?", (ticket,)).fetchone()
                    claimed = last["claimed"] if last else None
                raise self.wait_error(error_type, claimed)
            finally:
                conn.execute("DELETE FROM jobs WHERE id=?", (ticket,))

    def claim(self, owner, slots=2):
        with closing(self.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("SELECT id,point FROM jobs WHERE owner=? AND claimed=0 AND expires>? "
                                "ORDER BY expires LIMIT ?", (owner,time.time(),slots)).fetchall()
            conn.executemany("UPDATE jobs SET claimed=1 WHERE id=?", [(row["id"],) for row in rows])
            conn.commit()
            return [dict(row) for row in rows]

    def finish(self, owner, ticket, data, error):
        if error not in ("", "stream_auth", "stream_timeout", "stream_path", "capture_error", "capture_connected", "stream_unreachable"):
            raise HTTPException(422, "无效的错误类别")
        if not error and (not data or len(data)>MAX_BYTES):
            raise HTTPException(422, "无效的视频帧")
        with closing(self.connect()) as conn:
            if not conn.execute("UPDATE jobs SET result=?,error=? WHERE id=? AND owner=? AND claimed=1 "
                                "AND expires>? AND result IS NULL",
                                (data,error,ticket,owner,time.time())).rowcount:
                raise HTTPException(404, "取帧任务已结束")

class FleetFrameQueue(FrameQueue):
    def wait_error(self, error_type, claimed):
        from .capture_status import NO_RETURN, UNCLAIMED
        if claimed is None:
            return super().wait_error(error_type, claimed)
        return FrameWaitError(NO_RETURN if claimed else UNCLAIMED)
