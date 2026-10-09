"""报警事件化上线的飞书改表脚本（开发计划 M4，《报警事件化改造方案》第 7 节）

所有子命令默认只演练（打印要做什么），加 --apply 才写飞书。有冲突（同名字段类型不对、
流程找不到……）时什么都不写，先人工处理。改完再跑一次应当显示「已就绪」，可以放心重跑。

  check        --site 地块                         只读：切换前逐项核对
  records      --site 地块 [--skip-convert]        巡检记录表：加 5 个字段、加选项「AI跟踪中」、
                                                    「责任人」「推送群组」查找引用改人员 / 群组（改前导出旧值）；
                                                    --skip-convert 只加字段和选项（不影响旧版本，可以提前做）
  flows        --site 地块 --off|--on [--extra 标题]  停用 / 恢复「巡检异常复判正常」「二次报警派单」（及 extra）
  columns                                          主 base：模型配置表加「推送群」、规则表加「职能负责人」
  push-groups  [--site 地块]                       业务表「责任人」表里的群 → 模型配置表「推送群」
  release      --sites A,B --version V --url URL --sha SHA [--at "2026-10-12 22:00"]
  rehearse     [--keep]                            复制模板 → 在副本上跑 records / flows → 删除副本

用法（在 ai_inspection 目录下）：python tools/event_migration/migrate.py check --site 观云海云中苑
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import feishu as F  # noqa: E402

MAIN_APP = "U7BCbPxHeaA9ZLsnXU9cPVSanag"
T_MODELS = "tblsq0qKGr9gh2Iu"
T_RULES = "tblu5NVTkmgm8mE7"
T_POINTS = "tblwHKS6ZNVRgtpo"
T_ROSTER = "tbljps5EtNkAqTnc"
T_RELEASE = "tblLoH8sXqiQCRsY"
TEMPLATE_APP = "Bxdgbi0RTau5mBsb09qcaufcncE"
BACKUP_DIR = Path(__file__).resolve().parent / "backups"

T_NUMBER, T_SELECT, T_PERSON, T_ATTACHMENT, T_LOOKUP, T_GROUP = 2, 3, 11, 17, 19, 23
TYPE_NAMES = {T_NUMBER: "数字", T_SELECT: "单选", T_PERSON: "人员", T_ATTACHMENT: "附件",
              T_LOOKUP: "查找引用", T_GROUP: "群组"}
MULTI = {"multiple": True}

TRACKING = "AI跟踪中"
F_REVIEW = "复核员判定结果"
#: 巡检记录表新增的 5 个字段
NEW_FIELDS = [("恢复照片", T_ATTACHMENT, None), ("项目责任人", T_PERSON, MULTI),
              ("地块主任", T_PERSON, MULTI), ("项目总", T_PERSON, MULTI), ("职能负责人", T_PERSON, MULTI)]
#: 原地改类型（2026-09-30 在模板副本上实测：字段 ID 不变、历史值保留、改完程序能直接写）
CONVERT = [("责任人", T_PERSON, MULTI), ("推送群组", T_GROUP, MULTI)]
#: 切换时停用、回退时恢复
OLD_FLOWS = ("巡检异常复判正常", "二次报警派单")


@dataclass
class Op:
    kind: str                   # add_field / add_option / convert / flow / set_cell / conflict
    target: str
    detail: str = ""
    method: str = ""
    path: str = ""
    body: dict = field(default_factory=dict)

    def __str__(self) -> str:
        mark = "❌" if self.kind == "conflict" else "→"
        return f"  {mark} {self.target}：{self.detail}"


# ─── 计划（纯函数）────────────────────────────────────────────

def plan_record_fields(app: str, table: str, flds: list[dict]) -> list[Op]:
    by = {f.get("field_name"): f for f in flds}
    base = f"/bitable/v1/apps/{app}/tables/{table}/fields"
    ops: list[Op] = []
    for name, t, prop in NEW_FIELDS:
        f = by.get(name)
        if f is None:
            body: dict[str, Any] = {"field_name": name, "type": t}
            if prop:
                body["property"] = prop
            ops.append(Op("add_field", name, f"新增{TYPE_NAMES[t]}字段", "POST", base, body))
        elif f.get("type") != t:
            ops.append(Op("conflict", name, f"已有同名字段但类型是 {f.get('type')}，应为{TYPE_NAMES[t]}"))
    review = by.get(F_REVIEW)
    if review is None:
        ops.append(Op("conflict", F_REVIEW, "字段不存在"))
    else:
        opts = (review.get("property") or {}).get("options") or []
        if TRACKING not in [o.get("name") for o in opts]:
            keep = [{"id": o["id"], "name": o["name"], "color": o.get("color")} for o in opts]
            ops.append(Op("add_option", F_REVIEW, f"加选项「{TRACKING}」", "PUT",
                          f"{base}/{review['field_id']}",
                          {"field_name": F_REVIEW, "type": T_SELECT,
                           "property": {"options": keep + [{"name": TRACKING}]}}))
    for name, t, prop in CONVERT:
        f = by.get(name)
        if f is None:
            ops.append(Op("conflict", name, "字段不存在"))
        elif f.get("type") == T_LOOKUP:
            ops.append(Op("convert", name, f"查找引用 → {TYPE_NAMES[t]}（字段 ID 不变、旧值保留）", "PUT",
                          f"{base}/{f['field_id']}", {"field_name": name, "type": t, "property": prop}))
        elif f.get("type") != t:
            ops.append(Op("conflict", name, f"类型是 {f.get('type')}，既不是查找引用也不是{TYPE_NAMES[t]}"))
    return ops


def plan_flows(app: str, wfs: list[dict], enable: bool, extra: tuple[str, ...] = ()) -> list[Op]:
    want = "Enable" if enable else "Disable"
    ops: list[Op] = []
    for title in (*OLD_FLOWS, *extra):
        w = next((w for w in wfs if w.get("title") == title), None)
        if w is None:
            ops.append(Op("conflict", title, "流程不存在"))
        elif w.get("status") != want:
            ops.append(Op("flow", title, f"{w.get('status')} → {want}", "PUT",
                          f"/bitable/v1/apps/{app}/workflows/{w['workflow_id']}", {"status": want}))
    return ops


def _plan_column(table: str, flds: list[dict], name: str, t: int) -> list[Op]:
    f = next((f for f in flds if f.get("field_name") == name), None)
    if f is None:
        return [Op("add_field", name, f"新增{TYPE_NAMES[t]}列", "POST",
                   f"/bitable/v1/apps/{MAIN_APP}/tables/{table}/fields",
                   {"field_name": name, "type": t, "property": MULTI})]
    if f.get("type") != t:
        return [Op("conflict", name, f"已有同名列但类型是 {f.get('type')}，应为{TYPE_NAMES[t]}")]
    return []


def plan_columns(model_fields: list[dict], rule_fields: list[dict]) -> list[Op]:
    return (_plan_column(T_MODELS, model_fields, "推送群", T_GROUP)
            + _plan_column(T_RULES, rule_fields, "职能负责人", T_PERSON))


def ids_of(cell: Any) -> list[str]:
    out: list[str] = []
    for x in cell if isinstance(cell, list) else []:
        if isinstance(x, dict) and x.get("id") and x["id"] not in out:
            out.append(x["id"])
    return out


def plan_push_group(label: str, model_row: dict, owner_rows: list[dict]) -> list[Op]:
    """业务表「责任人」表各行的推送群组（通常只配了一个群）→ 模型配置表这一行的「推送群」"""
    ids: list[str] = []
    for r in owner_rows:
        for i in ids_of(r.get("fields", {}).get("推送群组")):
            if i not in ids:
                ids.append(i)
    if not ids:
        return [Op("conflict", label, "业务表「责任人」表里没有配群")]
    current = ids_of(model_row.get("fields", {}).get("推送群"))
    if sorted(current) == sorted(ids):
        return []
    detail = f"{len(current) or '空'} → {len(ids)} 个群" + ("（责任人表里不止一个群，全部写入）" if len(ids) > 1 else "")
    return [Op("set_cell", label, detail, "PUT",
               f"/bitable/v1/apps/{MAIN_APP}/tables/{T_MODELS}/records/{model_row['record_id']}",
               {"fields": {"推送群": [{"id": i} for i in ids]}})]


def rule_codes(cell: Any) -> set[str]:
    """点位「巡检规则」查找引用里的规则编码。search 接口回 {"type": 1005, "value": ["2026..."]}，
    list 接口回 [{"number": "2026...", "sequence": "1"}]，两种都认"""
    if isinstance(cell, dict):
        cell = cell.get("value", [])
    out: set[str] = set()
    for x in cell if isinstance(cell, list) else [cell]:
        if isinstance(x, dict):
            x = x.get("number") or x.get("text") or ""
        if str(x or "").strip():
            out.add(str(x).strip())
    return out


def parse_at(s: str) -> int:
    """「2026-10-12 22:00」（本机时区）→ 飞书日期字段要的毫秒时间戳"""
    return int(datetime.strptime(s.strip(), "%Y-%m-%d %H:%M").timestamp() * 1000)


def plan_release(label: str, row: dict, version: str, url: str, sha: str, at_ms: int | None) -> Op:
    return Op("set_cell", label, f"是否升级=是 目标版本={version} 生效时间={'立即' if at_ms is None else at_ms}",
              "PUT", f"/bitable/v1/apps/{MAIN_APP}/tables/{T_RELEASE}/records/{row['record_id']}",
              {"fields": {"是否升级": "是", "目标版本": version, "安装包URL": url,
                          "SHA256": sha.lower(), "生效时间": at_ms}})


# ─── 执行 ────────────────────────────────────────────────────

def show_and_run(title: str, ops: list[Op], apply: bool) -> int:
    print(f"\n[{title}]")
    if not ops:
        print("  ✅ 已就绪，不用改")
        return 0
    for op in ops:
        print(op)
    if any(op.kind == "conflict" for op in ops):
        print("  有冲突，什么都没写；人工处理后再跑")
        return 2
    if not apply:
        print("  （演练：加 --apply 才会写）")
        return 0
    for op in ops:
        F.api(op.method, op.path, json=op.body)
        print(f"  ✅ {op.target}")
    return 0


def backup_values(app: str, table: str, names: list[str], label: str) -> Path:
    """改类型前把旧值导出来留档（回退或核对用）"""
    BACKUP_DIR.mkdir(exist_ok=True)
    rows = F.search(app, table)
    data = [{"record_id": r["record_id"], **{n: r.get("fields", {}).get(n) for n in names}} for r in rows]
    p = BACKUP_DIR / f"{label}_{time.strftime('%Y%m%d_%H%M%S')}.json"
    p.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return p


def site_rows(site: str) -> list[dict]:
    rows = [r for r in F.search(MAIN_APP, T_MODELS) if F.txt(r["fields"].get("标准地块")) == site]
    if not rows:
        sys.exit(f"模型配置表里没有「{site}」")
    return rows


def biz_tables(site: str) -> list[tuple[str, str, str]]:
    """(业务表 token, 巡检记录表 id, 说明)，同一个业务表只出现一次"""
    out: list[tuple[str, str, str]] = []
    for r in site_rows(site):
        app, table = F.txt(r["fields"].get("业务表token")), F.txt(r["fields"].get("业务表id"))
        label = f"{site}/{F.txt(r['fields'].get('子地块')) or '无子地块'}"
        if not app or not table:
            sys.exit(f"{label} 的模型配置行没填业务表 token / id")
        if (app, table) not in [(a, t) for a, t, _ in out]:
            out.append((app, table, label))
    return out


def without_convert(ops: list[Op]) -> list[Op]:
    """去掉改类型：加字段和选项旧版本（2.8.x）不读不写，可以提前做；改类型后旧版本新建的记录
    没有责任人和推送群组，必须和升级同一晚做"""
    return [op for op in ops if op.kind != "convert"]


def run_records(app: str, table: str, label: str, apply: bool, skip_convert: bool = False) -> int:
    ops = plan_record_fields(app, table, F.fields(app, table))
    if skip_convert:
        ops = without_convert(ops)
    if apply and any(op.kind == "convert" for op in ops) and not any(op.kind == "conflict" for op in ops):
        p = backup_values(app, table, [name for name, _, _ in CONVERT], label.replace("/", "_"))
        print(f"  旧值已导出: {p}")
    return show_and_run(f"巡检记录表 {label}", ops, apply)


# ─── 子命令 ──────────────────────────────────────────────────

def cmd_records(a: argparse.Namespace) -> int:
    return max(run_records(app, table, label, a.apply, a.skip_convert)
               for app, table, label in biz_tables(a.site))


def cmd_flows(a: argparse.Namespace) -> int:
    rc = 0
    for app, _, label in biz_tables(a.site):
        ops = plan_flows(app, F.workflows(app), enable=a.on, extra=tuple(a.extra or ()))
        rc = max(rc, show_and_run(f"流程 {label}", ops, a.apply))
    return rc


def cmd_columns(a: argparse.Namespace) -> int:
    return show_and_run("主 base 加列", plan_columns(F.fields(MAIN_APP, T_MODELS), F.fields(MAIN_APP, T_RULES)),
                        a.apply)


def cmd_push_groups(a: argparse.Namespace) -> int:
    ops: list[Op] = []
    for row in F.search(MAIN_APP, T_MODELS):
        f = row["fields"]
        site, app = F.txt(f.get("标准地块")), F.txt(f.get("业务表token"))
        if not app or (a.site and site != a.site):
            continue
        label = f"{site}/{F.txt(f.get('子地块')) or '无子地块'}"
        try:
            owner_table = F.tables(app).get("责任人")
            owner_rows = F.search(app, owner_table) if owner_table else []
        except Exception as e:  # noqa: BLE001
            ops.append(Op("conflict", label, f"读业务表失败: {e}"))
            continue
        ops += plan_push_group(label, row, owner_rows)
    return show_and_run("模型配置表「推送群」", ops, a.apply)


def cmd_release(a: argparse.Namespace) -> int:
    at_ms = parse_at(a.at) if a.at else None
    rows = F.search(MAIN_APP, T_RELEASE)
    ops: list[Op] = []
    for site in [s.strip() for s in a.sites.split(",") if s.strip()]:
        hits = [r for r in rows if F.txt(r["fields"].get("标准地块")) == site]
        if not hits:
            ops.append(Op("conflict", site, "版本发布表里没有这个地块（机器没上报过，远程升级不了）"))
        for r in hits:
            label = f"{site}/{F.txt(r['fields'].get('子地块')) or '无子地块'}（当前 {F.txt(r['fields'].get('当前版本'))}）"
            ops.append(plan_release(label, r, a.version, a.url, a.sha, at_ms))
    return show_and_run(f"版本发布表 → {a.version}", ops, a.apply)


def cmd_check(a: argparse.Namespace) -> int:
    """只读：切换前逐项核对（不写任何东西）"""
    problems = 0
    for app, table, label in biz_tables(a.site):
        rec_ops = plan_record_fields(app, table, F.fields(app, table))
        flow_ops = plan_flows(app, F.workflows(app), enable=False)
        print(f"\n[{label}]")
        print("  巡检记录表: " + ("✅ 已就绪" if not rec_ops else f"❌ 还差 {len(rec_ops)} 项"))
        for op in rec_ops:
            print("   " + str(op))
        print("  旧流程: " + ("✅ 已停用" if not flow_ops else "❌ " + "、".join(op.target for op in flow_ops)))
        problems += bool(rec_ops) + bool(flow_ops)
    model_fields = F.fields(MAIN_APP, T_MODELS)
    rule_fields = F.fields(MAIN_APP, T_RULES)
    col_ops = plan_columns(model_fields, rule_fields)
    print("\n  主 base 列: " + ("✅" if not col_ops else "❌ 缺 " + "、".join(op.target for op in col_ops)))
    problems += bool(col_ops)
    for r in site_rows(a.site):
        f = r["fields"]
        group = ids_of(f.get("推送群"))
        print(f"  模型配置 {F.txt(f.get('子地块')) or '无子地块'}: 推送群 {'✅' if group else '❌ 空'}  "
              f"厂商={F.txt(f.get('厂商'))} 模型={F.txt(f.get('模型版本'))} 接口={F.txt(f.get('接口地址'))}")
        problems += not group
    codes: set[str] = set()
    for p in F.search(MAIN_APP, T_POINTS):
        if F.txt(p["fields"].get("标准地块")) == a.site:
            codes |= rule_codes(p["fields"].get("巡检规则"))
    if not codes:
        print("  ❌ 没找到本地块点位用的规则编码")
        problems += 1
    if any(f.get("field_name") == "职能负责人" for f in rule_fields):
        for r in F.search(MAIN_APP, T_RULES):
            if F.txt(r["fields"].get("规则编码")) in codes:
                ok = bool(ids_of(r["fields"].get("职能负责人")))
                print(f"  规则 {F.txt(r['fields'].get('规则编码'))} {F.txt(r['fields'].get('场景'))}: "
                      f"职能负责人 {'✅' if ok else '❌ 空'}")
                problems += not ok
    roster = [r for r in F.search(MAIN_APP, T_ROSTER) if F.txt(r["fields"].get("标准地块")) == a.site]
    print(f"  花名册: {'✅ 有这一行' if roster else '❌ 没有这个地块'}")
    problems += not roster
    for r in F.search(MAIN_APP, T_RELEASE):
        if F.txt(r["fields"].get("标准地块")) == a.site:
            f = r["fields"]
            print(f"  版本发布: 当前 {F.txt(f.get('当前版本'))}  是否升级={F.txt(f.get('是否升级')) or '空'}  "
                  f"目标={F.txt(f.get('目标版本')) or '空'}  结果={F.txt(f.get('升级结果')) or '空'}")
    print(f"\n{'✅ 全部就绪' if not problems else f'❌ 还有 {problems} 项没就绪'}")
    return 0 if not problems else 1


def cmd_rehearse(a: argparse.Namespace) -> int:
    """复制模板 → 在副本上跑 records / flows → 删除副本（演练完的副本不留）"""
    if not a.apply:
        print("将：复制模板 → 副本上执行 records（加字段 / 加选项 / 改类型）→ 核对 → 停用旧流程演练 → 删除副本")
        print("（演练：加 --apply 才会真的复制和删除）")
        return 0
    name = f"【演练副本·可删除】报警事件化改表演练{time.strftime('%m%d%H%M')}"
    app = F.api("POST", f"/bitable/v1/apps/{TEMPLATE_APP}/copy",
                json={"name": name, "without_content": False})["app"]["app_token"]
    print(f"副本: {app}（{name}）")
    rc = 0
    try:
        for i in range(30):
            try:
                tbls = F.tables(app)
                break
            except Exception:  # noqa: BLE001 - 复制是异步的
                if i == 29:
                    raise
                time.sleep(3)
        table = tbls["巡检记录"]
        rc = max(rc, run_records(app, table, "演练副本", apply=True))
        left = plan_record_fields(app, table, F.fields(app, table))
        print("\n[改后核对] " + ("✅ 巡检记录表已就绪" if not left else f"❌ 还差 {[str(op) for op in left]}"))
        rc = max(rc, 1 if left else 0)
        # 和程序升级自检用同一份字段要求核对：脚本改完 = v2.9 自检的巡检记录表部分能过
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from src.readiness import RECORD_FIELDS
        by = {f.get("field_name"): f for f in F.fields(app, table)}
        bad = [n for n, t in RECORD_FIELDS.items() if (by.get(n) or {}).get("type") != t]
        print("[自检口径] " + ("✅ 与 v2.9 升级自检的要求一致" if not bad else f"❌ 自检会报缺: {bad}"))
        rc = max(rc, 1 if bad else 0)
        rid = F.api("POST", f"/bitable/v1/apps/{app}/tables/{table}/records",
                    json={"fields": {F_REVIEW: TRACKING, "持续报警次数": 1, "状态": "首次报警"}})["record"]["record_id"]
        got = F.api("GET", f"/bitable/v1/apps/{app}/tables/{table}/records/{rid}")["record"]["fields"]
        ok = F.txt(got.get(F_REVIEW)) == TRACKING
        print(f"[写入核对] {'✅' if ok else '❌'} 能写「{F_REVIEW}={TRACKING}」")
        rc = max(rc, 0 if ok else 1)
        rc = max(rc, show_and_run("停用旧流程（副本里流程本来就全关）", plan_flows(app, F.workflows(app), enable=False),
                                  apply=True))
    finally:
        if a.keep:
            print(f"\n副本保留: https://i0x9p41p9t7.feishu.cn/base/{app}")
        else:
            F.api("DELETE", f"/drive/v1/files/{app}", params={"type": "bitable"})
            print("\n副本已删除")
    return rc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("check", "records", "flows"):
        p = sub.add_parser(name)
        p.add_argument("--site", required=True)
    sub.choices["flows"].add_argument("--extra", action="append", help="另外要停 / 恢复的流程标题，可多次")
    sub.choices["records"].add_argument("--skip-convert", action="store_true",
                                        help="只加字段和选项，不改「责任人」「推送群组」类型（可提前做）")
    g = sub.choices["flows"].add_mutually_exclusive_group(required=True)
    g.add_argument("--off", action="store_true")
    g.add_argument("--on", action="store_true")
    sub.add_parser("columns")
    sub.add_parser("push-groups").add_argument("--site")
    p = sub.add_parser("release")
    for arg in ("--sites", "--version", "--url", "--sha"):
        p.add_argument(arg, required=True)
    p.add_argument("--at", help="生效时间「2026-10-12 22:00」，不填 = 立即")
    sub.add_parser("rehearse").add_argument("--keep", action="store_true", help="不删副本，留着看")
    for p in sub.choices.values():
        p.add_argument("--apply", action="store_true", help="真的写飞书（默认只演练）")
    a = ap.parse_args(argv)
    return {"check": cmd_check, "records": cmd_records, "flows": cmd_flows, "columns": cmd_columns,
            "push-groups": cmd_push_groups, "release": cmd_release, "rehearse": cmd_rehearse}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
