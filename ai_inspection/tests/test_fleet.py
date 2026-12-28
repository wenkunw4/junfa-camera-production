import time
from types import SimpleNamespace
from pathlib import Path
import sqlite3


def test_fleet_pipeline(tmp_path,monkeypatch):
    import sys
    root=Path(__file__).resolve().parents[2]/"ai_inspection_server"
    monkeypatch.syspath_prepend(str(root))
    monkeypatch.syspath_prepend(str(root/"deploy"))
    import fleet
    from src.ai_provider import AIResult
    from src.rtsp_capture import CaptureResult
    from src.feishu_constants import FIELDS
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("JUNFA_A15_MODE","worker")
    monkeypatch.setenv("AI_INSPECTION_A15_WORKER_TOKEN","unused")
    monkeypatch.setenv("JUNFA_A15_HISTORY",str(tmp_path/"rounds.db"))
    monkeypatch.setenv("JUNFA_FLEET_ROOT",str(tmp_path))
    monkeypatch.setattr(fleet,"ROOT",tmp_path)
    monkeypatch.delenv("JUNFA_FLEET_CHANGE", raising=False)
    site=fleet.Site(dict(id=7,plot="标准",sub_plot="子"),"test")
    model={"厂商":"custom","模型版本":"vision","接口地址":"https://example.org/v1","API KEY":"dummy"}
    pkg=dict(plot="标准",sub_plot="子",enabled=True,model=dict(fields=model),
             points=[dict(record_id="abc",rule_code="123",name="hall",link="rtsp://example.org/1",fields={})],
             rules={"123":{"fields":{FIELDS.F_RULES_PROMPT:"inspect"}}})
    monkeypatch.setattr(site.hub.client,"config",lambda _:dict(version="1",config=pkg))
    monkeypatch.setattr(site.hub.client,"open_events",lambda:[])
    monkeypatch.setattr(fleet,"get_ai_provider",lambda _:SimpleNamespace(analyze=lambda *a,**k:AIResult("正常","ok","{}")))
    now=time.time()
    site.apply(site.refresh(),now)
    assert site.inspector.frame_policy.mode == "skip"
    assert site.cfg.plot_key()==("标准","子")
    due, interval, _ = site.schedule["abc"]
    assert interval == 600 and now <= due < now + interval
    site.valid_until = due + 1
    assert site.take(due - 0.01) is None
    point = site.take(due)
    assert point and not site.take(due)
    assert site.schedule["abc"][0] == due + interval
    path=tmp_path/"sample.jpg"
    path.write_bytes(b"image")
    monkeypatch.setattr(site.camera,"capture_frame",lambda *a,**kw:CaptureResult(True,str(path),None,12))
    stats = fleet.InspectionReport()
    stats.deadline = now + 600
    stats.planned = now
    stats.dispatch_ms = 0
    with fleet.Stages(4,2) as stages:
        stages.submit(site.inspector,point,site.rules,stats).result(5)
    site.limit.record(stats)
    assert stats.ai_success == 1 and stats.clear_at and not path.exists()
    assert "total" in site.limit.snapshot(time.time())["timing"]
    with sqlite3.connect("rounds.db") as conn:
        assert conn.execute("select point,outcome from rounds").fetchall()==[("abc","正常")]
    conn.close()
    from PIL import Image, ImageDraw
    from app.round_images import recent
    import shutil
    monkeypatch.setattr(shutil, "disk_usage", lambda _: SimpleNamespace(free=2**31))
    image = Image.new("RGB", (640, 360), "white")
    ImageDraw.Draw(image).rectangle((0, 0, 240, 300), fill="black")
    with fleet.Stages(4, 2) as stages:
        for i in range(4):
            image.save(path)
            report = fleet.InspectionReport()
            report.deadline = now + 600
            stages.submit(site.inspector, point, site.rules, report).result(5)
    latest, base, *_ = recent(tmp_path/"rounds.db", "abc")
    assert latest["outcome"] == base["outcome"] == "画面未变" and latest["has_image"]
    assert not base["has_image"]
    from app.round_images import latest_skips, load
    found = latest_skips(tmp_path/"rounds.db", [dict(record_id="abc", name="p", auto_no="a", sub_plot="s")],
                         0, latest["at"]+1)
    assert len(found)==1 and found[0]["count"]==3 and found[0]["baseline"]["seq"]==base["seq"]
    assert load(tmp_path/"rounds.db","abc",base["seq"],base["at"],False)
    with sqlite3.connect("rounds.previews.db") as conn:
        assert conn.execute("SELECT count(*) FROM frame_pairs").fetchone() == (1,)
        assert conn.execute("SELECT count(*) FROM previews WHERE seq>2").fetchone() == (2,)
    conn.close()
    assert latest["baseline"] == dict(seq=base["seq"], at=base["at"], exact=True)
    attempts = []
    def fake_analyze(*args, **kwargs):
        with site.limit:
            attempts.append(kwargs["point_id"])
            if len(attempts) == 1:
                raise fleet.ZhipuRateLimitError("429")
            return AIResult("正常", "ok", "{}")
    monkeypatch.setattr(site.inspector._ai, "analyze", fake_analyze)
    with fleet.Stages(4,2) as stages:
        for name in ("limited","next","expired"):
            path.write_bytes(b"frame")
            stats = fleet.InspectionReport()
            stats.deadline = now-1 if name=="expired" else now+600
            stats.planned = now
            stats.dispatch_ms = 0
            stages.submit(site.inspector,dict(point,record_id=name),site.rules,stats).result(5)
            assert stats.ai_success == int(name=="next")
            assert stats.expired == (name=="expired")
            assert not path.exists()
            assert site.limit.available(time.time(),1)
    assert attempts == ["limited","next"]
    assert site.limit.snapshot(time.time())["limits"] == 1
    # Skip is a distinct history entry, never a synthetic success or a write stage.
    def unchanged(*args, **kwargs):
        raise fleet.UnchangedFrame()
    monkeypatch.setattr(site.inspector, "_analyze_scenes", unchanged)
    path.write_bytes(b"frame")
    stats = fleet.InspectionReport()
    stats.deadline = now + 600
    with fleet.Stages(4, 2) as stages:
        stages.submit(site.inspector, point, site.rules, stats).result(5)
    assert stats.normal_skipped == 1 and not stats.ai_success and not stats.ai_total
    assert not path.exists()
    with sqlite3.connect("rounds.db") as conn:
        assert conn.execute("select outcome from rounds order by rowid desc limit 1").fetchone() == ("画面未变",)
    conn.close()
    site.close()
    bins=[0]*300
    for i in range(10000):
        bins[int(fleet.next_slot(i//200,str(i),300,0))]+=1
    assert min(bins)>0 and max(bins)<80


def test_fleet_off_hours_and_reopening(monkeypatch):
    from datetime import datetime
    root = Path(__file__).resolve().parents[2] / "ai_inspection_server"
    monkeypatch.syspath_prepend(str(root))
    monkeypatch.syspath_prepend(str(root/"deploy"))
    import fleet
    def at(hour, minute=0):
        return datetime(2026, 6, 1, hour, minute).timestamp()
    work = fleet.work_filter("09:00", "9")
    assert work(datetime.fromtimestamp(at(9))) and not work(datetime.fromtimestamp(at(18)))
    night = fleet.work_filter("22:00", "6")
    assert night(datetime.fromtimestamp(at(1))) and not night(datetime.fromtimestamp(at(4)))
    assert fleet.work_filter(None, None) is None
    assert fleet.work_filter("bad", "9") is False
    site = object.__new__(fleet.Site)
    site.busy = set()
    site.valid_until = at(20)
    site.limit = SimpleNamespace(available=lambda *_: True)
    site.windows = {"a":fleet.Window(), "b":fleet.Window()}
    site.schedule = {k:[at(8,57),600,{"record_id":k}] for k in site.windows}
    site.queue = fleet.DueQueue(site.schedule,site.busy)
    for w in site.windows.values():
        w.configure(at(8,57),600,("09:00",9),work,at(8))
    assert site.take(at(8,57)) is None and not site.busy
    assert site.windows["a"].read(at(9))["skipped"] == 1
    assert site.take(at(9)) is None
    site.windows["b"].configure(at(9,7),600,("22:00",6),night,at(9))
    assert site.take(at(9,7)) == {"record_id":"a"}
    assert site.take(at(9,7)) is None and site.busy == {"a"}
    assert site.schedule["b"][0] == at(9,17)

def test_vllm_static_and_high_risk(tmp_path, monkeypatch):
    import sys
    from PIL import Image, ImageDraw
    from src.ai_provider import AIResult
    from src.feishu_constants import FIELDS
    import pytest

    root = Path(__file__).resolve().parents[2] / "ai_inspection_server"
    monkeypatch.syspath_prepend(str(root))
    monkeypatch.syspath_prepend(str(root / "deploy"))
    import fleet
    monkeypatch.setattr(fleet, "VLLM", fleet.VllmPipeline(12, 12))
    monkeypatch.setattr(fleet, "SPILL", None)
    monkeypatch.setattr(fleet, "COMPACT", True)
    photo = tmp_path / "cam.jpg"
    im = Image.new("RGB", (1280, 720), "gray")
    ImageDraw.Draw(im).rectangle((100, 100, 600, 600), fill="black")
    im.save(photo)
    inspector = object.__new__(fleet.FleetInspector)
    inspector.frame_policy = fleet.FramePolicy("skip", 960)
    inspector._hub = None
    calls = []

    def analyze(data, prompt, **kw):
        calls.append((data, prompt))
        return AIResult("正常", "ok", "{}")

    inspector._ai = SimpleNamespace(fleet_limit=SimpleNamespace(pipeline=fleet.VLLM),
                                    analyze=analyze)
    codes = ["20260624003"]
    rules = {k: {"fields": {FIELDS.F_RULES_PROMPT: "inspect"}} for k in codes + ["20260624002-FIRE"]}
    run = lambda: inspector._analyze_scenes("cam", str(photo), codes, rules, True)
    run()
    with pytest.raises(fleet.UnchangedFrame):
        run()
    with pytest.raises(fleet.UnchangedFrame):
        run()
    assert len(calls) == 1 and "紧凑JSON" in calls[0][1]
    assert calls[0][0] != photo.read_bytes()
    inspector.frame_policy.mode = "shadow"
    run()
    assert len(calls) == 2 and fleet.VLLM.unchanged == 2 and fleet.VLLM.would_skip == 3
    codes[:] = ["20260624002-FIRE"]
    inspector.frame_policy.mode = "skip"
    inspector._ai.fleet_limit.pipeline = fleet.ModelPipeline(2, 1)
    events = ["open"]
    inspector._hub = SimpleNamespace(list_open=lambda key: events)
    monkeypatch.setattr(fleet.observation, "report", SimpleNamespace(event_key="a"), raising=False)
    run()
    run()
    assert len(calls) == 4 and calls[-1][0] == photo.read_bytes()
    events.clear()
    with pytest.raises(fleet.UnchangedFrame):
        run()
    with pytest.raises(fleet.UnchangedFrame):
        run()
    assert len(calls) == 4
    inspector._hub.list_open = lambda key: 1/0
    run()
    assert len(calls) == 5
    monkeypatch.delenv("JUNFA_SPILL_OWNERS", raising=False)
    assert fleet.make_spillover() is None
    monkeypatch.setenv("JUNFA_SPILL_OWNERS", "1")
    monkeypatch.setenv("JUNFA_SPILL_BASE", "http://example.org")
    with pytest.raises(ValueError):
        fleet.make_spillover()


def test_cloud_review_deadline_and_route_isolation(monkeypatch):
    import pytest
    root = Path(__file__).resolve().parents[2] / "ai_inspection_server"
    monkeypatch.syspath_prepend(str(root))
    monkeypatch.syspath_prepend(str(root / "deploy"))
    import fleet
    cfg = fleet.AIProviderConfig(type="openai", api_key="dummy", base_url="https://example.org/v1",
                                 model="test", request_timeout_sec=30, max_concurrency=4)
    provider = fleet.get_ai_provider(cfg)
    gate = provider.fleet_limit = fleet.SiteLimit(fleet.MODEL, 4, fleet.ZhipuRateLimitError,
                                                  expired_error=fleet.ZhipuTimeoutError)
    group = gate.pipeline = fleet.pipeline_for(cfg)
    assert group is fleet.pipeline_for(cfg) and group is not fleet.VLLM
    cfg.api_key = "other"
    other = fleet.pipeline_for(cfg)
    assert other is not group
    calls = []

    def send(image, prompt, timeout):
        calls.append(timeout)
        raise fleet.ZhipuRateLimitError("429")

    monkeypatch.setattr(provider, "_send_vision", send)
    report = SimpleNamespace(deadline=time.time()+60, model_ready=time.monotonic()-40,
                             requests=0, wait_ms=0, response_ms=0)
    monkeypatch.setattr(fleet.observation, "report", report, raising=False)
    with pytest.raises(fleet.ZhipuTimeoutError) as exc:
        provider.analyze(b"test", "first")
    assert exc.value.queue_expired and not calls
    for _ in range(3):
        with pytest.raises(fleet.ZhipuRateLimitError):
            provider.ask(b"test", "review")
    assert group.reviews == len(calls) == 3 and min(calls) > 29
    assert not group.available(0) and other.available(0)
    assert "dummy" not in str(gate.snapshot(time.time()))
