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

  function renderStatus(data) {
    const bar = $("status-bar");
    bar.replaceChildren();
    const eff = data.effective;
    const st = data.status;
    const modeCls = eff.mode === "block" ? "ok" : eff.mode === "shadow" ? "warn" : "";
    bar.append(pill("生效模式：" + (MODE_LABELS[eff.mode] || eff.mode), modeCls));
    bar.append(pill("模型：" + (eff.model || "-")));
    bar.append(pill(
      st.auditor_alive ? ("独立审核进程：在线（" + (st.auditor_heartbeat || "").replace("T", " ") + "）")
                       : ("独立审核进程：离线" + (st.auditor_heartbeat ? "（最后心跳 " + st.auditor_heartbeat + "）" : "（尚无心跳）")),
      st.auditor_alive ? "ok" : "danger"
    ));
    bar.append(pill("当前待审事件：" + st.pending + " 条", st.pending > 0 ? "warn" : ""));
    bar.append(pill(
      st.rule_source_db ? "规则表真源：管理后台 (database)" : "规则表真源：飞书同步（改提示词易被覆盖，需开 AI_INSPECTION_RULE_SOURCE=database）",
      st.rule_source_db ? "ok" : "warn"
    ));
  }

  async function load() {
    $("message").textContent = "正在读取二审配置…";
    const data = await api("/api/manage/hub/audit/settings");
    previous = data.values || {};
    defaultTemplate = data.defaults.prompt_template || "";
    currentMode = data.effective.mode;
    renderStatus(data);

    $("mode").value = data.effective.mode;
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
    $("audit-form").hidden = false;
    $("message").textContent = "";
  }

  $("reset-template").onclick = () => {
    $("prompt_template").value = defaultTemplate;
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
    for (const key of INT_FIELDS) {
      const raw = $(key).value.trim();
      if (raw !== "") values[key] = Number(raw);
    }
    const tmpl = $("prompt_template").value.trim();
    if (tmpl && tmpl !== defaultTemplate.trim()) {
      values.prompt_template = tmpl;
    }
    saveBtn.disabled = true;
    $("message").textContent = "正在保存配置…";
    try {
      const res = await api("/api/manage/hub/audit/settings", "PUT", { values, previous });
      await load();
      $("message").textContent = "配置已保存并生效（当前模式：" + (MODE_LABELS[res.mode] || res.mode) +
        (res.released_pending ? `，已自动放行 ${res.released_pending} 条待审事件` : "") + "）。";
    } catch (err) {
      $("message").textContent = err.message;
    } finally {
      saveBtn.disabled = false;
    }
  };

  load().catch(e => { $("message").textContent = e.message; });
})();
