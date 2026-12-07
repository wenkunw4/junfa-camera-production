"use strict";
const endpoint = "/api/manage/department-plots/roles";
const select = document.querySelector("select");
const message = document.querySelector("#message");
let busy = false;
const labels = {admin:"管理权限",overview:"职能权限 · 只读",point_maintainer:"智能化部门权限"};
async function api(options) {
  const res = await fetch(endpoint, options);
  const data = await res.json();
  if (!res.ok) throw new Error(data.detail || "请求失败");
  return data;
}
async function load() {
  const {departments,rows} = await api();
  const assigned = new Set(rows.map(row => row.department_id));
  select.replaceChildren(new Option("请选择部门",""));
  const names = Object.values(departments);
  for (const [id,name] of Object.entries(departments).sort((a,b)=>a[1].localeCompare(b[1],"zh"))) {
    if (!assigned.has(id)) select.add(new Option(names.indexOf(name) === names.lastIndexOf(name) ? name : name+" · "+id,id));
  }
  const tbody = document.querySelector("tbody");
  tbody.replaceChildren();
  for (const row of rows) {
    const tr = tbody.insertRow();
    const name = departments[row.department_id] || row.department_name;
    tr.insertCell().textContent = name;
    tr.insertCell().textContent = labels[row.role] || row.role;
    const actions = tr.insertCell();
    if (["overview","point_maintainer"].includes(row.role)) {
      const button = document.createElement("button");
      button.className = "secondary";
      button.textContent = "移除";
      button.onclick = () => { if (confirm("移除「"+name+"」的"+labels[row.role]+"？")) change(row.department_id,false,row.role); };
      actions.append(button);
    }
  }
  document.querySelector("#panel").hidden = false;
}
async function change(id, grant, role) {
  if (busy) return;
  busy = true;
  try {
    await api({method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({department_id:id,grant,role})});
    message.textContent = "权限已更新";
    await load();
  } catch (e) { message.textContent = e.message; }
  finally { busy = false; }
}
document.querySelector("form").onsubmit = event => { event.preventDefault(); change(select.value,true,document.querySelector("#role").value); };
load().then(() => { document.querySelector("#message").textContent = ""; }).catch(e => { message.textContent=e.message; });
