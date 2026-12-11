from conftest import ADMIN, API
from app import db
from app.preview_relay import PreviewRelay


def test_preview_media_round_trip(client, machine, conn, cfg):
    point = "202609212817"
    selection = f"{API}/admin/preview/{point}"
    assert client.post(selection).status_code == 401
    assert client.get(f"{API}/preview/jobs").status_code == 401
    assert client.get(f"{API}/preview/jobs", headers=machine).status_code == 403
    db.execute(conn, "UPDATE ai_inspection_machine SET plot=%s,sub_plot=%s WHERE machine_id=%s",
               ("伊顿庄园A15", "伊顿庄园A15", "gyh-01"))
    assert client.post(f"{API}/admin/preview/000000000000", headers=ADMIN).status_code == 404
    session = client.post(selection, headers=ADMIN).json()
    assert client.get(f"{API}/preview/jobs", headers=machine).json()["jobs"] == [
        {"point": point, "id": session["id"]}
    ]
    upload = f"{API}/preview/{point}/{session['id']}"
    for part, payload in [("init", b"init"), ("1", b"part")]:
        assert client.put(f"{upload}/{part}", headers=machine, content=payload).status_code == 200
        assert client.get(f"{selection}/{session['id']}/{part}", headers=ADMIN).content == payload
    assert client.post(selection, headers=ADMIN).json()["parts"] == ["1"]

    assert PreviewRelay(cfg.image.root).read(point, session["id"], "1") == b"part"
