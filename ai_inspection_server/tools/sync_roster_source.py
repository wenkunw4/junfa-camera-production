"""Mirror the external roster into the existing inspection table in place."""
import argparse
import sys
import uuid
from pathlib import Path

_TOOLS_DIR = str(Path(__file__).resolve().parent)
_SERVER_ROOT = str(Path(__file__).resolve().parents[1])
for _p in (_SERVER_ROOT, _TOOLS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app.cells import field
from app.config import load
from app.feishu import Feishu
from refresh_roster_people import SOURCE, key


def fields_by_name(api, table):
    path = "/bitable/v1/apps/%s/tables/%s/fields" % table
    fields = {}
    params = {"page_size": 100}
    while True:
        data = api.call("GET", path, params=params)
        fields.update((f["field_name"], f["type"]) for f in data["items"])
        if not data.get("has_more"):
            return fields
        params["page_token"] = data["page_token"]


def index(rows):
    by_serial, by_plot = {}, {}
    for row in rows:
        fields = row["fields"]
        serial, plot = field(fields, "序号"), key(fields)
        if not serial or not all(plot) or serial in by_serial or plot in by_plot:
            raise ValueError(f"源表或目标表标识缺失或重复: {serial}, {plot}")
        by_serial[serial] = by_plot[plot] = row
    return by_serial, by_plot


def sync(apply=False):
    cfg = load().feishu
    api = Feishu(cfg)
    target = (cfg.main_app_token, cfg.table_roster)
    tables = [SOURCE, target]

    def revisions():
        return [api.table_revisions(app)[table] for app, table in tables]

    versions = revisions()
    schema = fields_by_name(api, SOURCE)
    dest_schema = fields_by_name(api, target)
    for name, kind in schema.items():
        expected = 1 if kind == 1005 else kind
        if expected not in (1, 3) or dest_schema.get(name) != expected:
            raise ValueError(f"需核对字段映射: {name}")
    body = {"field_names": list(schema)}
    source, dest = [list(api.search_records(*t, body=body)) for t in tables]
    index(source)
    by_serial, by_plot = index(dest)
    used, changes, additions = set(), [], []
    for row in source:
        fields = row["fields"]
        serial = field(fields, "序号")
        numbered = by_serial.get(serial)
        named = by_plot.get(key(fields))
        if numbered and named and numbered["record_id"] != named["record_id"]:
            raise ValueError(f"序号与地块对应不同记录: {serial}")
        existing = numbered or named
        values = {name: field(fields, name) or None for name in schema}
        if existing is None:
            additions.append((row["record_id"], {k: v for k, v in values.items() if v is not None}))
            continue
        rid = existing["record_id"]
        if rid in used:
            raise ValueError(f"目标记录匹配多次: {rid}")
        used.add(rid)
        delta = {k: v for k, v in values.items() if field(existing["fields"], k) != (v or "")}
        if delta:
            changes.append({"record_id": rid, "fields": delta})
    orphaned = [key(r["fields"]) for r in dest if r["record_id"] not in used]
    print(f"源表 {len(source)}，目标 {len(dest)}，更新 {len(changes)}，新增 {len(additions)}，目标独有 {orphaned}", flush=True)
    if not apply:
        return
    if orphaned and additions:
        raise ValueError("同时出现未配对的新旧记录，需核对是否改名")
    if revisions() != versions:
        raise RuntimeError("读取期间表版本已变动，请重新同步")
    if changes:
        api.batch_update(*target, changes)
    for source_id, values in additions:
        token = str(uuid.uuid5(uuid.NAMESPACE_URL, "/".join((*target, source_id))))
        api.create_record(*target, values, client_token=token)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    sync(parser.parse_args().apply)
