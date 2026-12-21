import datetime as dt
import json

from dashboard.app.api.hub_maintenance import terminal_audit


NOW = dt.datetime(2026, 12, 21, 14, 36)


def machine(i=1, plot="甲", age=1, version="3.0.20", **flags):
    return dict(id=i, plot=plot, sub_plot=plot, access_status="已启用",
                online_status="在线" if age < 15 else "离线",
                last_heartbeat_at=NOW-dt.timedelta(minutes=age), cur_version=version,
                config_stale=0, stats_json=json.dumps(dict(relay_only=True, fleet_relay=True) | flags))


def test_terminal_status_and_history():
    rows = [machine(), machine(2, "乙", 25, "3.0.5"), machine(3, "伊顿庄园A15", version="3.0.18", fleet_relay=False),
            machine(4, "丙", relay_only=False)]
    data = terminal_audit(rows, [], {}, "3.0.20", NOW)
    assert [r["eligible"] for r in rows] == [True, False, True, False]
    assert [r["behind"] for r in rows] == [False, True, True, False]
    assert [r["mode"] for r in rows] == ["统一纯转发", "无法确认", "试点纯转发", "未确认纯转发"]
    assert all("stats_json" not in r for r in data["rows"])


def test_duplicate_disabled_and_blank_subplot():
    rows = [machine(), machine(2), machine(3, "乙")]
    rows[2]["access_status"] = "已停用"
    points = [dict(plot="甲", sub_plot="甲"), dict(plot="甲", sub_plot=""), dict(plot="乙", sub_plot="乙")]
    data = terminal_audit(rows, points, {}, "", NOW)
    assert not any(r["eligible"] or r["behind"] for r in rows)
    assert [r["duplicate"] for r in rows] == [True, True, False]
    assert [p["sub_plot"] for p in data["missing"]] == ["", "乙"]
