import datetime as dt
import sqlite3

from ai_inspection_server.app import clock, daily_analysis


def test_daily_analysis(tmp_path, monkeypatch):
    path = tmp_path / "history.db"
    monkeypatch.setenv("JUNFA_A15_HISTORY", str(path))
    now = dt.datetime(2026, 12, 21)
    rows = [{"id":"a"}, {"id":"b"}]
    assert daily_analysis.summary(rows, now) is None
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE rounds(point TEXT,at INTEGER,outcome TEXT)")
    start = clock.to_ms(now)
    db.executemany("INSERT INTO rounds VALUES(?,?,?)",
                   [("a", start, s) for s in ("正常","违规","无法判断","分析失败","截图失败")] +
                   [("a", start-1, "正常"), ("b", start, "正常")])
    db.commit()
    db.close()
    assert daily_analysis.summary(rows, now) == dict(day="2026-12-21", success=3, total=5)
    groups = {"甲": {}, "乙": {}}
    scoped = [dict(id="a", plot="甲"), dict(id="b", plot="乙")]
    combined = daily_analysis.summary(scoped, now, groups)
    assert groups["甲"]["daily_analysis"] == dict(success=2, total=4)
    assert groups["乙"]["daily_analysis"] == dict(success=1, total=1)
    assert combined["success"] == 3 and combined["total"] == 5
    assert daily_analysis.summary(rows[:1], now)["total"] == 4
    assert daily_analysis.summary(rows[1:], now)["success"] == 1
    assert daily_analysis.summary(rows, now+dt.timedelta(days=1))["total"] == 0


def test_per_rule_scope_and_deduplication(tmp_path, monkeypatch):
    path = tmp_path / "history.db"
    monkeypatch.setenv("JUNFA_A15_HISTORY", str(path))
    now = dt.datetime(2026, 12, 21, 11)
    at = clock.to_ms(now)
    day = (at+28800000)//86400000
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE rounds(point,at,outcome)")
        db.execute("INSERT INTO rounds VALUES ('a',?,'违规')", (at,))
        db.execute("CREATE TABLE scene_day(point,code,day,normal,violation,uncertain,failed)")
        db.executemany("INSERT INTO scene_day VALUES(?,?,?,?,?,?,?)", [
            ("a","fire",day,0,1,0,0),("a","water",day,1,0,0,0),("b","fire",day,0,5,0,0),
            ("a","old",day-1,1,0,0,0)])
    db.close()
    result = daily_analysis.summary([dict(id="a"),dict(id="a")], now)
    assert result["total"] == result["success"] == 1
    assert result["by_rule"] == dict(fire=dict(normal=0, violation=1, uncertain=0, failed=0),
                                     water=dict(normal=1, violation=0, uncertain=0, failed=0))
    assert daily_analysis.summary([dict(id="b")], now)["by_rule"]["fire"]["violation"] == 5


def test_unchanged_is_counted_once_per_plot(tmp_path, monkeypatch):
    path = tmp_path / "rounds.db"
    monkeypatch.setenv("JUNFA_A15_HISTORY", str(path))
    now = dt.datetime(2026, 12, 21)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE rounds(point,at,outcome)")
        db.executemany("INSERT INTO rounds VALUES ('a',?,?)", [(clock.to_ms(now), s)
                       for s in ("画面未变", "正常", "分析失败", "截图失败", "无相关图像")])
    db.close()
    groups = {"甲": {}}
    data = daily_analysis.summary([dict(id="a",plot="甲")]*2, now, groups)
    assert data["unchanged"] == data["success"] == 1 and data["total"] == 2
    assert groups["甲"]["daily_analysis"] == dict(success=1, total=2, unchanged=1, no_image=1)


def test_compare_adjacent_windows(tmp_path, monkeypatch, capsys):
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "deploy"))
    import vllm_report
    monkeypatch.setenv("JUNFA_FLEET_ROOT", str(tmp_path / "fleet"))
    with sqlite3.connect(tmp_path / "rounds.db") as db:
        db.execute("CREATE TABLE rounds(at,outcome)")
        db.executemany("INSERT INTO rounds VALUES (?,?)", [
            (99999,"违规"), (100000,"正常"), (200000,"正常"), (201000,"画面未变"),
            (202000,"截图失败"), (300000,"违规")])
    db.close()
    vllm_report.compare_report(200, 300)
    output = capsys.readouterr().out
    assert "画面未变跳过 0 跳过率 0.00%" in output
    assert "画面未变跳过 1 跳过率 50.00%" in output
    assert "违规" not in output
