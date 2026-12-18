from types import SimpleNamespace as NS
from app import execution as ex


def test_window():
    w = ex.Window()
    w.add(10, "missed", 3)
    for idx, kind in enumerate(("ok", "analysis", "capture", "skipped", "error")):
        w.finish(20, NS(ai_success=idx == 0, ai_total=idx < 2, screenshot_total=idx < 3,
                        screenshot_success=idx < 2, normal_skipped=idx == 3), idx == 4)
        assert w.read(20)[kind] == 1
    assert w.read(3609)["missed"] == 3
    assert w.read(3610)["missed"] == 0
    assert not any(w.read(3620).values())


def test_snapshot(tmp_path, monkeypatch):
    w = ex.Window()
    w.add(95, "analysis")
    w.add(97, "ok")
    fields = NS(F_POINTS_NAME="name", F_POINTS_AUTO="code")
    site = NS(schedule={"p": [60, 300, {"fields": {"name":"大堂", "password":"secret"}}]},
              busy={"p"}, windows={"p":w}, valid_until=120)
    enabled = {i:dict(plot=str(i), sub_plot="") for i in (1, 2)}
    ex.publish(tmp_path, {1:site}, enabled, 10, 100, fields)
    monkeypatch.setattr(ex.time, "time", lambda: 102)
    data = ex.read_snapshot(tmp_path, {"1"})
    assert not data["stale"] and data["since"] == 10
    row, = data["sites"]
    assert "points" not in row and row["late"] == row["busy"] == row["covered"] == 1
    assert not ex.read_snapshot(tmp_path, {"2"}, "1")["sites"]
    assert not ex.read_snapshot(tmp_path, None, "2")["sites"][0]["valid"]
    assert "secret" not in str(ex.read_snapshot(tmp_path, None, "1"))
    monkeypatch.setattr(ex.time, "time", lambda: 260)
    assert ex.read_snapshot(tmp_path, None)["stale"]


def test_deadline_rollover_skips_and_late_results():
    w = ex.Window()
    w.configure(0,600,(),None,0)
    w.finish(100, NS(ai_success=1, deadline=600, clear_at=99), False)
    assert w.performance(599)["expected"] == 0
    assert w.performance(600)["punctual"] == 1
    w.finish(1201, NS(ai_success=1, deadline=1200, clear_at=1201), False)
    w.finish(1300, NS(ai_success=1, deadline=1800), False)
    assert w.priority
    assert w.performance(2400) == dict(expected=4, actual=3, punctual=1, invalid_hours=0)
    assert w.performance(4200)["punctual"] == 0
    w.configure(4300,300,(),None,4200)
    assert w.performance(4500)["expected"] == 0


def test_exclude_inactive_hours():
    w = ex.Window()
    w.configure(86400,600,(),lambda dt: dt.timestamp() >= 87600,86400)
    assert w.performance(88800)["expected"] == 2
    w.configure(2400,600,("bad",),False,2400)
    assert w.performance(3000)["invalid_hours"] == 1


def test_idle_snapshot_refresh_and_change(tmp_path, monkeypatch):
    fields = NS(F_POINTS_NAME="name", F_POINTS_AUTO="code")
    enabled = {1: dict(plot="A", sub_plot="B")}
    site = NS(schedule={"p": [800,600,{"fields":{}}]}, busy=set(), windows={"p":ex.Window()}, valid_until=200)
    args = (tmp_path, {1:site}, enabled, 10)
    first = ex.publish(*args, 100, fields)
    assert first
    with monkeypatch.context() as m:
        m.setattr(ex.gzip, "open", lambda *a, **kw: (_ for _ in ()).throw(AssertionError()))
        assert ex.publish(*args, 160, fields, first) == first
    monkeypatch.setattr(ex.time, "time", lambda: 270)
    snap = ex.read_snapshot(tmp_path, None)
    assert snap["stamp"] == 160 and not snap["stale"]
    monkeypatch.setattr(ex.time, "time", lambda: 320)
    assert ex.read_snapshot(tmp_path, None)["stale"]
    assert ex.publish(*args, 320, fields, first) != first
    assert not ex.read_snapshot(tmp_path, None)["sites"][0]["valid"]


def test_hours_cache_changes_with_deadline_and_new_config():
    w = ex.Window()
    calls = []
    def working(t):
        calls.append(t)
        return True
    w.configure(86400,600,("09:00",9),working,86400)
    assert w.performance(87000)["expected"] == 1
    assert w.performance(87060)["expected"] == 1 and len(calls) == 1
    assert w.performance(87600)["expected"] == 2
    w.configure(87600,600,("22:00",6),lambda t:False,87600)
    assert w.performance(88800)["expected"] == 0
