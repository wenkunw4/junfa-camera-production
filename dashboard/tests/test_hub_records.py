"""已切换地块的事件从中台投影进看板，飞书记录同步停掉，历史行不重复计数。"""
import datetime as dt

from app.api import queries as q
from app import db
from app.hub_records import mark_cutover, refresh, should_deactivate_source, skipped_source_ids


def _hub_tables(conn):
    conn.raw.executescript("""
        CREATE TABLE dash_hub_cutover (
            id INTEGER PRIMARY KEY, plot TEXT, sub_plot TEXT, site_id INTEGER,
            channel TEXT, cutover_at DATETIME, created_at DATETIME);
        CREATE TABLE ai_inspection_event (
            event_id TEXT, plot TEXT, sub_plot TEXT, point_key TEXT, point_name TEXT,
            unit_name TEXT, rule_code TEXT, scene TEXT, status TEXT, close_reason TEXT,
            is_misjudge INTEGER, alarm_count INTEGER, ai_status TEXT, ai_reason TEXT,
            fs_record_id TEXT, first_alarm_at DATETIME, updated_at DATETIME, closed_at DATETIME);
        CREATE TABLE ai_inspection_event_image (
            event_id TEXT, kind TEXT, state TEXT, created_at DATETIME);
        CREATE TABLE ai_inspection_order (
            event_id TEXT, state TEXT, is_closed INTEGER, tw_status TEXT, tw_order_id TEXT,
            created_at DATETIME, updated_at DATETIME);
        CREATE TABLE ai_inspection_point (
            record_id TEXT, plot TEXT, sub_plot TEXT, status TEXT, err_log TEXT, is_deleted INTEGER);
        CREATE TABLE ai_inspection_machine (
            machine_id TEXT, plot TEXT, sub_plot TEXT, is_enabled INTEGER, cur_version TEXT,
            last_heartbeat_at DATETIME);
    """)


def test_cutover_projects_event_without_duplicating_feishu_row(conn, dataset, seed):
    _, admin = dataset
    _hub_tables(conn)
    now = dt.datetime.now().replace(microsecond=0)
    seed("dash_record", source_id=1, record_id="recFS", site_id=1, point_code="P1",
         std_scene="环境类", std_status="first_alarm", alarm_times=1, src_created_at=now,
         location="旧")
    conn.raw.execute(
        "INSERT INTO ai_inspection_event VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("11111111-1111-1111-1111-111111111111", "A", "同名地块", "P1", "垃圾房", "观云海",
         "R1", "环境类", "open", "", 0, 4, "违规", "满溢", "recFS", now, now, None))
    conn.raw.execute(
        "INSERT INTO ai_inspection_event_image VALUES (?,?,?,?)",
        ("11111111-1111-1111-1111-111111111111", "first", "ready", now))
    stats = mark_cutover(conn, "A", "同名地块", "feishu", at=now)
    assert stats["events"] == 1
    rows = q.records_page(conn, admin, q.Filters())["rows"]
    mirrored = [row for row in rows if row["record_id"] == "recFS"]
    assert len(mirrored) == 1
    assert mirrored[0]["alarm_times"] == 4
    assert mirrored[0]["ai_conclusion"] == "满溢"
    assert "hub:" in (mirrored[0]["photo_tokens"] or "")
    assert refresh(conn)["events"] == 1
    assert skipped_source_ids(conn) == {1}


def test_same_event_keeps_one_row_after_feishu_record_appears(conn, dataset):
    _hub_tables(conn)
    yesterday = dt.datetime.now().replace(microsecond=0) - dt.timedelta(days=1)
    event_id = "22222222-2222-2222-2222-222222222222"
    conn.raw.execute(
        "INSERT INTO ai_inspection_event VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (event_id, "A", "同名地块", "P1", "垃圾房", "", "R1", "环境类", "open", "", 0, 1,
         "违规", "满溢", "", yesterday, yesterday, None))
    conn.raw.execute("INSERT INTO dash_hub_cutover (plot, sub_plot, site_id, channel, cutover_at, created_at) "
                     "VALUES ('A','同名地块',1,'feishu',?,?)", (yesterday, yesterday))
    assert refresh(conn)["events"] == 1
    synced = db.scalar(conn, "SELECT synced_at FROM dash_record WHERE auto_no=%s", (event_id,))
    assert refresh(conn)["events"] == 0
    assert db.scalar(conn, "SELECT synced_at FROM dash_record WHERE auto_no=%s", (event_id,)) == synced
    later = dt.datetime.now().replace(microsecond=0) + dt.timedelta(minutes=5)
    conn.raw.execute("UPDATE ai_inspection_event SET fs_record_id='recFS', updated_at=? WHERE event_id=?",
                     (later, event_id))
    db.execute(conn, "UPDATE dash_source SET is_active=0 WHERE app_token='ai_inspection'")
    assert refresh(conn)["events"] == 1
    assert db.scalar(conn, "SELECT is_active FROM dash_source WHERE app_token='ai_inspection' AND table_id='record'") == 1
    rows = db.query(conn, "SELECT record_id FROM dash_record WHERE is_deleted=0 AND (record_id=%s OR auto_no=%s)",
                    ("recFS", event_id))
    assert [row["record_id"] for row in rows] == ["recFS"]


def test_late_image_is_projected_even_if_the_event_did_not_change(conn, dataset):
    _hub_tables(conn)
    yesterday = dt.datetime.now().replace(microsecond=0) - dt.timedelta(days=1)
    event_id = "33333333-3333-3333-3333-333333333333"
    conn.raw.execute(
        "INSERT INTO ai_inspection_event VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (event_id, "A", "同名地块", "P1", "垃圾房", "", "R1", "环境类" * 20, "closed", "ai_recovered",
         0, 1, "违规", "满溢", "", yesterday, yesterday, yesterday))
    conn.raw.execute("INSERT INTO dash_hub_cutover (plot, sub_plot, site_id, channel, cutover_at, created_at) "
                     "VALUES ('A','同名地块',1,'feishu',?,?)", (yesterday, yesterday))
    refresh(conn)
    assert db.scalar(conn, "SELECT photo_tokens FROM dash_record WHERE auto_no=%s", (event_id,)) in (None, "")
    assert len(db.scalar(conn, "SELECT scene FROM dash_record WHERE auto_no=%s", (event_id,))) == 32
    conn.raw.execute(
        "INSERT INTO ai_inspection_event_image (event_id, kind, state, created_at) VALUES (?,?,?,?)",
        (event_id, "first", "ready", dt.datetime.now()))
    assert refresh(conn)["events"] == 1
    assert "hub:" in db.scalar(conn, "SELECT photo_tokens FROM dash_record WHERE auto_no=%s", (event_id,))


def test_duplicate_key_does_not_abort_a_row():
    import sqlite3
    from app.hub_records import _duplicate_key
    assert _duplicate_key(sqlite3.IntegrityError("UNIQUE constraint failed: dash_record.source_id"))
    assert not _duplicate_key(RuntimeError("UNIQUE"))


def test_hub_source_stays_active_and_is_not_a_feishu_table():
    live = {("base", "tbl")}
    assert should_deactivate_source("base", "gone", live) is True
    assert should_deactivate_source("ai_inspection", "record", live) is False


def test_pending_and_blocked_audit_events_are_not_projected(conn, dataset):
    _hub_tables(conn)
    conn.raw.execute("ALTER TABLE ai_inspection_event ADD COLUMN audit_state TEXT NOT NULL DEFAULT ''")
    now = dt.datetime.now().replace(microsecond=0)
    conn.raw.execute("INSERT INTO dash_hub_cutover (plot, sub_plot, site_id, channel, cutover_at, created_at) "
                     "VALUES ('A','同名地块',1,'tianwen',?,?)", (now, now))
    for eid, status, reason, mj, ast in (
        ("44444444-4444-4444-4444-444444444441", "open", "", 0, "pending"),
        ("44444444-4444-4444-4444-444444444442", "closed", "ai_audit_misjudge", 1, "blocked"),
        ("44444444-4444-4444-4444-444444444443", "open", "", 0, "passed"),
        ("44444444-4444-4444-4444-444444444444", "open", "", 0, "rescued"),
    ):
        conn.raw.execute(
            "INSERT INTO ai_inspection_event VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (eid, "A", "同名地块", "P1", "1栋", "", "R1", "环境类", status, reason,
             mj, 1, "违规", "垃圾", "", now, now, now, ast))
    refresh(conn)
    projected = {r["auto_no"] for r in db.query(conn, "SELECT auto_no FROM dash_record WHERE auto_no LIKE '44444444-%'")}
    assert projected == {
        "44444444-4444-4444-4444-444444444443",
        "44444444-4444-4444-4444-444444444444",
    }


def test_refresh_auto_syncs_dash_hub_cutover_from_sites_and_backfills_orders(conn, dataset):
    _hub_tables(conn)
    conn.raw.execute("""
        CREATE TABLE ai_inspection_site (
            id INTEGER PRIMARY KEY AUTOINCREMENT, plot TEXT, sub_plot TEXT,
            channel TEXT, hub_records_only INTEGER DEFAULT 0)
    """)
    yesterday = dt.datetime.now().replace(microsecond=0) - dt.timedelta(days=1)
    cutover_at = yesterday - dt.timedelta(days=1)
    eid_a = "55555555-5555-5555-5555-555555555551"
    eid_b = "55555555-5555-5555-5555-555555555552"
    conn.raw.execute(
        "INSERT INTO ai_inspection_site (plot, sub_plot, channel, hub_records_only) VALUES ('A','同名地块','feishu',1)")
    conn.raw.execute(
        "INSERT INTO dash_hub_cutover (plot, sub_plot, site_id, channel, cutover_at, created_at) "
        "VALUES ('A','同名地块',1,'feishu',?,?)", (cutover_at, cutover_at))
    conn.raw.execute(
        "INSERT INTO ai_inspection_event VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (eid_a, "A", "同名地块", "P1", "垃圾房", "", "R1", "环境类", "open", "", 0, 1,
         "违规", "满溢", "", yesterday, yesterday, None))
    conn.raw.execute(
        "INSERT INTO ai_inspection_order VALUES (?,?,?,?,?,?,?)",
        (eid_a, "created", 0, "待整改", "TW-001", yesterday, yesterday))

    # 飞书渠道时只投影事件，不投影天问工单
    first = refresh(conn)
    assert first == {"events": 1, "orders": 0}
    assert db.scalar(conn, "SELECT COUNT(*) FROM dash_order WHERE order_no='TW-001'") == 0

    # 仅修改 ai_inspection_site 切到天问（不手动改 dash_hub_cutover）：下次 refresh 自动同步并补投影历史工单
    conn.raw.execute("UPDATE ai_inspection_site SET channel='tianwen' WHERE plot='A' AND sub_plot='同名地块'")
    second = refresh(conn)
    assert second["orders"] == 1
    row_a = db.one(conn, "SELECT channel, cutover_at FROM dash_hub_cutover WHERE plot='A' AND sub_plot='同名地块'")
    assert row_a["channel"] == "tianwen" and row_a["cutover_at"] == cutover_at
    assert db.scalar(conn, "SELECT COUNT(*) FROM dash_order WHERE order_no='TW-001'") == 1

    # 新增默认天问地块 B（尚未出现在 dash_hub_cutover）：refresh 自动补齐并投影事件和工单
    conn.raw.execute(
        "INSERT INTO ai_inspection_site (plot, sub_plot, channel, hub_records_only) VALUES ('B','同名地块','tianwen',0)")
    conn.raw.execute(
        "INSERT INTO ai_inspection_event VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (eid_b, "B", "同名地块", "P2", "车库", "", "R1", "环境类", "open", "", 0, 1,
         "违规", "积水", "", yesterday, yesterday, None))
    conn.raw.execute(
        "INSERT INTO ai_inspection_order VALUES (?,?,?,?,?,?,?)",
        (eid_b, "created", 0, "待整改", "TW-002", yesterday, yesterday))
    third = refresh(conn)
    assert third == {"events": 1, "orders": 1}
    row_b = db.one(conn, "SELECT site_id, channel FROM dash_hub_cutover WHERE plot='B' AND sub_plot='同名地块'")
    assert row_b == {"site_id": 2, "channel": "tianwen"}
    assert db.scalar(conn, "SELECT COUNT(*) FROM dash_order WHERE order_no='TW-002'") == 1

    # 切回飞书时 dash_hub_cutover 也自动同步回 feishu
    conn.raw.execute("UPDATE ai_inspection_site SET channel='feishu' WHERE plot='A' AND sub_plot='同名地块'")
    refresh(conn)
    assert db.scalar(conn, "SELECT channel FROM dash_hub_cutover WHERE plot='A' AND sub_plot='同名地块'") == "feishu"

    # 若中台写透已直接改好 dash_hub_cutover 并写入 cutover_sync:<id> 标记，refresh 仍精准补投影该地块历史工单并清理标记
    eid_a2 = "55555555-5555-5555-5555-555555555553"
    site_a_id = db.scalar(conn, "SELECT id FROM ai_inspection_site WHERE plot='A' AND sub_plot='同名地块'")
    conn.raw.execute(
        "INSERT INTO ai_inspection_event VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (eid_a2, "A", "同名地块", "P1", "垃圾房", "", "R1", "环境类", "open", "", 0, 1,
         "违规", "满溢2", "", yesterday, yesterday, None))
    conn.raw.execute(
        "INSERT INTO ai_inspection_order VALUES (?,?,?,?,?,?,?)",
        (eid_a2, "created", 0, "待整改", "TW-003", yesterday, yesterday))
    conn.raw.execute("UPDATE ai_inspection_site SET channel='tianwen' WHERE id=?", (site_a_id,))
    conn.raw.execute("UPDATE dash_hub_cutover SET channel='tianwen' WHERE plot='A' AND sub_plot='同名地块'")
    conn.raw.execute("INSERT INTO dash_hub_state (k, v) VALUES (?, '1')", (f"cutover_sync:{site_a_id}",))
    assert refresh(conn)["orders"] == 2
    assert db.scalar(conn, "SELECT COUNT(*) FROM dash_order WHERE order_no='TW-003'") == 1
    assert db.one(conn, "SELECT * FROM dash_hub_state WHERE k=%s", (f"cutover_sync:{site_a_id}",)) is None


def test_mark_cutover_defaults_to_site_channel_or_tianwen(conn, dataset):
    _hub_tables(conn)
    conn.raw.execute("""
        CREATE TABLE ai_inspection_site (
            id INTEGER PRIMARY KEY AUTOINCREMENT, plot TEXT, sub_plot TEXT,
            channel TEXT, hub_records_only INTEGER DEFAULT 0)
    """)
    conn.raw.execute(
        "INSERT INTO ai_inspection_site (plot, sub_plot, channel, hub_records_only) VALUES ('A','同名地块','feishu',0)")
    mark_cutover(conn, "A", "同名地块")
    assert db.scalar(conn, "SELECT channel FROM dash_hub_cutover WHERE plot='A' AND sub_plot='同名地块'") == "feishu"
    mark_cutover(conn, "B", "同名地块")
    assert db.scalar(conn, "SELECT channel FROM dash_hub_cutover WHERE plot='B' AND sub_plot='同名地块'") == "tianwen"


def test_pending_sync_sites_uses_pymysql_safe_like_placeholder(conn, dataset):
    """回归：PyMySQL 执行 cur.execute(sql, ()) 会对 SQL 做 % 格式化，LIKE 必须参数化而不能裸写单个 %。"""
    from app import hub_records

    _hub_tables(conn)
    conn.raw.execute("CREATE TABLE IF NOT EXISTS dash_hub_state (k TEXT PRIMARY KEY, v TEXT)")
    conn.raw.execute("CREATE TABLE ai_inspection_site (id INTEGER PRIMARY KEY AUTOINCREMENT, plot TEXT, sub_plot TEXT)")
    conn.raw.execute("INSERT INTO ai_inspection_site (id, plot, sub_plot) VALUES (7, 'A', '子地块1')")
    conn.raw.execute("INSERT INTO dash_hub_state (k, v) VALUES ('cutover_sync:7', '1')")

    class _PyMySQLStrictConn:
        def __init__(self, inner):
            self._inner = inner

        def cursor(self):
            inner_cur = self._inner.cursor()

            class _Cur:
                def __enter__(self_c):
                    return self_c

                def __exit__(self_c, *a):
                    return False

                def execute(self_c, sql, args=()):
                    # 模拟 PyMySQL mogrify(sql, args)：任何裸露的单个 % 在 args=() 时直接抛 TypeError
                    sql % tuple(args or ())
                    return inner_cur.execute(sql, args)

                def fetchall(self_c):
                    return inner_cur.fetchall()

            return _Cur()

    keys, sites = hub_records._pending_sync_sites(_PyMySQLStrictConn(conn))
    assert keys == ["cutover_sync:7"]
    assert sites == {("A", "子地块1")}
