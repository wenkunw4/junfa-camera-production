"""Relay A15 H.264 previews without touching the inspection scheduler."""
import re
import subprocess
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from .hub_client import HubClient, HubError
from .rtsp_capture import RTSPCapture
from .utils import get_logger

log = get_logger("preview_relay")
PILOT_POINTS = {"202609212817", "202609212815", "202611275631"}
PILOT_SITE = "伊顿庄园A15"
MAX_PART = 2 * 1024 * 1024


def _preview_source(url):
    source = urlsplit(url)
    if re.fullmatch(r"/Streaming/Channels/[0-9]+01/?", source.path, re.IGNORECASE):
        path = re.sub(r"01(/?)$", r"02\1", source.path)
        return urlunsplit(source._replace(path=path))
    if source.path.lower() == "/cam/realmonitor":
        query = re.sub(r"(^|&)subtype=0(?=&|$)", r"\1subtype=1", source.query, flags=re.IGNORECASE)
        return urlunsplit(source._replace(query=query))
    return url


def _failure_reason(stderr):
    message = stderr.lower()
    for markers, reason in (
        (("401 unauthorized", "403 forbidden"), "RTSP 鉴权失败"),
        (("404 not found",), "RTSP 取流路径不存在"),
        (("timed out", "timeout"), "RTSP 取流超时"),
        (("refused", "unreachable"), "RTSP 连接失败"),
        (("permission denied", "access is denied"), "媒体进程或临时目录权限不足"),
        (("unrecognized option", "option not found"), "FFmpeg 不支持预览取流参数"),
        (("could not write header", "not supported", "codec"), "视频编码无法封装"),
    ):
        if any(marker in message for marker in markers):
            return reason
    return "FFmpeg 提前退出"


def _publish(runtime, client, point, session_id, cancelled):
    client = HubClient(client.base, client.token, timeout=16)
    endpoint = f"/preview/{point}/{session_id}/"
    reason = 'FFmpeg 提前退出'
    try:
        camera = next((p for p in (runtime.package or {}).get("points", [])
                       if p.get("record_id") == point
                       or (runtime.cfg.plot_key() == (PILOT_SITE, PILOT_SITE)
                           and point in PILOT_POINTS and str(p.get("auto_no")) == point)), {})
        url = camera.get("link")
        ffmpeg = RTSPCapture._find_ffmpeg()
        if not ffmpeg:
            reason = '找不到 FFmpeg'
            raise RuntimeError(reason)
        if not isinstance(url, str) or not url.strip().lower().startswith(("rtsp://", "rtsps://")):
            reason = '未找到点位 RTSP 地址'
            raise RuntimeError(reason)
        url = _preview_source(url.strip())
        with tempfile.TemporaryDirectory(prefix="junfa-preview-") as directory:
            folder = Path(directory)
            stderr_file = folder / "ffmpeg.err"
            with stderr_file.open("wb") as stderr:
                process = subprocess.Popen([
                    ffmpeg, "-nostdin", "-loglevel", "error", "-rtsp_transport", "tcp",
                    "-timeout", "8000000", "-i", url, "-map", "0:v:0", "-an",
                    "-c:v", "copy", "-f", "hls", "-hls_time", "1", "-hls_list_size", "5",
                    "-hls_segment_type", "fmp4", "-hls_flags", "temp_file+delete_segments",
                    "-hls_segment_filename", "%08d.m4s", "live.m3u8",
                ], cwd=folder, stdout=subprocess.DEVNULL, stderr=stderr, **RTSPCapture._win_popen_kwargs())
            try:
                sent_init = False
                last_part = -1
                while not cancelled.wait(0.25) and process.poll() is None:
                    if not sent_init and (folder / "live.m3u8").is_file():
                        initialization = (folder / "init.mp4").read_bytes()
                        client._request("PUT", endpoint + "init", raw=initialization, content_type="video/mp4")
                        sent_init = True
                    if not sent_init:
                        continue
                    for part in sorted(folder.glob("*.m4s")):
                        index = int(part.stem)
                        if index <= last_part or cancelled.is_set():
                            continue
                        try:
                            with part.open("rb") as stream:
                                data = stream.read(MAX_PART + 1)
                        except FileNotFoundError:
                            continue
                        if len(data) > MAX_PART:
                            reason = "视频分片超过 2 MiB，请检查码率和关键帧间隔"
                            raise RuntimeError(reason)
                        client._request("PUT", endpoint + str(index), raw=data, content_type="video/mp4")
                        last_part = index
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
            with stderr_file.open("rb") as stderr:
                reason = _failure_reason(stderr.read(16384).decode("utf-8", "replace"))
        if cancelled.is_set():
            return
    except HubError as exc:
        reason = f"媒体分片上报失败（HTTP {exc.status}）" if exc.status else "媒体分片上报连接失败"
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        if isinstance(exc, OSError):
            reason = f"媒体进程或临时文件失败（{type(exc).__name__}，错误码 {exc.winerror if hasattr(exc, 'winerror') else exc.errno}）"
    if cancelled.is_set():
        return
    log.warning("实时预览失败 点位 %s：%s", point, reason)
    try:
        client._request("PUT", endpoint + "error", raw=b"", content_type="application/octet-stream")
    except HubError:
        log.info("A15 preview relay unavailable")


def run(runtime, client):
    workers = {}
    try:
        while not runtime._stop.is_set():
            try:
                jobs = client._request("GET", "/preview/jobs").get("jobs", [])
            except HubError:
                jobs = []
            wanted = {(job["point"], job["id"]) for job in jobs
                      if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(job.get("point", "")))
                      and re.fullmatch(r"[A-Za-z0-9_-]{24}", str(job.get("id", "")))}
            for key in workers.keys() - wanted:
                worker, stop = workers.pop(key)
                stop.set()
                worker.join(5)
            for point, session_id in wanted - workers.keys():
                stop = threading.Event()
                worker = threading.Thread(target=_publish, args=(runtime, client, point, session_id, stop),
                                          name="hub-preview-stream", daemon=True)
                workers[(point, session_id)] = worker, stop
                worker.start()
            runtime._stop.wait(2 if workers else 6)
    finally:
        for _, stop in workers.values():
            stop.set()
        for worker, _ in workers.values():
            worker.join(5)
