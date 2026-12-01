"use strict";
const $ = id => document.getElementById(id);
const sections = {
  rules:["巡检规则",["场景","规则编码"],["scene","rule_code"]],
  sites:["地块与子地块",["标准地块","子地块"],["plot","sub_plot"]],
  models:["模型与远程维护",["标准地块","子地块"],["plot","sub_plot"]],
  roster:["地块人员名册",["标准地块"],["plot"]],
  releases:["客户端版本发布",["标准地块","子地块"],["plot","sub_plot"]],
  templates:["厂家 RTSP 模板",["厂家","路径前缀","码流后缀"],["item_key","path_prefix","stream_suffix"]]
};
const kind = new URLSearchParams(location.search).get("kind");
const [title, headings, columns] = sections[kind];
const url = "/api/manage/config/"+kind;
let rows=[], currentKey="", version="", generation=0, saving=false;
async function api(path="",options={}) {
  const response=await fetch(url+path,{cache:"no-store",...options});
  if(!response.ok) {
    const error=await response.json().catch(()=>({}));
    throw new Error(typeof error.detail==="string"?error.detail:"配置请求失败，请重试");
  }
  return response.json();
}
function render() {
  const body=document.querySelector("tbody");
  body.replaceChildren();
  const query=$("filter").value.trim().toLowerCase();
  const matches=rows.filter(row=>columns.some(k=>String(row[k]??"").toLowerCase().includes(query)));
  for(const row of matches) {
    const tr=body.insertRow();
    for(const k of columns) tr.insertCell().textContent=row[k] || "—";
    const btn=document.createElement("button");
    btn.className="secondary"; btn.textContent="编辑"; btn.onclick=()=>openEditor(String(row.item_key));
    tr.insertCell().append(btn);
  }
  $("message").textContent="共 "+matches.length+" 条";
}
async function refresh() {
  rows=await api(); render(); $("add").disabled=false;
}
async function openEditor(key) {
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
      const large=f.structured || f.label==="Prompts";
      let choices={"是否启用":[["1","启用"],["0","停用"]],"是否升级":[["","未设置"],["否","否"],["是","是"]]}[f.label];
      if (useSiteList && f.label==="标准地块") {
        choices=[["","请选择标准地块"], ...plots.map(plot=>[plot,plot])];
      }
      if (useSiteList && f.label==="子地块") choices=[];
      const input=document.createElement(choices?"select":large?"textarea":"input");
      if(choices) for(const [value,name] of choices) input.add(new Option(name,value));
      if(large){ input.rows=f.structured?3:7; label.className="point-wide"; }
      if(f.secret){ input.type="password"; input.autocomplete="new-password"; input.placeholder=key?"留空保留原值":"请输入"; }
      if(f.structured) input.placeholder='[{"id":"…"}]';
      input.value=f.label==="是否启用" && !key?"1":f.value;
      input.dataset.original=f.value; input.name=f.label; input.disabled=f.locked;
      label.append(input); $("fields").append(label);
    }
    if (useSiteList) {
      const form = document.querySelector("form");
      const plot = form.elements["标准地块"];
      const sub = form.elements["子地块"];
      const updateSubplots = () => {
        if (!sub) return;
        const options = data.sites.filter(site=>site.plot===plot.value);
        sub.replaceChildren(...options.map(site=>new Option(site.sub_plot || "无子地块",site.sub_plot)));
        sub.disabled = !options.length;
      };
      plot.required=true;
      plot.onchange=updateSubplots;
      updateSubplots();
      if (!plots.length) {
        $("error").textContent="请先在「基础数据 → 地块与子地块」登记地块。";
        return;
      }
    }
    $("save").disabled=false;
  } catch(error) { $("error").textContent=error.message; }
}
$("title").textContent=document.title=title;
$("hint").textContent=kind==="templates"?"模板用于生成点位地址，现有点位在重新保存时应用。":"";
for(const text of [...headings,"操作"]){const th=document.createElement("th");th.textContent=text;$("head").append(th);}
$("add").onclick=()=>openEditor("");
$("close").onclick=()=>{if(!saving)$("editor").close();};
$("editor").oncancel=e=>{if(saving)e.preventDefault();};
$("editor").onclose=()=>{generation++;$("fields").replaceChildren();};
$("filter").oninput=render;
document.querySelector("form").onsubmit=async e=>{
  e.preventDefault(); if(saving)return;
  const changes={};
  for(const input of $("fields").querySelectorAll("input,textarea,select")) {
    if(!input.disabled && input.value!==input.dataset.original) changes[input.name]=input.value;
  }
  if(!Object.keys(changes).length){$("error").textContent="请先修改字段";return;}
  saving=true; $("save").disabled=true; $("error").textContent="正在保存…";
  try{
    await api("",{method:"POST",headers:{"Content-Type":"application/json","X-Admin-Intent":"maintain-config"},body:JSON.stringify({key:currentKey,version,changes})});
    $("editor").close(); await refresh();
  }catch(error){($("editor").open?$("error"):$("message")).textContent=error.message;}
  finally{saving=false;$("save").disabled=false;}
};
refresh().catch(error=>{$("message").textContent=error.message;});
