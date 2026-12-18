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
