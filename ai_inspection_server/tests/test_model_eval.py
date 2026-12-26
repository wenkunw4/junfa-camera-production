import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Response
from app import db
from test_ai_audit import _post_event_with_image


def test_replay_uses_real_rules_and_scoped_sample(conn, client, machine, ctx, monkeypatch):
    from dashboard.app.api import model_eval as ev, management
    from ai_inspection_server.app import digital_scope

    eid = _post_event_with_image(client, machine)
    monkeypatch.setattr(ev.db, "session", lambda *a, **kw: nullcontext(conn))
    monkeypatch.setattr(ev.db, "query", db.query)
    monkeypatch.setattr(management, "hub_jpeg", lambda *a: Response(b"mock jpeg"))
    req = SimpleNamespace(app=SimpleNamespace(state=ctx), headers={"X-Admin-Intent": "maintain-config"})
    code = "20260624001"
    assert ev.samples(req, tag=code)[0]["event_id"] == eid
    assert ev.samples(req, tag="other") == []
    model = dict(provider="demo", model="4b", base="https://demo.example/v1")
    monkeypatch.setenv("DASH_MODEL_TEST_BASES", model["base"])
    monkeypatch.setattr(ev.library, "catalog", lambda c: {"m":model})

    def fake(address, secret, payload):
        assert "看垃圾桶" in str(payload)
        assert secret == "private"
        return json.dumps({"status":"正常"}), 35

    monkeypatch.setattr(ev.library, "vision_request", fake)
    trial = ev.Trial(**model, model_id="m", codes=[code], event_id=eid, secret="private")
    result = ev.run(trial, req)
    assert result["scenes"][0]["status"] == "正常"
    assert "private" not in str(result)
    trial.signature = "changed"
    with pytest.raises(HTTPException) as exc:
        ev.run(trial, req)
    assert exc.value.status_code == 409
    monkeypatch.setattr(digital_scope, "plots", lambda c: {"other"})
    assert ev.samples(req) == []
    with pytest.raises(HTTPException) as exc:
        ev.run(trial, req)
    assert exc.value.status_code == 404


def test_replay_rejects_partial_and_duplicate_codes():
    from dashboard.app.api.model_eval import _parse
    a = {"code":"a", "status":"正常"}
    b = {"code":"b", "status":"违规", "bboxes":[{"box_2d":[10,20,300,400]}]}
    for bad in [[a], [b,b], [a,b,b]]:
        with pytest.raises(ValueError):
            _parse(json.dumps({"scenes":bad}), ["a","b"])
    assert _parse(json.dumps({"scenes":[b,a]}), ["a","b"])[1]["boxes"] == [[10,20,300,400]]
