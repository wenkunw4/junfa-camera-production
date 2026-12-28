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


def test_scene_counters_keep_one_round_and_reset_at_beijing_midnight(tmp_path, monkeypatch):
    path = tmp_path / "history.db"
    monkeypatch.setenv("JUNFA_A15_MODE", "worker")
    monkeypatch.setenv("JUNFA_A15_HISTORY", str(path))
    monkeypatch.setattr(central.time, "time", lambda: 57599)
    central.record_round("a", "违规", "", 1, 2, {"x": "违规", "y": "正常"})
    central.record_round("a", "分析失败", "", 1, 2, {"x": "分析失败", "y": "分析失败"})
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM rounds").fetchone() == (2,)
        assert conn.execute("SELECT * FROM scene_day ORDER BY code").fetchall() == [
            ("a", "x", 0, 0, 1, 0, 1), ("a", "y", 0, 1, 0, 0, 1)]
        monkeypatch.setattr(central.time, "time", lambda: 57600)
        central.record_round("a", "无法判断", "", 1, 2, {"x": "无法判断"})
        assert conn.execute("SELECT * FROM scene_day WHERE day=1").fetchall() == [("a", "x", 1, 0, 0, 1, 0)]
    conn.close()



def test_preview_rotation_including_missing_frames(tmp_path, monkeypatch):
    import shutil
    from types import SimpleNamespace
    monkeypatch.setattr(shutil, "disk_usage", lambda _: SimpleNamespace(free=2**31))
    monkeypatch.setenv("JUNFA_A15_MODE", "worker")
    monkeypatch.setenv("JUNFA_A15_HISTORY", str(tmp_path/"rounds.db"))
    path = tmp_path/"f.jpg"
    Image.new("RGB", (1200, 800)).save(path)
    for i in range(12):
        central.record_round("a", "违规", "", 1, 1, image_path=path, boxes=[{"box_2d":[1,2,3,4]}])
    central.record_round("a", "截图失败", "", 1, 0)
    with sqlite3.connect(tmp_path/"rounds.previews.db") as db:
        assert db.execute("SELECT count(*),min(seq),count(jpeg) FROM previews").fetchone() == (10,4,9)
        size, boxes = db.execute("SELECT length(jpeg), boxes FROM previews WHERE seq=12").fetchone()
        assert 0 < size <= 65536 and "box_2d" in boxes
    with sqlite3.connect(tmp_path/"rounds.db") as db:
        assert db.execute("SELECT count(*) FROM rounds").fetchone()[0] == 13


def test_frame_links_rotate_without_copying_photos(tmp_path, monkeypatch):
    import shutil
    from types import SimpleNamespace
    monkeypatch.setattr(shutil, "disk_usage", lambda _: SimpleNamespace(free=2**31))
    monkeypatch.setenv("JUNFA_A15_MODE", "worker")
    monkeypatch.setenv("JUNFA_A15_HISTORY", str(tmp_path/"rounds.db"))
    path = tmp_path/"frame.jpg"
    Image.new("RGB", (320, 192)).save(path)
    for i in range(7):
        ref = central.record_round("a", "正常", "", 1, 1, image_path=path)
        central.record_round("a", "画面未变", "", 1, 0, image_path=path, reference=ref)
    with sqlite3.connect(tmp_path/"rounds.previews.db") as db:
        assert db.execute("SELECT count(jpeg) FROM previews").fetchone()[0] == 10
        assert db.execute("SELECT seq,base_seq FROM frame_pairs ORDER BY seq").fetchall() == [
            (i,i-1) for i in range(6,15,2)]
    db.close()
