"use strict";
const endpoint = "/api/manage/department-plots/roles";
const select = document.querySelector("#department");
const addButton = document.querySelector("form button");
let departments = {};
const message = document.querySelector("#message");
let busy = false;
const labels = {admin:"管理权限",overview:"职能权限 · 只读",point_maintainer:"智能化部门权限"};
async function api(options) {
  const res = await fetch(endpoint, {...options,cache:"no-store"});
  const data = await res.json();
  if (!res.ok) throw new Error(data.detail || "请求失败");
  return data;
}
async function load() {
  const result = await api();
  departments = result.departments;
  render(result.rows);
}
function render(rows) {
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
  addButton.disabled = true;
  addButton.textContent = "正在保存…";
  message.textContent = "正在保存权限…";
  try {
    const {rows} = await api({method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({department_id:id,grant,role})});
    render(rows);
    message.textContent = grant ? "已添加「"+departments[id]+"」的"+labels[role] : "权限已移除";
  } catch (e) { message.textContent = e.message; }
  finally {
    busy = false;
    addButton.disabled = false;
    addButton.textContent = "添加权限";
  }
}
document.querySelector("form").onsubmit = event => { event.preventDefault(); change(select.value,true,document.querySelector("#role").value); };
load().then(() => { document.querySelector("#message").textContent = ""; }).catch(e => { message.textContent=e.message; });
