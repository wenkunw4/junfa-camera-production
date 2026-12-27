"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const INT_FIELDS = [
    "timeout_sec", "max_block_wait_sec", "auditor_stale_sec",
    "dedup_cooldown_min", "breaker_threshold", "breaker_pause_sec"
  ];
  const MODE_LABELS = { off: "已关闭 (off)", shadow: "影子模式 (shadow)", block: "全量拦截 (block)" };
  let previous = {}, defaultTemplate = "", currentMode = "shadow";

  async function api(url, method = "GET", body) {
    const headers = { "Content-Type": "application/json", "X-Admin-Intent": "maintain-hub" };
    const resp = await fetch(url, { method, headers, body: body ? JSON.stringify(body) : undefined, cache: "no-store" });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(typeof data.detail === "string" ? data.detail : "请求失败，请检查登录状态或参数");
    return data;
  }

  function pill(text, cls = "") {
    const el = document.createElement("span");
    el.className = "audit-pill" + (cls ? " " + cls : "");
    el.textContent = text;
    return el;
  }

  let models={}, selected="";
  const example={image_hint:"1 张全景图",site:"示例项目",point_name:"东门",category:"环境类",rule_name:"垃圾堆放",rule_code:"001",labels:"垃圾袋",ai_reason:"疑似垃圾堆积",rule_criteria:"仅在清晰可见垃圾堆积时确认，清运作业除外。"};
  const prompt=$("prompt_template");
  function describe(){
    const ref=$("model-ref").value, m=models[ref];
    $("probe-box").hidden=!m;
    $("auth-field").hidden=!m || !!m.direct;
    $("auth-field").style.display=$("auth-field").hidden?"none":"";
    $("endpoint").textContent=m?.direct?(m.vllm?"本机 vLLM":"本机 Ollama")+" 直连 · 无需密钥 · 审核关闭思考":m?m.provider+" · "+m.base:"沿用服务启动配置，支持原有 Ollama 服务";
    $("secret").value="";
    $("secret").required=!!m && !m.direct && ref!==selected;
    $("secret").placeholder=selected===ref?"留空保留已保存的审核密钥":"请输入审核密钥";
    $("probe-result").textContent="仅发送一张蓝色测试图，可能计费。不会保存配置或派单。";
  }
  $("model-ref").onchange=describe;
  $("secret").oninput=()=>{$("probe-result").textContent="密钥已修改，尚未测试。";};
  const choice=()=>({ref:$("model-ref").value,secret:$("secret").value.trim()});
  $("probe").onclick=async()=>{
    $("probe").disabled=true;
    $("model-ref").disabled=$("secret").disabled=$("save").disabled=true;
    $("probe-result").textContent="视觉测试中…";
    try{
      const r=await api("/api/manage/hub/audit/probe","POST",choice());
      $("probe-result").textContent=(r.found?"已识别蓝色":"未能识别蓝色")+" · "+r.ms+" ms";
    }catch(e){$("probe-result").textContent=e.message;}
    finally{$("probe").disabled=$("model-ref").disabled=$("secret").disabled=$("save").disabled=false;}
  };
  prompt.oninput=()=>{
    const missing=["{image_hint}","{rule_criteria}"].filter(k=>!prompt.value.includes(k));
    $("prompt-state").textContent=prompt.value.length+" / 4000 · "+(missing.length?"缺少 "+missing.join("、"):"必填变量齐全");
    $("sample").hidden=true;
  };
  for(const k of Object.keys(example)){
    const b=document.createElement("button");
    b.type="button";b.className="secondary";b.textContent="{"+k+"}";
    b.onclick=()=>{prompt.setRangeText(b.textContent,prompt.selectionStart,prompt.selectionEnd,"end");prompt.focus();prompt.oninput();};
    $("tokens").append(b);
  }
  $("preview").onclick=()=>{
    $("sample").textContent=prompt.value.replace(/{{|}}|{(\w+)}/g,(v,k)=>k?example[k]??v:v[0]);
    $("sample").hidden=!$("sample").hidden;
  };
  function renderStatus(data) {
    const bar = $("status-bar");
    bar.replaceChildren();
    const eff = {...data.effective,mode:currentMode};
    const st = data.status;
    const modeCls = eff.mode === "block" ? "ok" : eff.mode === "shadow" ? "warn" : "";
    bar.append(pill("生效模式：" + (MODE_LABELS[eff.mode] || eff.mode), modeCls));
    bar.append(pill("配置模型：" + (eff.model || "-")));
    bar.append(pill("进程最近上报："+(data.reported_model||"暂无")));
    bar.append(pill(
      st.auditor_alive ? ("独立审核进程：在线（" + (st.auditor_heartbeat || "").replace("T", " ") + "）")
                       : ("独立审核进程：离线" + (st.auditor_heartbeat ? "（最后心跳 " + st.auditor_heartbeat + "）" : "（尚无心跳）")),
      st.auditor_alive ? "ok" : "danger"
    ));
    bar.append(pill("当前待审事件：" + st.pending + " 条", st.pending > 0 ? "warn" : ""));
    bar.append(pill(
      st.rule_source_db ? "巡检规则由后台维护" : "巡检规则来自飞书同步，审核模板在本页独立维护",
      st.rule_source_db ? "ok" : "warn"
    ));
  }

  async function load() {
    $("save-note").textContent="";
    $("message").textContent = "正在读取二审配置…";
    const data = await api("/api/manage/hub/audit/settings");
    models=data.models||{};
    selected=data.selected||"";
    $("model-ref").replaceChildren(new Option("服务默认模型",""),...Object.entries(models).map(([key,m])=>new Option(m.name+" · "+m.model+(m.direct?" · 本机直连":""),key)));
    $("model-ref").value=selected;
    describe();
    for(const [key,b] of Object.entries(data.bounds)){
      if($(key)) continue;
      const label=document.createElement("label");
      label.textContent=b.label;
      const input=document.createElement("input"),hint=document.createElement("small");
      input.type="number";input.step="1";input.id=key;hint.id="hint-"+key;
      label.append(input,hint);$("advanced").append(label);INT_FIELDS.push(key);
    }
    previous = data.values || {};
    defaultTemplate = data.defaults.prompt_template || "";
    currentMode = data.effective.enabled===false?"off":data.effective.mode;
    const recovery=$("recovery_template");
    recovery.defaultValue=data.defaults.recovery_template||"";
    recovery.value=previous.recovery_template||recovery.defaultValue;
    $("reset-recovery").onclick=()=>{recovery.value=recovery.defaultValue;};
    renderStatus(data);

    $("mode").value = currentMode;
    for (const key of INT_FIELDS) {
      const input = $(key);
      const b = data.bounds[key];
      if (b) {
        input.min = b.min;
        input.max = b.max;
      }
      input.placeholder = String(data.defaults[key]);
      input.value = previous[key] !== undefined ? String(previous[key]) : "";
      $("hint-" + key).textContent = `范围 ${b.min}~${b.max}，留空沿用默认 ${data.defaults[key]}`;
    }
    $("prompt_template").value = previous.prompt_template || defaultTemplate;
    prompt.oninput();
    $("audit-form").hidden = false;
    $("message").textContent = "";
  }

  $("reset-template").onclick = () => {
    prompt.value = defaultTemplate;prompt.oninput();
    $("message").textContent = "已还原默认模板（尚未保存）。";
  };

  $("refresh").onclick = () => load().catch(e => { $("message").textContent = e.message; });

  $("audit-form").onsubmit = async ev => {
    ev.preventDefault();
    const saveBtn = $("save");
    if (saveBtn.disabled) return;
    const nextMode = $("mode").value;
    if (nextMode !== currentMode) {
      const warn = nextMode === "block"
        ? "确认切换为「全量拦截模式」？误判将直接拦截不建天问单、不发群提醒（存疑与异常自动放行）。"
        : `确认从「${MODE_LABELS[currentMode] || currentMode}」切换为「${MODE_LABELS[nextMode] || nextMode}」？当前待审事件将自动放行。`;
      if (!confirm(warn)) return;
    }
    const values = { mode: nextMode };
    if(!prompt.value.trim() || !$("recovery_template").value.trim()){
      $("save-note").textContent="提示词不能为空，若需使用默认模板请点击恢复默认。";
      return;
    }
    for (const key of INT_FIELDS) {
      const raw = $(key).value.trim();
      if (raw !== "") values[key] = Number(raw);
    }
    const tmpl = $("prompt_template").value.trim();
    if (tmpl && tmpl !== defaultTemplate.trim()) {
      values.prompt_template = tmpl;
    }
    const recovery=$("recovery_template");
    if(recovery.value.trim() && recovery.value.trim()!==recovery.defaultValue.trim()) values.recovery_template=recovery.value.trim();
    if(nextMode==="block" && currentMode==="block" && ($("model-ref").value!==selected || values.prompt_template!==previous.prompt_template || values.recovery_template!==previous.recovery_template)
      && !confirm("当前为拦截模式。保存后新模型或提示词将影响实际派单和恢复判断，确认保存？")) return;
    saveBtn.disabled = $("probe").disabled = true;
    $("message").textContent = "正在保存配置…";
    try {
      const res = await api("/api/manage/hub/audit/settings", "PUT", { values, previous, choice:choice() });
      await load();
      $("message").textContent = "配置已保存，后续审核使用新配置（模式：" + (MODE_LABELS[res.mode] || res.mode) +
        (res.released_pending ? `，已自动放行 ${res.released_pending} 条待审事件` : "") + "）。";
    } catch (err) {
      $("message").textContent = err.message;
    } finally {
      $("save-note").textContent=$("message").textContent;
      saveBtn.disabled = $("probe").disabled = false;
    }
  };

  load().catch(e => { $("message").textContent = e.message; });
})();
