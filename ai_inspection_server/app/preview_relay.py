"""Short-lived A15 media sessions shared by the production API workers."""
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from fastapi import HTTPException

PILOT_POINTS = {"202609212817", "202609212815", "202611275631"}
PILOT_SITE = "伊顿庄园A15"
MAX_PART = 2 * 1024 * 1024


class PreviewRelay:
    def __init__(self, data_dir):
        self.directory = Path(data_dir) / "_preview_a15"

    @contextmanager
    def _connect(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.directory / "relay.sqlite3", timeout=5)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("CREATE TABLE IF NOT EXISTS sessions (point TEXT PRIMARY KEY, "
                         "id TEXT UNIQUE NOT NULL, until REAL NOT NULL, init BLOB, error TEXT NOT NULL DEFAULT '')")
            conn.execute("CREATE TABLE IF NOT EXISTS parts (session TEXT NOT NULL REFERENCES sessions(id) "
                         "ON DELETE CASCADE, seq INTEGER NOT NULL, data BLOB NOT NULL, PRIMARY KEY(session,seq))")
            yield conn

    def select(self, point):
        if point not in PILOT_POINTS:
            raise HTTPException(404, "该点位未加入实时预览试点")
        with self._connect() as conn:
            now = time.time()
            conn.execute("DELETE FROM sessions WHERE until<=?", (now,))
            conn.execute("INSERT INTO sessions(point,id,until) VALUES(?,?,?) "
                         "ON CONFLICT(point) DO UPDATE SET until=excluded.until",
                         (point, secrets.token_urlsafe(18), now + 15))
            session = conn.execute("SELECT id,init IS NOT NULL AS ready,error FROM sessions WHERE point=?",
                                   (point,)).fetchone()
            parts = conn.execute("SELECT seq FROM parts WHERE session=? ORDER BY seq", (session["id"],))
            return {"id": session["id"], "ready": bool(session["ready"]),
                    "parts": [str(row["seq"]) for row in parts], "error": session["error"]}

    def jobs(self):
        with self._connect() as conn:
            conn.execute("DELETE FROM sessions WHERE until<=?", (time.time(),))
            return {"jobs": [dict(row) for row in conn.execute("SELECT point,id FROM sessions")]}

    def upload(self, point, session_id, part, data):
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT 1 FROM sessions WHERE point=? AND id=? AND until>?",
                                (point, session_id, time.time())).fetchone():
                raise HTTPException(404, "预览会话已结束")
            if part == "init":
                conn.execute("UPDATE sessions SET init=? WHERE id=?", (data, session_id))
            elif part == "error":
                conn.execute("UPDATE sessions SET error=? WHERE id=?",
                             ("现场暂时无法转发，请检查摄像头取流和 H.264 编码", session_id))
            elif part.isascii() and part.isdecimal() and len(part) <= 8:
                conn.execute("INSERT OR REPLACE INTO parts VALUES(?,?,?)", (session_id, int(part), data))
                conn.execute("DELETE FROM parts WHERE session=? AND seq NOT IN "
                             "(SELECT seq FROM parts WHERE session=? ORDER BY seq DESC LIMIT 5)",
                             (session_id, session_id))
                conn.execute("UPDATE sessions SET error='' WHERE id=?", (session_id,))
            else:
                raise HTTPException(422, "无效的媒体分片")

    def read(self, point, session_id, part):
        with self._connect() as conn:
            args = (point, session_id, time.time())
            if part == "init":
                row = conn.execute("SELECT init FROM sessions WHERE point=? AND id=? AND until>?", args).fetchone()
            elif part.isascii() and part.isdecimal() and len(part) <= 8:
                row = conn.execute("SELECT data FROM sessions JOIN parts ON session=id "
                                   "WHERE point=? AND id=? AND until>? AND seq=?", (*args, int(part))).fetchone()
            else:
                row = None
            if not row or row[0] is None:
                raise HTTPException(404, "媒体分片未就绪")
            return row[0]
