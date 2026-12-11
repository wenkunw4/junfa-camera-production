import pytest
from fastapi import HTTPException

from conftest import ADMIN, API
from app import db
from app.preview_relay import PreviewRelay


def test_preview_media_round_trip_and_terminal_isolation(client, machine, conn, cfg, now):
    point = "recP1"
    selection = f"{API}/admin/preview/{point}"
    assert client.post(selection).status_code == 401
    assert client.get(f"{API}/preview/jobs").status_code == 401
    assert client.post(selection, headers=ADMIN).status_code == 409
    db.execute(conn, "UPDATE ai_inspection_machine SET cur_version='3.0.17',last_heartbeat_at=%s WHERE machine_id='gyh-01'",
               (now.now(),))
    assert client.post(f"{API}/admin/preview/unknown", headers=ADMIN).status_code == 404
    session = client.post(selection, headers=ADMIN).json()
    assert client.get(f"{API}/preview/jobs", headers=machine).json()["jobs"] == [
        {"point": point, "id": session["id"]}
    ]
    other = client.post(f"{API}/admin/machines", headers=ADMIN,
                        json={"machine_id": "other-site-01", "plot": "other-site"}).json()
    foreign = {"Authorization": "Bearer " + other["token"]}
    upload = f"{API}/preview/{point}/{session['id']}"
    assert client.get(f"{API}/preview/jobs", headers=foreign).json()["jobs"] == []
    assert client.put(f"{upload}/init", headers=foreign, content=b"avcC").status_code == 404
    for part, payload in [("init", b"avcC"), ("1", b"part")]:
        assert client.put(f"{upload}/{part}", headers=machine, content=payload).status_code == 200
        assert client.get(f"{selection}/{session['id']}/{part}", headers=ADMIN).content == payload
    assert client.post(selection, headers=ADMIN).json()["parts"] == ["1"]
    assert PreviewRelay(cfg.image.root).read(point, session["id"], "1") == b"part"


def test_pilot_keeps_working_on_manually_patched_a15(client, machine, conn, now):
    site = "伊顿庄园A15"
    point = "202609212815"
    db.execute(conn, "UPDATE ai_inspection_point SET plot=%s,sub_plot=%s,auto_no=%s WHERE record_id='recP1'",
               (site, site, point))
    db.execute(conn, "UPDATE ai_inspection_machine SET plot=%s,sub_plot=%s,cur_version='3.0.15',last_heartbeat_at=%s WHERE machine_id='gyh-01'",
               (site, site, now.now()))
    assert client.post(f"{API}/admin/preview/{point}", headers=ADMIN).status_code == 200
    assert client.get(f"{API}/preview/jobs", headers=machine).json()["jobs"][0]["point"] == point


def test_hevc_is_converted_before_playback(tmp_path, monkeypatch):
    from app import preview_relay

    relay = PreviewRelay(tmp_path)
    point = "202609212815"
    session = relay.select(point, "terminal")["id"]
    relay.upload(point, session, "init", b"hvcC", "terminal")
    assert relay.select(point, "terminal")["ready"] is False
    def convert(init, fragment):
        assert (init, fragment) == (b"hvcC", b"raw")
        return b"avcC", b"h264"
    monkeypatch.setattr(preview_relay, "transcode_hevc", convert)
    relay.upload(point, session, "0", b"raw", "terminal")
    state = relay.select(point, "terminal")
    assert state["ready"] and state["transcoded"] and state["parts"] == ["0"]
    assert relay.read(point, session, "init") == b"avcC"
    assert relay.read(point, session, "0") == b"h264"

def test_preview_concurrency_limits_and_reuse(tmp_path):
    relay = PreviewRelay(tmp_path)
    first = relay.select("rec1", "site-1")
    assert relay.select("rec1", "site-1")["id"] == first["id"]
    with pytest.raises(HTTPException) as busy_terminal:
        relay.select("rec2", "site-1")
    assert busy_terminal.value.status_code == 429
    relay.select("rec2", "site-2")
    relay.select("rec3", "site-3")
    with pytest.raises(HTTPException) as busy_hub:
        relay.select("rec4", "site-4")
    assert busy_hub.value.status_code == 429
