"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const section = new URLSearchParams(location.search).get("section");
  const dispatch = { tianwen:"天问", feishu:"飞书", none:"停用派单" };
  const sections = {
    sites: {
      title:"地块派单渠道", description:"维护地块派单渠道、天问项目映射及飞书镜像。",
      columns:{project:"项目",plot:"标准地块",sub_plot:"子地块",channel:"派单渠道",tw_owner_id:"天问项目 ID"},
      fields:[
        ["channel","派单渠道",Object.entries(dispatch)], ["mirror_feishu","同步写入飞书","checkbox"],
        ["hub_records_only","巡检记录仅存中台（关闭本地块飞书业务表读写）","checkbox"],
        ["tw_owner_id","天问项目 ID","text"], ["tw_room_id","天问公区房屋 ID","text"],
        ["tw_cust_id","天问公区客户 ID","text"]
      ]
    },
    rules: {
      title:"规则派单配置", description:"按巡检规则维护触发次数和处理时限。派单类别由 AI 事件分类决定。",
      columns:{scene:"规则",rule_code:"规则编码",order_threshold:"触发次数",sla_minutes:"处理时限（分钟）"},
      fields:[
        ["tw_enabled","启用天问派单","checkbox"], ["order_threshold","触发次数","number"],
        ["sla_minutes","处理时限（分钟）","number"]
      ]
    },
    machines: {
      title:"终端接入状态", description:"版本取自终端上报，离线时仅供追溯。调度依据最近执行快照，纳入调度不代表本轮已完成。",
      columns:{project:"项目",machine_id:"终端标识",plot:"标准地块",sub_plot:"子地块",cur_version:"最后上报版本",audit:"核查结果",mode:"运行模式",schedule:"中台调度",sync:"配置",access_status:"接入状态",online_status:"在线状态",last_heartbeat_at:"最后心跳",offline_since:"离线起算时间",offline_reason:"离线依据"}
    },
    alerts:{title:"终端告警参数", description:"设置离线和巡检停滞阈值。后台任务约每 30 秒读取一次。"},
    sync:{title:"飞书同步参数", description:"设置中台检查和全量复查间隔，从下一轮同步开始生效。"},
    orders:{title:"天问派单参数", description:"设置工单发送上限、重试和首图等待阈值。后台任务约每 30 秒读取一次。"}
  };
  const config = Object.hasOwn(sections,section) ? sections[section] : null;
  if (!config) {
    $("message").textContent = "请选择中台维护栏目。";
    return;
  }
  const endpoint = "/api/manage/hub/" + (config.columns ? section : "settings/" + section);
  let auditFilter="全部登记", missing=[], auditTarget="";
  const filters={
    "全部登记":r=>!r.missing,
    "有效终端":r=>r.access_status==="已启用",
    "在线":r=>r.online_status==="在线",
    "离线":r=>r.online_status==="离线",
    "未上线":r=>r.online_status==="未上线",
    "版本落后":r=>r.behind,
    "在线未确认纯转发":r=>r.mode==="未确认纯转发",
    "重复登记":r=>r.duplicate,
    "配置过期":r=>r.sync==="已过期",
    "不符合调度条件":r=>r.access_status==="已启用" && !r.eligible,
    "符合但未纳入":r=>r.eligible && r.schedule==="未纳入",
    "无匹配终端":r=>r.missing
  };
  function auditRows(list) {
    const cards=$("audit-cards");
    cards.replaceChildren();
    for(const [label,test] of Object.entries(filters)){
      const button=document.createElement("button");
      button.type="button";
      button.className=auditFilter===label?"primary":"secondary";
      button.setAttribute("aria-pressed",String(auditFilter===label));
      button.textContent=label+" "+list.filter(test).length;
      button.onclick=()=>{auditFilter=label;renderRecords();};
      cards.append(button);
    }
    return list.filter(filters[auditFilter]);
  }
  function applyAudit(data,snapshot){
    const fresh=snapshot?.stale===false && Array.isArray(snapshot.sites);
    const sites=new Map((fresh?snapshot.sites:[]).map(s=>[String(s.owner),s]));
    missing=data.missing;
    auditTarget=data.target;
    $("audit-note").textContent="升级包基准 "+(auditTarget||"未设置")+" · "+(fresh?"调度快照 "+new Date(snapshot.stamp*1000).toLocaleString("zh-CN"):"调度快照不可用或已过期")+" · 各项可重叠，按项目及搜索范围统计";
    for(const r of data.rows){
      const site=sites.get(r.owner);
      r.schedule=!fresh?"待确认":!site?"未纳入":!site.valid?"配置无效":site.total?"已纳入 · "+site.total+" 点":"无调度点位";
      const issues=[];
      if(r.online_status!=="在线") issues.push(r.online_status);
      if(r.behind) issues.push("版本落后");
      if(!r.cur_version) issues.push("无版本");
      if(r.mode==="无法确认" && r.online_status==="在线") issues.push("模式待确认");
      if(r.duplicate) issues.push("重复登记");
      if(r.sync==="已过期") issues.push("配置过期");
      if(r.access_status==="已启用" && !r.eligible) issues.push("不符合调度条件");
      if(r.mode==="试点纯转发") issues.push("试点模式");
      if(!fresh || !site?.valid || !site.total) issues.push("调度"+r.schedule);
      r.audit=r.access_status!=="已启用"?r.access_status:issues.join(" · ") || (auditTarget?"正常":"版本待核对");
    }
    for(const r of missing) r.audit="无有效登记 · "+r.point_count+" 个点位";
    rows=data.rows;
  }
  let rows = [], previous = {}, selected;

  if (section === "machines") {
    $("audit-tools").hidden=false;
    $("search").value=new URLSearchParams(location.search).get("machine") || "";
    $("audit-refresh").onclick=()=>loadRecords().catch(e=>{$("message").textContent=e.message;});
    $("installer-tools").hidden = false;
    const project = $("machine-project"), plot = $("machine-plot"), sub = $("machine-sub");
    let sites = [];
    plot.onchange = () => {
      sub.replaceChildren(...sites.filter(s => s.plot === plot.value).map(s => new Option(s.sub_plot || "无子地块",s.sub_plot)));
    };
    project.onchange = () => {
      const plots = [...new Set(sites.filter(site=>!project.value || site.project===project.value).map(site=>site.plot))];
      plot.replaceChildren(...plots.map(name=>new Option(name,name)));
      plot.onchange();
    };
    $("add-machine").onclick = async () => {
      const button = $("add-machine");
      button.disabled = true;
      try {
        sites = (await api("/api/manage/hub/sites")).filter(s => Number(s.is_enabled) === 1);
        if (!sites.length) throw new Error("请先在基础数据中登记并启用地块与子地块。");
        const names = [...new Set(sites.map(site=>site.project).filter(Boolean))];
        project.replaceChildren(new Option("所有项目",""), ...names.map(name=>new Option(name,name)));
        project.onchange();
        $("machine-id").value = "";
        $("machine-message").textContent = "";
        $("machine-dialog").showModal();
      } catch (e) { $("message").textContent = e.message; }
      finally { button.disabled = false; }
    };
    $("machine-close").onclick = () => $("machine-dialog").close();
    submit($("machine-form"),$("machine-message"),async () => {
      const result = await api(endpoint,"POST",{plot:plot.value,sub_plot:sub.value,machine_id:$("machine-id").value.trim()});
      $("machine-dialog").close();
      auditFilter="全部登记";
      $("search").value = result.machine_id;
      await loadRecords();
      $("message").textContent = "已登记待安装终端。现场打开通用安装包，选择对应地块即可。";
    });

  }

  async function api(url, method="GET", body) {
    const headers = {"Content-Type":"application/json","X-Admin-Intent":"maintain-hub"};
    const response = await fetch(url,{method,headers,body:JSON.stringify(body),cache:"no-store"});
    const result = await response.json().catch(()=>({}));
    if (!response.ok) throw new Error(typeof result.detail === "string" ? result.detail : "请求失败，请检查登录状态和填写内容");
    return result;
  }
  function control(name, label, type, value) {
    const wrapper = document.createElement("label");
    wrapper.textContent = label;
    const input = document.createElement(Array.isArray(type) ? "select" : "input");
    input.name = name;
    if (Array.isArray(type)) {
      for (const [key, caption] of type) input.add(new Option(caption,key));
      if (!type.some(([key])=>key===value)) input.add(new Option(value,value));
    } else input.type = type;
    if (type === "checkbox") {
      wrapper.classList.add("hub-toggle");
      input.checked = Boolean(value);
    }
    else input.value = value ?? "";
    if (type === "number") input.step = "1";
    wrapper.append(input);
    return wrapper;
  }
  function openEditor(row) {
    selected = row;
    $("editor-title").textContent = section==="sites" ? [row.plot,row.sub_plot].filter(Boolean).join(" / ") : (row.scene || row.rule_code);
    $("edit-fields").replaceChildren(...config.fields.map(([key,label,type])=>control(key,label,type,row[key])));
    $("save-message").textContent = "";
    $("editor").showModal();
  }
  function display(key,value) {
    if (key==="channel") return dispatch[value] || value || "—";
    if (key==="is_enabled") return value ? "已启用" : "已停用";
    if (key==="last_heartbeat_at" || key==="offline_since") return value?.replace("T"," ") || "—";
    return value ?? "—";
  }
  function renderRecords() {
    const query = $("search").value.toLowerCase().trim();
    const columns = Object.keys(config.columns);
    const all=section==="machines"?rows.concat(missing):rows;
    const project = $("hub-project");
    if (columns.includes("project")) {
      $("hub-project-label").hidden = false;
      const active = project.value;
      const names = [...new Set(all.map(row=>row.project).filter(Boolean))].sort((a,b)=>a.localeCompare(b,"zh"));
      project.replaceChildren(new Option("所有项目",""), ...names.map(name=>new Option(name,name)));
      project.value = names.includes(active) ? active : "";
    }
    let matches = all.filter(row=>(!project.value || row.project===project.value) &&
      columns.some(k=>String(display(k,row[k])).toLowerCase().includes(query)));
    if(section==="machines") matches=auditRows(matches);
    $("rows").replaceChildren();
    for (const row of matches) {
      const tr = $("rows").insertRow();
      for (const key of columns) {
        const cell = tr.insertCell();
        if (row.missing) cell.textContent=row[key] || (key==="sub_plot"?"（空）":"—");
        else if (key === "online_status") {
          const tag = document.createElement("span");
          tag.className = "badge " + ({"在线":"healthy","离线":"terminal-offline"}[row[key]] || "disabled");
          tag.textContent = row[key];
          cell.append(tag);
        } else cell.textContent = display(key,row[key]);
      }
      if (config.fields) {
        const button = document.createElement("button");
        button.className = "secondary";
        button.textContent = "编辑";
        button.onclick = () => openEditor(row);
        tr.insertCell().append(button);
      } else if (section==="machines") {
        const cell = tr.insertCell();
        if(row.missing) continue;
        if(row.access_status==="已启用"){
          const link=document.createElement("button");
          link.type="button";
          link.className="secondary";
          link.textContent="前往升级";
          link.onclick=()=>parent.postMessage({type:"terminal:locate",module:"config-releases",machine:row.machine_id},location.origin);
          cell.append(link);
        }
        if (row.can_issue_code) {
          const button = document.createElement("button");
          button.className = "secondary";
          button.textContent = "生成接入码";
          button.onclick = async () => {
            if (!confirm("为 "+row.machine_id+" 生成新的接入码？此地块尚未使用的旧码将失效。")) return;
            button.disabled = true;
            try {
              const result = await api(endpoint+"/"+encodeURIComponent(row.machine_id)+"/enroll-code","POST");
              $("enroll-machine").textContent = row.machine_id;
              $("enroll-code").value = result.code;
              $("enroll-dialog").showModal();
            } catch (error) { $("message").textContent = error.message; }
            finally { button.disabled = false; }
          };
          cell.append(button);
        }
        const reset = document.createElement("button");
        reset.type = "button";
        reset.className = "secondary";
        reset.textContent = "重置登记";
        reset.onclick = async () => {
          if (!confirm("重置「"+row.machine_id+"」的接入登记？旧终端将无法继续上报，之后可用通用安装包重装或换机。")) return;
          reset.disabled = true;
          try {
            await api(endpoint+"/"+encodeURIComponent(row.machine_id)+"/reset-registration","POST");
            await loadRecords();
            $("message").textContent = "登记已重置，可以重新安装该子地块的客户端。";
          } catch (error) {
            $("message").textContent = error.message;
          } finally {
            reset.disabled = false;
          }
        };
        cell.append(reset);
      }
    }
    $("message").textContent = matches.length ? "共 " + matches.length + " 条" : "没有匹配的记录";
  }
  async function loadRecords() {
    if(section==="machines"){
      $("audit-refresh").disabled=true;
      try {
        const [data,snapshot]=await Promise.all([api(endpoint+"?audit=true"),api("/api/manage/inspection-execution").catch(()=>null)]);
        applyAudit(data,snapshot);
      } finally { $("audit-refresh").disabled=false; }
    } else rows = await api(endpoint);
    $("records").hidden = false;
    renderRecords();
  }
  async function loadParameters() {
    const data = await api(endpoint);
    previous = data.values;
    $("parameter-fields").replaceChildren();
    for (const field of data.fields) {
      const wrapper = control(field.name,field.label,"number",previous[field.name]);
      const input = wrapper.querySelector("input");
      input.min = field.minimum;
      input.max = field.maximum;
      input.placeholder = String(field.default);
      const hint = document.createElement("small");
      hint.textContent = "留空沿用服务器配置 · 程序默认 " + field.default;
      wrapper.append(hint);
      $("parameter-fields").append(wrapper);
    }
    $("message").textContent = "";
    $("parameters").hidden = false;
  }
  function submit(form, status, send) {
    form.onsubmit = async event => {
      event.preventDefault();
      const button = form.querySelector("button");
      if (button.disabled) return;
      button.disabled = true;
      status.textContent = "正在保存…";
      try { await send(); }
      catch (error) { status.textContent = error.message; }
      finally { button.disabled = false; }
    };
  }

  $("title").textContent = document.title = config.title;
  $("description").textContent = config.description;
  $("close").onclick = () => { if (!$("edit").querySelector("button").disabled) $("editor").close(); };
  $("editor").oncancel = event => { if ($("edit").querySelector("button").disabled) event.preventDefault(); };
  $("search").oninput = renderRecords;
  $("hub-project").onchange = renderRecords;
  $("enroll-close").onclick = () => $("enroll-dialog").close();
  $("enroll-dialog").onclose = () => { $("enroll-code").value = ""; };
  if (config.columns) {
    for (const label of [...Object.values(config.columns), ...(config.fields || section==="machines" ? ["操作"] : [])]) {
      const th = document.createElement("th");
      th.textContent = label;
      $("columns").append(th);
    }
    if (config.fields) submit($("edit"),$("save-message"),async () => {
      const values = {};
      for (const [key,,type] of config.fields) {
        const input = $("edit").elements[key];
        values[key] = type==="checkbox" ? input.checked : type==="number" ? input.valueAsNumber : input.value.trim();
      }
      const changed = config.fields.some(([key,,type]) => values[key] !== (type==="checkbox" ? Boolean(selected[key]) : selected[key]));
      if (!changed) { $("save-message").textContent = "配置没有变更"; return; }
      for (const [key,,type] of config.fields) {
        if (values[key] === (type==="checkbox" ? Boolean(selected[key]) : selected[key])) delete values[key];
      }
      if (section==="sites" && "channel" in values && !confirm("确认变更这个地块的派单渠道？")) {
        $("save-message").textContent = ""; return;
      }
      const path = section==="sites" ? endpoint : endpoint+"/"+encodeURIComponent(selected.rule_code);
      if (section==="sites") Object.assign(values,{plot:selected.plot,sub_plot:selected.sub_plot});
      const result = await api(path,"PATCH",values);
      $("editor").close();
      await loadRecords();
      if (result.requeued) $("message").textContent = "配置已保存，重新排队 " + result.requeued + " 条待配置工单";
      else $("message").textContent = "配置已保存";
    });
    loadRecords().catch(error=>{$("message").textContent = error.message;});
  } else {
    submit($("parameters"),$("message"),async () => {
      const values = {};
      for (const input of $("parameter-fields").querySelectorAll("input")) {
        if (input.value !== "") values[input.name] = input.valueAsNumber;
      }
      await api(endpoint,"PUT",{values,previous});
      await loadParameters();
      $("message").textContent = "参数已保存";
    });
    loadParameters().catch(error=>{$("message").textContent = error.message;});
  }
})();
