import json
from contextlib import contextmanager
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db


def test_maintenance_forms_and_terminal_package(conn, ctx, monkeypatch):
    from dashboard.app.api import config_maintenance as config
    from dashboard.app.api.auth import CurrentUser, load_user
    from app import configpkg

    @contextmanager
    def session(_, autocommit=False):
        with db.transaction(conn):
            yield conn

    monkeypatch.setattr(config,"_vault",lambda:ctx.vault)
    monkeypatch.setattr(config.db,"session",session)
    monkeypatch.setattr(config.db,"query",db.query)
    monkeypatch.setattr(config.db,"one",lambda c,s,a=(): db.one(c,s.removesuffix(" FOR UPDATE"),a))
    monkeypatch.setattr(config.db,"scalar",db.scalar)
    app=FastAPI()
    app.state.cfg=ctx.cfg
    app.include_router(config.router)
    app.dependency_overrides[load_user]=lambda:CurrentUser(1,"admin","admin",True,[])
    client=TestClient(app)
    configs={
        "sites":{"标准地块":"A","子地块":"B","是否启用":"1","推送群":'[{"id":"oc_original"}]'},
        "rules":{"规则编码":"R","场景":"规则名称","摄像头位置分类":"环境类","Prompts":"检查地面"},
        "models":{"标准地块":"A","子地块":"B","厂商":"test","模型版本":"model","API KEY":"private-test-key"},
        "roster":{"标准地块":"A","项目总姓名":"测试"},
        "releases":{"标准地块":"A","子地块":"B","目标版本":"1.2.3","是否升级":"否"},
        "templates":{"摄像头厂家":"TEST","路径前缀":"/ch/","码流后缀":"01"}
    }
    for kind,changes in configs.items():
        url="/api/manage/config/"+kind
        version=client.get(url+"/form").json()["version"]
        headers={"X-Admin-Intent":"maintain-config"}
        resp=client.post(url,json=dict(version=version,changes=changes),headers=headers)
        assert resp.status_code==200,resp.text
        key=client.get(url).json()[0]["item_key"]
        detail=client.get(url+"/form",params={"key":key}).json()
        assert detail["fields"] and "private-test-key" not in str(detail)
        resp=client.post(url,json=dict(key=str(key),version="stale",changes={}),headers=headers)
        assert resp.status_code==409
    rules_url = "/api/manage/config/rules"
    [rule] = client.get(rules_url).json()
    assert rule["tag"] == "规则名称"
    key = rule["item_key"]
    version = client.get(rules_url+"/form", params={"key":key}).json()["version"]
    assert client.post(rules_url, headers=headers, json=dict(
        key=key, version=version, changes={"巡检标签":"卫生"})).status_code == 200
    new = {**configs["rules"], "规则编码":"R2", "巡检标签":" 卫生 "}
    duplicate = client.post(rules_url, headers=headers, json=dict(
        version=client.get(rules_url+"/form").json()["version"], changes=new))
    assert duplicate.status_code == 409
    blank = client.post(rules_url, headers=headers, json=dict(
        key=key, version=client.get(rules_url+"/form", params={"key":key}).json()["version"],
        changes={"业务判定标准":"  "}))
    assert blank.status_code == 422
    created = client.post(rules_url, headers=headers, json=dict(
        version=client.get(rules_url+"/form").json()["version"],
        changes={"规则编码":"R2","场景":"烟雾","摄像头位置分类":"环境类","业务判定标准":"检查烟雾"}))
    assert created.status_code == 200
    saved = json.loads(db.scalar(conn, "SELECT fields_json FROM ai_inspection_rule WHERE rule_code='R2'"))
    assert saved["业务判定标准"] == "检查烟雾"
    assert '"bboxes"' in saved["客户端输出要求"] and saved["客户端输出要求"] in saved["Prompts"]
    package=configpkg.get(conn,ctx,"A","B")[1]
    assert package["model"]["fields"]["API KEY"]=="private-test-key"
    assert package["release"]["fields"]["目标版本"]=="1.2.3"
    assert package["roster"]["项目总姓名"]=="测试"
    models = "/api/manage/config/models"
    [model] = client.get(models).json()
    assert model["push_group_status"] == "已配置 1 个群"
    result = client.get(models+"/form", params={"key": model["item_key"]}).json()
    push_group = next(field for field in result["fields"] if field["label"] == "推送群")
    assert push_group["value"] == "oc_original" and push_group["group_input"]

    def update_groups(value, version=result["version"]):
        return client.post(models, headers=headers, json={
            "key": model["item_key"], "version": version, "changes": {"推送群": value},
        })

    assert update_groups("ou_not_a_chat").status_code == 422
    assert update_groups("oc_first\noc_second\noc_first").status_code == 200
    assert update_groups("oc_stale").status_code == 409
    groups = [{"id": "oc_first"}, {"id": "oc_second"}]
    package = configpkg.get(conn, ctx, "A", "B")[1]
    assert package["push_group"] == package["model"]["fields"]["推送群"] == groups
    assert package["model"]["fields"]["API KEY"] == "private-test-key"
    [site] = client.get("/api/manage/config/sites").json()
    site_detail = client.get("/api/manage/config/sites/form", params={"key": site["item_key"]}).json()
    site_groups = next(field for field in site_detail["fields"] if field["label"] == "推送群")
    assert json.loads(site_groups["value"]) == groups
    version = client.get(models+"/form", params={"key": model["item_key"]}).json()["version"]
    assert update_groups("", version).status_code == 200
    assert configpkg.get(conn, ctx, "A", "B")[1]["push_group"] == []
    monkeypatch.setattr(config.library,"_vault",lambda:ctx.vault)
    library = models + "/catalog"
    inventory = client.get(library+"?include_existing=true")
    assert inventory.status_code == 200 and "private-test-key" not in inventory.text
    assert inventory.json()[0]["model"] == package["model"]["fields"]["模型版本"]
    assert client.get(library).json() == []
    definition = dict(name="本地",provider="custom",model="vision-1",base="https://vision.example.com/v1")
    assert client.post(library,json=definition).status_code==403
    [entry] = client.post(library,json=definition,headers=headers).json()
    def assign(**values):
        version = client.get(models+"/form",params={"key":model["item_key"]}).json()["version"]
        return client.post(models,headers=headers,json=dict(key=model["item_key"],version=version,changes=values))
    changes={"巡检模型ID":entry["id"],"厂商":"custom","模型版本":"vision-1","接口地址":definition["base"]}
    assert assign(**changes).status_code==422
    changes["API KEY"]="new-private-key"
    assert assign(**changes).status_code==200
    assert "new-private-key" not in client.get(library).text
    assert client.post(library,headers=headers,json=dict(entry,remove=True)).status_code==409
    assert client.post(library,headers=headers,json=dict(entry,model="vision-2")).status_code==409
    updated=configpkg.get(conn,ctx,"A","B")[1]["model"]["fields"]
    assert updated["模型版本"]=="vision-1" and updated["API KEY"]=="new-private-key"
    assert client.post(library+"/probe",headers=headers,json=dict(base=entry["base"],model="vision-1",key=model["item_key"])).status_code==422
    monkeypatch.setenv("DASH_MODEL_TEST_BASES",entry["base"])
    class MockVision:
        status_code = 200
        def __enter__(self): return self
        def __exit__(self,*_): pass
        def iter_content(self,size):
            yield '{"choices":[{"message":{"content":"蓝色"}}]}'.encode()
    def fake_post(address,**kwargs):
        assert address==entry["base"]+"/chat/completions"
        assert kwargs["headers"]["Authorization"]=="Bearer new-private-key"
        assert not kwargs["allow_redirects"]
        return MockVision()
    monkeypatch.setattr(config.library.requests,"post",fake_post)
    check=client.post(library+"/probe",headers=headers,json=dict(base=entry["base"],model="vision-1",key=model["item_key"]))
    assert check.json()["found"] and "new-private-key" not in check.text
    before = configpkg.get(conn,ctx,"A","B")[0]
    [entry] = client.post(library,headers=headers,json=dict(entry,thinking="off",thinking_api="qwen")).json()
    after, pkg = configpkg.get(conn,ctx,"A","B")
    assert before != after and pkg["model"]["inspection_options"] == {"enable_thinking": False}
    assert client.post(library,headers=headers,json=dict(entry,thinking="default")).status_code == 200
    assert configpkg.get(conn,ctx,"A","B")[1]["model"]["inspection_options"] == {}
    [current] = client.get(library).json()
    [direct] = client.post(library, headers=headers,json=dict(current,direct=True,thinking="off")).json()
    pkg = configpkg.get(conn,ctx,"A","B")[1]["model"]
    assert pkg["direct_ollama"] and pkg["inspection_options"] == {"think":False}
    assert "API KEY" not in pkg["fields"] and pkg["fields"]["接口地址"]=="http://127.0.0.1:11434"
    assert client.get(models).json()[0]["model_status"] == "本机直连"
    monkeypatch.setattr(config.library,"local_request",lambda *args: ("蓝色",32))
    probe = dict(model_id=direct["id"], model=direct["model"],base=direct["base"])
    assert client.post(library+"/probe",headers=headers,json=probe).json()["found"]
    assert client.post(library+"/probe",headers=headers,json=dict(probe,model="other")).status_code==409
    [direct] = client.post(library,headers=headers,json=dict(direct,vllm=True)).json()
    local_pkg = configpkg.get(conn,ctx,"A","B")[1]["model"]
    assert local_pkg["inspection_options"] == {"vllm":True, "think":False}
    assert local_pkg["fields"]["接口地址"] == "http://127.0.0.1:18139/v1"
    [current] = client.post(library,headers=headers,json=dict(direct,direct=False)).json()
    assert configpkg.get(conn,ctx,"A","B")[1]["model"]["fields"]["API KEY"]=="new-private-key"
    local = dict(name="本地4B", provider="本地qwen", model="qwen3.5:4b",
                 base="https://chat.wy-jf.com:3000/v1", thinking_api="auto")
    from ai_inspection_server.app.model_thinking import options
    for mode, expected in [("on", {"think": True}), ("off", {"think": False}), ("default", {})]:
        saved = client.post(library, headers=headers, json=dict(local, thinking=mode))
        assert saved.status_code == 200, saved.text
        local = next(m for m in client.get(library).json() if m["model"] == "qwen3.5:4b")
        assert local["thinking"] == mode and options(local) == expected
    assert client.post(library, headers=headers, json=dict(local, remove=True)).status_code == 200
    from app import clock, runtime
    from app import digital_scope as local_scope
    from ai_inspection_server.app import digital_scope

    # SQLite fixtures serialize writes; MySQL locks the project scope row.
    original_one = digital_scope.db.one
    if hasattr(conn, "raw"):
        monkeypatch.setattr(digital_scope.db, "one", lambda c,sql,args=(): original_one(c,sql.removesuffix(" FOR UPDATE"),args))
    runtime.kv_set(conn, local_scope.KEY, json.dumps(["A"]))
    now = clock.now()
    db.insert(conn, "ai_inspection_site", dict(plot="可重新纳入",sub_plot="已有子地块",created_at=now,updated_at=now))
    url = "/api/manage/config/sites"
    assert {r["plot"] for r in client.get(url).json()} == {"A"}
    for plot, sub in (("新建地块","新建子地块"), ("可重新纳入","已有子地块")):
        version = client.get(url+"/form").json()["version"]
        assert client.post(url, headers=headers, json=dict(
            version=version, changes={"标准地块":plot,"子地块":sub,"是否启用":"1"})).status_code == 200
    assert {r["plot"] for r in client.get(url).json()} == {"A","新建地块","可重新纳入"}
    assert db.scalar(conn, "SELECT channel FROM ai_inspection_site WHERE plot='A' AND sub_plot='B'") == "tianwen"
    assert db.scalar(conn, "SELECT channel FROM ai_inspection_site WHERE plot='新建地块' AND sub_plot='新建子地块'") == "tianwen"
    db.update(conn, "ai_inspection_site", {"tw_owner_id": "OWNER-A-UUID"}, "plot='A' AND sub_plot='B'")
    version = client.get(url+"/form").json()["version"]
    assert client.post(url, headers=headers, json=dict(
        version=version, changes={"标准地块": "A", "子地块": "C", "是否启用": "1"})).status_code == 200
    assert db.scalar(conn, "SELECT tw_owner_id FROM ai_inspection_site WHERE plot='A' AND sub_plot='C'") == "OWNER-A-UUID"
    app.dependency_overrides[load_user]=lambda:CurrentUser(2,"reader","overview",False,[],source="camera_feishu")
    assert client.get("/api/manage/config/models").status_code==403
