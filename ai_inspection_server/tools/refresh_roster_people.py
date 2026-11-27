"""Refresh inspection contacts from synchronized employee numbers."""
import argparse
import json
import os
import sys
from collections import Counter, defaultdict
from pathlib import Path

_SERVER_ROOT = str(Path(__file__).resolve().parents[1])
if _SERVER_ROOT not in sys.path:
    sys.path.insert(0, _SERVER_ROOT)

from app.cells import field, id_list
from app.config import load
from app.feishu import Feishu

SOURCE = ("RSbbb0vrsaQR3zsjZOQc617jnJd", "tblrbu4ELzdr1goZ")
DEFAULT_OVERRIDES_FILE = Path(__file__).resolve().with_name("temporary_numbers.json")
ROLES = {
    "项目管家负责人": "项目管家负责人姓名 (人员 )",
    "项目总": "项目总姓名 (人员 )",
    "地块主任": "地块主任姓名 (人员 )",
    "项目秩序负责人": "项目秩序负责人姓名 (人员 )",
    "项目环境负责人": "项目环境负责人姓名 (人员 )",
    "地块秩序主管": "地块秩序主管",
    "地块环境主管": "地块环境主管姓名 (人员 )",
}


def load_temporary_numbers(path=None):
    """Load optional local (name, old_number) -> new_number overrides without storing PII in git."""
    raw_path = path or os.environ.get("ROSTER_OVERRIDES_FILE")
    file_path = Path(raw_path) if raw_path else DEFAULT_OVERRIDES_FILE
    if not file_path.is_file():
        return {}
    data = json.loads(file_path.read_text(encoding="utf-8"))
    overrides = {}
    if isinstance(data, list):
        for item in data:
            name = str(item.get("name") or "").strip()
            old_no = str(item.get("old_number") or "").strip()
            new_no = str(item.get("new_number") or "").strip()
            if name and old_no and new_no:
                overrides[(name, old_no)] = new_no
    elif isinstance(data, dict):
        for k, new_no in data.items():
            if "|" in k:
                name, old_no = k.split("|", 1)
                if name.strip() and old_no.strip() and str(new_no or "").strip():
                    overrides[(name.strip(), old_no.strip())] = str(new_no).strip()
    return overrides


def pages(api, path, params):
    params = dict(params, page_size=50, user_id_type="open_id")
    seen = set()
    while True:
        data = api.call("GET", path, params=params)
        yield data
        if not data.get("has_more"):
            return
        cursor = data.get("page_token")
        if not cursor or cursor in seen:
            raise RuntimeError("通讯录分页不完整")
        seen.add(cursor)
        params["page_token"] = cursor


def directory(api, numbers):
    matches = defaultdict(dict)

    def collect(user):
        number = user.get("employee_no")
        if number in numbers:
            matches[number][user["open_id"]] = user

    departments, users = set(), set()
    for data in pages(api, "/contact/v3/scopes", {"department_id_type": "open_department_id"}):
        departments.update(data.get("department_ids", []))
        users.update(data.get("user_ids", []))
    for root in (["0"] if "0" in departments else sorted(departments)):
        path = f"/contact/v3/departments/{root}/children"
        for data in pages(api, path, {"fetch_child": "true", "department_id_type": "open_department_id"}):
            departments.update(d["open_department_id"] for d in data.get("items", []))
    for dept in sorted(departments):
        for data in pages(api, "/contact/v3/users/find_by_department", {"department_id": dept}):
            for user in data.get("items", []):
                collect(user)
                users.discard(user["open_id"])
    users = sorted(users)
    for start in range(0, len(users), 50):
        params = {"user_ids": users[start:start + 50], "user_id_type": "open_id"}
        for user in api.call("GET", "/contact/v3/users/batch", params=params).get("items", []):
            collect(user)
    return matches


def key(fields):
    return field(fields, "项目"), field(fields, "标准地块")


def run(apply, corrections_only=False, overrides_file=None):
    cfg = load().feishu
    api = Feishu(cfg)
    temporary_numbers = load_temporary_numbers(overrides_file)
    target = (cfg.main_app_token, cfg.table_roster)
    columns = ["项目", "标准地块"] + [role + suffix for role in ROLES for suffix in ("姓名", "工号")]
    source_revision = api.table_revisions(SOURCE[0])[SOURCE[1]]
    target_revision = api.table_revisions(target[0])[target[1]]
    sources = defaultdict(list)
    for row in api.search_records(*SOURCE, body={"field_names": columns}):
        sources[key(row["fields"])].append(row["fields"])
    rows = list(api.search_records(*target, body={"field_names": columns + list(ROLES.values())}))
    counts = Counter(key(row["fields"]) for row in rows)
    numbers = {field(row["fields"], r + "工号") for row in rows for r in ROLES} - {""}
    members = directory(api, numbers | set(temporary_numbers.values()))
    summary = Counter()
    changes = []
    for row in rows:
        fields = row["fields"]
        project = key(fields)
        update = {}
        for role, person in ROLES.items():
            number = field(fields, role + "工号")
            name = field(fields, role + "姓名")
            corrected = temporary_numbers.get((name, number))
            if corrections_only and not corrected:
                continue
            candidates = members.get(corrected or number, {})
            if not all(project) or counts[project] != 1 or len(sources[project]) != 1:
                result = "地块无法唯一匹配"
            elif number != field(sources[project][0], role + "工号"):
                result = "等待工号同步"
            elif corrected and name != field(sources[project][0], role + "姓名"):
                result = "等待姓名同步"
            elif number in ("", "-"):
                result = "工号为空"
            elif len(candidates) != 1:
                result = "工号重复" if candidates else "通讯录无匹配"
            else:
                uid, user = next(iter(candidates.items()))
                status = user.get("status") or {}
                if corrected and user.get("name") != name:
                    result = "新工号与通讯录姓名不符"
                elif status.get("is_resigned") or status.get("is_frozen"):
                    result = "账号已离职或冻结"
                elif id_list(fields.get(person)) == [uid]:
                    result = "已匹配"
                else:
                    result = "待刷新"
                    update[person] = [{"id": uid}]
            summary[result] += 1
            if result != "已匹配":
                print(*project, role, result)
        if update:
            changes.append({"record_id": row["record_id"], "fields": update})
    print(json.dumps({"记录": len(rows), "涉及更新记录": len(changes), **summary}, ensure_ascii=False), flush=True)
    if apply and changes:
        if (source_revision != api.table_revisions(SOURCE[0])[SOURCE[1]]
                or target_revision != api.table_revisions(target[0])[target[1]]):
            raise RuntimeError("核对期间表已变化，下轮重新匹配")
        api.batch_update(*target, changes)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--corrections-only", action="store_true")
    parser.add_argument("--overrides", help="可选本地临时工号映射 JSON 文件路径（默认同目录 temporary_numbers.json）")
    args = parser.parse_args()
    run(args.apply, args.corrections_only, args.overrides)
