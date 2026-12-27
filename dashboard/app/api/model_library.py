"""Shared model definitions. Site credentials remain in encrypted config rows."""
import base64
import io
import json
import os
import re
import time
from urllib.parse import urlsplit
from typing import Literal
from uuid import uuid4

import requests
from PIL import Image
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .. import db
from .point_maintenance import _vault

router = APIRouter(prefix="/models/catalog")
KEY = "vision-model-library-v1"
LINK = "巡检模型ID"
IDENTITY = ("厂商", "模型版本", "接口地址")


def writable(request):
    if (getattr(request.app.state, "point_preview", False)
            or request.headers.get("X-Admin-Intent") != "maintain-config"
            or request.headers.get("Sec-Fetch-Site") == "cross-site"):
        raise HTTPException(403, "请从管理后台操作")


def catalog(conn, lock=False):
    row = db.one(conn, "SELECT v FROM ai_inspection_kv WHERE k=%s" + (" FOR UPDATE" if lock else ""), (KEY,))
    return json.loads(row["v"]) if row else {}


def endpoint(value):
    url = value.strip().rstrip("/")
    try:
        u = urlsplit(url)
        if (u.scheme == "https" and u.hostname and not u.username and not u.password
                and not u.query and not u.fragment and not re.search(r"[\s\\@?#]",url)
                and not url.endswith("/chat/completions") and u.port != 0):
            return url
    except ValueError:
        pass
    raise HTTPException(422, "请填写 HTTPS 接口根地址，不含凭据、参数或 /chat/completions")


class Definition(BaseModel):
    id: str = ""
    version: str = ""
    name: str = Field(min_length=1,max_length=64)
    provider: str = Field(min_length=1,max_length=64)
    model: str = Field(min_length=1,max_length=160)
    base: str = Field(min_length=1,max_length=400)
    thinking: Literal["default", "off", "on"] | None = None
    thinking_api: Literal["auto", "openai", "qwen", "thinking"] | None = None
    direct: bool = False
    vllm: bool | None = None
    remove: bool = False


def public(items):
    return [{"id":k, **v} for k,v in items.items()]


def inventory(conn, items):
    from ai_inspection_server.app import digital_scope
    from ai_inspection_server.app.cells import field
    entries = public(items)
    def identity(d):
        return (d["provider"].strip().lower(), d["model"].strip(), d["base"].strip().rstrip("/"))
    known = {identity(d) for d in entries}
    rows = db.query(conn, "SELECT plot,fields_enc FROM ai_inspection_config_row "
                          "WHERE table_key='models' AND is_deleted=0")
    vault = _vault()
    for row in digital_scope.filter_plots(rows, digital_scope.plots(conn)):
        fields = vault.open(row["fields_enc"])
        provider, model, address = (field(fields, k).strip() for k in IDENTITY)
        if not provider or not model or fields.get(LINK) in items:
            continue
        try:
            base = endpoint(address)
        except HTTPException:
            base = ""  # Never expose credentials embedded in legacy URLs.
        entry = dict(name=model, provider=provider, model=model, base=base)
        key = identity(entry)
        if key not in known:
            entries.append(entry)
            known.add(key)
    return entries


@router.get("")
def library(request: Request, include_existing: bool = False):
    with db.session(request.app.state.cfg.db,autocommit=True) as conn:
        items = catalog(conn)
        return inventory(conn, items) if include_existing else public(items)


@router.post("")
def maintain(body: Definition, request: Request):
    from ai_inspection_server.app import runtime, digital_scope, model_thinking as mt, sync
    writable(request)
    vault = _vault()
    value = dict(name=body.name.strip(), provider=body.provider.strip(), model=body.model.strip(),
                 base=mt.LOCAL_BASE if body.direct and body.base == mt.LOCAL_BASE else endpoint(body.base),
                 version=uuid4().hex)
    if not all(value.values()):
        raise HTTPException(422, "请填写完整模型信息")
    with db.session(request.app.state.cfg.db) as conn:
        items = catalog(conn, True)
        key = body.id or uuid4().hex
        old = items.get(key)
        if body.id and (not old or old["version"] != body.version):
            raise HTTPException(409,"模型已变更，请刷新")
        if not body.remove and any(v["name"]==value["name"] and k!=key for k,v in items.items()):
            raise HTTPException(409,"模型名称重复")
        previous = items.copy()
        if body.remove:
            items.pop(key,None)
        else:
            if body.direct:
                value["direct"] = True
                if body.vllm if body.vllm is not None else (old or {}).get("vllm"):
                    value["vllm"] = True
                if "cloud" in value["model"].lower():
                    raise HTTPException(422,"请使用本机已安装的模型")
                if not old:
                    value["base"] = mt.LOCAL_BASE
            auto = mt.automatic(value["model"], value["base"])
            value["thinking"] = body.thinking or (old or {}).get("thinking") or ("off" if auto else "default")
            value["thinking_api"] = body.thinking_api or (old or {}).get("thinking_api") or "auto"
            if value["thinking"] != "default" and not mt.options(value):
                raise HTTPException(422, "请指定支持的思考参数，或跟随模型默认")
            items[key] = value
        affected = set()
        allowed = digital_scope.plots(conn)
        rows = db.query(conn,"SELECT plot,sub_plot,fields_enc FROM ai_inspection_config_row "
                        "WHERE table_key='models' AND is_deleted=0 FOR UPDATE")
        for row in rows:
            fields = vault.open(row["fields_enc"])
            linked = old and fields.get(LINK) == key
            if linked and (body.remove or any(value[k] != old[k] for k in ("provider","model","base"))):
                raise HTTPException(409,"模型已被引用，无法删除或替换。请新增模型后在「模型与远程维护」切换。")
            changed = (mt.direct(fields, previous) != mt.direct(fields, items)
                       or mt.resolve(fields, previous) != mt.resolve(fields, items))
            if linked and old.get("direct") and not body.remove and not body.direct and not fields.get("API KEY"):
                raise HTTPException(409, "关联地块无 API Key，请新增转发模型后切换")
            if (linked or changed) and allowed is not None and row["plot"] not in allowed:
                raise HTTPException(409,"存在范围外关联地块")
            if changed:
                affected.add((row["plot"], row["sub_plot"]))
        encoded = json.dumps(items,ensure_ascii=False)
        if len(encoded.encode()) > 64000:
            raise HTTPException(422,"模型库已满")
        runtime.kv_set(conn,KEY,encoded)
        for plot, sub in sorted(affected):
            sync.bump_site(conn, plot, sub)
    return public(items)


def bind(fields, changes, items, previous):
    from ai_inspection_server.app.cells import text
    key = changes.get(LINK)
    if key:
        item = items.get(key)
        if not item or any(changes.get(k) != item[v] for k,v in zip(IDENTITY,("provider","model","base"))):
            raise HTTPException(409,"模型已变更，请刷新后重新选择")
        if item.get("direct"):
            if item["base"] != previous.rstrip("/"):
                fields.pop("API KEY", None)
            return
        if not text(fields.get("API KEY")):
            raise HTTPException(422,"请填写地块 API Key")
    elif LINK in changes or any(k in changes for k in IDENTITY):
        fields.pop(LINK,None)
    if "接口地址" in changes:
        address = endpoint(changes["接口地址"])
        fields["接口地址"] = address
        if address != previous.rstrip("/") and not changes.get("API KEY","").strip():
            raise HTTPException(422,"更换接口地址时请重新输入 API Key")


class Probe(BaseModel):
    provider: str = ""
    model_id: str = ""
    base: str = Field(max_length=400)
    model: str = Field(min_length=1,max_length=160)
    secret: str = Field(default="",max_length=1024)
    key: str = ""


@router.post("/probe")
def probe(body: Probe, request: Request):
    writable(request)
    if body.model_id:
        with db.session(request.app.state.cfg.db, autocommit=True) as conn:
            item = catalog(conn).get(body.model_id)
        if not item or (body.model, body.base) != (item["model"], item["base"]):
            raise HTTPException(409,"模型已变更，请刷新")
        if item.get("direct"):
            return run_probe(body, request, None, item)
    address = endpoint(body.base)
    require_allowed(address)
    return run_probe(body, request, address)


def require_allowed(address):
    allowed = os.getenv("DASH_MODEL_TEST_BASES","https://open.bigmodel.cn/api/paas/v4")
    if address not in {v.strip().rstrip("/") for v in allowed.split(",")}:
        raise HTTPException(422,"测试地址未授权，请将完整 HTTPS 根地址加入后台 DASH_MODEL_TEST_BASES，多个地址用逗号分隔")



def local_request(item, encoded, prompt, structured=True):
    from ai_inspection_server.app import model_thinking
    try:
        from ai_inspection_server.ai_inspection.src.ollama_chat import analyze
    except ModuleNotFoundError:
        from ai_inspection.src.ollama_chat import analyze
    start = time.monotonic()
    try:
        answer = analyze(item["model"], encoded, prompt, 45, model_thinking.options(item), structured=structured)
    except (TimeoutError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from None
    return answer, round((time.monotonic()-start)*1000)


def run_probe(body, request, address, local=None):
    image = io.BytesIO()
    Image.new("RGB",(256,256),(0,0,255)).save(image,"PNG")
    encoded = base64.b64encode(image.getvalue()).decode("ascii")
    if local:
        answer, ms = local_request(local, encoded, "图中主要颜色是什么？仅回答中文颜色名称。", False)
        return probe_result(answer, ms)
    secret = test_secret(body, request, address)
    uri = "data:image/png;base64,"+encoded
    from ai_inspection_server.app import model_thinking
    with db.session(request.app.state.cfg.db, autocommit=True) as conn:
        opts = model_thinking.resolve_item(dict(provider=body.provider, model=body.model, base=address),
                                           catalog(conn), body.model_id)
    payload = {**opts, "model":body.model,"messages":[{"role":"user","content":[
        {"type":"image_url","image_url":{"url":uri}},
        {"type":"text","text":"图中主要颜色是什么？仅回答中文颜色名称。"}]}],"max_tokens":256}
    answer, ms = vision_request(address, secret, payload)
    return probe_result(answer, ms)


def probe_result(answer, ms):
    return {"found":answer.strip().strip("。.!！").lower() in ("蓝","蓝色","blue","纯蓝色"),
            "ms":ms}


def vision_request(address, secret, payload):
    start = time.monotonic()
    try:
        with requests.post(address+"/chat/completions",json=payload,
                           headers={"Authorization":"Bearer "+secret},
                           allow_redirects=False, timeout=(5,45),stream=True) as response:
            raw=bytearray()
            for chunk in response.iter_content(8192):
                raw.extend(chunk)
                if len(raw)>1048576:
                    raise HTTPException(502,"响应超过 1 MB")
            if response.status_code != 200:
                reason={401:"鉴权失败",403:"未获授权",404:"请核对接口地址或模型名称",
                        429:"请求受限"}.get(response.status_code,"请检查接口和视觉能力")
                if response.status_code==429:
                    code=str(json.loads(raw)["error"]["code"])
                    reason={"1302":"账户速率限制（1302）","1305":"模型访问量过大（1305）"}.get(code,reason)
                raise HTTPException(422,f"HTTP {response.status_code} · {reason}")
            answer=json.loads(raw)["choices"][0]["message"]["content"]
            if not isinstance(answer,str) or not answer.strip():
                raise ValueError()
    except (requests.RequestException,ValueError,KeyError,IndexError,TypeError,AttributeError,OSError):
        raise HTTPException(422,"无法取得视觉结果，请检查网络、证书和接口格式") from None
    return answer, round((time.monotonic()-start)*1000)


def test_secret(body, request, address):
    from ai_inspection_server.app import digital_scope
    from ai_inspection_server.app.cells import field
    secret = body.secret.strip()
    if not secret and body.key:
        with db.session(request.app.state.cfg.db,autocommit=True) as conn:
            row = db.one(conn,"SELECT plot,fields_enc FROM ai_inspection_config_row WHERE table_key='models' "
                         "AND record_id=%s AND is_deleted=0",(body.key,))
            scope = digital_scope.plots(conn)
            if row and (scope is None or row["plot"] in scope):
                fields = _vault().open(row["fields_enc"])
                if field(fields,"接口地址").rstrip("/") == address:
                    secret = field(fields,"API KEY").strip()
    if not secret or re.search(r"[\s,，;；]",secret) or not secret.isascii():
        raise HTTPException(422,"请填写一个用于测试的 API Key")
    return secret
