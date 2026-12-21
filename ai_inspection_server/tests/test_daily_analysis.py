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
