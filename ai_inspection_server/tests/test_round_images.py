import sqlite3
from ai_inspection_server.app import round_images as images


def test_match_only_retained_round(tmp_path):
    path = tmp_path/"rounds.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE rounds(point,at,outcome)")
        db.executemany("INSERT INTO rounds VALUES('p',10,'正常')", [()] * 11)
    assert not images.recent(path, "p")[0]["has_image"]
    with sqlite3.connect(path.with_suffix(".previews.db")) as db:
        db.execute("CREATE TABLE previews(point,at,seq,jpeg,boxes)")
        db.executemany("INSERT INTO previews VALUES('p',10,?,?, '[]')", [(1,b"old"),(11,b"new")])
    assert images.load(path,"p",11,10,True) == b"new"
    assert not images.load(path,"p",1,10,False)
    assert not images.load(path,"p",11,9,False)
    assert not images.load(path,"other",11,10,False)


def test_skip_matches_exact_retained_preview_or_labels_legacy_reference(tmp_path):
    path = tmp_path/"rounds.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE rounds(point,at,outcome)")
        db.executemany("INSERT INTO rounds VALUES('p',10,?)", [("正常",),("正常",),("画面未变",)])
    db.close()
    side = path.with_suffix(".previews.db")
    with sqlite3.connect(side) as db:
        db.execute("CREATE TABLE previews(point,at,seq,jpeg,boxes)")
        db.executemany("INSERT INTO previews VALUES('p',10,?,?, '[]')", [(1,b"a"),(2,b"b"),(3,b"c")])
    db.close()
    assert images.recent(path, "p")[0]["baseline"] == dict(seq=2,at=10,exact=False)
    with sqlite3.connect(side) as db:
        db.execute("CREATE TABLE frame_pairs(point,at,seq,base_seq,base_at)")
        db.execute("INSERT INTO frame_pairs VALUES('p',10,3,1,10)")
    db.close()
    assert images.recent(path, "p")[0]["baseline"] == dict(seq=1,at=10,exact=True)
    with sqlite3.connect(side) as db:
        db.execute("DELETE FROM previews WHERE seq=1")
    db.close()
    assert "baseline" not in images.recent(path, "p")[0]
