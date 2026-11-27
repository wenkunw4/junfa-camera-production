#!/usr/bin/env python3
"""新增地块接入。

  python onboard.py check   <地块名>              查现状，只读
  python onboard.py create  <地块名> [--chat 群名] [--sub 子地块] [--dry-run]
  python onboard.py verify  <地块名>              自检，只读

create 是幂等的：每一步都先查再建，重复跑不会产生第二份。
--dry-run 打印将要做什么但不写任何东西，用来确认人员映射对不对。
"""
from __future__ import annotations

import argparse
import json
import sys
import time

import feishu as F
from feishu import (MAIN_APP, T_MODELS, T_ROSTER, T_POINTS, T_RELEASE,
                    SCHED_APP, T_SCHED, TEMPLATE_APP, BIZ_FOLDER,
                    FUNC_HEAD, SCENES, WORKFLOWS_ON, api, search, txt, people)
from feedback_policy import feedback_retirement_issues

OK, WARN, BAD = "✅", "⚠", "❌"


# ── 查 ──────────────────────────────────────────────────

def resolve_site(name: str) -> tuple[str, str | None]:
    """把用户给的名字解析成 (标准地块, 子地块)。

    日常叫法多半是子地块名（「金盾俊园一期A1-2A地块」），但系统各表都按
    标准地块做主键（「金盾一期A1-2A地块」）。直接拿子地块名去查会全空，
    看起来像「这个地块不存在」，实际只是名字层级不对。
    """
    rows = search(MAIN_APP, T_MODELS)
    for it in rows:
        if txt(it["fields"].get("标准地块")) == name:
            return name, None
    subs = [(txt(it["fields"].get("标准地块")), txt(it["fields"].get("子地块")))
            for it in rows if txt(it["fields"].get("子地块")) == name]
    if len(subs) == 1:
        std, sub = subs[0]
        print(f"   注：「{name}」是子地块，标准地块为「{std}」，按标准地块查\n")
        return std, sub
    if len(subs) > 1:
        print(f"   {WARN}「{name}」对应多个标准地块：{[s for s, _ in subs]}，请指定")
    return name, None


def find_model_row(site: str):
    for it in search(MAIN_APP, T_MODELS):
        if txt(it["fields"].get("标准地块")) == site:
            return it
    return None


def find_roster(site: str):
    for it in search(MAIN_APP, T_ROSTER):
        if txt(it["fields"].get("标准地块")) == site:
            return it["fields"]
    return None


def find_sched(site: str):
    for it in search(SCHED_APP, T_SCHED):
        if txt(it["fields"].get("地块")) == site:
            return it["fields"]
    return None


def find_chat(name_hint: str):
    out, pt = [], None
    while True:
        p = {"page_size": 100}
        if pt:
            p["page_token"] = pt
        d = api("GET", "/im/v1/chats", params=p)
        out += d.get("items", [])
        if not d.get("has_more"):
            break
        pt = d.get("page_token")
    exact = [c for c in out if c.get("name") == name_hint]
    if exact:
        return exact[0]
    fuzzy = [c for c in out if name_hint in c.get("name", "")]
    return fuzzy[0] if len(fuzzy) == 1 else (fuzzy or None)


def find_biz_table(site: str):
    files = api("GET", "/drive/v1/files",
                params={"folder_token": BIZ_FOLDER, "page_size": 200}).get("files", [])
    return [f for f in files if site in f.get("name", "")]


def cmd_check(site: str, chat_hint: str | None = None) -> dict:
    print(f"═══ {site} 现状 ═══\n")
    model = find_model_row(site)
    tok = txt(model["fields"].get("业务表token")) if model else ""
    print(f"{OK if model else BAD} 模型配置表   " +
          (f"已有行，业务表token={tok or '（空）'}" if model else "无此地块"))

    biz = find_biz_table(site)
    print(f"{OK if biz else BAD} 业务表        " +
          (f"{[f['name'] for f in biz]}" if biz else "未创建"))

    roster = find_roster(site)
    if roster:
        need = ["地块环境主管姓名 (人员 )", "地块秩序主管", "项目环境负责人姓名 (人员 )",
                "项目秩序负责人姓名 (人员 )", "地块主任姓名 (人员 )", "项目总姓名 (人员 )"]
        miss = [k for k in need if not people(roster.get(k, []))]
        print(f"{OK if not miss else WARN} 花名册        " +
              ("六个角色齐全" if not miss else f"缺 {[k.split('姓名')[0] for k in miss]}"))
    else:
        print(f"{BAD} 花名册        无此地块，人员无法填充")

    sched = find_sched(site)
    print(f"{OK if sched else WARN} 排期表        " +
          (f"{txt(sched.get('分类'))} / {txt(sched.get('排期状态'))} / 远控 {txt(sched.get('远控'))}"
           if sched else "无此地块"))

    if chat_hint:
        c = find_chat(chat_hint)
        if isinstance(c, dict):
            print(f"{OK} 飞书群        {c['name']}  {c['chat_id']}")
        elif isinstance(c, list) and c:
            print(f"{WARN} 飞书群        匹配到多个：{[x['name'] for x in c]}，请给准确群名")
        else:
            print(f"{BAD} 飞书群        找不到「{chat_hint}」，确认群已建且机器人已入群")

    pts = sum(1 for it in search(MAIN_APP, T_POINTS)
              if txt(it["fields"].get("标准地块")) == site)
    print(f"{OK if pts else WARN} 巡检点位      {pts} 个")
    rel = sum(1 for it in search(MAIN_APP, T_RELEASE)
              if txt(it["fields"].get("标准地块")) == site)
    print(f"{OK if rel else WARN} 版本上报      {rel} 条")
    return {"model": model, "biz": biz, "roster": roster, "points": pts}


# ── 建 ──────────────────────────────────────────────────

def plan_owners(roster: dict, chat_id: str) -> dict:
    """花名册 → 四个场景的责任人配置。映射关系见 SKILL.md。"""
    def one(key):
        p = people(roster.get(key, []))
        return p[0] if p else None
    env_owner = one("地块环境主管姓名 (人员 )")
    ord_owner = one("地块秩序主管")
    env_mgr = one("项目环境负责人姓名 (人员 )")
    ord_mgr = one("项目秩序负责人姓名 (人员 )")
    director = one("地块主任姓名 (人员 )")
    proj = one("项目总姓名 (人员 )")
    plan = {}
    for scene in SCENES:
        is_env = scene == "环境类"
        plan[scene] = {
            "责任人": env_owner if is_env else ord_owner,
            "专业经理": env_mgr if is_env else ord_mgr,
            "地块主任": director,
            "项目总": proj,
            "职能责任人": FUNC_HEAD[scene],
            "_chat": chat_id,
        }
    return plan


def ensure_option(table: str, field_name: str, value: str, dry: bool) -> bool:
    """单选字段的选项不存在时写入会直接失败，不会自动创建。先补上。"""
    d = api("GET", f"/bitable/v1/apps/{MAIN_APP}/tables/{table}/fields",
            params={"page_size": 200})
    fld = next((f for f in d["items"] if f["field_name"] == field_name), None)
    if not fld:
        return False
    opts = (fld.get("property") or {}).get("options") or []
    if value in [o["name"] for o in opts]:
        return True
    print(f"   补「{field_name}」单选选项：{value}")
    if dry:
        return True
    new = [{"id": o["id"], "name": o["name"], "color": o.get("color")} for o in opts]
    new.append({"name": value})
    api("PUT", f"/bitable/v1/apps/{MAIN_APP}/tables/{table}/fields/{fld['field_id']}",
        json={"field_name": field_name, "type": 3, "property": {"options": new}})
    return True


def model_defaults() -> dict:
    """模型参数取任一现有有效行，保证与其他地块一致。"""
    for it in search(MAIN_APP, T_MODELS):
        f = it["fields"]
        if txt(f.get("状态")) == "有效" and txt(f.get("业务表token")):
            return {"厂商": txt(f.get("厂商")), "接口地址": txt(f.get("接口地址")),
                    "模型版本": txt(f.get("模型版本")), "API KEY": txt(f.get("API KEY"))}
    return {}


def cmd_create(site: str, chat_hint: str, sub: str | None, dry: bool) -> int:
    sub = sub or site
    print(f"═══ 接入 {site}（子地块 {sub}）{'· 演练' if dry else ''} ═══\n")

    roster = find_roster(site)
    if not roster:
        print(f"{BAD} 花名册里没有「{site}」，责任人无法填充。先补花名册。")
        return 2
    chat = find_chat(chat_hint)
    if not isinstance(chat, dict):
        print(f"{BAD} 群「{chat_hint}」定位失败：{chat}")
        return 2
    print(f"   群 {chat['name']}  {chat['chat_id']}")

    plan = plan_owners(roster, chat["chat_id"])
    print("\n[人员映射]")
    for scene, r in plan.items():
        cells = " ".join(f"{k}={(r[k] or ('—', ''))[0]}"
                         for k in ("责任人", "专业经理", "地块主任", "项目总", "职能责任人"))
        print(f"   {scene:<6} {cells}")
    missing = [(s, k) for s, r in plan.items()
               for k in ("责任人", "专业经理", "地块主任", "项目总") if not r[k]]
    if missing:
        print(f"   {WARN} 缺人：{missing}（会留空，报警可能找不到接收人）")

    # 1 业务表
    biz = find_biz_table(site)
    if biz:
        app_token = biz[0]["token"]
        print(f"\n[1] 业务表已存在，复用 {biz[0]['name']}  {app_token}")
    elif dry:
        print(f"\n[1] 将从模板复制 → 摄像头智能巡检方案_{site}-V1.2")
        app_token = "<dry-run>"
    else:
        print(f"\n[1] 从模板复制…")
        r = api("POST", f"/bitable/v1/apps/{TEMPLATE_APP}/copy",
                json={"name": f"摄像头智能巡检方案_{site}-V1.2",
                      "folder_token": BIZ_FOLDER, "without_content": False})
        app_token = (r.get("app") or r)["app_token"]
        for i in range(30):
            time.sleep(3)
            try:
                api("GET", f"/bitable/v1/apps/{app_token}/tables", params={"page_size": 50})
                break
            except Exception:
                if i == 29:
                    raise
        print(f"    {app_token}")

    if dry:
        print("\n[2-4] 演练结束，未写入任何内容。去掉 --dry-run 执行。")
        return 0

    tbls = {t["name"]: t["table_id"] for t in
            api("GET", f"/bitable/v1/apps/{app_token}/tables",
                params={"page_size": 50})["items"]}
    print(f"    6 张表: {list(tbls)}")

    # Feedback collection was retired on 2026-11-15. A stale copy must not be
    # activated or silently re-opened by onboarding.
    feedback_issues = feedback_retirement_issues(api, app_token, tbls)
    if feedback_issues:
        print(f"{BAD} 反馈入口检查未通过：" + "；".join(feedback_issues))
        print("请先按取消反馈方案修正模板/业务表，再继续接入；未继续填人、绑定或启用流程。")
        return 2

    # 2 责任人
    print("\n[2] 填责任人表")
    recs = search(app_token, tbls["责任人"], page_size=50)
    for it in recs:
        scene = txt(it["fields"].get("场景分类"))
        if scene not in plan:
            print(f"    {WARN} 未知场景「{scene}」跳过")
            continue
        r = plan[scene]
        fields = {k: [{"id": r[k][1]}] for k in
                  ("责任人", "专业经理", "地块主任", "项目总", "职能责任人") if r[k]}
        fields["推送群组"] = [{"id": r["_chat"]}]
        api("PUT", f"/bitable/v1/apps/{app_token}/tables/{tbls['责任人']}/records/{it['record_id']}",
            json={"fields": fields})
        print(f"    {scene} 已填 {len(fields)-1} 个角色 + 群组")

    # 3 模型配置
    print("\n[3] 模型配置表")
    row = find_model_row(site)
    if row:
        rid = row["record_id"]
        print(f"    已有行 {rid}，补齐缺失列")
    else:
        ensure_option(T_MODELS, "标准地块", site, dry)
        ensure_option(T_MODELS, "子地块", sub, dry)
        r = api("POST", f"/bitable/v1/apps/{MAIN_APP}/tables/{T_MODELS}/records",
                json={"fields": {"标准地块": site, "子地块": sub, "状态": "有效"}})
        rid = r["record"]["record_id"]
        print(f"    新建行 {rid}")
    # 逐列写：一次性 POST 任何一列格式错会整行失败，还可能留半截记录
    cols = dict(model_defaults())
    cols["业务表token"] = app_token
    cols["业务表id"] = tbls["巡检记录"]
    for k, v in cols.items():
        if not v:
            continue
        try:
            api("PUT", f"/bitable/v1/apps/{MAIN_APP}/tables/{T_MODELS}/records/{rid}",
                json={"fields": {k: v}})
            print(f"    {OK} {k}")
        except Exception as e:
            print(f"    {BAD} {k}: {str(e)[:70]}")

    # 4 自动化
    print("\n[4] 打开自动化流程")
    wf = api("GET", f"/bitable/v1/apps/{app_token}/workflows",
             params={"page_size": 50}).get("workflows", [])
    for w in wf:
        if w["title"] in WORKFLOWS_ON and w["status"] != "Enable":
            api("PUT", f"/bitable/v1/apps/{app_token}/workflows/{w['workflow_id']}",
                json={"status": "Enable"})
            print(f"    {OK} {w['title']}")
        elif w["title"] in WORKFLOWS_ON:
            print(f"    {OK} {w['title']}（已是 Enable）")

    print(f"\n业务表: https://i0x9p41p9t7.feishu.cn/base/{app_token}")
    print("\n下一步：配巡检点位、装客户端。点位没配完，机器装了也不产生记录。")
    return 0


# ── 自检 ─────────────────────────────────────────────────

def cmd_verify(site: str) -> int:
    print(f"═══ {site} 自检 ═══\n")
    row = find_model_row(site)
    if not row:
        print(f"{BAD} 模型配置表没有这个地块")
        return 1
    f = row["fields"]
    tok = txt(f.get("业务表token"))
    tid = txt(f.get("业务表id"))
    bad = 0

    def chk(cond, label, detail=""):
        nonlocal bad
        print(f"{OK if cond else BAD} {label:<18} {detail}")
        if not cond:
            bad += 1

    chk(bool(tok), "业务表token", tok or "空")
    chk(bool(tid), "业务表id", tid or "空")
    chk(txt(f.get("状态")) == "有效", "状态", txt(f.get("状态")))
    for k in ("地块主任", "环境主管", "秩序主管", "环境专业经理", "秩序专业经理"):
        v = people(f.get(k, []))
        chk(bool(v), f"查找引用·{k}", v[0][0] if v else "空")
    if not tok:
        return 1

    tbls = {t["name"]: t["table_id"] for t in
            api("GET", f"/bitable/v1/apps/{tok}/tables", params={"page_size": 50})["items"]}
    chk(len(tbls) == 6, "业务表 6 张表", str(list(tbls)))
    feedback_issues = feedback_retirement_issues(api, tok, tbls)
    chk(not feedback_issues, "反馈入口已停用", "；".join(feedback_issues))

    duty = search(tok, tbls["责任人"], page_size=50)
    for it in duty:
        fl = it["fields"]
        scene = txt(fl.get("场景分类"))
        filled = sum(1 for k in ("责任人", "专业经理", "地块主任", "项目总", "职能责任人")
                     if people(fl.get(k, [])))
        grp = people(fl.get("推送群组", [])) or fl.get("推送群组")
        chk(filled == 5 and bool(grp), f"责任人·{scene}", f"{filled}/5 角色，群组{'有' if grp else '无'}")

    wf = api("GET", f"/bitable/v1/apps/{tok}/workflows",
             params={"page_size": 50}).get("workflows", [])
    for name in WORKFLOWS_ON:
        w = next((x for x in wf if x["title"] == name), None)
        chk(bool(w) and w["status"] == "Enable", f"流程·{name}",
            w["status"] if w else "不存在")

    # 数据一致性：已派单的记录数必须等于工单数
    recs = search(tok, tbls["巡检记录"])
    wos = search(tok, tbls["工单"])
    marked = sum(1 for r in recs if txt(r["fields"].get("复核员判定结果")) == "工单")
    if recs:
        chk(marked == len(wos), "派单数==工单数",
            f"{marked} vs {len(wos)}" + ("" if marked == len(wos) else "  自动化可能未真正生效"))
    else:
        print(f"{WARN} {'暂无巡检记录':<18} 点位配好、机器上线后再验")

    print(f"\n{'全部通过' if bad == 0 else f'{bad} 项未通过'}")
    return 0 if bad == 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["check", "create", "verify"])
    ap.add_argument("site")
    ap.add_argument("--chat", help="飞书群名，create 必填")
    ap.add_argument("--sub", help="子地块名，默认与标准地块同名")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    site, sub_hint = resolve_site(a.site)
    if a.cmd == "check":
        cmd_check(site, a.chat)
        return 0
    if a.cmd == "verify":
        return cmd_verify(site)
    if not a.chat:
        return ap.error("create 需要 --chat 指定推送群")
    return cmd_create(site, a.chat, a.sub or sub_hint, a.dry_run)


if __name__ == "__main__":
    sys.exit(main())
