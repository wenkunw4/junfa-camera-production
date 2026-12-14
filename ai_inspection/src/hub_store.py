"""本机 SQLite：配置缓存、未关闭事件、发件箱。中台连不上时巡检照常，恢复后按顺序补推。"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any


_SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
  k TEXT PRIMARY KEY,
  v TEXT
);
CREATE TABLE IF NOT EXISTS open_event (
  event_id TEXT PRIMARY KEY,
  point_record_id TEXT NOT NULL DEFAULT '',
  point_key TEXT NOT NULL DEFAULT '',
  count INTEGER NOT NULL DEFAULT 1,
  boxes_json TEXT,
  first_boxes_json TEXT,
  ai_reason TEXT NOT NULL DEFAULT '',
  created_ms INTEGER NOT NULL DEFAULT 0,
  seq INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'open',
  closed_at REAL NOT NULL DEFAULT 0,
  latest_path TEXT NOT NULL DEFAULT '',
  first_path TEXT NOT NULL DEFAULT '',
  recovery_path TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  dedup_key TEXT NOT NULL UNIQUE,
  payload_json TEXT,
  file_path TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  next_at REAL NOT NULL DEFAULT 0,
  done_at REAL NOT NULL DEFAULT 0,
  last_error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS point_status (
  record_id TEXT PRIMARY KEY,
  status TEXT NOT NULL,
  err_log TEXT NOT NULL DEFAULT '',
  at_ms INTEGER NOT NULL DEFAULT 0,
  pending INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS point_runtime (
  record_id TEXT PRIMARY KEY,
  at_ms INTEGER NOT NULL,
  run_status TEXT NOT NULL,
  error_code TEXT NOT NULL,
  last_ai_at INTEGER,
  pending INTEGER NOT NULL DEFAULT 1
);
"""


class HubStore:
    def __init__(self, directory: str):
        self.root = Path(directory)
        self.root.mkdir(parents=True, exist_ok=True)
        self.images = self.root / "images"
        self.images.mkdir(exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(self.root / "hub.sqlite3"), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)
        self._ensure_column('point_runtime', 'error_detail', "TEXT NOT NULL DEFAULT ''")
        self._ensure_column('point_runtime', 'heartbeat_at', 'INTEGER')
        self._ensure_column("open_event", "first_boxes_json", "TEXT")
        self._ensure_column("open_event", "closed_at", "REAL NOT NULL DEFAULT 0")
        self._ensure_column("outbox", "done_at", "REAL NOT NULL DEFAULT 0")

    def _ensure_column(self, table: str, name: str, decl: str) -> None:
        cols = {row[1] for row in self._db.execute(f"PRAGMA table_info({table})")}
        if name not in cols:
            self._db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
            self._db.commit()

    def close(self) -> None:
        self._db.close()

    def kv_get(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._db.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return row["v"] if row and row["v"] is not None else default

    def kv_set(self, key: str, value: str) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO kv (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (key, value))
            self._db.commit()

    def save_config(self, version: str, package: dict) -> None:
        self.kv_set("config_version", version)
        self.kv_set("config_json", json.dumps(package, ensure_ascii=False))
        self.kv_set("config_fetched_at", str(time.time()))

    def load_config(self) -> tuple[str, dict | None, float]:
        raw = self.kv_get("config_json")
        package = None
        if raw:
            try:
                package = json.loads(raw)
            except ValueError:
                package = None
        try:
            fetched = float(self.kv_get("config_fetched_at") or 0)
        except ValueError:
            fetched = 0.0
        return self.kv_get("config_version"), package if isinstance(package, dict) else None, fetched

    def get_event(self, event_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM open_event WHERE event_id=?", (event_id,)).fetchone()
        return dict(row) if row else None

    def open_for(self, point_key: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM open_event WHERE point_key=? AND status='open' ORDER BY created_ms",
                (point_key,)).fetchall()
        return [dict(r) for r in rows]

    def upsert_event(self, row: dict) -> None:
        cols = ("event_id", "point_record_id", "point_key", "count", "boxes_json", "first_boxes_json",
                "ai_reason", "created_ms", "seq", "status", "closed_at", "latest_path", "first_path",
                "recovery_path")
        text_cols = {"event_id", "point_record_id", "point_key", "boxes_json", "first_boxes_json",
                     "ai_reason", "status", "latest_path", "first_path", "recovery_path"}
        values = []
        for col in cols:
            value = row.get(col)
            if value is None:
                value = "" if col in text_cols else 0
            values.append(value)
        assignments = ", ".join(f"{c}=excluded.{c}" for c in cols if c != "event_id")
        with self._lock:
            self._db.execute(
                f"INSERT INTO open_event ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
                f"ON CONFLICT(event_id) DO UPDATE SET {assignments}",
                values)
            self._db.commit()

    def mark_closed(self, event_ids: set[str]) -> None:
        if not event_ids:
            return
        with self._lock:
            now = time.time()
            self._db.executemany(
                "UPDATE open_event SET status='closed', closed_at=CASE WHEN closed_at>0 THEN closed_at ELSE ? END "
                "WHERE event_id=? AND status='open'",
                [(now, e) for e in event_ids])
            self._db.commit()

    def has_pending(self, event_id: str) -> bool:
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM outbox WHERE state='pending' AND payload_json LIKE ?",
                ('%"event_id": "' + event_id + '"%',)).fetchone()
        return row is not None

    def enqueue(self, kind: str, dedup_key: str, payload: dict, file_path: str = "") -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO outbox (kind, dedup_key, payload_json, file_path, state, attempts, next_at) "
                "VALUES (?, ?, ?, ?, 'pending', 0, ?) "
                "ON CONFLICT(dedup_key) DO NOTHING",
                (kind, dedup_key, json.dumps(payload, ensure_ascii=False), file_path, time.time()))
            self._db.commit()

    def due(self, limit: int = 30) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM outbox WHERE state='pending' AND next_at<=? ORDER BY id LIMIT ?",
                (time.time(), limit)).fetchall()
        return [dict(r) for r in rows]

    def finish(self, job_id: int) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE outbox SET state='done', last_error='', done_at=? WHERE id=?",
                (time.time(), job_id))
            self._db.commit()

    def retry(self, job_id: int, attempts: int, error: str, dead: bool) -> None:
        delay = min(1800, 2 ** min(attempts, 8))
        state = "dead" if dead else "pending"
        with self._lock:
            self._db.execute(
                "UPDATE outbox SET state=?, attempts=?, next_at=?, last_error=? WHERE id=?",
                (state, attempts, time.time() + delay, error[:500], job_id))
            self._db.commit()

    def event_still_queued(self, event_id: str) -> bool:
        """图片要等同一事件的上报先成功，否则中台会回 409。"""
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM outbox WHERE kind='event' AND state='pending' AND payload_json LIKE ?",
                ('%"event_id": "' + event_id + '"%',)).fetchone()
        return row is not None

    def set_point(self, record_id: str, status: str, err_log: str, at_ms: int) -> bool:
        """状态没变就不动。返回是否新记了一条待上报。"""
        with self._lock:
            cur = self._db.execute(
                "SELECT status FROM point_status WHERE record_id=?", (record_id,)).fetchone()
            if cur and cur["status"] == status:
                return True
            self._db.execute(
                "INSERT INTO point_status (record_id, status, err_log, at_ms, pending) VALUES (?, ?, ?, ?, 1) "
                "ON CONFLICT(record_id) DO UPDATE SET status=excluded.status, err_log=excluded.err_log, "
                "at_ms=excluded.at_ms, pending=1",
                (record_id, status, err_log[:500], at_ms))
            self._db.commit()
        return True

    def points(self, pending_only: bool) -> list[dict]:
        sql = "SELECT * FROM point_status"
        if pending_only:
            sql += " WHERE pending=1"
        with self._lock:
            rows = self._db.execute(sql).fetchall()
        return [dict(r) for r in rows]

    def record_runtime(self, record_id, run_status, error_code='', last_ai_at=None, at_ms=None, heartbeat_at=None, error_detail=''):
        at_ms = at_ms or int(time.time()*1000)
        with self._lock:
            self._db.execute('INSERT INTO point_runtime (record_id,at_ms,run_status,error_code,last_ai_at,pending,heartbeat_at,error_detail) VALUES (?,?,?,?,?,1,?,?) '
                'ON CONFLICT(record_id) DO UPDATE SET at_ms=excluded.at_ms,run_status=excluded.run_status,'
                'error_code=excluded.error_code,error_detail=excluded.error_detail,last_ai_at=COALESCE(excluded.last_ai_at,point_runtime.last_ai_at),'
                'heartbeat_at=COALESCE(excluded.heartbeat_at,point_runtime.heartbeat_at),pending=1 WHERE excluded.at_ms>=point_runtime.at_ms',
                (record_id,at_ms,run_status,error_code,last_ai_at,heartbeat_at,error_detail))
            self._db.commit()

    def runtime_pending(self):
        with self._lock:
            return [dict(r) for r in self._db.execute('SELECT * FROM point_runtime WHERE pending=1 LIMIT 500')]

    def runtime_ack(self, rows):
        with self._lock:
            self._db.executemany('UPDATE point_runtime SET pending=0 WHERE record_id=? AND at_ms=? AND run_status=? AND error_code=? AND error_detail=?',
                                 [(r['record_id'],r['at_ms'],r['run_status'],r['error_code'],r.get('error_detail', '')) for r in rows])
            self._db.commit()

    def clear_point_pending(self, record_ids: list[str]) -> None:
        if not record_ids:
            return
        with self._lock:
            self._db.executemany(
                "UPDATE point_status SET pending=0 WHERE record_id=?", [(r,) for r in record_ids])
            self._db.commit()

    def has_unfinished(self, event_id: str) -> bool:
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM outbox WHERE state IN ('pending','dead') AND payload_json LIKE ?",
                ('%"event_id": "' + event_id + '"%',)).fetchone()
        return row is not None

    def purge(self, *, done_keep_sec: int = 7 * 86400, image_keep_sec: int = 86400) -> dict[str, int]:
        """删掉已推完的发件箱，以及关闭超过一天、且没有待推送任务的本地图片。

        未关闭事件的图还要用来比对，不能删。待推送或已放弃的任务还指着文件，也不能删。
        """
        now = time.time()
        removed_jobs = 0
        removed_files = 0
        with self._lock:
            cur = self._db.execute(
                "DELETE FROM outbox WHERE state='done' AND (done_at=0 OR done_at<?)",
                (now - done_keep_sec,))
            removed_jobs = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            rows = self._db.execute(
                "SELECT event_id, latest_path, first_path, recovery_path FROM open_event "
                "WHERE status='closed' AND (closed_at=0 OR closed_at<?)",
                (now - image_keep_sec,)).fetchall()
            self._db.commit()
        for row in rows:
            event_id = row["event_id"]
            if self.has_unfinished(event_id):
                continue
            for path in (row["latest_path"], row["first_path"], row["recovery_path"]):
                if not path:
                    continue
                file = Path(path)
                if file.is_file():
                    file.unlink()
                    removed_files += 1
                parent = file.parent
                if parent != self.images and parent.is_dir() and not any(parent.iterdir()):
                    parent.rmdir()
            with self._lock:
                self._db.execute(
                    "UPDATE open_event SET latest_path='', first_path='', recovery_path='' WHERE event_id=?",
                    (event_id,))
                self._db.commit()
        return {"jobs": removed_jobs, "files": removed_files}

    def counts(self) -> dict[str, int]:
        with self._lock:
            row = self._db.execute(
                "SELECT COALESCE(SUM(state='pending'),0), COALESCE(SUM(state='dead'),0) FROM outbox"
            ).fetchone()
        return {"outbox_pending": int(row[0] or 0), "outbox_dead": int(row[1] or 0)}

    def payload(self, row: dict) -> dict[str, Any]:
        try:
            data = json.loads(row.get("payload_json") or "{}")
        except ValueError:
            data = {}
        return data if isinstance(data, dict) else {}
