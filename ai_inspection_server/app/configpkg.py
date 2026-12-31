"""按地块打配置包。现场每 60 秒带着本地版本号来问一次，没变就不返回内容。

版本号 = 地块配置代数 + 内容指纹。同步进程改了数据、事件被中台关闭，都会把代数加一。
"""
from __future__ import annotations

import datetime as dt
import json
import threading
from typing import Dict, Optional, Tuple

from . import cells, clock, db, inspection_tags, rule_prompts
from .config_source import database_owned
from .runtime import Ctx, kv_get
from . import model_thinking

RECORD_TYPE_SCREENSHOT = "截图"
RULE_INACTIVE = "无效"

_cache: Dict[Tuple[str, str], Tuple[int, str, dict]] = {}
_lock = threading.Lock()


def site_row(conn, plot: str, sub_plot: str) -> Optional[dict]:
    return db.one(conn, "SELECT * FROM ai_inspection_site WHERE plot=%s AND sub_plot=%s", (plot, sub_plot))


def ensure_site(conn, plot: str, sub_plot: str) -> dict:
    from .cutover_sync import DEFAULT_SITE_CHANNEL, inherited_tw_owner_id, sync_dash_cutover
    row = site_row(conn, plot, sub_plot)
    if row is None:
        now = clock.now()
        inserted = bool(db.insert(conn, "ai_inspection_site", {
            "plot": plot, "sub_plot": sub_plot, "channel": DEFAULT_SITE_CHANNEL,
            "tw_owner_id": inherited_tw_owner_id(conn, plot),
            "created_at": now, "updated_at": now}, ignore=True))
        if inserted:
            sync_dash_cutover(conn, plot, sub_plot)
        row = site_row(conn, plot, sub_plot)
    return row


def _config_row(conn, ctx: Ctx, key: str, plot: str, sub_plot: Optional[str]) -> Optional[dict]:
    if sub_plot is None:
        row = db.one(conn, "SELECT record_id, fields_enc FROM ai_inspection_config_row WHERE table_key=%s "
                           "AND plot=%s AND is_deleted=0 ORDER BY id LIMIT 1", (key, plot))
    else:
        row = db.one(conn, "SELECT record_id, fields_enc FROM ai_inspection_config_row WHERE table_key=%s "
                           "AND plot=%s AND sub_plot=%s AND is_deleted=0 ORDER BY id LIMIT 1",
                     (key, plot, sub_plot))
    if row is None:
        return None
    return {"record_id": row["record_id"], "fields": ctx.vault.open(row["fields_enc"])}


def roster_fields(conn, ctx: Ctx, plot: str) -> dict:
    row = _config_row(conn, ctx, "roster", plot, None)
    return row["fields"] if row else {}


def inspection_model(conn, ctx: Ctx, plot: str, sub: str) -> Optional[dict]:
    """安装和配置下发共用模型库的直连判定，不能只凭厂商名称免 Key。"""
    model = _config_row(conn, ctx, "models", plot, sub)
    if model:
        catalog = json.loads(kv_get(conn, model_thinking.KEY) or "{}")
        model["inspection_options"] = model_thinking.resolve(model["fields"], catalog)
        if model_thinking.direct(model["fields"], catalog):
            model["direct_ollama"] = True
            model["fields"].pop("API KEY", None)
            model["fields"]["接口地址"] = (model_thinking.VLLM_BASE if model["inspection_options"].get("vllm")
                                         else model_thinking.LOCAL_BASE)
    return model


def model_ready(model: Optional[dict], *, installing: bool = False) -> bool:
    fields = (model or {}).get("fields") or {}
    provider = cells.field(fields, "厂商")
    if not provider or not cells.field(fields, "模型版本") or cells.field(fields, "状态") not in ("", "有效"):
        return False
    address = cells.field(fields, "接口地址")
    if model.get("direct_ollama") is True:
        vllm = model.get("inspection_options", {}).get("vllm") is True
        expected = model_thinking.VLLM_BASE if vllm else model_thinking.LOCAL_BASE
        return provider.lower() == "本地qwen" and address == expected
    # 兼容旧版接入，远端 HTTPS 地址仍在终端自检时校验。
    return bool(cells.field(fields, "API KEY")) and (installing or address.startswith("https://"))


def build(conn, ctx: Ctx, site: dict) -> Tuple[str, dict]:
    plot, sub = site["plot"], site["sub_plot"]
    points, codes = [], set()
    for r in db.query(conn, "SELECT record_id, name, auto_no, rule_code, rule_codes_json, scene, record_type, fields_enc, status "
                            "FROM ai_inspection_point "
                            "WHERE plot=%s AND sub_plot=%s AND is_deleted=0 ORDER BY id", (plot, sub)):
        if r["record_type"] and r["record_type"] != RECORD_TYPE_SCREENSHOT:
            continue
        fields = ctx.vault.open(r["fields_enc"])
        # search 接口里公式、查找引用是 {"type":..,"value":[..]} 的形态，和现场以前读到的不一样。
        # 常用的几项在这里抹平成字符串，现场不必关心飞书的单元格长什么样。
        assigned = inspection_tags.effective_codes(r)
        points.append({"rule_codes": assigned, "record_id": r["record_id"], "name": r["name"], "auto_no": r["auto_no"],
                       "rule_code": r["rule_code"], "scene": r["scene"], "link": cells.field(fields, "link"),
                       "fields": fields, "status": r["status"]})
        codes.update(assigned)
    rules = {}
    if codes:
        for r in db.query(conn, "SELECT record_id, rule_code, scene, tag, fs_status, fields_json FROM ai_inspection_rule "
                                "WHERE is_deleted=0 AND rule_code IN (%s) ORDER BY id" % db.placeholders(len(codes)),
                          sorted(codes)):
            if r["fs_status"] == RULE_INACTIVE or r["rule_code"] in rules:
                continue
            fields = rule_prompts.prepare_rule_fields_for_client(json.loads(r["fields_json"]))
            if not fields.get(rule_prompts.FIELD_CRITERIA):
                fields[rule_prompts.FIELD_CRITERIA] = rule_prompts.extract_rule_parts(fields)[0]
            rules[r["rule_code"]] = {"record_id": r["record_id"], "fields": fields,
                                     "tag": r["tag"] or r["scene"] or r["rule_code"]}
    for point in points:
        active = [code for code in point["rule_codes"] if code in rules]
        point["rule_codes"] = active
        point["rule_code"] = active[0] if active else ""
        point["fields"]["巡检规则"] = point["rule_code"]
    model = inspection_model(conn, ctx, plot, sub)
    push_group = cells.ids(json.loads(site["push_group_json"])) if site["push_group_json"] else []
    if model and ("推送群" in model["fields"] or push_group):
        model["fields"]["推送群"] = push_group
    release = None if database_owned("releases") else _config_row(conn, ctx, "releases", plot, sub)
    since = clock.now() - dt.timedelta(days=ctx.cfg.api.closed_event_days)
    closed = [{"event_id": r["event_id"], "reason": r["close_reason"], "closed_at": clock.to_ms(r["closed_at"])}
              for r in db.query(conn, "SELECT event_id, close_reason, closed_at FROM ai_inspection_event "
                                      "WHERE plot=%s AND sub_plot=%s AND status='closed' AND closed_at>=%s "
                                      "AND close_reason<>'ai_recovered' ORDER BY closed_at", (plot, sub, since))]
    content = {
        "plot": plot, "sub_plot": sub, "channel": site["channel"], "enabled": bool(site["is_enabled"]),
        "points": [{k: v for k, v in p.items() if k != "status"} for p in points],
        "rules": rules, "model": model, "release": release,
        "roster": roster_fields(conn, ctx, plot),
        "push_group": push_group,
    }
    version = "%d-%s" % (site["config_gen"], ctx.vault.digest(content)[:10])
    package = dict(content, points=points, closed_events=closed, version=version)
    return version, package


def get(conn, ctx: Ctx, plot: str, sub_plot: str) -> Tuple[str, dict]:
    """取本地块配置包，按配置代数缓存。"""
    site = ensure_site(conn, plot, sub_plot)
    key = (plot, sub_plot)
    with _lock:
        hit = _cache.get(key)
    if hit and hit[0] == site["config_gen"]:
        return hit[1], hit[2]
    version, package = build(conn, ctx, site)
    with _lock:
        _cache[key] = (site["config_gen"], version, package)
    return version, package


def clear_cache() -> None:
    with _lock:
        _cache.clear()
