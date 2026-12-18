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
    site.inspector._inspect_point_phased([point],site.rules)
    with sqlite3.connect("rounds.db") as conn:
        assert conn.execute("select point,outcome from rounds").fetchall()==[("abc","正常")]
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
