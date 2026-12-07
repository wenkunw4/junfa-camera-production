"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const STATE_META = {
    blocked: ["已拦截", "terminal-offline"],
    passed: ["确认放行", "healthy"],
    passed_uncertain: ["存疑放行", "disabled"],
    fallback_passed: ["降级放行", "disabled"],
    rescued: ["人工已捞回", "healthy"],
    pending: ["待审核", "disabled"],
    "": ["影子记录", "disabled"]
  };
  let allRows = [], loadedFilters = false;

  async function api(url, method = "GET", body) {
    const headers = { "Content-Type": "application/json", "X-Admin-Intent": "maintain-hub" };
    const resp = await fetch(url, { method, headers, body: body ? JSON.stringify(body) : undefined, cache: "no-store" });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(typeof data.detail === "string" ? data.detail : "请求失败");
    return data;
  }

  function fmtTime(val) {
    return val ? String(val).replace("T", " ").slice(0, 19) : "—";
  }

  function siteText(r) {
    if (!r.plot) return "—";
    return r.sub_plot && r.sub_plot !== r.plot ? `${r.plot}${r.sub_plot}` : r.plot;
  }

  function badge(text, cls) {
    const span = document.createElement("span");
    span.className = "badge " + cls;
    span.textContent = text;
    return span;
  }

  function renderCards(data) {
    const s = data.summary || {};
    const items = [
      ["已完成模型审核", String(s.audit_completed ?? 0), "", "completed"],
      ["审核通过 · 已推送天问", String(s.audit_passed_and_sent ?? 0), "accent-ok", "sent"],
      ["审核通过 · 未确认派单", String((s.passed_confirm ?? 0) - (s.audit_passed_and_sent ?? 0)), "accent-warn"],
      ["审核未通过 · 已拦截", String(s.blocked ?? 0), "accent-block", "blocked"],
      ["拦截/误判率", s.total ? ((s.reject_rate || 0) * 100).toFixed(1) + "%" : "—", "accent-block"],
      ["存疑放行", String(s.passed_uncertain ?? 0), "accent-warn"],
      ["降级放行 / 捞回", `${s.fallback_passed ?? 0} / ${s.rescued ?? 0}`, "accent-warn"],
      ["模型均耗时", s.avg_cost_ms ? (s.avg_cost_ms / 1000).toFixed(1) + "s" : "—", "accent-ok"]
    ];
    const box = $("cards");
    box.replaceChildren();
    for (const [label, value, cls, filter] of items) {
      const card = document.createElement(filter ? "button" : "div");
      if (filter) {
        card.type = "button";
        card.onclick = () => {
          $("audit-state").value = filter === "blocked" ? "blocked" : "";
          $("audit-outcome").value = filter === "blocked" ? "" : filter;
          $("verdict").value = "";
          $("search").value = "";
          load().catch(e => { $("message").textContent = e.message; });
        };
      }
      card.className = "audit-card" + (cls ? " " + cls : "");
      const sp = document.createElement("span");
      sp.textContent = label;
      const st = document.createElement("strong");
      st.textContent = value;
      card.append(sp, st);
      box.append(card);
    }
  }

  function renderTable() {
    const q = $("search").value.trim().toLowerCase();
    const rows = q ? allRows.filter(r =>
      [r.event_id, r.plot, r.sub_plot, r.point_name, r.rule_name, r.rule_code,
       r.what_seen, r.reason, r.event_ai_reason, r.tw_order_id]
        .some(v => String(v || "").toLowerCase().includes(q))
    ) : allRows;
    const tbody = $("rows");
    tbody.replaceChildren();
    for (const r of rows) {
      const tr = tbody.insertRow();
      tr.insertCell().textContent = fmtTime(r.created_at);

      const siteCell = tr.insertCell();
      siteCell.textContent = siteText(r);
      if (r.point_name) {
        const sm = document.createElement("small");
        sm.style.display = "block";
        sm.textContent = r.point_name;
        siteCell.append(sm);
      }

      tr.insertCell().textContent = r.rule_name || r.rule_code || "—";

      const stCell = tr.insertCell();
      const [stLabel, stCls] = STATE_META[r.audit_state || ""] || [r.audit_state || "—", "disabled"];
      stCell.append(badge(stLabel, stCls));

      const vCell = tr.insertCell();
      vCell.textContent = `${r.verdict || r.status || "—"}` + (r.what_seen ? ` · 见「${r.what_seen}」` : "");
      if (r.reason) {
        const sm = document.createElement("small");
        sm.style.display = "block";
        sm.textContent = r.reason;
        vCell.append(sm);
      }

      const modeText = r.status === "dedup_blocked" ? "冷却去重" : (r.status === "done" ? (r.mode === "block" ? "拦截二审" : "影子二审") : r.status);
      tr.insertCell().textContent = `${modeText} / ${r.cost_ms ? (r.cost_ms / 1000).toFixed(1) + "s" : "0s"}`;

      const orderCell = tr.insertCell();
      if (r.manual_override === "rescued") {
        orderCell.textContent = `已捞回（${r.override_by || "-"}）` + (r.tw_order_id ? ` · ${r.tw_order_id}` : "");
      } else {
        orderCell.textContent = r.tw_order_id || (r.order_state ? `状态:${r.order_state}` : "—");
      }

      const actCell = tr.insertCell();
      const btn = document.createElement("button");
      btn.className = "secondary";
      btn.textContent = r.audit_state === "blocked" ? "查看 / 捞回" : "查看详情";
      btn.onclick = () => openDetail(r);
      actCell.append(btn);
    }
    $("message").textContent = rows.length ? `共 ${rows.length} 条记录` : "当前筛选条件下没有二审记录";
  }

  function makeImageFigure(caption, src) {
    const fig = document.createElement("figure");
    const cap = document.createElement("figcaption");
    cap.textContent = caption;
    const img = document.createElement("img");
    img.src = src;
    img.alt = caption;
    img.onerror = () => {
      img.hidden = true;
      const err = document.createElement("small");
      err.textContent = "图片暂不可用或已过保留期";
      fig.append(err);
    };
    fig.append(cap, img);
    return fig;
  }

  function openDetail(r) {
    $("detail-title").textContent = `${siteText(r)} · ${r.point_name || "-"}`;
    $("detail-sub").textContent = `事件号 ${r.event_id} · 规则 ${r.rule_name || r.rule_code || "-"} · 审核时间 ${fmtTime(r.created_at)}`;
    const body = $("detail-body");
    body.replaceChildren();

    const dl = document.createElement("dl");
    dl.className = "detail-grid";
    const meta = [
      ["处置状态", (STATE_META[r.audit_state || ""] || [r.audit_state || "影子记录"])[0]],
      ["二审结论", r.verdict || r.status || "—"],
      ["二审看到内容", r.what_seen || "—"],
      ["二审判定理由", r.reason || r.last_error || "—"],
      ["前序小模型报警", r.event_ai_reason || "—"],
      ["模型 / 耗时 / Token", `${r.model || "-"} · ${r.cost_ms || 0}ms · 输入 ${r.prompt_tokens || 0} / 输出 ${r.eval_tokens || 0}`],
      ["天问工单", r.tw_order_id || (r.order_state || "未建单")],
      ["人工覆写", r.manual_override === "rescued" ? `已由 ${r.override_by || "-"} 于 ${fmtTime(r.override_at)} 捞回${r.override_note ? "（" + r.override_note + "）" : ""}` : "无"]
    ];
    for (const [k, v] of meta) {
      const wrap = document.createElement("div");
      const dt = document.createElement("dt"); dt.textContent = k;
      const dd = document.createElement("dd"); dd.textContent = v;
      wrap.append(dt, dd);
      dl.append(wrap);
    }
    body.append(dl);

    if (r.has_image) {
      const gallery = document.createElement("div");
      gallery.className = "audit-gallery";
      const base = `/api/manage/hub/audit/records/${encodeURIComponent(r.event_id)}/image`;
      gallery.append(makeImageFigure("全景带红框图（送审图 1）", `${base}?marked=1`));
      let boxCount = 0;
      try {
        const parsed = r.boxes_json ? JSON.parse(r.boxes_json) : [];
        boxCount = Array.isArray(parsed) ? Math.min(parsed.length, 2) : 0;
      } catch (_) {}
      for (let i = 0; i < boxCount; i++) {
        gallery.append(makeImageFigure(`框内局部放大原图 ${i + 1}`, `${base}?crop=${i}`));
      }
      body.append(gallery);
    }

    if (r.audit_state === "blocked") {
      const box = document.createElement("div");
      box.className = "audit-rescue-box";
      const title = document.createElement("strong");
      title.textContent = "人工捞回（确认为真实违规）";
      const desc = document.createElement("p");
      desc.style.margin = "6px 0 0";
      desc.textContent = "点击捞回后，系统将重新打开该事件、立即触发天问建单与飞书通知，并停止后续同位置冷却拦截复用本条误判结论。";
      const row = document.createElement("div");
      row.className = "audit-rescue-row";
      const note = document.createElement("input");
      note.placeholder = "可选：填写捞回说明（例如：实为散落塑料袋，非地锁）";
      note.maxLength = 255;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "primary";
      btn.textContent = "人工捞回并派单";
      const status = document.createElement("p");
      status.setAttribute("role", "status");
      btn.onclick = async () => {
        if (!confirm("确认人工捞回该拦截事件并立即触发派单？")) return;
        btn.disabled = true;
        status.textContent = "正在捞回并派单…";
        try {
          await api(`/api/manage/hub/audit/records/${encodeURIComponent(r.event_id)}/rescue`, "POST", { note: note.value.trim() });
          $("detail").close();
          await load();
          $("message").textContent = `已成功捞回事件 ${r.event_id.slice(0, 8)} 并触发派单。`;
        } catch (err) {
          status.textContent = err.message;
          btn.disabled = false;
        }
      };
      row.append(note, btn);
      box.append(title, desc, row, status);
      body.append(box);
    }

    $("detail").showModal();
  }

  async function load() {
    $("message").textContent = "正在读取二审记录…";
    const qs = new URLSearchParams({ days: $("days").value, limit: "200" });
    if ($("audit-outcome").value) qs.set("outcome", $("audit-outcome").value);
    if ($("audit-state").value) qs.set("audit_state", $("audit-state").value);
    if ($("verdict").value) qs.set("verdict", $("verdict").value);
    if ($("plot").value) qs.set("plot", $("plot").value);
    if ($("rule").value) qs.set("rule_code", $("rule").value);
    const data = await api("/api/manage/hub/audit/records?" + qs.toString());
    if (!loadedFilters) {
      for (const p of data.plots || []) $("plot").add(new Option(p, p));
      for (const rule of data.rules || []) $("rule").add(new Option(`${rule.scene || rule.rule_code} (${rule.rule_code})`, rule.rule_code));
      loadedFilters = true;
    }
    allRows = data.audits || [];
    renderCards(data);
    renderTable();
  }

  $("detail-close").onclick = () => $("detail").close();
  $("refresh").onclick = () => load().catch(e => { $("message").textContent = e.message; });
  for (const id of ["days", "audit-outcome", "audit-state", "verdict", "plot", "rule"]) {
    $(id).onchange = () => load().catch(e => { $("message").textContent = e.message; });
  }
  $("search").oninput = renderTable;

  load().catch(e => { $("message").textContent = e.message; });
})();
