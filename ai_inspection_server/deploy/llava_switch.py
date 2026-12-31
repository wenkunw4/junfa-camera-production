"""Run with the production hub environment, only after local GPU smoke tests."""
import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

for line in Path("/opt/ai-inspection/env").read_text().splitlines():
    if "=" in line and not line.lstrip().startswith("#"):
        key, value = line.split("=", 1)
        os.environ[key.strip()] = value

from app import config, db, runtime, crypto, sync, clock, model_thinking as mt
from app.cells import field

cfg = config.load()
vault = crypto.Vault(cfg.api.data_key)
old = "qwen3.5:9b"
new = "LLaVA-OneVision-2.5-4B-Instruct"
audit_key = "runtime-config:audit"
with db.session(cfg.db) as c:
    items = {r["k"]:json.loads(r["v"]) for r in db.query(c,
        "SELECT k,v FROM ai_inspection_kv WHERE k IN (%s,%s) FOR UPDATE", (mt.KEY,audit_key))}
    catalog = items[mt.KEY]
    audit = items[audit_key]
    target = audit["_target"]
    assert target["model"] == old and target["direct"] and target["vllm"]
    original, = [m for m in catalog.values() if m["model"] == old and m.get("vllm")]
    assert not any(m["model"] == new for m in catalog.values())
    key = uuid4().hex
    item = dict(original, model=new, name="LLaVA OneVision 2.5 4B 本机直连", version=uuid4().hex, thinking="off")
    catalog[key] = item
    identity = [item[k] for k in ("provider","model","base")] + ["vllm-local"]
    target.update(name=item["name"], model=new, revision=uuid4().hex,
                  ref=hashlib.sha256(json.dumps(identity).encode()).hexdigest())
    sites = set()
    count = 0
    for r in db.query(c, "SELECT * FROM ai_inspection_config_row WHERE table_key='models' AND is_deleted=0 FOR UPDATE"):
        f = vault.open(r["fields_enc"])
        if field(f,"模型版本") != old:
            continue
        assert mt.direct(f,catalog)
        f[mt.LINK] = key
        f["模型版本"] = new
        assert mt.direct(f,catalog)
        changed = db.update(c,"ai_inspection_config_row",
            dict(fields_enc=vault.seal(f),content_hash=vault.digest(sync._stable("models",f)),
                 synced_at=clock.now()),"id=%s",(r["id"],))
        assert changed == 1
        sites.add((r["plot"],r["sub_plot"]))
        count += 1
    assert count == 28, count
    for k,v in items.items():
        runtime.kv_set(c,k,json.dumps(v,ensure_ascii=False))
    for site in sites:
        sync.bump_site(c,*site)
print("review and inspection switched",count,len(sites))
