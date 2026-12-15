from pathlib import Path
import subprocess,sqlite3
import pytest
from src import central_capture as central
from src.config import AppConfig
from PIL import Image

@pytest.mark.parametrize("codec",["libx264","libx265"])
def test_decode_copied_frame(codec,tmp_path,monkeypatch):
    ff=central.RTSPCapture._find_ffmpeg()
    if not ff:
        pytest.skip("ffmpeg unavailable")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AI_INSPECTION_A15_WORKER_TOKEN","dummy")
    monkeypatch.setenv("AI_INSPECTION_PREVIEW_FFMPEG",ff)
    monkeypatch.setenv("JUNFA_A15_HISTORY","rounds.db")
    monkeypatch.setenv("JUNFA_A15_MODE","worker")
    cfg=AppConfig.load(str(Path(__file__).resolve().parents[2]/"ai_inspection_server/deploy/a15-worker.yaml"))
    assert cfg.plot_key()==(central.SITE,central.SITE)
    subprocess.run([ff,"-loglevel","error","-f","lavfi","-i","testsrc2=size=640x360","-frames:v","3","-c:v",codec,"sample.mp4"],check=True)
    raw=subprocess.check_output([ff,"-loglevel","error","-i","sample.mp4","-map","0:v:0","-an","-c:v","copy","-frames:v","1","-movflags","empty_moov+frag_keyframe+default_base_moof","-f","mp4","pipe:1"])
    capture=central.CentralCapture(cfg,None)
    monkeypatch.setattr(capture.gateway,"_request",lambda *args,**kwargs:raw)
    result=capture.capture_frame("rec123",detect_regions=[(0,0,320,240)])
    assert result.success,result.error
    with Image.open(result.file_path) as im:
        assert im.size==(320,240)
    central.record_round("rec123","正常","ok",result.duration_ms,50)
    db=sqlite3.connect("rounds.db")
    assert db.execute("SELECT outcome FROM rounds").fetchone()==("正常",)
    db.close()


@pytest.mark.parametrize("connected, expected", [(True, "capture_connected"), (False, "stream_unreachable")])
def test_ambiguous_frame_failure_checks_local_connection(monkeypatch, connected, expected):
    from unittest.mock import MagicMock
    runtime = MagicMock()
    runtime.package = {"points":[{"record_id":"p","link":"rtsp://camera:8554/401"}]}
    probe = MagicMock()
    if not connected:
        probe.side_effect = TimeoutError()
    monkeypatch.setattr(central.socket, "create_connection", probe)
    monkeypatch.setattr(central.RTSPCapture, "_find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 1, b"", b"rtsp://camera:8554/401 I/O error"))
    central.forward(runtime, {"point":"p","id":"t"})
    probe.assert_called_once_with(("camera",8554), timeout=1)
    assert runtime.client._request.call_args.kwargs["params"]["error"] == expected
