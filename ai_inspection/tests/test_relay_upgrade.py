import hashlib
import io
import json
import zipfile
from types import SimpleNamespace
import main
from src.hub_runtime import HubRuntime
from src.hub_store import HubStore


def test_next_upgrade_and_receipt(monkeypatch,tmp_path):
    stream=io.BytesIO()
    with zipfile.ZipFile(stream,"w") as z:
        for name in ("VERSION","src/__init__.py","main.py","deploy/apply_update.py"):
            z.writestr(name,"3.0.20")
    payload=stream.getvalue()
    cfg=SimpleNamespace(site_name="site",sub_plot="sub")
    sent=[]
    client=SimpleNamespace(heartbeat=lambda body:sent.append(body))
    runtime=HubRuntime(cfg,HubStore(str(tmp_path/"data")),client)
    runtime.relay_mode=True
    runtime.package={"release":{"record_id":"task","fields":{"是否升级":"是","目标版本":"3.0.20",
        "安装包URL":"https://example.org/package.zip","SHA256":hashlib.sha256(payload).hexdigest()}}}
    fake=SimpleNamespace(_cfg=cfg,_hub=runtime,relay_mode=True)
    monkeypatch.setattr(main,"_install_dir",lambda:tmp_path)
    monkeypatch.setattr(main,"_upgrade_last_check",0)
    monkeypatch.setattr(main,"_updater_spawned_at",0)
    monkeypatch.setattr(main.urllib.request,"urlopen",lambda *a,**kw:io.BytesIO(payload))
    launched=[]
    monkeypatch.setattr(main,"_spawn_updater",lambda p,d,v:launched.append((p.is_file(),d,v)) or True)
    assert main._maybe_self_upgrade(fake)
    assert launched==[(True,tmp_path,"3.0.20")]
    work=tmp_path/"updates"/"3.0.20"
    assert json.loads((work/"pending.json").read_text())["record_id"]=="task"
    result=work/"result.json"
    result.write_text(json.dumps(dict(record_id="task",ok=True,version="3.0.20")))
    main._report_pending_upgrade(SimpleNamespace(hub=runtime))
    assert sent[-1]["stats"]["fleet_relay"] and sent[-1]["upgrade"]["record_id"]=="task"
    assert not result.exists()
    runtime.store.close()
