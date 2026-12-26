"""Only serve the exact frame for a retained round, even on timestamp collisions."""
import json
import sqlite3
from contextlib import closing
from .capture_status import round_view


def recent(path, point):
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = [round_view(row) for row in db.execute(
            "SELECT rowid AS seq,* FROM rounds WHERE point=? ORDER BY at DESC,rowid DESC LIMIT 10", (point,))]
    ready = {}
    side = path.with_suffix(".previews.db")
    if rows and side.is_file():
        try:
            with closing(sqlite3.connect(side.as_uri()+"?mode=ro", uri=True, timeout=.3)) as db:
                ready = {(seq, at): boxes != "[]" for seq, at, boxes in db.execute(
                    "SELECT seq,at,boxes FROM previews WHERE point=? AND jpeg IS NOT NULL", (point,))}
        except sqlite3.Error:
            pass
    for row in rows:
        key = row["seq"], row["at"]
        row.update(has_image=key in ready, marked=ready.get(key, False))
    return rows


def load(path, point, seq, at, marked):
    if not any(r["seq"] == seq and r["at"] == at and r["has_image"] for r in recent(path, point)):
        return None
    with closing(sqlite3.connect(path.with_suffix(".previews.db").as_uri()+"?mode=ro", uri=True)) as db:
        row = db.execute("SELECT jpeg,boxes FROM previews WHERE point=? AND seq=? AND at=?",
                         (point, seq, at)).fetchone()
    if not row:
        return None
    if marked and row[1] != "[]":
        from .images import draw_boxes
        return draw_boxes(row[0], json.loads(row[1]))
    return row[0]
