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
