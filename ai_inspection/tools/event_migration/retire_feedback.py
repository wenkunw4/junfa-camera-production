"""Retire feedback entry points, preserving all non-feedback configuration.

Default is a local preview. --apply requires fresh binding checks and runs two
pilots before the remaining bases. No record or message mutation is permitted.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import copy
from datetime import datetime
import fcntl
import json
from pathlib import Path
import re
import threading
import time
from zoneinfo import ZoneInfo

import requests
import feishu as F
import scan_feedback_retirement as S

HERE = Path(__file__).resolve().parent
SCAN = HERE / "feedback_retirement_scan_20261115"
OUT = HERE / "feedback_retirement_apply_20261115"
LABELS = {"工单处理反馈", "AI误判反馈"}
FEEDBACK_FIELDS = {"是否属于AI误判", "AI误判说明"}
PILOTS = ["EsDVbCbfWaAklqsCl61crLBanrb", "RpelbyunOaKJaYsuPg7c9I0rnHf"]
HTTP_LOCK = threading.Lock()
SWITCH_LOCK = threading.Lock()
FILE_LOCK = threading.Lock()
NEXT_HTTP = 0.0
NEXT_SWITCH = 0.0
HEADERS = {}
ALLOWED = set()


def now():
    return datetime.now(ZoneInfo("Asia/Shanghai")).isoformat()


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def emit(event, **data):
    print(json.dumps({"at": now(), "event": event, **data}, ensure_ascii=False), flush=True)


def api(method, path, body=None, params=None):
    global NEXT_HTTP
    mutation = method not in {"GET", "POST"}
    if method == "POST":
        assert path.endswith(("/records/search", "/workflows/list")), path
    if mutation:
        native = re.fullmatch(r"/base/v3/bases/([^/]+)/workflows/([^/]+)(/disable)?", path)
        form = re.fullmatch(r"/bitable/v1/apps/([^/]+)/tables/[^/]+/forms/[^/]+", path)
        assert (native and native[1] in ALLOWED) or (form and form[1] in ALLOWED), path
        if native:
            assert (method == "PUT" and not native[3] and set(body) == {"title", "status", "steps"}) or (
                method == "PATCH" and native[3] == "/disable" and body == {}), (method, path)
        else:
            assert method == "PATCH" and body == {"shared": False}, (method, path, body)
    for attempt in range(4):
        with HTTP_LOCK:
            delay = max(0, NEXT_HTTP - time.monotonic())
            if delay:
                time.sleep(delay)
            NEXT_HTTP = time.monotonic() + 0.24
        try:
            response = requests.request(method, F.BASE + path, headers=HEADERS,
                                        json=body, params=params, timeout=30)
            result = response.json()
            if response.ok and result.get("code") == 0:
                return result.get("data") or {}
            code, message = result.get("code"), result.get("msg")
            if code not in F.RETRYABLE | {800004135} or attempt == 3:
                raise RuntimeError(f"{method} {path}: {code} {message}")
        except requests.RequestException:
            if mutation:
                # An uncertain write is reconciled by re-reading on resume.
                raise RuntimeError(f"{method} {path}: uncertain network outcome; re-read before retry") from None
            if attempt == 3:
                raise RuntimeError(f"{method} {path}: network request failed") from None
        time.sleep(1 + attempt * 2)
    raise RuntimeError(f"{method} {path}: retries exhausted")


def pages(method, path, item_key="items", body=None, params=None):
    items, token = [], None
    while True:
        query, payload = dict(params or {}), copy.deepcopy(body)
        if token:
            if path.endswith("/workflows/list"):
                payload["page_token"] = token
            else:
                query["page_token"] = token
        data = api(method, path, payload, query)
        items.extend(data.get(item_key, []))
        if not data.get("has_more"):
            return items
        next_token = data.get("page_token")
        assert next_token and next_token != token, path
        token = next_token


def native(base):
    return pages("POST", f"/base/v3/bases/{base}/workflows/list", body={"page_size": 100})


def definition(base, wid):
    data = api("GET", f"/base/v3/bases/{base}/workflows/{wid}")
    return data.get("workflow", data)


def canonical(flow):
    return {name: flow[name] for name in ("title", "status", "steps")}


def stripped(flow, *, keep_orphan_button_config=False):
    after = copy.deepcopy(canonical(flow))
    removed = 0
    for step in after["steps"]:
        data = step.get("data", {})
        if "btn_list" not in data:
            continue
        old = data["btn_list"]
        data["btn_list"] = [b for b in old if b.get("text") not in LABELS]
        removed += len(old) - len(data["btn_list"])
        if old and not data["btn_list"]:
            # The server omits btn_list after its last button is removed.
            del data["btn_list"]
            if not keep_orphan_button_config:
                # The API restores this default even if button_config is absent.
                # An old mutual_exclusion=True is invalid without buttons.
                data["button_config"] = {"mutual_exclusion": False,
                                         "not_repeat_click_mode": "AllUser"}
    found = S.walk(after["steps"])
    assert not any(b["feedback"] for b in found), (flow["title"], "unrecognized feedback control")
    return after, removed


def feedback_flow(flow):
    if "反馈" not in flow["title"]:
        return False
    steps = flow["steps"]
    assert steps and steps[0]["type"] == "AddRecordTrigger", flow["title"]
    assert steps[0]["data"]["table_name"] in S.FEEDBACK_TABLES, flow["title"]
    for step in steps[1:]:
        assert step["type"] == "SetRecordAction", (flow["title"], step["type"])
        assert step["data"]["table_name"] in {"巡检记录", "工单"}, flow["title"]
        values = step["data"].get("field_values", [])
        assert values and {f["field_name"] for f in values} <= FEEDBACK_FIELDS, flow["title"]
    return True


def form_path(base, form):
    return f"/bitable/v1/apps/{base}/tables/{form['table_id']}/forms/{form['view_id']}"


def read_form(base, form):
    data = api("GET", form_path(base, form))
    return data.get("form", data)


def check_binding(entry):
    if entry.get("template"):
        return []
    rows = []
    for model in entry["models"]:
        data = api("GET", f"/bitable/v1/apps/{S.MAIN}/tables/{S.MODELS}/records/{model['model_record_id']}")["record"]
        f = data["fields"]
        assert F.txt(f.get("状态")) == "有效", "Model no longer active"
        assert F.txt(f.get("业务表token")) == entry["base"], "Business base binding changed"
        assert F.txt(f.get("业务表id")) == model["record_table"], "Record table binding changed"
        rows.append({"record_id": data["record_id"], "fields": {n: f.get(n) for n in S.MODEL_NAMES}})
    return rows


def snapshot(entry):
    base = entry["base"]
    models = check_binding(entry)
    tables = pages("GET", f"/bitable/v1/apps/{base}/tables", params={"page_size": 100})
    assert {t["name"] for t in tables} >= S.FEEDBACK_TABLES | {"巡检记录", "工单"}
    forms = []
    for table in tables:
        if table["name"] not in S.FEEDBACK_TABLES:
            continue
        views = pages("GET", f"/bitable/v1/apps/{base}/tables/{table['table_id']}/views", params={"page_size": 100})
        for view in views:
            if view.get("view_type") != "form":
                continue
            item = {"table": table["name"], "table_id": table["table_id"], "view_id": view["view_id"]}
            item["form"] = read_form(base, item)
            forms.append(item)
    assert {f["table"] for f in forms} == S.FEEDBACK_TABLES
    flows = native(base)
    definitions = {w["workflow_id"]: definition(base, w["workflow_id"]) for w in flows}
    assert all(d["status"] == next(w["status"] for w in flows if w["workflow_id"] == wid)
               for wid, d in definitions.items()), "Concurrent workflow status change"
    legacy = pages("GET", f"/bitable/v1/apps/{base}/workflows", "workflows", params={"page_size": 100})
    result = {"at": now(), "entry": entry, "models": models, "tables": tables, "forms": forms,
              "native": flows, "definitions": definitions, "legacy": legacy}
    # Validate all candidates before any write in this base.
    for flow in definitions.values():
        stripped(flow)
        feedback_flow(flow)
    return result


def expected_definitions(before):
    expected = {}
    for wid, definition_ in before["definitions"].items():
        wanted, _ = stripped(definition_)
        if feedback_flow(definition_):
            wanted["status"] = "disabled"
        expected[wid] = wanted
    return expected


def journal(base, action):
    with FILE_LOCK:
        path = OUT / base / "journal.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"at": now(), **action}, ensure_ascii=False) + "\n")


def disable(base, wid):
    global NEXT_SWITCH
    with SWITCH_LOCK:
        delay = max(0, NEXT_SWITCH - time.monotonic())
        if delay:
            time.sleep(delay)
        NEXT_SWITCH = time.monotonic() + 1.6
        return api("PATCH", f"/base/v3/bases/{base}/workflows/{wid}/disable", {})


def verify(base, before):
    expected = expected_definitions(before)
    workflows = native(base)
    assert {w["workflow_id"] for w in workflows} == set(expected), "Workflow set changed"
    actual = {}
    for workflow in workflows:
        wid = workflow["workflow_id"]
        actual[wid] = canonical(definition(base, wid))
        assert actual[wid] == expected[wid], (workflow["title"], "definition/status differs")
        assert workflow["status"] == expected[wid]["status"], (workflow["title"], "list status differs")
    forms = []
    for form in before["forms"]:
        actual_form = read_form(base, form)
        assert actual_form["shared"] is False, (form["table"], "sharing still enabled")
        # Closing sharing clears its URL and access limit in the API response.
        for key, value in form["form"].items():
            if key in {"shared", "shared_url", "shared_limit"}:
                continue
            assert actual_form.get(key) == value, (form["table"], "other form setting changed", key)
        forms.append({**form, "form": actual_form})
    legacy = pages("GET", f"/bitable/v1/apps/{base}/workflows", "workflows", params={"page_size": 100})
    assert sorted((w["workflow_id"], w["status"], w["title"]) for w in legacy) == sorted(
        (w["workflow_id"], w["status"], w["title"]) for w in before["legacy"]), "Legacy automation changed"
    check_binding(before["entry"])
    result = {"at": now(), "base": base, "verified": True, "definitions": actual, "forms": forms,
              "legacy": legacy, "other_configuration_preserved": True, "real_message_delivery": "not_triggered"}
    save(OUT / base / "after_verified.json", result)
    return result


def run_base(entry, apply):
    base, folder = entry["base"], OUT / entry["base"]
    path = folder / "before.json"
    if path.exists():
        before = json.loads(path.read_text())
        check_binding(entry)
    else:
        before = snapshot(entry)
        save(path, before)
    expected = expected_definitions(before)
    changes = []
    for wid, flow in before["definitions"].items():
        wanted, count = stripped(flow)
        if count:
            changes.append({"workflow_id": wid, "title": flow["title"], "buttons": count,
                            "enabled": S.enabled(flow), "wanted": wanted})
    feedback = [(wid, flow) for wid, flow in before["definitions"].items() if feedback_flow(flow) and S.enabled(flow)]
    counts = {"buttons": sum(c["buttons"] for c in changes),
              "enabled_buttons": sum(c["buttons"] for c in changes if c["enabled"]),
              "button_workflows": len(changes), "feedback_flows_disabled": len(feedback),
              "forms_closed": sum(bool(f["form"].get("shared")) for f in before["forms"])}
    save(folder / "plan.json", {"at": now(), "changes": changes, "counts": counts,
                                "feedback_workflow_ids": [wid for wid, _ in feedback]})
    morning = next(b for b in json.loads((SCAN / "summary.json").read_text())["bases"] if b["base"] == base)
    morning_defs = {w["id"]: json.loads((SCAN / base / f"workflow_{w['id']}.json").read_text()) for w in morning["workflows"]}
    drift = [wid for wid, flow in before["definitions"].items() if wid not in morning_defs or canonical(flow) != canonical(morning_defs[wid])]
    save(folder / "scan_drift.json", {"changed_workflow_ids": drift})
    emit("BASE_PREPARED", base=base, sites=entry["sites"], counts=counts, changed_since_scan=len(drift))
    if not apply:
        return {"base": base, "sites": entry["sites"], "preview": True, "counts": counts}
    for form in before["forms"]:
        live = read_form(base, form)
        if not live.get("shared"):
            continue
        assert {k: v for k, v in live.items() if k != "shared_url"} == {
            k: v for k, v in form["form"].items() if k != "shared_url"}, "Form changed concurrently"
        journal(base, {"action": "close_form", "path": form_path(base, form), "before": live})
        api("PATCH", form_path(base, form), {"shared": False})
        assert read_form(base, form)["shared"] is False
    for wid, original in feedback:
        live = definition(base, wid)
        if live["status"] == "disabled":
            assert canonical(live) == expected[wid]
            continue
        assert canonical(live) == canonical(original), "Feedback workflow changed concurrently"
        journal(base, {"action": "disable_feedback", "workflow_id": wid})
        disable(base, wid)
        assert canonical(definition(base, wid)) == expected[wid], "Feedback disable not verified"
    for change in changes:
        wid, wanted = change["workflow_id"], change["wanted"]
        live = canonical(definition(base, wid))
        if live == wanted:
            continue
        original = before["definitions"][wid]
        intermediate, _ = stripped(original, keep_orphan_button_config=True)
        assert live in (canonical(original), intermediate), "Notification workflow changed concurrently"
        journal(base, {"action": "remove_feedback_buttons", "workflow_id": wid, "count": change["buttons"]})
        api("PUT", f"/base/v3/bases/{base}/workflows/{wid}", wanted)
        got = canonical(definition(base, wid))
        if got != wanted:
            save(folder / f"unexpected_{wid}.json", {"expected": wanted, "actual": got})
            raise RuntimeError(f"Workflow update did not match expected definition: {wid}")
    verify(base, before)
    result = {"at": now(), "base": base, "sites": entry["sites"], "template": bool(entry.get("template")),
              "success": True, "counts": counts, "other_configuration_preserved": True}
    save(folder / "result.json", result)
    emit("BASE_VERIFIED", **result)
    return result


def summary():
    entries = json.loads((SCAN / "scope.json").read_text())["bases"]
    results, failures = [], []
    for entry in entries + [{"base": S.TEMPLATE, "template": True}]:
        folder = OUT / entry["base"]
        if (folder / "result.json").exists():
            results.append(json.loads((folder / "result.json").read_text()))
        elif (folder / "error.json").exists():
            failures.append(json.loads((folder / "error.json").read_text()))
    production = [r for r in results if not r.get("template")]
    totals = {key: sum(r["counts"][key] for r in production) for key in
              ["buttons", "enabled_buttons", "button_workflows", "feedback_flows_disabled", "forms_closed"]}
    value = {"at": now(), "production_target": len(entries), "production_success": len(production),
             "template_success": any(r.get("template") for r in results), "totals": totals,
             "failures": failures, "results": results,
             "direct_edit_permissions": "unchanged; existing editors can still add records directly",
             "historical_messages": "unchanged", "historical_records": "unchanged",
             "actual_message_delivery": "not_triggered; observe next natural alarm"}
    save(OUT / "summary.json", value)
    return value


def main():
    global HEADERS, ALLOWED
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--phase", choices=["pilots", "rest", "all", "verify"], default="pilots")
    args = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / ".run.lock").open("w") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        HEADERS = {"Authorization": "Bearer " + F.token(), "X-App-Id": F._creds()[0],
                   "Content-Type": "application/json; charset=utf-8"}
        entries = json.loads((SCAN / "scope.json").read_text())["bases"]
        ALLOWED = {entry["base"] for entry in entries} | {S.TEMPLATE}
        templates = [{"base": S.TEMPLATE, "sites": [["模板", "模板"]], "models": [], "template": True}]
        if args.phase in {"pilots", "all"}:
            for base in PILOTS:
                run_base(next(e for e in entries if e["base"] == base), args.apply)
            if args.apply:
                save(OUT / "pilots_verified.json", {"at": now(), "bases": PILOTS})
        if args.phase in {"rest", "all"}:
            assert (OUT / "pilots_verified.json").exists() or not args.apply, "Pilots must be verified first"
            with ThreadPoolExecutor(max_workers=3) as pool:
                pending = {pool.submit(run_base, e, args.apply): e for e in entries + templates if e["base"] not in PILOTS}
                for future in as_completed(pending):
                    entry = pending[future]
                    try:
                        future.result()
                    except Exception as ex:
                        error = {"at": now(), "base": entry["base"], "sites": entry["sites"], "error": str(ex)}
                        save(OUT / entry["base"] / "error.json", error)
                        emit("BASE_ERROR", **error)
        if args.phase == "verify":
            with ThreadPoolExecutor(max_workers=3) as pool:
                pending = {}
                for entry in entries + templates:
                    before_path = OUT / entry["base"] / "before.json"
                    if before_path.exists():
                        pending[pool.submit(verify, entry["base"], json.loads(before_path.read_text()))] = entry
                for future in as_completed(pending):
                    entry = pending[future]
                    try:
                        future.result()
                        emit("FINAL_VERIFIED", base=entry["base"], sites=entry["sites"])
                    except Exception as ex:
                        emit("FINAL_VERIFY_ERROR", base=entry["base"], sites=entry["sites"], error=str(ex))
                        raise
        value = summary()
        emit("SUMMARY", **{k: v for k, v in value.items() if k != "results"})


if __name__ == "__main__":
    main()
