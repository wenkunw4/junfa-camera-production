import hashlib
import json

import pytest

from app import configpkg, db, model_thinking, runtime
from conftest import API, PLOT_A


@pytest.mark.parametrize("vllm,stored_key", [(True, ""), (False, ""), (True, "legacy")])
def test_direct_qwen_install_and_relay_ready(client, synced, conn, ctx, monkeypatch, tmp_path, vllm, stored_key):
    monkeypatch.setenv("AI_INSPECTION_INSTALLER_SHA256", hashlib.sha256(b"fixture").hexdigest())
    monkeypatch.setenv("AI_INSPECTION_CONFIG_SOURCE", "database")
    monkeypatch.setenv("JUNFA_FLEET_KEY", "test-fleet")
    monkeypatch.setenv("JUNFA_FLEET_ROOT", str(tmp_path))
    (tmp_path / "ready").touch()
    item = dict(provider="本地qwen", model="qwen3.5:9b", base="https://example.org/v1",
                direct=True, vllm=vllm)
    runtime.kv_set(conn, model_thinking.KEY, json.dumps({"q": item}))
    fields = {"厂商": item["provider"], "模型版本": item["model"], "接口地址": item["base"],
              "状态": "有效", model_thinking.LINK: "q"}
    headers = {"Authorization": "Bearer fixture"}

    def claim(data):
        db.update(conn, "ai_inspection_config_row", {"fields_enc": ctx.vault.seal(data)},
                  "record_id=%s", ("recModelA",))
        return client.post(API + "/installer/claim", headers=headers, json={"plot": PLOT_A})

    for changes in ({"状态": "停用"}, {"接口地址": "https://other.example/v1"},
                    {"模型版本": "other"}, {model_thinking.LINK: ""}, {"厂商": "zhipu"}):
        assert claim(dict(fields, **changes)).status_code == 409
    if stored_key:
        fields["API KEY"] = stored_key
    result = claim(fields)
    assert result.status_code == 200, result.text
    enrolled = client.post(API + "/enroll", json={"plot": PLOT_A, "version": "3.0.20",
                                                "code": result.json()["code"]})
    assert enrolled.status_code == 200, enrolled.text
    auth = {"Authorization": "Bearer " + enrolled.json()["token"]}
    assert client.get(API + "/frames/ready", headers=auth).json() == {"ready": True, "model_ready": True}
    model = configpkg.get(conn, ctx, PLOT_A, "")[1]["model"]
    assert model["direct_ollama"] and "API KEY" not in model["fields"]
    assert model["fields"]["接口地址"] == (model_thinking.VLLM_BASE if vllm else model_thinking.LOCAL_BASE)
    assert "model" not in client.get(API + "/config?relay=1", headers=auth).json()["config"]


def test_keyless_exemption_requires_trusted_local_qwen():
    fields = {"厂商": "本地Qwen", "模型版本": "qwen3.5:9b", "接口地址": model_thinking.LOCAL_BASE}
    for installing in (True, False):
        assert not configpkg.model_ready(None, installing=installing)
        assert not configpkg.model_ready({"fields": fields}, installing=installing)
        for changes in ({"接口地址": "https://example.org"}, {"厂商": "zhipu"}, {"状态": "停用"}, {"模型版本": ""}):
            model = {"direct_ollama": True, "fields": dict(fields, **changes)}
            assert not configpkg.model_ready(model, installing=installing)
    remote = {"fields": dict(fields, 接口地址="https://example.org")}
    assert not configpkg.model_ready(remote)
    remote["fields"]["API KEY"] = "fixture"
    assert configpkg.model_ready(remote)
    remote["fields"]["接口地址"] = "http://example.org"
    assert not configpkg.model_ready(remote)
