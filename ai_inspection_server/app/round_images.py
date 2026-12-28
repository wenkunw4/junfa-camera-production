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
    ready, pairs = {}, {}
    side = path.with_suffix(".previews.db")
    if rows and side.is_file():
        try:
            with closing(sqlite3.connect(side.as_uri()+"?mode=ro", uri=True, timeout=.3)) as db:
                ready = {(seq, at): boxes != "[]" for seq, at, boxes in db.execute(
                    "SELECT seq,at,boxes FROM previews WHERE point=? AND jpeg IS NOT NULL", (point,))}
                if any(r["outcome"] == "画面未变" for r in rows):
                    pairs = {(seq, at): (base_seq, base_at) for seq, at, base_seq, base_at in db.execute(
                        "SELECT seq,at,base_seq,base_at FROM frame_pairs WHERE point=?", (point,))}
        except sqlite3.Error:
            pass
    for row in rows:
        key = row["seq"], row["at"]
        row.update(has_image=key in ready, marked=ready.get(key, False))
    latest = next((r for r in rows if r["outcome"] == "画面未变"), None)
    for row in rows:
        if row["outcome"] == "画面未变" and row is not latest:
            row.update(has_image=False, marked=False)
    if latest and latest["has_image"]:
        ref = pairs.get((latest["seq"], latest["at"]))
        if ref in ready and ref[0] < latest["seq"]:
            latest["baseline"] = dict(seq=ref[0], at=ref[1], exact=True)
        elif ref is None:
            i = rows.index(latest)
            if i+1 < len(rows):
                previous = rows[i+1]
                if previous["outcome"] == "正常" and previous["has_image"]:
                    latest["baseline"] = dict(seq=previous["seq"], at=previous["at"], exact=False)
    return rows


def latest_skips(path, points, start, end):
    """One entry per point, no JPEG reads until the user selects a comparison."""
    if not path.is_file():
        return []
    found = []
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=2)) as db:
        for point in points:
            key = point["record_id"]
            skips = db.execute("SELECT rowid,at FROM rounds WHERE point=? AND at>=? AND at<? "
                               "AND outcome='画面未变' ORDER BY at DESC,rowid DESC", (key, start, end)).fetchall()
            if skips:
                seq, at = skips[0]
                found.append(dict(id=key, name=point["name"], code=point["auto_no"], sub=point["sub_plot"],
                                  seq=seq, at=at, count=len(skips)))
    side = path.with_suffix(".previews.db")
    if found and side.is_file():
        with closing(sqlite3.connect(side.as_uri()+"?mode=ro", uri=True, timeout=2)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='frame_pairs'").fetchone():
                for item in found:
                    pair = db.execute(
                        "SELECT f.base_seq,f.base_at FROM frame_pairs f "
                        "JOIN previews a ON a.point=f.point AND a.seq=f.seq AND a.at=f.at "
                        "JOIN previews b ON b.point=f.point AND b.seq=f.base_seq AND b.at=f.base_at "
                        "WHERE f.point=? AND f.seq=? AND f.at=? AND f.base_seq<f.seq "
                        "AND a.jpeg IS NOT NULL AND b.jpeg IS NOT NULL",
                        (item["id"], item["seq"], item["at"])).fetchone()
                    if pair:
                        item["baseline"] = dict(seq=pair[0], at=pair[1])
    return sorted(found, key=lambda item: (item["at"], item["seq"]), reverse=True)


def load(path, point, seq, at, marked):
    retained = any(r["seq"] == seq and r["at"] == at and r["has_image"] for r in recent(path, point))
    side = path.with_suffix(".previews.db")
    if not side.is_file():
        return None
    with closing(sqlite3.connect(side.as_uri()+"?mode=ro", uri=True)) as db:
        if not retained:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='frame_pairs'").fetchone():
                return None
            pair = db.execute("SELECT seq,at,base_seq,base_at FROM frame_pairs WHERE point=? "
                              "ORDER BY at DESC,seq DESC LIMIT 1", (point,)).fetchone()
            if not pair or (seq, at) not in (pair[:2], pair[2:]):
                return None
        row = db.execute("SELECT jpeg,boxes FROM previews WHERE point=? AND seq=? AND at=?",
                         (point, seq, at)).fetchone()
    if not row:
        return None
    if marked and row[1] != "[]":
        from .images import draw_boxes
        return draw_boxes(row[0], json.loads(row[1]))
    return row[0]
