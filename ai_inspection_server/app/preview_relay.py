"""Short-lived camera previews shared by the production API workers."""
import os
import secrets
import subprocess
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from fastapi import HTTPException

PILOT_POINTS = {"202609212817", "202609212815", "202611275631"}
PILOT_SITE = "伊顿庄园A15"
MAX_PART = 2 * 1024 * 1024
MAX_STREAMS = 3



def transcode_hevc(initialization, fragment):
    """Encode one keyframe-aligned camera fragment for the browser."""
    ffmpeg = os.environ.get("AI_INSPECTION_PREVIEW_FFMPEG", "ffmpeg")
    try:
        result = subprocess.run(
            [ffmpeg, "-nostdin", "-loglevel", "error", "-protocol_whitelist", "pipe",
             "-threads", "2", "-f", "mp4", "-i", "pipe:0", "-map", "0:v:0", "-an",
             "-filter_threads", "1", "-vf", r"scale=w=min(960\,iw):h=-2",
             "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast",
             "-tune", "zerolatency", "-pix_fmt", "yuv420p",
             "-movflags", "empty_moov+default_base_moof+frag_keyframe+skip_trailer",
             "-f", "mp4", "pipe:1"],
            input=initialization + fragment, capture_output=True, timeout=12, check=True,
        )
    except FileNotFoundError:
        raise RuntimeError("中台缺少 FFmpeg，暂时无法转换 H.265") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError("中台 H.265 转码超时") from None
    except (OSError, subprocess.CalledProcessError):
        raise RuntimeError("中台 H.265 转码失败，请检查 FFmpeg 的 libx264 支持和源视频") from None

    output = result.stdout
    offset = 0
    while offset + 8 <= len(output):
        size = int.from_bytes(output[offset:offset + 4], "big")
        if size < 8 or offset + size > len(output):
            break
        if output[offset + 4:offset + 8] == b"moof" and b"avcC" in output[:offset]:
            return output[:offset], output[offset:]
        offset += size
    raise RuntimeError("中台转码没有生成可播放的 H.264 分片")


class PreviewRelay:
    def __init__(self, data_dir):
        self.directory = Path(data_dir) / "_camera_previews"

    @contextmanager
    def _connect(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.directory / "relay.sqlite3", timeout=5)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("CREATE TABLE IF NOT EXISTS sessions (point TEXT PRIMARY KEY, "
                         "id TEXT UNIQUE NOT NULL, owner TEXT NOT NULL, until REAL NOT NULL, init BLOB, error TEXT NOT NULL DEFAULT '')")
            conn.execute("CREATE TABLE IF NOT EXISTS parts (session TEXT NOT NULL REFERENCES sessions(id) "
                         "ON DELETE CASCADE, seq INTEGER NOT NULL, data BLOB NOT NULL, PRIMARY KEY(session,seq))")
            yield conn

    def select(self, point, owner):
        with self._connect() as conn:
            now = time.time()
            conn.execute("DELETE FROM sessions WHERE until<=?", (now,))
            existing = conn.execute("SELECT owner FROM sessions WHERE point=?", (point,)).fetchone()
            if existing and existing["owner"] != owner:
                conn.execute("DELETE FROM sessions WHERE point=?", (point,))
                existing = None
            if existing is None:
                if conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] >= MAX_STREAMS:
                    raise HTTPException(429, "同时预览路数已满，请关闭一路后再试")
                if conn.execute("SELECT 1 FROM sessions WHERE owner=?", (owner,)).fetchone():
                    raise HTTPException(429, "该终端已有一路预览，请先关闭后再试")
            conn.execute("INSERT INTO sessions(point,id,owner,until) VALUES(?,?,?,?) "
                         "ON CONFLICT(point) DO UPDATE SET until=excluded.until",
                         (point, secrets.token_urlsafe(18), owner, now + 15))
            session = conn.execute("SELECT id,init IS NOT NULL AS ready,error FROM sessions WHERE point=?",
                                   (point,)).fetchone()
            parts = conn.execute("SELECT seq FROM parts WHERE session=? ORDER BY seq", (session["id"],))
            return {"id": session["id"], "ready": bool(session["ready"]),
                    "parts": [str(row["seq"]) for row in parts if row["seq"] >= 0],
                    "error": session["error"], "transcoded": self._source_init(conn, session["id"]) is not None}

    def jobs(self, owner):
        with self._connect() as conn:
            return {"jobs": [dict(row) for row in conn.execute(
                "SELECT point,id FROM sessions WHERE owner=? AND until>?", (owner, time.time()))]}

    @staticmethod
    def _source_init(conn, session_id):
        return conn.execute("SELECT data FROM parts WHERE session=? AND seq=-1", (session_id,)).fetchone()

    @staticmethod
    def _check_session(conn, point, session_id, owner):
        if not conn.execute("SELECT 1 FROM sessions WHERE point=? AND id=? AND owner=? AND until>?",
                            (point, session_id, owner, time.time())).fetchone():
            raise HTTPException(404, "预览会话已结束")

    def upload(self, point, session_id, part, data, owner):
        if part in ("init", "error"):
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                self._check_session(conn, point, session_id, owner)
                if part == "error":
                    conn.execute("UPDATE sessions SET error=? WHERE id=? AND error=''",
                                 ("现场暂时无法转发，请检查摄像头子码流", session_id))
                elif b"hvcC" in data:
                    conn.execute("INSERT OR REPLACE INTO parts VALUES(?, -1, ?)", (session_id, data))
                elif b"avcC" in data:
                    conn.execute("UPDATE sessions SET init=? WHERE id=?", (data, session_id))
                else:
                    conn.execute("UPDATE sessions SET error=? WHERE id=?",
                                 ("当前视频编码不在试点支持范围内", session_id))
            return

        if not part.isascii() or not part.isdecimal() or len(part) > 8:
            raise HTTPException(422, "无效的媒体分片")
        with self._connect() as conn:
            self._check_session(conn, point, session_id, owner)
            source = self._source_init(conn, session_id)
        initialization = None
        if source:
            try:
                initialization, data = transcode_hevc(source["data"], data)
                if len(data) > MAX_PART:
                    raise RuntimeError("中台转码后的分片过大")
            except RuntimeError as exc:
                with self._connect() as conn:
                    conn.execute("UPDATE sessions SET error=? WHERE id=?", (str(exc), session_id))
                raise HTTPException(422, str(exc)) from None

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._check_session(conn, point, session_id, owner)
            if initialization:
                conn.execute("UPDATE sessions SET init=COALESCE(init,?) WHERE id=?", (initialization, session_id))
            conn.execute("INSERT OR REPLACE INTO parts VALUES(?,?,?)", (session_id, int(part), data))
            conn.execute("DELETE FROM parts WHERE session=? AND seq>=0 AND seq NOT IN "
                         "(SELECT seq FROM parts WHERE session=? AND seq>=0 ORDER BY seq DESC LIMIT 5)",
                         (session_id, session_id))
            conn.execute("UPDATE sessions SET error='' WHERE id=? AND init IS NOT NULL", (session_id,))

    def read(self, point, session_id, part):
        with self._connect() as conn:
            args = (point, session_id, time.time())
            if part == "init":
                row = conn.execute("SELECT init FROM sessions WHERE point=? AND id=? AND until>?", args).fetchone()
            elif part.isascii() and part.isdecimal() and len(part) <= 8:
                row = conn.execute("SELECT data FROM sessions JOIN parts ON session=id "
                                   "WHERE point=? AND id=? AND until>? AND seq>=0 AND seq=?", (*args, int(part))).fetchone()
            else:
                row = None
            if not row or row[0] is None:
                raise HTTPException(404, "媒体分片未就绪")
            return row[0]
