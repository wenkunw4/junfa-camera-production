"""Digital-camera project scope, maintained independently of the Feishu source."""
import json

from . import db, runtime

KEY = "digital-camera-plots"


def plots(conn, *, lock=False):
    if lock:
        row = db.one(conn, "SELECT v FROM ai_inspection_kv WHERE k=%s FOR UPDATE", (KEY,))
        raw = row["v"] if row else None
    else:
        raw = runtime.kv_get(conn, KEY)
    if raw is None:
        return None
    values = json.loads(raw)
    if not isinstance(values, list) or any(not isinstance(value, str) or not value for value in values):
        raise ValueError("数字摄像头项目地块配置无效")
    return set(values)


def include_plot(conn, plot):
    current = plots(conn, lock=True)
    if current is not None and plot not in current:
        runtime.kv_set(conn, KEY, json.dumps(sorted(current | {plot}), ensure_ascii=False))


def reported_pairs(conn):
    return {(row["plot"], row["sub_plot"]) for row in db.query(
        conn, "SELECT DISTINCT plot,sub_plot FROM ai_inspection_machine WHERE last_heartbeat_at IS NOT NULL")}


def filter_plots(rows, selected):
    return rows if selected is None else [row for row in rows if row["plot"] in selected]
