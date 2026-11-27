"""Read-only inventory of feedback entry points in deployed Feishu bases.

Only GET and the two explicitly read-only POST endpoints are permitted.
No workflow, form, record, sharing setting, or message is modified.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import Counter
from datetime import datetime
from zoneinfo import ZoneInfo
import json
from pathlib import Path
import threading
import time

import requests
import feishu as F

MAIN = "U7BCbPxHeaA9ZLsnXU9cPVSanag"
MODELS = "tblsq0qKGr9gh2Iu"
RELEASES = "tblLoH8sXqiQCRsY"
TEMPLATE = "Bxdgbi0RTau5mBsb09qcaufcncE"
MODEL_NAMES = ["标准地块", "子地块", "状态", "业务表token", "业务表id"]
RELEASE_NAMES = ["标准地块", "子地块", "当前版本", "上报时间"]
FEEDBACK_TABLES = {"工单反馈表", "AI误判反馈表"}
LOCK = threading.Lock()
NEXT_CALL = 0.0
HEADERS = {}


def api(method, path, body=None, params=None):
    global NEXT_CALL
    assert method == "GET" or (method == "POST" and
        (path.endswith("/records/search") or path.endswith("/workflows/list"))), (method, path)
    for attempt in range(4):
        with LOCK:
            delay = max(0, NEXT_CALL - time.monotonic())
            if delay:
                time.sleep(delay)
            NEXT_CALL = time.monotonic() + 0.15
        try:
            response = requests.request(method, F.BASE + path, headers=HEADERS,
                                        json=body, params=params, timeout=25)
            value = response.json()
            if response.ok and value.get("code") == 0:
                return value.get("data") or {}
            if value.get("code") not in F.RETRYABLE | {800004135} or attempt == 3:
                raise RuntimeError(f"{method} {path}: {value.get('code')} {value.get('msg')}")
        except requests.RequestException:
            if attempt == 3:
                raise RuntimeError(f"{method} {path}: network request failed") from None
        time.sleep(1 + attempt * 2)
    raise RuntimeError(f"{method} {path}: retries exhausted")


def paged(method, path, item_key="items", body=None, params=None):
    result, token = [], None
    while True:
        query = dict(params or {})
        payload = dict(body or {}) if body is not None else None
        if token:
            if path.endswith("/workflows/list"):
                payload["page_token"] = token
            else:
                query["page_token"] = token
        data = api(method, path, payload, query)
        result.extend(data.get(item_key, []))
        if not data.get("has_more"):
            return result
        next_token = data.get("page_token")
        assert next_token and next_token != token, (path, "invalid pagination")
        token = next_token


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def fields(base, table):
    return paged("GET", f"/bitable/v1/apps/{base}/tables/{table}/fields",
                 params={"page_size": 100})


def selected_records(table, names):
    actual = {f["field_name"] for f in fields(MAIN, table)}
    assert set(names) <= actual, (table, set(names) - actual)
    return paged("POST", f"/bitable/v1/apps/{MAIN}/tables/{table}/records/search",
                 body={"field_names": names}, params={"page_size": 500})


def key(row):
    f = row["fields"]
    std = F.txt(f.get("标准地块"))
    return std, F.txt(f.get("子地块")) or std


def enabled(flow):
    return str(flow.get("status", "")).lower() in {"enable", "enabled"}


def walk(value, path="$", feedback_ids=()):
    found = []
    if isinstance(value, dict):
        for name, child in value.items():
            loc = f"{path}.{name}"
            if name in {"btn_list", "buttons", "actions"} and isinstance(child, list):
                for index, button in enumerate(child):
                    encoded = json.dumps(button, ensure_ascii=False)
                    found.append({"path": f"{loc}[{index}]", "button": button,
                                  "feedback": "反馈" in encoded or any(t in encoded for t in feedback_ids)})
            found.extend(walk(child, loc, feedback_ids))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            found.extend(walk(child, f"{path}[{index}]", feedback_ids))
    return found


def scan_base(entry, out):
    base = entry["base"]
    result = {**entry, "scanned_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),
              "errors": [], "forms": [], "workflows": [], "field_references": []}
    tables = paged("GET", f"/bitable/v1/apps/{base}/tables", params={"page_size": 100})
    result["tables"] = tables
    feedback_ids = [t["table_id"] for t in tables if t["name"] in FEEDBACK_TABLES]
    for table in tables:
        if table["name"] not in FEEDBACK_TABLES | {"巡检记录", "工单"}:
            continue
        fs = fields(base, table["table_id"])
        save(out / base / f"fields_{table['table_id']}.json", fs)
        for field in fs:
            if "反馈" in field["field_name"] or "误判" in field["field_name"]:
                result["field_references"].append({"table": table["name"], **field})
        if table["name"] in FEEDBACK_TABLES:
            views = paged("GET", f"/bitable/v1/apps/{base}/tables/{table['table_id']}/views",
                          params={"page_size": 100})
            for view in views:
                if view.get("view_type") != "form":
                    continue
                try:
                    form = api("GET", f"/bitable/v1/apps/{base}/tables/{table['table_id']}/forms/{view['view_id']}")
                    result["forms"].append({"table": table["name"], "table_id": table["table_id"],
                                            "view": view, "form": form.get("form", form)})
                except Exception as ex:
                    result["errors"].append(str(ex))
    native = paged("POST", f"/base/v3/bases/{base}/workflows/list", body={"page_size": 100})
    legacy = paged("GET", f"/bitable/v1/apps/{base}/workflows", item_key="workflows",
                   params={"page_size": 100})
    result["legacy_workflows"] = legacy
    native_ids = set()
    for flow in native:
        wid = flow["workflow_id"]
        native_ids.add(wid)
        try:
            definition = api("GET", f"/base/v3/bases/{base}/workflows/{wid}")
            definition = definition.get("workflow", definition)
            save(out / base / f"workflow_{wid}.json", definition)
            buttons = walk(definition.get("steps", []), feedback_ids=feedback_ids)
            serialized = json.dumps(definition.get("steps", []), ensure_ascii=False)
            result["workflows"].append({"id": wid, "title": flow["title"], "status": flow["status"],
                "enabled": enabled(flow), "buttons": buttons,
                "references_feedback_table": any(t in serialized for t in [*feedback_ids, *FEEDBACK_TABLES]),
                "steps": [{"id": s.get("id"), "type": s.get("type"),
                           "data_keys": list((s.get("data") or {}).keys())}
                          for s in definition.get("steps", [])]})
        except Exception as ex:
            result["errors"].append(str(ex))
    result["legacy_only_enabled"] = [w for w in legacy if enabled(w) and w["workflow_id"] not in native_ids]
    if result["legacy_only_enabled"]:
        result["errors"].append("Enabled legacy-only workflows require separate definition inspection")
    result["enabled_feedback_buttons"] = sum(b["feedback"] for w in result["workflows"] if w["enabled"] for b in w["buttons"])
    result["disabled_feedback_buttons"] = sum(b["feedback"] for w in result["workflows"] if not w["enabled"] for b in w["buttons"])
    result["shared_forms"] = sum(bool(f["form"].get("shared")) for f in result["forms"])
    result["enabled_feedback_named_flows"] = [w["title"] for w in result["workflows"] if w["enabled"] and "反馈" in w["title"]]
    save(out / base / "audit.json", result)
    print(json.dumps({"base": base, "sites": entry["sites"], "enabled_buttons": result["enabled_feedback_buttons"],
        "disabled_buttons": result["disabled_feedback_buttons"], "shared_forms": result["shared_forms"],
        "feedback_flows": result["enabled_feedback_named_flows"], "errors": result["errors"]}, ensure_ascii=False), flush=True)
    return result


def main():
    global HEADERS
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    HEADERS = {"Authorization": "Bearer " + F.token(), "Content-Type": "application/json; charset=utf-8",
               "X-App-Id": F._creds()[0]}
    models = selected_records(MODELS, MODEL_NAMES)
    releases = selected_records(RELEASES, RELEASE_NAMES)
    latest = {}
    for row in releases:
        k = key(row)
        if not F.txt(row["fields"].get("上报时间")):
            continue
        if k not in latest or (row["fields"].get("上报时间") or 0) > (latest[k]["fields"].get("上报时间") or 0):
            latest[k] = row
    entries, excluded, missing_base = {}, [], []
    for model in models:
        k, f = key(model), model["fields"]
        base = F.txt(f.get("业务表token"))
        reason = "inactive" if F.txt(f.get("状态")) != "有效" else "never_reported" if k not in latest else "missing_base" if not base else ""
        if reason:
            item = {"site": k, "model_id": model["record_id"], "base": base, "reason": reason}
            excluded.append(item)
            if reason == "missing_base":
                missing_base.append(item)
            continue
        entry = entries.setdefault(base, {"base": base, "sites": [], "models": []})
        if list(k) not in entry["sites"]:
            entry["sites"].append(list(k))
        entry["models"].append({"model_record_id": model["record_id"], "record_table": F.txt(f.get("业务表id")),
                                "release": latest[k]})
    scope = {"at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(), "models": len(models),
             "reported_keys": len(latest), "bases": list(entries.values()), "excluded": excluded,
             "reported_without_active_model": [list(k) for k in latest if k not in {key(m) for m in models if F.txt(m['fields'].get('状态')) == '有效'}]}
    save(args.out / "scope.json", scope)
    print("SCOPE " + json.dumps({"bases": len(entries), "site_keys": sum(len(e["sites"]) for e in entries.values()),
                                 "models": len(models), "excluded": len(excluded), "missing_base": missing_base}, ensure_ascii=False), flush=True)
    results, errors = [], []
    work = list(entries.values()) + [{"base": TEMPLATE, "sites": [["模板", "模板"]], "models": [], "template": True}]
    with ThreadPoolExecutor(max_workers=3) as pool:
        pending = {pool.submit(scan_base, e, args.out): e for e in work}
        for future in as_completed(pending):
            e = pending[future]
            try:
                results.append(future.result())
            except Exception as ex:
                errors.append({"base": e["base"], "sites": e["sites"], "error": str(ex)})
                print("ERROR " + json.dumps(errors[-1], ensure_ascii=False), flush=True)
    production = [r for r in results if not r.get("template")]
    summary = {"at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(), "read_only": True,
               "target_bases": len(entries), "scanned_bases": len(production),
               "site_keys": sum(len(e["sites"]) for e in entries.values()),
               "enabled_feedback_buttons": sum(r["enabled_feedback_buttons"] for r in production),
               "disabled_feedback_buttons": sum(r["disabled_feedback_buttons"] for r in production),
               "shared_forms": sum(r["shared_forms"] for r in production),
               "enabled_feedback_named_flows": sum(len(r["enabled_feedback_named_flows"]) for r in production),
               "workflow_patterns": dict(Counter(w["title"] for r in production for w in r["workflows"] if w["enabled"])),
               "errors": errors,
               "definition_review_needed": [{"base": r["base"], "sites": r["sites"], "issues": r["errors"]}
                                            for r in results if r["errors"]],
               "bases": results}
    save(args.out / "summary.json", summary)
    print("DONE " + json.dumps({k: v for k, v in summary.items() if k not in {"bases", "workflow_patterns"}}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
