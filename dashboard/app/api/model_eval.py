"""Manual, single-image replay. Never enter the event or dispatch pipeline."""
import base64
import hashlib
import json
import re
from threading import Lock

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field

from .. import db
from . import model_library as library

router = APIRouter(prefix="/models/catalog/eval")
_slot = Lock()


class Trial(library.Probe):
    event_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    codes: list[str] = Field(min_length=1, max_length=12)
    signature: str = ""


def _samples(conn, event_id="", plot="", feedback="", tag=""):
    from ai_inspection_server.app import digital_scope
    scope = digital_scope.plots(conn)
    clauses, params = ["i.kind='first'", "i.state='ready'"], []
    if scope is not None:
        if not scope:
            return []
        clauses.append("e.plot IN (" + ",".join(["%s"] * len(scope)) + ")")
        params.extend(scope)
    if event_id:
        clauses.append("e.event_id=%s")
        params.append(event_id)
    if plot:
        clauses.append("e.plot=%s")
        params.append(plot)
    if tag:
        clauses.append("(e.rule_code=%s OR INSTR(e.matched_rule_codes_json,%s)>0)")
        params.extend([tag, json.dumps(tag, ensure_ascii=False)])
    if feedback == "false":
        clauses.append("(o.handling_status=2 OR e.is_misjudge=1)")
    elif feedback == "done":
        clauses.append("o.handling_status=1 AND COALESCE(e.is_misjudge,0)=0")
    return db.query(conn, "SELECT e.event_id,e.plot,e.sub_plot,e.point_name,e.first_alarm_at,"
                    "e.scene,e.is_misjudge,o.handling_status FROM ai_inspection_event e "
                    "JOIN ai_inspection_event_image i ON i.event_id=e.event_id "
                    "LEFT JOIN ai_inspection_order o ON o.event_id=e.event_id WHERE "
                    + " AND ".join(clauses) + " ORDER BY e.id DESC LIMIT 30", tuple(params))


@router.get("/samples")
def samples(request: Request, plot: str = "", feedback: str = "", tag: str = ""):
    with db.session(request.app.state.cfg.db, autocommit=True) as conn:
        return _samples(conn, plot=plot, feedback=feedback, tag=tag)


@router.get("/image/{event_id}")
def image(request: Request, event_id: str):
    from .management import hub_jpeg
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", event_id):
        raise HTTPException(422, "事件编号无效")
    with db.session(request.app.state.cfg.db, autocommit=True) as conn:
        if not _samples(conn, event_id=event_id):
            raise HTTPException(404, "样本不可用")
    return hub_jpeg(request, f"events/{event_id}/images/first", {"marked": 0})


def _prompt(conn, codes):
    from ai_inspection_server.app import rule_prompts
    try:
        from ai_inspection_server.ai_inspection.src.scene_format import scene_prompt, CATEGORY_HINT
    except ModuleNotFoundError:
        from ai_inspection.src.scene_format import scene_prompt, CATEGORY_HINT
    rows = db.query(conn, "SELECT rule_code,scene,tag,fields_json FROM ai_inspection_rule "
                    "WHERE is_deleted=0 AND COALESCE(fs_status,'')<>'无效' AND rule_code IN ("
                    + ",".join(["%s"] * len(codes)) + ")", tuple(codes))
    rules = {}
    for row in rows:
        fields = rule_prompts.prepare_rule_fields_for_client(json.loads(row["fields_json"]))
        if not fields.get(rule_prompts.FIELD_CRITERIA):
            fields[rule_prompts.FIELD_CRITERIA] = rule_prompts.extract_rule_parts(fields)[0]
        if not fields.get("Prompts"):
            raise HTTPException(422, "规则没有提示词")
        rules[row["rule_code"]] = dict(tag=row["tag"] or row["scene"] or row["rule_code"], fields=fields)
    if len(rules) != len(codes) or set(rules) != set(codes):
        raise HTTPException(422, "标签重复或已失效，请重新选择")
    if len(codes) > 1:
        return scene_prompt(codes, rules)
    r = rules[codes[0]]
    return f"当前巡检标签【{r['tag']}】\n" + r["fields"]["Prompts"] + CATEGORY_HINT


def _parse(answer, codes):
    obj = json.loads(answer)
    rows = [obj] if len(codes) == 1 else obj["scenes"]
    result = {}
    for row in rows:
        code = str(row.get("code", codes[0] if len(codes) == 1 else ""))
        status = row["status"]
        if code in result or code not in codes or status not in ("正常", "违规", "无法判断", "无相关图像"):
            raise ValueError()
        boxes = []
        for box in (row.get("bboxes") or [])[:32]:
            xy = box.get("box_2d")
            if (isinstance(xy, list) and len(xy) == 4 and
                    all(type(v) in (float, int) and 0 <= v <= 1000 for v in xy)
                    and xy[0] < xy[2] and xy[1] < xy[3]):
                boxes.append(xy)
        result[code] = dict(code=code, status=status, reason=str(row.get("reason") or "")[:400], boxes=boxes)
    if set(result) != set(codes):
        raise ValueError()
    return [result[c] for c in codes]


@router.post("/run")
def run(body: Trial, request: Request):
    from ai_inspection_server.app import model_thinking as mt
    library.writable(request)
    address = body.base.rstrip("/")
    if not _slot.acquire(blocking=False):
        raise HTTPException(429, "已有评测进行中，请稍后再试")
    try:
        with db.session(request.app.state.cfg.db, autocommit=True) as conn:
            item = library.catalog(conn).get(body.model_id)
            if not item or mt.identity(item) != (body.provider.strip().lower(), body.model, address):
                raise HTTPException(409, "请先存入模型库或刷新配置")
            prompt = _prompt(conn, body.codes)
        if not item.get("direct"):
            address = library.endpoint(address)
            library.require_allowed(address)
            secret = library.test_secret(body, request, address)
        raw = image(request, body.event_id).body
        signature = hashlib.sha256(raw + prompt.encode()).hexdigest()
        if body.signature and body.signature != signature:
            raise HTTPException(409, "样本或提示词已变化，请重新评测")
        encoded = base64.b64encode(raw).decode("ascii")
        if item.get("direct"):
            answer, ms = library.local_request(item, encoded, prompt)
        else:
            uri = "data:image/jpeg;base64," + encoded
            payload = {**mt.options(item), "model": body.model, "messages": [{"role": "user", "content": [
                {"type": "text", "text": prompt}, {"type": "image_url", "image_url": {"url": uri}}
            ]}], "response_format": {"type": "json_object"}}
            answer, ms = library.vision_request(address, secret, payload)
        try:
            return dict(signature=signature, ms=ms, scenes=_parse(answer, body.codes))
        except (ValueError, KeyError, TypeError, AttributeError):
            return dict(signature=signature, ms=ms, error="场景返回不完整或格式错误")
    finally:
        _slot.release()
