"""Transport one encoded keyframe per request. Decoding runs on the hub."""
import os
from pathlib import Path
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote, urlsplit
import socket
import re

from .hub_client import HubClient, HubError
from .rtsp_capture import RTSPCapture, CaptureResult
from .utils import get_logger

log = get_logger("central_capture")
SITE = "伊顿庄园A15"


def is_worker():
    return os.getenv("JUNFA_A15_MODE") == "worker"


def relay_only(cfg):
    return (Path(__file__).resolve().parents[1] / "A15_RELAY_ONLY").is_file() and cfg.plot_key() == (SITE, SITE)


def _connection_evidence(url, fallback):
    # Only on ambiguous failures. Never send credentials or start a second stream.
    try:
        target = urlsplit(url)
        if not target.hostname:
            return fallback
        with socket.create_connection((target.hostname, target.port or (322 if target.scheme == "rtsps" else 554)), timeout=1):
            return "capture_connected"
    except (TimeoutError, ConnectionRefusedError):
        return "stream_unreachable"
    except (ValueError, OSError):
        return fallback


def forward(runtime, job):
    error = ""
    data = b""
    camera = next((p for p in (runtime.package or {}).get("points", [])
                   if p["record_id"] == job["point"]), {})
    url = str(camera.get("link") or "").strip()
    try:
        if not url.lower().startswith(("rtsp://", "rtsps://")):
            raise ValueError("missing source")
        result = subprocess.run([
            RTSPCapture._find_ffmpeg() or "ffmpeg", "-nostdin", "-loglevel", "error",
            "-rtsp_transport", "tcp", "-timeout", "8000000", "-i", url,
            "-map", "0:v:0", "-an", "-c:v", "copy", "-frames:v", "1",
            "-movflags", "empty_moov+frag_keyframe+default_base_moof", "-f", "mp4", "pipe:1",
        ], capture_output=True, timeout=11, **RTSPCapture._win_popen_kwargs())
        if result.returncode or not result.stdout:
            message = result.stderr.lower()
            if re.search(rb"401 +unauthorized|method [a-z]+ failed: 401", message):
                error = "stream_auth"
            elif re.search(rb"404 +not found|method [a-z]+ failed: 404", message):
                error = "stream_path"
            elif any(marker in message for marker in (b"connection refused", b"no route", b"network is unreachable")):
                error = "stream_unreachable"
            else:
                error = _connection_evidence(url, "stream_timeout" if b"timed out" in message else "capture_error")
        elif len(result.stdout) <= 5*1024*1024:
            data = result.stdout
        else:
            error = "capture_connected"
    except subprocess.TimeoutExpired:
        error = _connection_evidence(url, "stream_timeout")
    except (OSError, ValueError):
        error = "capture_error"
    try:
        runtime.client._request("PUT", "/frames/jobs/" + quote(job["id"], safe=""),
                                raw=data, params={"error": error}, content_type="video/mp4")
    except HubError as exc:
        log.warning("转发上报失败 %s HTTP %s", job["point"], exc.status)


def serve(runtime, version, health):
    runtime.app_version = version
    runtime.note_tick()
    while not runtime.maybe_heartbeat(version, force=True):
        if runtime._stop.wait(5):
            return
    client = HubClient(runtime.client.base, runtime.client.token, timeout=5)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = set()
        while not runtime._stop.is_set():
            for future in tuple(pending):
                if future.done():
                    pending.remove(future)
                    if future.exception():
                        log.error("取帧任务异常 %s", type(future.exception()).__name__)
            try:
                if len(pending)<2:
                    jobs = client._request("GET", "/frames/jobs", params={"slots": 2-len(pending)}).get("jobs", [])
                    pending.update(pool.submit(forward, runtime, job) for job in jobs)
                health()
                runtime.note_tick()
                runtime.refresh()
            except HubError as exc:
                log.warning("中台取帧队列不可用 HTTP %s", exc.status)
            runtime._stop.wait(0.5 if pending else 1)


class CentralCapture(RTSPCapture):
    def __init__(self, cfg, feishu):
        super().__init__(cfg.screenshot, feishu=feishu)
        self.gateway = HubClient(cfg.hub.base_url, cfg.hub.token, timeout=25)
        self.slots = threading.BoundedSemaphore(2)

    def _capture_frame(self, point_id, rtsp_url, detect_regions):
        with self.slots:
            start = time.monotonic()
            try:
                if hasattr(self,"local_queue"):
                    raw = self.local_queue.capture(self.owner,point_id,lambda status,detail:HubError(status,"frame",detail))
                else:
                    raw = self.gateway._request("POST", "/frames/capture/" + quote(point_id, safe=""),
                                                accept_bytes=True)
                command = [os.getenv("AI_INSPECTION_PREVIEW_FFMPEG", "ffmpeg"), "-nostdin",
                           "-loglevel", "error", "-protocol_whitelist", "pipe", "-threads", "2",
                           "-f", "mp4", "-i", "pipe:0", "-frames:v", "1"]
                if detect_regions:
                    x, y, width, height = map(int, detect_regions[0])
                    if width > 0 and height > 0:
                        command.extend(["-vf", f"crop={width}:{height}:{x}:{y}"])
                command.extend(["-threads", "1", "-q:v", str(self._cfg.quality), "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"])
                from contextlib import nullcontext
                with getattr(self,"decoders",nullcontext()):
                    result = subprocess.run(command, input=raw, capture_output=True, timeout=8, check=True)
                path = self._output_dir / f"{time.time_ns()}.jpg"
                path.write_bytes(result.stdout)
                valid, message = self._check_output_file(str(path), result.returncode)
                if not valid:
                    path.unlink(missing_ok=True)
                    return self._fail(point_id, message, start)
                self._record_success(point_id)
                return CaptureResult(True, str(path), None, int((time.monotonic()-start)*1000))
            except HubError as exc:
                reason = {"stream_auth":"RTSP 鉴权失败","stream_path":"RTSP 路径不存在",
                          "stream_timeout":"RTSP 取流超时","stream_unreachable":"RTSP 连接失败",
                          "capture_connected":"已连接摄像头，现场取帧失败",
                          "capture_error":"现场取帧失败"}.get(str(exc), "中台未收到终端视频帧")
                return CaptureResult(False, None, reason, int((time.monotonic()-start)*1000))
            except (OSError, subprocess.SubprocessError):
                return CaptureResult(False, None, "中台视频帧解码或写入失败", int((time.monotonic()-start)*1000))


def _count_scenes(conn, point, at, outcomes):
    # Keep one counter per point/rule, resetting on the next Beijing calendar day.
    # The existing six-column history stays readable by old releases.
    conn.execute("CREATE TABLE IF NOT EXISTS scene_day (point TEXT,code TEXT,day INTEGER,"
                 "normal INTEGER,violation INTEGER,uncertain INTEGER,failed INTEGER,"
                 "PRIMARY KEY(point,code)) WITHOUT ROWID")
    day = (at + 28800000) // 86400000
    counts = [(point, code, day, status == "正常", status == "违规",
               status not in ("正常", "违规", "分析失败"), status == "分析失败")
              for code, status in outcomes.items()]
    conn.executemany(
        "INSERT INTO scene_day VALUES (?,?,?,?,?,?,?) ON CONFLICT(point,code) DO UPDATE SET "
        "normal=(day=excluded.day)*normal+excluded.normal, "
        "violation=(day=excluded.day)*violation+excluded.violation, "
        "uncertain=(day=excluded.day)*uncertain+excluded.uncertain, "
        "failed=(day=excluded.day)*failed+excluded.failed, day=excluded.day", counts)


def _round_preview(path):
    if not path:
        return None
    from PIL import Image
    import io
    with Image.open(path) as im:
        im.draft("RGB", (800, 450))
        im.thumbnail((960, 720), Image.Resampling.BILINEAR)
        rgb = im.convert("RGB")
        for quality in (76, 55, 38):
            buf = io.BytesIO()
            rgb.save(buf, "JPEG", quality=quality)
            if buf.tell() <= 65536:
                return buf.getvalue()
            rgb.thumbnail((640, 480) if quality == 76 else (400, 300))


def _save_preview(point, at, seq, path, boxes, reference=None, normal_history=None):
    # Separate file so preview storage failure cannot roll back a patrol result.
    import sqlite3
    import json
    import shutil
    from contextlib import closing
    target = Path(os.environ["JUNFA_A15_HISTORY"]).with_suffix(".previews.db")
    jpeg = None
    try:
        if path and shutil.disk_usage(target.parent).free > 1024**3:
            jpeg = _round_preview(path)
    except Exception:
        log.warning("巡检预览图压缩失败，点位 %s", point)
    if not jpeg and not target.exists():
        return
    marks = [{"label": str(b.get("label", ""))[:30], "box_2d": b["box_2d"]}
             for b in (boxes or [])[:32] if isinstance(b, dict) and
             isinstance(b.get("box_2d"), list) and len(b["box_2d"]) == 4 and
             all(isinstance(v, (int, float)) and 0 <= v <= 1000 for v in b["box_2d"])]
    with closing(sqlite3.connect(target, timeout=1)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS previews(point TEXT, at INTEGER, seq INTEGER, "
                   "boxes TEXT, jpeg BLOB, PRIMARY KEY(point,at,seq))")
        db.execute("CREATE TABLE IF NOT EXISTS frame_pairs(point TEXT, at INTEGER, seq INTEGER, "
                   "base_seq INTEGER, base_at INTEGER, PRIMARY KEY(point,at,seq))")
        if normal_history is not None:
            # Replace this point's evidence, keeping the preceding skip only if it is now the base.
            db.execute("DELETE FROM frame_pairs WHERE point=?", (point,))
            keep = list(normal_history)
            if reference and jpeg:
                db.execute("INSERT INTO frame_pairs VALUES(?,?,?,?,?)", (point, at, seq, *reference))
                keep.append(reference[0])
            marks_sql = ",".join("?" for _ in keep) or "NULL"
            if keep:
                db.execute(f"DELETE FROM previews WHERE point=? AND seq NOT IN ({marks_sql})", (point, *keep))
            else:
                db.execute("DELETE FROM previews WHERE point=?", (point,))
        db.execute("INSERT OR REPLACE INTO previews VALUES(?,?,?,?,?)",
                   (point, at, seq, json.dumps(marks, ensure_ascii=False), jpeg))
        # Pin the latest comparison within the same ten-preview budget.
        pair = db.execute("SELECT seq,base_seq FROM frame_pairs WHERE point=? "
                          "ORDER BY at DESC,seq DESC LIMIT 1", (point,)).fetchone() or (-1, -1)
        db.execute("DELETE FROM previews WHERE rowid IN (SELECT rowid FROM previews WHERE point=? "
                   "ORDER BY (seq IN (?,?)) DESC,at DESC,seq DESC LIMIT -1 OFFSET 10)", (point, *pair))
        db.execute("DELETE FROM frame_pairs WHERE point=? AND seq<>?", (point, pair[0]))


def record_round(point, outcome, reason, capture_ms, analysis_ms, scene_outcomes=None,
                 image_path=None, boxes=None, reference=None):
    if not is_worker():
        return
    import sqlite3
    from contextlib import closing
    try:
        with closing(sqlite3.connect(os.environ["JUNFA_A15_HISTORY"])) as conn, conn:
            conn.execute("CREATE TABLE IF NOT EXISTS rounds (point TEXT,at INTEGER,outcome TEXT,"
                         "reason TEXT,capture_ms INTEGER,analysis_ms INTEGER)")
            conn.execute("CREATE INDEX IF NOT EXISTS rounds_by_point ON rounds(point,at)")
            conn.execute("DELETE FROM rounds WHERE rowid IN (SELECT rowid FROM rounds WHERE point=? ORDER BY at DESC,rowid DESC LIMIT -1 OFFSET 999)", (point,))
            at = int(time.time()*1000)
            cursor = conn.execute("INSERT INTO rounds VALUES(?,?,?,?,?,?)",
                         (point,at,outcome,str(reason or "")[:500],capture_ms,analysis_ms))
            normal_history = None
            if outcome == "画面未变":
                normal_history = [r[0] for r in conn.execute(
                    "SELECT seq FROM (SELECT rowid AS seq,outcome FROM rounds WHERE point=? "
                    "ORDER BY at DESC,rowid DESC LIMIT 10) WHERE outcome<>'画面未变'", (point,))]
            if scene_outcomes:
                _count_scenes(conn, point, at, scene_outcomes)
    except (OSError, KeyError, sqlite3.Error):
        log.exception("无法记录 A15 巡检结果")
        return
    try:
        _save_preview(point, at, cursor.lastrowid, image_path, boxes, reference, normal_history)
    except Exception:
        log.warning("巡检预览图保存失败，点位 %s", point, exc_info=True)
    return cursor.lastrowid, at
