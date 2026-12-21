"use strict";
const el = id => document.getElementById(id);
const endpoint = "/api/manage/department-plots";
let data, previous, saving = false;
async function api(options) {
  const response = await fetch(endpoint, options);
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(error.detail || "请求失败，请返回后台重新登录后重试");
  }
  return response.json();
}
function edit(row) {
  previous = row;
  el("dept").value = row?.department_id || "";
  el("project").value = data.plot_projects[row?.plot] || "";
  loadPlots();
  el("plot").value = row?.plot || "";
  el("editor").hidden = false;
  el("dept").focus();
}
el("mapping-project").onchange=()=>{el("mapping-plot").value="";render();};
el("mapping-plot").onchange=render;
function render() {
  const query = el("search").value.trim().toLowerCase();
  el("rows").replaceChildren();
  for (const row of standardPlotScope(data.rows,el("mapping-project"),el("mapping-plot"),r=>data.plot_projects[r.plot])) {
    const name = data.departments[row.department_id] || "通讯录不可见 · " + row.department_id;
    if (!(row.plot + name).toLowerCase().includes(query)) continue;
    const tr = el("rows").insertRow();
    tr.insertCell().textContent = row.plot;
    tr.insertCell().textContent = name;
    const actions = tr.insertCell();
    for (const label of ["修改", "移除"]) {
      const button = document.createElement("button");
      button.textContent = label;
      button.className = "secondary";
      button.onclick = () => {
        if (saving) return;
        if (label === "修改") edit(row);
        else if (confirm("移除「" + name + "」对「" + row.plot + "」的授权？")) save(row, null);
      };
      actions.append(button);
    }
  }
  if (!el("rows").children.length) el("rows").insertRow().insertCell().textContent = "没有匹配的映射";
}
function loadPlots() {
  const project = el("project").value;
  const plots = data.plots.filter(plot => !project || data.plot_projects[plot] === project);
  el("plot").replaceChildren(new Option("请选择地块",""), ...plots.map(plot => new Option(plot,plot)));
}
el("project").onchange = loadPlots;
async function load() {
  data = await api();
  const departments = Object.entries(data.departments).sort((a,b) => a[1].localeCompare(b[1],"zh"));
  const counts = new Map();
  for (const [,name] of departments) counts.set(name,(counts.get(name)||0)+1);
  el("dept").replaceChildren(new Option("请选择部门",""), ...departments.map(([id,name]) => new Option(counts.get(name)>1 ? name+" · "+id : name,id)));
  const projects = [...new Set(Object.values(data.plot_projects || {}))].sort((a,b)=>a.localeCompare(b,"zh"));
  el("project").replaceChildren(new Option("所有项目",""), ...projects.map(project=>new Option(project,project)));
  loadPlots();
  render();
  el("panel").hidden = false;
}
async function save(old, target) {
  if (saving) return;
  saving = true;
  try {
    await api({method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({previous:old,target})});
    el("editor").hidden = true;
    el("message").textContent = "已保存";
    await load();
  } catch (e) { el("message").textContent = e.message; }
  finally { saving = false; }
}
el("add").onclick = () => edit(null);
el("cancel").onclick = () => { el("editor").hidden = true; };
el("search").oninput = render;
el("editor").onsubmit = e => {
  e.preventDefault();
  save(previous,{department_id:el("dept").value,plot:el("plot").value});
};
load().then(() => { document.querySelector("#message").textContent = ""; }).catch(e => { el("message").textContent = e.message; });
