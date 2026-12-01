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
        "sites":{"标准地块":"A","子地块":"B","是否启用":"1"},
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
    package=configpkg.get(conn,ctx,"A","B")[1]
    assert package["model"]["fields"]["API KEY"]=="private-test-key"
    assert package["release"]["fields"]["目标版本"]=="1.2.3"
    assert package["roster"]["项目总姓名"]=="测试"
    app.dependency_overrides[load_user]=lambda:CurrentUser(2,"reader","overview",False,[],source="camera_feishu")
    assert client.get("/api/manage/config/models").status_code==403
