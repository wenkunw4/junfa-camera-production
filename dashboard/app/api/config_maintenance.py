"""管理员维护终端配置；请求只提交有改动的字段。"""
import json
import re
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from pymysql.err import IntegrityError

from .. import db
from . import model_eval, model_library as library
from .client_releases import router as client_releases_router
from .management import require_management_admin
from .point_maintenance import _vault

router = APIRouter(prefix="/api/manage/config", dependencies=[Depends(require_management_admin)])
router.include_router(client_releases_router)
router.include_router(library.router)
router.include_router(model_eval.router)
PLOT, SUB = "标准地块", "子地块"
PUSH_GROUP = "推送群"
SITE_SCOPED = {"models", "releases", "roster"}
PLOT_CONFIG = SITE_SCOPED | {"sites"}
COLUMNS = {
    "sites": {PLOT:"plot", SUB:"sub_plot", "是否启用":"is_enabled", "推送群":"push_group_json"},
    "templates": {"摄像头厂家":"brand", "路径前缀":"path_prefix", "码流后缀":"stream_suffix"},
}
FIELDS = {
    "sites": ["项目", *COLUMNS["sites"]], "templates": list(COLUMNS["templates"]),
    "rules": ["规则编码","场景","巡检标签","摄像头位置分类","业务判定标准","客户端输出要求","工作开始时间","工作时长","记录方式","状态","职能负责人","复核人员"],
    "models": [PLOT,SUB,PUSH_GROUP,"厂商","模型版本","接口地址","API KEY","超时秒数","每分钟配额","并发上限","todesk远程信息","状态"],
    "releases": [PLOT,SUB,"目标版本","安装包URL","SHA256","是否升级","中台接入码","备注"],
    "roster": [PLOT,"项目总姓名","地块主任姓名","地块环境主管姓名","地块秩序主管姓名"],
}
SECRET = {"API KEY","todesk远程信息","ip/电脑密码/摄像头账号/密码","中台接入码"}
STRUCTURED = {"推送群","信息人员","智能化责任人","复核人员","职能负责人"}
TABLE = {"sites":"ai_inspection_site","templates":"ai_inspection_rtsp_template","rules":"ai_inspection_rule"}
IDENT = {"sites":"id","templates":"brand"}


def scope(kind):
    if kind not in FIELDS:
        raise HTTPException(404, "配置栏目不存在")
    table = TABLE.get(kind, "ai_inspection_config_row")
    condition = "1=1" if kind in COLUMNS else "is_deleted=0"
    args = ()
    if kind == "rules":
        from ai_inspection_server.app.inspection_tags import LEGACY_CODE
        condition += " AND rule_code<>%s"
        args = (LEGACY_CODE,)
    if table == "ai_inspection_config_row":
        condition += " AND table_key=%s"
        args = (kind,)
    return table, IDENT.get(kind,"record_id"), condition, args


class Edit(BaseModel):
    key: str = ""
    version: str = ""
    changes: dict[str,str] = Field(max_length=100)


def fields_for(kind, row, vault):
    if not row:
        return {}
    if kind in COLUMNS:
        return {label:row[col] for label,col in COLUMNS[kind].items()}
    if kind == "rules":
        return {**json.loads(row["fields_json"]), "巡检标签": row["tag"] or row["scene"]}
    return vault.open(row["fields_enc"])


def labels(kind, fields):
    if kind == "roster":
        return list(dict.fromkeys(FIELDS[kind]+sorted(set(fields)-{"序号","SourceID","项目"})))
    return FIELDS[kind]


def push_group_ids(raw):
    from ai_inspection_server.app.cells import id_list

    return id_list(json.loads(raw)) if raw else []


def model_site(conn, plot, sub, *, lock=False):
    return db.one(conn, "SELECT id,push_group_json FROM ai_inspection_site WHERE plot=%s AND sub_plot=%s"
                  + (" FOR UPDATE" if lock else ""), (plot, sub))


def push_group_value(value):
    ids = list(dict.fromkeys(re.split(r"[\s,，]+", value.strip()))) if value.strip() else []
    if any(not re.fullmatch(r"oc_[A-Za-z0-9_-]{1,125}", chat_id) for chat_id in ids):
        raise HTTPException(422, "推送群请输入以 oc_ 开头的飞书群 ID，多个群每行填写一个")
    return [{"id": chat_id} for chat_id in ids]


@router.get("/{kind}")
def records(kind: str, request: Request):
    from ai_inspection_server.app import digital_scope
    table, ident, condition, args = scope(kind)
    cols = {"sites":"plot,sub_plot","rules":"scene,rule_code,tag,fs_status","templates":"path_prefix,stream_suffix"}.get(kind,"plot,sub_plot")
    with db.session(request.app.state.cfg.db,autocommit=True) as conn:
        if kind == "models":
            from ai_inspection_server.app import model_thinking
            model_items = library.catalog(conn)
            rows = db.query(conn, "SELECT m.record_id AS item_key,m.plot,m.sub_plot,m.fields_enc,s.id AS site_id,s.push_group_json "
                                  "FROM ai_inspection_config_row m LEFT JOIN ai_inspection_site s "
                                  "ON s.plot=m.plot AND s.sub_plot=m.sub_plot "
                                  "WHERE m.table_key=%s AND m.is_deleted=0 ORDER BY m.plot,m.sub_plot", args)
            vault = _vault()
            for row in rows:
                fields = vault.open(row.pop("fields_enc"))
                from ai_inspection_server.app.cells import field
                provider, model, key = (field(fields, label) for label in ("厂商","模型版本","API KEY"))
                status = field(fields, "状态")
                row["model_name"] = model
                row["provider"] = provider
                row["model_id"] = fields.get(library.LINK,"")
                address = field(fields,"接口地址")
                row["model_status"] = ("已停用" if status and status != "有效" else
                                       "本机直连" if model_thinking.direct(fields, model_items) else
                                       "已配置" if provider and model and key and address.startswith("https://") else
                                       "配置不完整" if provider or model or key else "未配置")
                count = len(push_group_ids(row.pop("push_group_json")))
                row["push_group_status"] = f"已配置 {count} 个群" if count else "未配置"
            configured = {(r["plot"], r["sub_plot"]) for r in rows}
            for site in db.query(conn, "SELECT id,plot,sub_plot,push_group_json FROM ai_inspection_site ORDER BY plot,sub_plot"):
                if (site["plot"], site["sub_plot"]) not in configured:
                    count = len(push_group_ids(site["push_group_json"]))
                    rows.append(dict(plot=site["plot"], sub_plot=site["sub_plot"], site_id=site["id"], model_status="未配置",
                                     push_group_status=f"已配置 {count} 个群" if count else "未配置"))
        elif kind == "releases":
            from ai_inspection_server.app.cells import field

            rows = db.query(conn, "SELECT record_id AS item_key,plot,sub_plot,fields_enc "
                                  "FROM ai_inspection_config_row WHERE table_key=%s AND is_deleted=0 ORDER BY plot,sub_plot", args)
            for row in rows:
                fields = _vault().open(row.pop("fields_enc"))
                row.update(cur_version=field(fields, "当前版本"), target_version=field(fields, "目标版本"),
                           upgrade_result=field(fields, "升级结果"))
        else:
            rows = db.query(conn,f"SELECT {ident} AS item_key,{cols} FROM {table} WHERE {condition} ORDER BY {cols}",args)
        if kind in PLOT_CONFIG:
            from ai_inspection_server.app.plot_projects import mapping
            projects = mapping(conn)
            for item in rows:
                item["project"] = projects.get(item["plot"], "")
        return digital_scope.filter_plots(rows, digital_scope.plots(conn)) if kind in PLOT_CONFIG else rows


@router.get("/{kind}/form")
def form(kind: str, request: Request, key: str = ""):
    from ai_inspection_server.app import digital_scope
    from ai_inspection_server.app.cells import text
    table, ident, condition, args = scope(kind)
    vault = _vault()
    with db.session(request.app.state.cfg.db,autocommit=True) as conn:
        row = db.one(conn,f"SELECT * FROM {table} WHERE {condition} AND {ident}=%s",args+(key,)) if key else None
        allowed = digital_scope.plots(conn) if kind in PLOT_CONFIG else None
        if key and (not row or (allowed is not None and row["plot"] not in allowed)):
            raise HTTPException(404,"配置已不存在")
        fields = fields_for(kind,row,vault)
        if kind == "models" and row:
            site = model_site(conn, row["plot"], row["sub_plot"])
            fields[PUSH_GROUP] = push_group_ids(site["push_group_json"]) if site else []
        if kind == "sites" and row:
            project = db.one(conn, "SELECT project FROM ai_inspection_plot_project WHERE plot=%s", (row["plot"],))
            fields["项目"] = project["project"] if project else ""
        available = labels(kind,fields)
        if not key and kind == "roster":
            sample = db.one(conn,f"SELECT fields_enc FROM {table} WHERE {condition} ORDER BY id LIMIT 1",args)
            if sample:
                available = labels(kind,fields_for(kind,sample,vault))
        items = []
        rule_criteria = rule_shell = ""
        if kind == "rules":
            from ai_inspection_server.app import rule_prompts
            rule_criteria, rule_shell, _ = rule_prompts.extract_rule_parts(fields)
        for label in available:
            val = fields.get(label)
            group_input = kind == "models" and label == PUSH_GROUP
            structured = not group_input and (label in STRUCTURED or "(人员" in label)
            if kind == "sites" and label == "推送群" and val:
                val=json.loads(val)
            if kind == "rules" and label == "业务判定标准":
                value = rule_criteria
            elif kind == "rules" and label == "客户端输出要求":
                value = rule_shell
            else:
                value = "\n".join(val or []) if group_input else (
                    json.dumps(val,ensure_ascii=False,indent=2) if structured and val else text(val))
            items.append(dict(label=label,value="" if label in SECRET else value,secret=label in SECRET,
                              structured=structured,group_input=group_input,
                              collapsible=bool(kind == "rules" and label == "客户端输出要求"),
                              prompt_shared=bool(kind == "rules" and label == "业务判定标准"),
                              locked=bool(key and label in (PLOT,SUB,"规则编码","摄像头厂家"))))
        impact = None
        if kind == "rules" and row:
            from ai_inspection_server.app.inspection_tags import effective_codes
            counts = db.query(conn, "SELECT rule_code,rule_codes_json,COUNT(*) AS n FROM ai_inspection_point "
                              "WHERE is_deleted=0 GROUP BY rule_code,rule_codes_json")
            impact = sum(int(r["n"]) for r in counts if row["rule_code"] in effective_codes(r))
        sites = []
        if not key and kind in SITE_SCOPED:
            site_columns = "plot,sub_plot,push_group_json" if kind == "models" else "plot,sub_plot"
            sites = db.query(conn, f"SELECT {site_columns} FROM ai_inspection_site ORDER BY plot,sub_plot")
            if kind == "models":
                for site in sites:
                    site["push_groups"] = "\n".join(push_group_ids(site.pop("push_group_json")))
            from ai_inspection_server.app.plot_projects import mapping
            projects = mapping(conn)
            for site in sites:
                site["project"] = projects.get(site["plot"], "")
    return dict(fields=items,version=vault.digest(fields),impact=impact,sites=digital_scope.filter_plots(sites, allowed))


@router.post("/{kind}")
def save(kind: str, body: Edit, request: Request):
    from ai_inspection_server.app import clock, digital_scope, sync, db as hub
    from ai_inspection_server.app.cells import text
    from ai_inspection_server.app.config_source import database_owned
    table, ident, condition, args = scope(kind)
    if getattr(request.app.state,"point_preview",False) or request.headers.get("X-Admin-Intent")!="maintain-config" or request.headers.get("Sec-Fetch-Site")=="cross-site":
        raise HTTPException(403,"请从已启用维护的管理后台保存")
    if kind == "releases" and database_owned("releases"):
        raise HTTPException(409, "请在客户端版本发布页面选中终端后发布升级")
    vault = _vault()
    with db.session(request.app.state.cfg.db) as conn:
        site = None
        presets = library.catalog(conn, True) if kind=="models" and library.LINK in body.changes else {}
        if kind == "models" and body.key:
            current_site = db.one(conn, f"SELECT plot,sub_plot FROM {table} WHERE {condition} AND {ident}=%s",
                                  args+(body.key,))
            if current_site:
                # Feishu sync also locks the site before updating its model row.
                site = model_site(conn, current_site["plot"], current_site["sub_plot"], lock=True)
        row = db.one(conn,f"SELECT * FROM {table} WHERE {condition} AND {ident}=%s FOR UPDATE",args+(body.key,)) if body.key else None
        fields = fields_for(kind,row,vault)
        if kind == "models" and row:
            if not current_site or (row["plot"], row["sub_plot"]) != (current_site["plot"], current_site["sub_plot"]):
                raise HTTPException(409,"配置已有变更，请重新打开")
            fields[PUSH_GROUP] = push_group_ids(site["push_group_json"]) if site else []
        if kind == "sites" and row:
            project = db.one(conn, "SELECT project FROM ai_inspection_plot_project WHERE plot=%s FOR UPDATE", (row["plot"],))
            fields["项目"] = project["project"] if project else ""
        if (body.key and not row) or body.version != vault.digest(fields):
            raise HTTPException(409,"配置已有变更，请重新打开")
        permitted = set(labels(kind,fields))
        if kind == "rules":
            permitted.add("Prompts")
        if kind=="roster" and not row:
            sample=db.one(conn,f"SELECT fields_enc FROM {table} WHERE {condition} ORDER BY id LIMIT 1",args)
            if sample:
                permitted.update(labels(kind,fields_for(kind,sample,vault)))
        if kind=="models":
            permitted.add(library.LINK)
            previous = text(fields.get("接口地址"))
        model_groups = None
        for label,value in body.changes.items():
            if label not in permitted or (row and label in (PLOT,SUB,"规则编码","摄像头厂家")):
                raise HTTPException(422,"包含不可修改的字段")
            if kind == "models" and label == PUSH_GROUP:
                model_groups = push_group_value(value)
                continue
            if label in STRUCTURED or "(人员" in label:
                try:
                    value=json.loads(value or "[]")
                    if not isinstance(value,list) or any(not isinstance(v,dict) or not v.get("id") for v in value):
                        raise ValueError()
                except ValueError:
                    raise HTTPException(422,f"{label} 需要包含 id 的 JSON 数组") from None
            fields[label]=value
        if kind=="models":
            library.bind(fields,body.changes,presets,previous)
        if kind == "releases" and text(fields.get("是否升级")) == "是":
            url = urlsplit(text(fields.get("安装包URL")))
            if not (url.scheme in ("http","https") and url.hostname and text(fields.get("目标版本"))
                    and re.fullmatch(r"[0-9a-fA-F]{64}",text(fields.get("SHA256")))):
                raise HTTPException(422,"启用升级需要目标版本、安装包 HTTP(S) 地址和 64 位 SHA256")
        if kind == "models" and not row and not all(text(fields.get(k)) for k in ("厂商","模型版本")):
            raise HTTPException(422,"请填写模型厂商和模型版本")
        now=clock.now()
        plot,sub=text(fields.get(PLOT)),text(fields.get(SUB))
        if kind in ("sites","models","roster","releases") and (not plot or max(len(plot),len(sub))>64):
            raise HTTPException(422,"请填写有效的标准地块，地块名称最多 64 字")
        allowed = digital_scope.plots(conn) if kind in PLOT_CONFIG else None
        if allowed is not None and plot not in allowed and (kind != "sites" or row):
            raise HTTPException(404, "该地块不在数字摄像头项目范围")
        if allowed is not None and plot not in allowed and kind == "sites" and not row:
            existing = db.one(conn, "SELECT plot,sub_plot FROM ai_inspection_site WHERE plot=%s AND sub_plot=%s", (plot,sub))
            if existing and (existing["plot"],existing["sub_plot"]) == (plot,sub):
                digital_scope.include_plot(conn, plot)
                return {"ok":True, "existing_site":True}
        if not row and kind in SITE_SCOPED:
            if kind == "roster":
                registered = db.one(conn, "SELECT id FROM ai_inspection_site WHERE plot=%s LIMIT 1", (plot,))
            elif kind == "models":
                site = registered = model_site(conn, plot, sub, lock=True)
            else:
                registered = db.one(conn, "SELECT id FROM ai_inspection_site WHERE plot=%s AND sub_plot=%s", (plot,sub))
            if not registered:
                raise HTTPException(422, "请从基础数据选择已登记的地块")
        if model_groups is not None:
            if not site:
                raise HTTPException(422, "请先在地块与子地块中登记对应地块")
            hub.update(conn, "ai_inspection_site", {
                "push_group_json": json.dumps(model_groups, ensure_ascii=False), "updated_at": now,
            }, "id=%s", (site["id"],))
            if row and set(body.changes) == {PUSH_GROUP}:
                sync.bump_site(conn, plot, sub)
                return {"ok": True}
        if kind == "models":
            fields.pop(PUSH_GROUP, None)
        if kind in COLUMNS:
            values={col:fields.get(label,"") for label,col in COLUMNS[kind].items()}
            if kind=="sites":
                from ai_inspection_server.app.cutover_sync import DEFAULT_SITE_CHANNEL, inherited_tw_owner_id
                flag=str(fields.get("是否启用",1))
                if flag not in ("0","1"):
                    raise HTTPException(422,"是否启用请填写 1 或 0")
                values.update(plot=plot,sub_plot=sub,is_enabled=int(flag),updated_at=now)
                if "推送群" in body.changes:
                    values["push_group_json"]=json.dumps(fields["推送群"],ensure_ascii=False)
                if not row:
                    values["channel"]=DEFAULT_SITE_CHANNEL
                    values["tw_owner_id"]=inherited_tw_owner_id(conn, plot)
                    values["created_at"]=now
            elif not values["brand"] or not values["path_prefix"].startswith("/"):
                raise HTTPException(422,"请填写厂家及以 / 开头的路径前缀")
        else:
            values=dict(content_hash=vault.digest(sync._stable(kind,fields)),synced_at=now)
            if kind=="rules":
                from ai_inspection_server.app import rule_prompts
                from ai_inspection_server.app.inspection_tags import LEGACY_CODE, LEGACY_CODES, SHELL, normalize_tag
                if "业务判定标准" in body.changes and not body.changes["业务判定标准"].strip():
                    raise HTTPException(422, "业务判定标准不能为空")
                # 新增规则无需手写 JSON 规范。兼容旧表完整 Prompts 和已自定义的单标签模板。
                if not row and "业务判定标准" in body.changes and not text(fields.get("客户端输出要求")):
                    fields["客户端输出要求"] = SHELL
                # 若仅修改了两段之一，先补齐另一段（兼容尚未执行拆分脚本的存量规则）
                if ("业务判定标准" in body.changes or "客户端输出要求" in body.changes) and "Prompts" not in body.changes:
                    prev_criteria, prev_shell, _ = rule_prompts.extract_rule_parts(fields_for(kind, row, vault))
                    if "业务判定标准" not in body.changes and not rule_prompts.multiline_text(fields.get("业务判定标准")):
                        fields["业务判定标准"] = prev_criteria
                    if "客户端输出要求" not in body.changes and not rule_prompts.multiline_text(fields.get("客户端输出要求")):
                        fields["客户端输出要求"] = prev_shell
                if "Prompts" in body.changes and "业务判定标准" not in body.changes:
                    fields.pop("业务判定标准", None)
                    fields.pop("客户端输出要求", None)
                fields = rule_prompts.sync_rule_fields(fields)
                code=text(fields.get("规则编码"))
                need = ("场景", "摄像头位置分类") if not row else ("场景",)
                if not code or not all(text(fields.get(k)) for k in need) or not rule_prompts.raw_prompt_text(fields):
                    raise HTTPException(422,"规则编码、场景和业务判定标准均为必填" + ("，新增规则须填写位置分类" if not row else ""))
                if not row and db.one(conn,"SELECT id FROM ai_inspection_rule WHERE rule_code=%s AND is_deleted=0 FOR UPDATE",(code,)):
                    raise HTTPException(409,"规则编码已存在")
                if len(code) > 64:
                    raise HTTPException(422, "规则编码不能超过 64 个字符")
                if code == LEGACY_CODE:
                    raise HTTPException(422,"该编码已拆分并保留用于历史记录")
                if (code in LEGACY_CODES and text(fields.get("状态")) == "无效"
                        and db.one(conn, "SELECT id FROM ai_inspection_rule WHERE rule_code=%s "
                                         "AND is_deleted=0 AND fs_status<>'无效'", (LEGACY_CODE,))):
                    raise HTTPException(409, f"旧规则 {LEGACY_CODE} 仍在使用此标签，请在点位列表调整绑定")
                tag = normalize_tag(text(fields.pop("巡检标签", text(fields["场景"]))))
                if not tag or len(tag) > 128 or any(ord(ch)<32 for ch in tag):
                    raise HTTPException(422,"巡检标签须为 1 至 128 个字符")
                if db.one(conn, "SELECT id FROM ai_inspection_rule WHERE tag=%s AND record_id<>%s FOR UPDATE",
                          (tag, body.key)):
                    raise HTTPException(409, "巡检标签已存在，请换一个名称")
                values=dict(content_hash=vault.digest(sync._stable(kind,fields)),synced_at=now)
                values.update(tag=tag,rule_code=code,scene=text(fields["场景"]),fs_status=text(fields.get("状态")),fields_json=json.dumps(fields,ensure_ascii=False))
            else:
                if not row and db.one(conn,f"SELECT id FROM {table} WHERE {condition} AND plot=%s AND sub_plot=%s FOR UPDATE",args+(plot,sub)):
                    raise HTTPException(409,"该地块已有配置")
                values.update(plot=plot,sub_plot=sub,table_key=kind,fields_enc=vault.seal(fields))
            if not row:
                values["record_id"]="cfg_"+uuid4().hex
        try:
            if row:
                hub.update(conn,table,values,f"{ident}=%s AND {condition}",(body.key,)+args)
            else:
                hub.insert(conn,table,values)
                if kind == "sites":
                    from ai_inspection_server.app.cutover_sync import sync_dash_cutover
                    sync_dash_cutover(conn, plot, sub)
        except IntegrityError as exc:
            if exc.args[0]==1062:
                raise HTTPException(409,"该配置已存在") from None
            raise
        if kind == "sites" and "项目" in body.changes:
            project_name = text(fields["项目"])
            if not project_name or len(project_name) > 128:
                raise HTTPException(422, "项目名称须为 1 至 128 个字符")
            hub.upsert(conn, "ai_inspection_plot_project", [dict(plot=plot, project=project_name)], update_cols=["project"])
        if kind=="sites" and not row and allowed is not None:
            digital_scope.include_plot(conn, plot)
        if kind!="templates":
            sync.bump_site(conn,"*" if kind=="rules" else plot,"*" if kind in ("rules","roster") else sub)
    return {"ok":True}
