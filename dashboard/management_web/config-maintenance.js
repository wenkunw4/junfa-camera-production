"use strict";
const $ = id => document.getElementById(id);
const sections = {
  rules:["巡检规则",["巡检标签","规则名称","规则编码","状态"],["tag","scene","rule_code","fs_status"]],
  sites:["地块与子地块",["标准地块","子地块"],["plot","sub_plot"]],
  models:["模型与远程维护",["标准地块","子地块","厂商","模型","模型配置","推送群"],["plot","sub_plot","provider","model_name","model_status","push_group_status"]],
  roster:["地块人员名册",["标准地块"],["plot"]],
  releases:["客户端版本发布",["标准地块","子地块","当前版本（飞书）","目标版本","升级结果（飞书）"],["plot","sub_plot","cur_version","target_version","upgrade_result"]],
  templates:["厂家 RTSP 模板",["厂家","路径前缀","码流后缀"],["item_key","path_prefix","stream_suffix"]]
};
const isLibrary=new URLSearchParams(location.search).get("kind")==="library";
const kind = isLibrary?"models":new URLSearchParams(location.search).get("kind");
let definitions=[];
const postJSON=data=>({method:"POST",headers:{"Content-Type":"application/json","X-Admin-Intent":"maintain-config"},body:JSON.stringify(data)});
const [title, headings, columns] = sections[kind];
const hasProjects = !isLibrary && columns.includes("plot");
if (hasProjects) {
  headings.unshift("项目");
  columns.unshift("project");
  $("config-project-label").hidden = $("config-plot-label").hidden = false;
}
const url = "/api/manage/config/"+kind;
const configForm = $("editor").querySelector("form");
let rows=[], currentKey="", version="", generation=0, saving=false;
async function api(path="",options={}) {
  const response=await fetch(path.startsWith("/api/") ? path : url+path,{cache:"no-store",...options});
  if(!response.ok) {
    const error=await response.json().catch(()=>({}));
    throw new Error(typeof error.detail==="string"?error.detail:"配置请求失败，请重试");
  }
  return response.json();
}
function render() {
  const body=$("config-rows");
  body.replaceChildren();
  const query=$("filter").value.trim().toLowerCase();
  const scope=hasProjects?standardPlotScope(rows,$("config-project"),$("config-plot")):rows;
  const matches=scope.filter(row=>
    columns.some(k=>String(row[k]??"").toLowerCase().includes(query)));
  for(const row of matches) {
    const tr=body.insertRow();
    for(const k of columns) tr.insertCell().textContent=row[k] || "—";
    const btn=document.createElement("button");
    btn.className="secondary"; btn.textContent=row.item_key ? "编辑" : "配置";
    btn.onclick=()=>openEditor(String(row.item_key || ""),row);
    if(kind==="models"){
      const pick=document.createElement("button");
      pick.className="primary";pick.textContent="选模型";
      pick.onclick=()=>openEditor(String(row.item_key||""),row,true);
      tr.cells[columns.indexOf("model_name")].append(document.createElement("br"),pick);
    }
    const actions = tr.insertCell();
    actions.append(btn);
    if (kind==="models") {
      for (const [label,field] of [["改 Key","API KEY"],["改群 ID","推送群"]]) {
        if ((field==="API KEY" && !row.item_key) || (field==="推送群" && !row.site_id)) continue;
        const quick = document.createElement("button");
        quick.type="button"; quick.className="secondary"; quick.textContent=label;
        quick.onclick=()=>editModelInline(tr,row,field);
        actions.append(quick);
      }
    }
  }
  $("message").textContent="共 "+matches.length+" 条";
}
async function editModelInline(tr,row,field) {
  const next = tr.nextElementSibling;
  if (next?.classList.contains("model-inline-edit")) next.remove();
  const editor = tr.parentNode.insertRow(tr.sectionRowIndex+1);
  editor.className="model-inline-edit";
  const cell = editor.insertCell();
  cell.colSpan=columns.length+1;
  const form = document.createElement("form");
  const label = document.createElement("label");
  label.textContent=field;
  const secret=field==="API KEY";
  const input=document.createElement(secret?"input":"textarea");
  if (secret) {
    input.type="password"; input.autocomplete="new-password"; input.required=true;
  } else {
    input.rows=2; input.placeholder="每行一个群 ID，清空后保存可取消推送";
  }
  label.append(input);
  const save=document.createElement("button");
  save.type="submit"; save.className="primary"; save.textContent="保存";
  const cancel=document.createElement("button");
  cancel.type="button"; cancel.className="secondary"; cancel.textContent="取消";
  cancel.onclick=()=>editor.remove();
  const status=document.createElement("span");
  status.setAttribute("role","status");
  form.append(label,save,cancel,status);
  cell.append(form);
  save.disabled=true;
  try {
    const useSite = !secret;
    const key = String(useSite ? row.site_id : row.item_key);
    const endpoint = useSite ? "/api/manage/config/sites" : url;
    const data=await api(endpoint+"/form?key="+encodeURIComponent(key));
    const value = data.fields.find(item=>item.label===field)?.value || "";
    if (useSite && value) {
      input.value = JSON.parse(value).map(group=>group.id || group).join("\n");
    } else input.value=value;
    save.disabled=false;
    input.focus();
    form.onsubmit=async event=>{
      event.preventDefault();
      save.disabled=true;
      status.textContent="正在保存…";
      try {
        const ids = useSite ? input.value.split(/\r?\n/).map(id=>id.trim()).filter(Boolean) : [];
        if (ids.some(id=>!/^oc_[A-Za-z0-9_-]{1,125}$/.test(id))) throw new Error("请每行填写一个以 oc_ 开头的飞书群 ID");
        const entered = useSite ? JSON.stringify([...new Set(ids)].map(id=>({id}))) : input.value;
        await api(endpoint,{method:"POST",headers:{"Content-Type":"application/json","X-Admin-Intent":"maintain-config"},
          body:JSON.stringify({key,version:data.version,changes:{[field]:entered}})});
        await refresh();
        $("message").textContent="已保存 "+row.plot+" / "+row.sub_plot+" 的"+field;
      } catch (error) {
        status.textContent=error.message;
        save.disabled=false;
      }
    };
  } catch (error) { status.textContent=error.message; }
}

async function refresh() {
  if(isLibrary){
    definitions=await api("/catalog?include_existing=true");
    drawLibrary();
    $("add").disabled=false;
    return;
  }
  rows=await api();
  if(kind==="models") definitions=await api("/catalog");
  render(); $("add").disabled=false;
}
const modelFields = new Set(["厂商","模型版本","接口地址","API KEY","超时秒数","每分钟配额","并发上限"]);
const modelTabs = $("model-tabs");
function selectModelTab(tab) {
  for (const button of modelTabs.querySelectorAll("button")) {
    button.setAttribute("aria-pressed", String(button.dataset.modelTab===tab));
  }
  for (const field of $("fields").querySelectorAll("[data-model-panel]")) {
    field.hidden = field.dataset.modelPanel!==tab;
  }
}
modelTabs.addEventListener("click", event => {
  const tab = event.target.closest("[data-model-tab]");
  if (tab) selectModelTab(tab.dataset.modelTab);
});
configForm.addEventListener("invalid", event => {
  if (kind==="models") {
    const panel = event.target.closest("[data-model-panel]");
    selectModelTab(panel?.dataset.modelPanel || "site");
  }
}, true);

async function openEditor(key,initialSite,choose=false) {
  const seq=++generation;
  $("caption").textContent=(key?"编辑":"新增")+title;
  $("fields").replaceChildren(); $("error").textContent=""; $("impact").textContent="正在读取配置…";
  $("save").disabled=true; $("editor").showModal();
  try {
    const data=await api("/form?key="+encodeURIComponent(key));
    if(seq!==generation || !$("editor").open) return;
    currentKey=key; version=data.version;
    $("impact").textContent=data.impact!=null?"已关联 "+data.impact+" 个点位":"";
    const useSiteList = !key && ["models", "releases", "roster"].includes(kind);
    const plots = [...new Set(data.sites.map(site=>site.plot))];
    for(const f of data.fields) {
      const label=document.createElement("label"); label.textContent=f.label;
      if (kind==="models") label.dataset.modelPanel=modelFields.has(f.label)?"model":"site";
      const large=f.structured || f.group_input || f.label==="Prompts" || f.prompt_shared || f.collapsible;
      let choices={"是否启用":[["1","启用"],["0","停用"]],"是否升级":[["","未设置"],["否","否"],["是","是"]]}[f.label];
      if (useSiteList && f.label==="标准地块") {
        choices=[["","请选择标准地块"], ...plots.map(plot=>[plot,plot])];
      }
      if (useSiteList && f.label==="子地块") choices=[];
      const input=document.createElement(choices?"select":large?"textarea":"input");
      if(choices) for(const [value,name] of choices) input.add(new Option(name,value));
      if(large){
        input.rows=f.prompt_shared?12:(f.collapsible?8:(f.label==="Prompts"?7:3));
        label.className="point-wide";
      }
      if(f.secret){ input.type="password"; input.autocomplete="new-password"; input.placeholder=key?"留空保留原值":"请输入"; }
      if(f.structured) input.placeholder='[{"id":"…"}]';
      if(f.group_input) {
        input.placeholder="请输入以 oc_ 开头的飞书群 ID";
        input.spellcheck=false;
      }
      input.value=f.label==="是否启用" && !key?"1":f.value;
      input.dataset.original=f.value; input.name=f.label; input.disabled=f.locked;
      if(f.label==="巡检标签"){
        input.maxLength=128;
        input.placeholder="默认使用规则名称，标签不可重复";
      }
      if(kind==="rules" && f.label==="场景")label.textContent="规则名称";
      label.append(input);
      if(f.prompt_shared) {
        const help=document.createElement("small");
        help.textContent="仅填写本标签的违规条件与豁免项。多标签巡检会将各项标准一起交给模型。";
        label.append(help);
      }
      if(f.group_input) {
        const help=document.createElement("small");
        help.textContent="多个群可每行填一个。清空并保存会取消该地块的报警群推送。";
        label.append(help);
      }
      if(f.collapsible) {
        label.firstChild.textContent="画框与输出格式";
        const details=document.createElement("details");
        details.className="point-wide rule-shell-box";
        const summary=document.createElement("summary");
        summary.textContent="单标签画框与输出格式（点击展开）";
        const help=document.createElement("small");
        help.textContent="新增规则时留空会自动填入单标签输出格式。多标签巡检使用统一的分项输出格式，AI 审核只读取业务判定标准。";
        label.append(help);
        details.append(summary, label);
        $("fields").append(details);
      } else {
        $("fields").append(label);
      }
    }
    if (useSiteList) {
      const form = configForm;
      const plot = form.elements["标准地块"];
      const sub = form.elements["子地块"];
      const groups = form.elements["推送群"];
      const updateGroups = () => {
        if (!groups || !sub) return;
        const site=data.sites.find(site=>site.plot===plot.value && site.sub_plot===sub.value);
        groups.value=groups.dataset.original=site?.push_groups || "";
      };
      const updateSubplots = () => {
        if (!sub) return;
        const options = data.sites.filter(site=>site.plot===plot.value);
        sub.replaceChildren(...options.map(site=>new Option(site.sub_plot || "无子地块",site.sub_plot)));
        sub.disabled = !options.length;
        updateGroups();
      };
      const projectLabel = document.createElement("label");
      projectLabel.textContent = "项目";
      const project = document.createElement("select");
      const names = [...new Set(data.sites.map(site=>site.project).filter(Boolean))].sort((a,b)=>a.localeCompare(b,"zh"));
      project.replaceChildren(new Option("所有项目",""),...names.map(name=>new Option(name,name)));
      projectLabel.append(project);
      plot.closest("label").before(projectLabel);
      project.onchange = () => {
        const names = [...new Set(data.sites.filter(site=>!project.value || site.project===project.value).map(site=>site.plot))];
        plot.replaceChildren(...names.map(name=>new Option(name,name)));
        updateSubplots();
      };
      if (initialSite) plot.value=initialSite.plot;
      plot.required=true;
      plot.onchange=updateSubplots;
      if (sub) sub.onchange=updateGroups;
      updateSubplots();
      if (initialSite && sub) { sub.value=initialSite.sub_plot; updateGroups(); }
      if (!plots.length) {
        $("error").textContent="请先在「基础数据 → 地块与子地块」登记地块。";
        return;
      }
    }
    if (kind==="models") {
      modelTabs.hidden = false;
      addPicker(initialSite);
      selectModelTab(choose?"model":"site");
    }
    $("save").disabled=false;
  } catch(error) { $("error").textContent=error.message; }
}
$("title").textContent=document.title=title;
$("hint").textContent=kind==="templates"?"模板用于生成点位地址，现有点位在重新保存时应用。":
  kind==="rules"?"每条规则对应一个唯一标签。改名会同步到已关联的点位，点位可在摄像头点位维护中批量调整。":
  kind==="models"?"模型库统一维护厂商与接口。每个子地块单独使用自己的 API Key、推送群和远程信息。":"";
for(const text of [...headings,"操作"]){const th=document.createElement("th");th.textContent=text;$("head").append(th);}
$("add").onclick=()=>openEditor("");
$("close").onclick=()=>{if(!saving)$("editor").close();};
$("editor").oncancel=e=>{if(saving)e.preventDefault();};
$("editor").onclose=()=>{generation++;modelTabs.hidden=true;$("fields").replaceChildren();};
$("filter").oninput=render;
$("config-project").onchange=()=>{$("config-plot").value="";render();};
$("config-plot").onchange=render;
configForm.onsubmit=async e=>{
  e.preventDefault(); if(saving)return;
  const changes={};
  for(const input of $("fields").querySelectorAll("input,textarea,select")) {
    if(input.name && !input.disabled && input.value!==input.dataset.original) changes[input.name]=input.value;
  }
  const picked=definitions.find(d=>d.id===$("model-choice")?.value);
  if(kind==="models" && picked && ($("model-choice").dataset.changed==="yes" || !currentKey)){
    Object.assign(changes,{"巡检模型ID":picked.id,"厂商":picked.provider,"模型版本":picked.model,"接口地址":picked.base});
  }
  if(kind==="models" && !picked && $("model-choice")?.dataset.changed==="yes")changes["巡检模型ID"]="";
  if(!Object.keys(changes).length){$("error").textContent="请先修改字段";return;}
  saving=true; $("save").disabled=true; $("error").textContent="正在保存…";
  try{
    await api("",{method:"POST",headers:{"Content-Type":"application/json","X-Admin-Intent":"maintain-config"},body:JSON.stringify({key:currentKey,version,changes})});
    $("editor").close(); await refresh();
  }catch(error){($("editor").open?$("error"):$("message")).textContent=error.message;}
  finally{saving=false;$("save").disabled=false;}
};
if(isLibrary) {
  $("title").textContent=document.title="大模型管理";
  const evaluate=document.createElement("button");
  evaluate.textContent="巡检模型评测";
  evaluate.onclick=async()=>{
    evaluate.disabled=true;
    try {
      const {openEvaluation}=await import("./model-eval.js");
      await openEvaluation({api,postJSON,definitions});
    } catch(error){ $("message").textContent=error.message; }
    finally { evaluate.disabled=false; }
  };
  $("add").before(evaluate);
  $("add").textContent="新增模型";$("add").onclick=()=>definitionDialog();
  const block=document.createElement("section");block.id="model-library";
  $("hint").textContent="统一管理视觉模型的厂商、模型 ID 和接口地址。已有独立模型存入模型库后可供选择，原配置保持不变。";
  $("generic-config").querySelector(".table-scroll").remove();
  $("generic-config").append(block);
  $("filter").placeholder="搜索名称、厂商、模型 ID 或接口";
  $("filter").oninput=drawLibrary;
}
if (kind!=="releases") refresh().catch(error=>{$("message").textContent=error.message;});

if (kind==="releases") {
  $("latest-client-package").hidden=false;
  $("client-releases").hidden=false;
  $("generic-config").hidden=true;
  $("add").hidden=true;
  $("hint").textContent="升级任务由客户端从中台领取，当前版本和更新结果以客户端上报为准。未接入的终端可在「中台维护 → 终端接入状态」处理。";
  const selected = new Set();
  const selectAll = $("client-select-all");
  const bulk = $("client-publish-selected");
  const status = $("client-release-status");
  const table = $("client-release-rows");
  const releaseDialog = $("client-release-dialog");
  const releaseForm = $("client-release-form");
  const packageDialog = $("client-package-dialog");
  const packageForm = $("client-package-form");
  const packageEdit = $("client-package-edit");
  const packageSummary = $("client-package-summary");
  const headers = {"Content-Type":"application/json","X-Admin-Intent":"maintain-config"};
  let clients = [], visible = [], targets = [], ready = false, savingRelease = false;
  let latestPackage = null, savingPackage = false;
  const when = value => value ? value.replace("T"," ").slice(0,19) : "—";

  const versions=$("progress-version"), details=$("progress-dialog");
  const cards=document.querySelectorAll("#progress [data-group]");
  let group="", requestId=0;
  function groupOf(row) {
    if (["版本已确认","版本已确认（心跳复核）","已超过目标版本"].includes(row.status)) return "已完成";
    if (row.status==="升级失败") return "升级失败";
    if (["目标版本已上报，待心跳复核","版本与失败回执冲突","待客户端领取","配置已下发","待接入中台","已回报，待确认版本","目标版本已上报，待升级回执"].includes(row.status)) return "进行中";
    return "";
  }
  function receipt(cell,row) {
    if(!row.receipt_history)return;
    const info=document.createElement("details"), title=document.createElement("summary");
    title.textContent="历史失败回执 · "+when(row.reported_at);
    info.append(title,document.createTextNode([row.result,row.error_log].filter(Boolean).join(" · ")));
    cell.append(info);
  }
  function drawProgress() {
    const scoped=visible.filter(row=>row.target_version===versions.value);
    for (const card of cards) {
      card.querySelector("strong").textContent=scoped.filter(row=>groupOf(row)===card.dataset.group).length;
      card.disabled=!ready || !versions.value;
    }
    if (!details.open) return;
    const subset=scoped.filter(row=>groupOf(row)===group);
    $("progress-heading").textContent=versions.value+" · "+group+"（"+subset.length+" 台）";
    const body=$("progress-rows");
    body.replaceChildren();
    for (const row of subset) {
      const tr=body.insertRow();
      for (const value of [row.machine_id,[row.plot,row.sub_plot].filter(Boolean).join(" / "),row.cur_version,row.status,
                           row.receipt_history?"最近心跳 "+when(row.last_heartbeat_at):[row.result,row.error_log].filter(Boolean).join("\n"),when(row.reported_at)])
        tr.insertCell().textContent=value || "—";
      receipt(tr.cells[4],row);
    }
    if (!subset.length) {
      const cell=body.insertRow().insertCell();
      cell.colSpan=6;
      cell.textContent="暂无该状态的客户端";
    }
  }
  function refreshProgress() {
    const published=visible.filter(r=>r.target_version).sort((a,b)=>String(b.published_at).localeCompare(String(a.published_at)));
    const options=[...new Set(published.map(r=>r.target_version))];
    const previous=versions.value;
    versions.replaceChildren(...options.map(v=>new Option(v,v)));
    if (options.includes(previous)) versions.value=previous;
    $("progress").hidden=false;
    $("progress-time").textContent=options.length ? "按终端当前任务统计 · 每 30 秒刷新 · 最近刷新 "+new Date().toLocaleTimeString() : "暂无已发布任务";
    drawProgress();
  }
  versions.onchange=drawProgress;
  for (const card of cards) card.onclick=()=>{
    group=card.dataset.group;
    details.showModal();
    drawProgress();
  };
  $("progress-close").onclick=()=>details.close();

  function showPackage(value) {
    latestPackage=value;
    packageSummary.textContent=value
      ? "版本 "+value.version+" · 更新于 "+when(value.updated_at)
      : "尚未配置。保存后可在发布时直接使用。";
  }
  function fillPackage(form) {
    for (const key of ["version","url","sha256"]) {
      form.elements[key].value=latestPackage?.[key] || "";
    }
  }
  async function refreshPackage() {
    try {
      const result=await api("/latest-package");
      showPackage(result.package);
      packageEdit.disabled=!result.writable;
    } catch (error) {
      latestPackage=null;
      packageSummary.textContent=error.message;
    }
  }
  packageEdit.onclick=()=>{
    fillPackage(packageForm);
    $("client-package-error").textContent="";
    packageDialog.showModal();
  };
  $("client-package-close").onclick=()=>{if(!savingPackage) packageDialog.close();};
  packageDialog.oncancel=event=>{if(savingPackage) event.preventDefault();};
  packageForm.onsubmit=async event=>{
    event.preventDefault();
    if (savingPackage) return;
    savingPackage=true;
    $("client-package-save").disabled=true;
    $("client-package-error").textContent="";
    try {
      const body=Object.fromEntries(new FormData(packageForm));
      const result=await api("/latest-package",{method:"PUT",headers,body:JSON.stringify(body)});
      showPackage(result.package);
      packageDialog.close();
    } catch (error) {
      $("client-package-error").textContent=error.message;
    } finally {
      savingPackage=false;
      $("client-package-save").disabled=false;
    }
  };

  function renderClients() {
    const q = $("client-filter").value.trim().toLowerCase();
    visible = standardPlotScope(clients,$("client-project"),$("client-plot")).filter(row=>
      [row.project,row.machine_id,row.plot,row.sub_plot,row.cur_version,row.target_version,row.status]
      .some(value=>String(value || "").toLowerCase().includes(q)));
    const shown = new Set(visible.map(r=>r.client_id));
    for(const id of selected) if(!shown.has(id)) selected.delete(id);
    refreshProgress();
    table.replaceChildren();
    for (const row of visible) {
      const tr = table.insertRow();
      const select = document.createElement("input");
      select.type="checkbox";
      select.setAttribute("aria-label","选择 "+row.machine_id);
      select.checked=selected.has(row.client_id);
      select.disabled=!ready;
      select.onchange=()=>{
        if (select.checked) selected.add(row.client_id);
        else selected.delete(row.client_id);
        renderSelection();
      };
      tr.insertCell().append(select);
      for (const value of [row.machine_id,[row.plot,row.sub_plot].filter(Boolean).join(" / "),
        row.cur_version || "待上报",row.target_version,row.status || "未发布",when(row.last_heartbeat_at)]) {
        tr.insertCell().textContent=value || "—";
      }
      receipt(tr.cells[5],row);
      if(!row.receipt_history) for (const value of [row.result,row.error_log,row.reported_at && ("结果上报 "+when(row.reported_at))]) {
        if (!value) continue;
        const info=document.createElement("small");
        info.textContent=value;
        tr.cells[5].append(info);
      }
      const actions = tr.insertCell();
      const publish = document.createElement("button");
      publish.type="button";
      publish.className="secondary";
      publish.textContent="发布更新";
      publish.disabled=!ready;
      publish.onclick=()=>openPublish([row.client_id]);
      actions.append(publish);
      const locate=document.createElement("button");
      locate.className="secondary";
      locate.type="button";
      locate.textContent="查看终端";
      locate.onclick=()=>parent.postMessage({type:"terminal:locate",module:"hub-machines",machine:row.machine_id},location.origin);
      actions.append(locate);
      if (row.can_cancel) {
        const cancel = document.createElement("button");
        cancel.type="button";
        cancel.className="secondary";
        cancel.textContent="取消发布";
        cancel.onclick=()=>cancelRelease(row);
        actions.append(cancel);
      }
    }
    if (!visible.length) {
      const cell=table.insertRow().insertCell();
      cell.colSpan=8;
      cell.textContent="没有符合条件的客户端";
    }
    renderSelection();
  }
  function renderSelection() {
    const count=visible.filter(row=>selected.has(row.client_id)).length;
    selectAll.disabled=!ready || !visible.length;
    selectAll.checked=!!visible.length && count===visible.length;
    selectAll.indeterminate=count>0 && count<visible.length;
    bulk.disabled=!ready || !selected.size;
    bulk.textContent=selected.size ? "批量发布（"+selected.size+"）" : "批量发布";
  }
  async function refreshClients(text="", background=false) {
    const id=++requestId;
    $("client-refresh").disabled=true;
    try {
      const data=await api("/clients");
      if (id!==requestId) return;
      clients=data.clients;
      ready=data.ready;
      if (!background) selected.clear();
      renderClients();
      status.textContent=text || (ready ? "共 "+clients.length+" 台已登记客户端" : "客户端定向发布等待数据库迁移。");
    } catch (error) {
      status.textContent=error.message;
    } finally {
      if (id===requestId) $("client-refresh").disabled=false;
    }
  }
  async function openPublish(ids) {
    await refreshPackage();
    if (releaseDialog.open || packageDialog.open) return;
    targets=ids;
    releaseForm.reset();
    fillPackage(releaseForm);
    $("client-release-error").textContent="";
    const targetNames=clients.filter(row=>ids.includes(row.client_id)).map(row=>row.machine_id);
    $("client-release-targets").textContent=ids.length===1 ? targetNames[0] : "已选 "+ids.length+" 台客户端";
    releaseDialog.showModal();
  }
  async function cancelRelease(row) {
    if (!confirm("取消对 "+row.machine_id+" 的更新？客户端已开始的安装可能继续完成。")) return;
    try {
      await api("/clients/"+row.client_id+"/cancel",{method:"POST",headers,body:JSON.stringify({dispatch_id:row.dispatch_id})});
      await refreshClients("已取消 "+row.machine_id+" 的更新。");
    } catch (error) {
      status.textContent=error.message;
    }
  }
  $("client-refresh").onclick=()=>refreshClients();
  $("client-project").onchange=()=>{ $("client-plot").value=""; selected.clear(); renderClients(); };
  $("client-plot").onchange=()=>{ selected.clear(); renderClients(); };
  $("client-filter").value=new URLSearchParams(location.search).get("machine") || "";
  $("client-filter").oninput=()=>{ selected.clear(); renderClients(); };
  selectAll.onchange=()=>{
    for (const row of visible) {
      if (selectAll.checked) selected.add(row.client_id);
      else selected.delete(row.client_id);
    }
    renderClients();
  };
  bulk.onclick=()=>openPublish([...selected]);
  $("client-release-close").onclick=()=>{if(!savingRelease) releaseDialog.close();};
  releaseDialog.oncancel=event=>{if(savingRelease) event.preventDefault();};
  releaseForm.onsubmit=async event=>{
    event.preventDefault();
    if (savingRelease) return;
    savingRelease=true;
    $("client-release-save").disabled=true;
    $("client-release-error").textContent="正在发布…";
    try {
      const body={...Object.fromEntries(new FormData(releaseForm)),client_ids:targets};
      const result=await api("/clients/publish",{method:"POST",headers,body:JSON.stringify(body)});
      releaseDialog.close();
      await refreshClients("已发布 "+result.published+" 台，已有相同任务 "+result.unchanged+" 台，当前版本已达到目标 "+result.skipped+" 台。");
    } catch (error) {
      $("client-release-error").textContent=error.message;
    } finally {
      savingRelease=false;
      $("client-release-save").disabled=false;
    }
  };
  setInterval(()=>{
    if (!document.hidden && !$("client-refresh").disabled && !releaseDialog.open && !packageDialog.open)
      refreshClients("",true);
  },30000);
  refreshClients();
  refreshPackage();
}

function drawLibrary(){
  const root=$("model-library");
  const query=$("filter").value.trim().toLowerCase();
  const matches=definitions.filter(d=>[d.name,d.provider,d.model,d.base,d.provider.toLowerCase()==="zhipu"?"智谱":""].some(v=>v.toLowerCase().includes(query)));
  $("message").textContent="共 "+definitions.length+" 个模型"+(query?" · 匹配 "+matches.length+" 个":"");
  root.innerHTML='<div class="model-cards"></div>';
  const grid=root.firstElementChild;
  if(!matches.length) grid.textContent=query?"未找到匹配的模型":"暂无模型，请点击新增模型。";
  for(const d of matches){
    const card=document.createElement("article");card.className="panel";
    const provider=d.provider.toLowerCase()==="zhipu"?"智谱 · zhipu":d.provider;
    for(const [tag,value] of [["small",provider+" · "+(d.id?"共享模型":"已有独立模型")],["h3",d.name],
        ["p","模型 ID　"+d.model],["small",d.vllm?"本机 vLLM 直连 · 127.0.0.1:18139":d.direct?"本机 Ollama 直连 · 127.0.0.1:11434":d.base||"接口地址待核对"],
        ["small","巡检思考 · "+({default:"跟随模型默认",off:"关闭",on:"开启"})[d.thinking||defaultThinking(d.model,d.base||"")]]]){
      const node=document.createElement(tag);node.textContent=value;card.append(node);
    }
    const btn=document.createElement("button");btn.className="secondary";
    btn.textContent=d.id?"维护模型":"存入模型库";
    btn.onclick=()=>definitionDialog(d);
    card.append(btn);grid.append(card);
  }
}
function defaultThinking(model,base){
  return model.trim().toLowerCase()==="qwen3.6-flash" ||
    (model.trim()==="qwen3.8:latest" && base.trim().replace(/[/]+$/,"")==="https://chat.wy-jf.com:3000/v1")?"off":"default";
}
function definitionDialog(d={}){
  const dialog=document.createElement("dialog");dialog.className="detail-dialog";
  dialog.innerHTML='<header><h2>视觉模型配置</h2><button class="close-button">×</button></header><form class="detail-body library-fields"><p>本机直连使用中台服务器的 Ollama 或 vLLM，无需 Key，不经过 New API。其他服务使用 HTTPS 接口。思考模式同步到关联地块的巡检，AI 二审保持独立。已引用模型更换版本请新增模型。</p><label>显示名称<input name="name" required placeholder="例如 A15 本地视觉模型"></label><label>厂商标识<input name="provider" required placeholder="zhipu、tongyi、doubao 或 custom"></label><label>模型 ID<input name="model" required placeholder="填写服务端实际模型名"></label><label>巡检接入方式<select name="route"><option value="api">HTTPS 接口 / New API</option><option value="local">本机 Ollama 直连</option><option value="vllm">本机 vLLM 直连</option></select></label><small data-direct hidden>直连 127.0.0.1:11434 · 请填写已安装的模型 ID，失败时不转发。</small><label>接口根地址<input type="url" name="base" required placeholder="https://vision.example.com/v1"></label><label>巡检思考模式<select name="thinking"><option value="default">跟随模型默认</option><option value="off">关闭</option><option value="on">开启</option></select></label><label>思考参数<select name="thinking_api"><option value="auto">自动识别</option><option value="qwen">千问 · enable_thinking</option><option value="openai">OpenAI / Ollama · reasoning_effort</option><option value="thinking">thinking.type</option></select></label><output></output><footer><button type="submit" class="primary">保存模型</button><button type="button" class="secondary">删除</button></footer></form>';
  document.body.append(dialog);
  dialog.onclose=()=>dialog.remove();dialog.querySelector("header button").onclick=()=>dialog.close();
  const f=dialog.querySelector("form"),del=f.querySelector(".secondary");
  for(const input of f.querySelectorAll("input")) input.value=d[input.name]||"";
  const {model,base,thinking,thinking_api:protocol}=f.elements;
  const route=f.elements.route, localBase="http://127.0.0.1:11434";
  route.value=d.vllm?"vllm":d.direct?"local":"api";
  route.options[0].disabled=d.base===localBase;
  protocol.value=d.thinking_api||"auto";
  const showProtocol=()=>{protocol.parentElement.style.display=route.value!=="api"||thinking.value==="default"?"none":"grid";};
  function syncMode(){
    thinking.disabled=model.value.trim().toLowerCase()==="glm-4.1v-thinking-flash";
    thinking.value=thinking.disabled?"default":d.thinking||defaultThinking(model.value,base.value);
    showProtocol();
  }
  function routeChanged(){
    const local=route.value!=="api";
    base.disabled=local;
    base.parentElement.style.display=local?"none":"grid";
    const hint=f.querySelector("[data-direct]");
    hint.hidden=!local;
    hint.textContent=(route.value==="vllm"?"127.0.0.1:18139/v1":"127.0.0.1:11434")+" · 请填写服务中的模型 ID，失败时不转发";
    showProtocol();
  }
  route.onchange=routeChanged;
  routeChanged();
  model.onchange=base.onchange=syncMode;
  thinking.onchange=showProtocol;
  syncMode();
  del.hidden=!d.id;del.onclick=()=>{if(confirm("确认删除该模型？")) persist(true);};
  f.onsubmit=e=>{e.preventDefault();persist(false);};
  async function persist(remove){
    const output=f.querySelector("output");
    try{
      const direct=route.value!=="api";
      definitions=await api("/catalog",postJSON({...d,...Object.fromEntries(new FormData(f)),direct,vllm:route.value==="vllm",
        base:direct?(d.id?d.base:localBase):base.value,thinking:thinking.value,remove}));
      dialog.close();await refresh();
    }catch(err){(dialog.open?output:$("message")).textContent=err.message;}
  }
  dialog.showModal();
}
function addPicker(row){
  const fields=$("fields"),box=document.createElement("div");
  box.dataset.modelPanel="model";box.className="point-wide";
  box.innerHTML='<label>从模型库选择<select id="model-choice"></select></label><small>切换地址需重新输入 Key。点击测试将从后台发送一张纯色测试图，调用一次所选模型，可能计费。</small>';
  const select=box.querySelector("select"), el=name=>configForm.elements.namedItem(name);
  select.add(new Option("独立配置",""));
  for(const d of definitions)select.add(new Option(d.name+" · "+d.model+(d.direct?" · 本机直连":""),d.id));
  select.value=row?.model_id||"";
  const keys=["厂商","模型版本","接口地址"];
  function apply(reset){
    const d=definitions.find(x=>x.id===select.value);
    keys.forEach((k,i)=>{
      const input=el(k);input.readOnly=!!d;
      if(reset)input.value=d?[d.provider,d.model,d.base][i]:input.dataset.original;
    });
    const direct=!!d?.direct;
    el("API KEY").disabled=direct;
    el("API KEY").closest("label").style.display=direct?"none":"";
    el("接口地址").closest("label").style.display=direct?"none":"";
    box.querySelector("small").textContent=direct?(d.vllm?"本机 vLLM":"本机 Ollama")+" 直连 · 无需 API Key，测试使用中台服务器。":"切换地址需重新输入 Key。测试会调用一次模型，可能计费。";
    if(reset){select.dataset.changed="yes";el("API KEY").value="";result.textContent="";}
    el("API KEY").placeholder=el("接口地址").value!==el("接口地址").dataset.original?"新地址需填写新 Key":currentKey?"留空保留原值":"请输入";
  }
  fields.prepend(box);
  const check=document.createElement("div");check.dataset.modelPanel="model";check.className="point-wide";
  const btn=document.createElement("button"),result=document.createElement("output");
  btn.type="button";btn.className="secondary";btn.textContent="测试视觉模型";
  check.append(btn,result); fields.append(check);
  select.onchange=()=>apply(true);apply(false);
  btn.onclick=async()=>{
    btn.disabled=true;result.textContent="正在测试图片识别…";
    try{
      const r=await api("/catalog/probe",postJSON({provider:el("厂商").value,model_id:select.value,base:el("接口地址").value,model:el("模型版本").value,secret:el("API KEY").value,key:currentKey}));
      result.textContent=(r.found?"视觉测试通过，已识别蓝色":"接口可达，未按要求回答蓝色")+" · "+r.ms+" ms";
    }catch(err){result.textContent=err.message;}finally{btn.disabled=false;}
  };
}
