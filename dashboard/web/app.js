/* AI 巡检业务看板 · 单页深色版
   地图铺满视口，两侧浮动面板，点地块出抽屉看明细。
   不用任何框架和图表库：内容就是一张地图加几个表，引构建链不划算。 */
"use strict";

const $ = (s, r = document) => r.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const num = n => (n ?? 0).toLocaleString("zh-CN");
const pct = (a, b) => b ? Math.round(a / b * 100) : 0;
const rate = n => n == null ? "—" : `${num(n)}%`;
const feedbackLabel = value => value === 1 ? "有反馈" : value === 0 ? "未反馈" : "待同步";
const duration = n => n == null ? "—" : n < 60 ? `${num(n)} 分钟` : `${num(Math.round(n / 60 * 10) / 10)} 小时`;
const fmtT = s => s ? String(s).slice(0, 16).replace("T", " ") : "";

const STATUS_CN = { open: "待整改", reviewing: "待复核", done: "已完成", rejected: "AI误判", unknown: "未知" };
const REC_CN = { first_alarm: "首次报警", repeat_alarm: "多次报警", auto_cleared: "AI判断正常", unknown: "未知" };
const REVIEW_CN = { confirmed: "确认违规", false_positive: "复核正常", auto_cleared: "AI恢复正常",
  escalated: "已派单", resolved: "已处理", none: "未复核", unknown: "未知" };
const LV_CN = ["未升级", "地块责任人", "项目责任人", "地块主任", "项目总", "职能负责人"];

// 手机上默认只展示前 8 条：37 行列表要划很久才到底。
// 这个数字和 CSS 里 .slist.folded .srow:nth-child(n+9) 对应，改要一起改。
const FOLD_AT = 8;

const state = {
  user: null, options: null, baseOptions: null, sceneOptionsKey: "", sceneOptionsSeq: 0, sceneOptionsAbort: null, data: null, geo: null, proj: null, dateMax: "",
  filters: { from: "", to: "", std_site: "", site_id: "", scene: "" },
  view: { k: 1, x: 0, y: 0 }, tilt: false,
  drawer: null, dtab: "records", page: 1, timer: null, listOpen: false, freshTimer: null,
  loadSeq: 0, drawerSeq: 0, loadAbort: null, drawerAbort: null,
  detail: {}, dataError: false, siteSearch: "", siteSort: "alarm_records",
};

/* ── 请求 ── */
async function api(path, signal) {
  const r = await fetch(path, { credentials: "same-origin", signal });
  if (r.status === 401) { showLogin(); throw Object.assign(new Error("未登录"), {status:401}); }
  if (!r.ok) {
    let m = `请求失败 ${r.status}`;
    try { m = (await r.json()).detail || m; } catch { /* 非 JSON */ }
    throw Object.assign(new Error(m), {status:r.status});
  }
  return r.json();
}
function qs(extra = {}) {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries({ ...state.filters, ...extra }))
    if (v !== "" && v != null) p.set(k, v);
  return p.toString();
}
function toast(m) {
  const t = $("#toast"); t.textContent = m; t.hidden = false;
  clearTimeout(toast._t); toast._t = setTimeout(() => t.hidden = true, 3000);
}
function showLogin() {
  document.body.classList.remove("drawer-open");
  clearInterval(state.timer); clearInterval(state.freshTimer);
  state.loadAbort?.abort(); state.drawerAbort?.abort();
  state.loadSeq++; state.drawerSeq++;
  $("#login").hidden = false; $("#app").hidden = true;
  $("#boot-screen").hidden = true;
}
function showApp() { $("#login").hidden = true; $("#app").hidden = false; }

/* ── 登录 ── */
$("#login-form").addEventListener("submit", async e => {
  e.preventDefault();
  const err = $("#login-err"); err.hidden = true;
  try {
    const r = await fetch("/api/login", {
      method: "POST", headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify({ username: $("#u").value, password: $("#p").value }),
    });
    if (!r.ok) throw new Error((await r.json()).detail || "登录失败");
    await boot().catch(handleBootError);
  } catch (ex) { err.textContent = ex.message; err.hidden = false; }
});
$("#logout").addEventListener("click", async () => {
  await fetch("/api/logout", { method: "POST", credentials: "same-origin" });
  location.reload();
});

initMapControls();

/* ── 面板 ── */
function visibleSites(sites) {
  const q = state.siteSearch.toLocaleLowerCase();
  return sites.filter(s => [s.project, s.std_site, s.sub_site].join(" ").toLocaleLowerCase().includes(q))
    .sort((a,b) => (b[state.siteSort] || 0) - (a[state.siteSort] || 0) || a.site_id - b.site_id);
}
function trendChart() {
  return lineChart(state.data.by_day, [
    { key:"n", label:"巡检", color:"#2fd3e1" },
    { key:"escalated", label:"已派单记录", color:"#f5a623" }],132,Math.max(180,($("#panel-right").clientWidth||308)-28));
}
function refreshPanelGeometry() {
  $("#chart-tip").hidden=true;
  if(!state.data)return;
  $("#trend-content").innerHTML=trendChart();
  bindChartTips($("#panel-right"));
  applyView();
}
function panelWidthLimit(width,other,viewport) {
  return Math.max(240,Math.min(width,600,viewport-other-272));
}
function initPanelControls() {
  if(initPanelControls.ready)return;
  initPanelControls.ready=true;
  let drag=null,frame=null;
  const update = () => {
    if(frame!==null)cancelAnimationFrame(frame);
    frame=requestAnimationFrame(()=>{frame=null;refreshPanelGeometry();});
  };
  const setWidth = (side,width) => {
    const other=$(side==='left'?'#panel-right':'#panel-left').getBoundingClientRect().width;
    const value=panelWidthLimit(width,other,innerWidth);
    document.documentElement.style.setProperty(`--${side}-panel-width`,`${value}px`);
    const handle=$(`#resize-${side}`);
    handle.setAttribute('aria-valuenow',Math.round(value));
    handle.setAttribute('aria-valuemin',240);
    handle.setAttribute('aria-valuemax',Math.floor(Math.min(600,innerWidth-other-272)));
    update();
  };
  for(const side of ['left','right']){
    const handle=$(`#resize-${side}`);
    handle.addEventListener('pointerdown',e=>{
      if(e.button!==0||innerWidth<=880)return;
      e.preventDefault();handle.setPointerCapture(e.pointerId);
      drag={side,id:e.pointerId,x:e.clientX,width:$(`#panel-${side}`).getBoundingClientRect().width};
      document.body.classList.add('resizing-panels');
    });
    handle.addEventListener('pointermove',e=>{
      if(!drag||drag.side!==side||drag.id!==e.pointerId)return;
      setWidth(side,drag.width+(e.clientX-drag.x)*(side==='left'?1:-1));
    });
    const end=()=>{drag=null;document.body.classList.remove('resizing-panels');};
    for(const type of ['pointerup','pointercancel','lostpointercapture'])handle.addEventListener(type,end);
    handle.addEventListener('keydown',e=>{
      if(!['ArrowLeft','ArrowRight'].includes(e.key)||innerWidth<=880)return;
      e.preventDefault();setWidth(side,$(`#panel-${side}`).getBoundingClientRect().width+(e.key==='ArrowRight'?1:-1)*(side==='left'?1:-1)*20);
    });
  }
  addEventListener('blur',()=>{drag=null;document.body.classList.remove('resizing-panels');});
  initPanelControls.fit=()=>{
    if(innerWidth<=880)return;
    const max=(innerWidth-272)/2;
    for(const side of ['left','right'])setWidth(side,Math.min(max,$(`#panel-${side}`).getBoundingClientRect().width));
  };
}
function renderPanels() {
  const d = state.data, k = d.kpi;
  const openOrders = (k.order_pending || 0);
  const shown = visibleSites(d.sites).length;

  $("#panel-left").innerHTML = `
    <div class="sec">
      <h3>地块总览</h3>
      <div class="site-count"><span>已上线地块</span><strong>${num(d.sites.length)}<small> 个</small></strong></div>
      <p class="note">每行数字依次为：报警记录 / 工单 / 工单完成；⚠ 为报错点位数。</p>
      <form id="site-search" class="filters" style="margin-bottom:10px">
        <input name="q" aria-label="搜索地块" placeholder="搜索标准地块、子地块" value="${esc(state.siteSearch)}" style="width:100%">
        <select name="sort" aria-label="地块排序">${[["alarm_records","报警量排序"],["p_fault","报错点位排序"],["order_pending","待处理工单排序"]]
          .map(([value,label]) => `<option value="${value}"${state.siteSort === value ? " selected" : ""}>${label}</option>`).join("")}</select>
        <button type="submit">查找</button>
      </form>
      <div class="slist${state.listOpen ? "" : " folded"}">${visibleSites(d.sites).map(s => `
        <div class="srow" data-site="${s.site_id}">
          <span class="nm">${esc(s.sub_site)}<small>${esc(s.district || s.project || "")}　点位 ${s.p_total}</small></span>
          <span class="st"><i>${num(s.alarm_records ?? s.records)}</i><i class="a">${num(s.orders)}</i><i class="c">${num(s.order_done)}</i>${
            s.p_fault ? `<i class="f">⚠${s.p_fault}</i>` : ""}<i class="loc" data-loc title="在地图上定位">◎</i></span>
        </div>`).join("")}</div>
      ${shown > FOLD_AT ? `<button class="ghost foldbtn" id="foldbtn">${
        state.listOpen ? "收起" : `展开全部 ${shown} 个地块`}</button>` : ""}
    </div>`;

  $("#panel-right").innerHTML = `
    <div class="sec">
      <h3>总览</h3>
      <div class="kpis">
        <div class="kpi points-kpi" role="button" tabindex="0" data-kpi="points"><span class="k">点位数量</span><span class="v">${num(k.points_total)}</span>
          <span class="n">有效 ${num(k.points_valid)} · 无效 ${num(k.points_invalid)}</span></div>
        <div class="kpi" role="button" tabindex="0" data-kpi="alarms"><span class="k">报警记录</span><span class="v">${num(k.alarm_records)}</span>
          <span class="n">每条计 1，不累加连续次数</span></div>
        <div class="kpi alert" role="button" tabindex="0" data-kpi="orders"><span class="k">实际工单</span><span class="v">${num(k.orders)}</span>
          <span class="n">完成 ${num(k.order_done)}，待处理 ${num(openOrders)}；误判 ${num(k.order_rejected)}，未知 ${num(k.order_unknown)}</span></div>
        <div class="kpi bad" role="button" tabindex="0" data-kpi="high"><span class="k">升至项目总+</span><span class="v">${num(k.high_escalation)}</span>
          <span class="n">报警 5 次以上</span></div>
        <div class="kpi"><span class="k">报警点位占比</span><span class="v">${rate(k.alarm_point_rate)}</span>
          <span class="n">有报警 ${num(k.alarming_points)} / 当前有效 ${num(k.points_valid)} 个</span></div>
        <div class="kpi" role="button" tabindex="0" data-kpi="misjudge"><span class="k">AI 误判率</span><span class="v">${rate(k.misjudge_rate)}</span>
          <span class="n">误判 ${num(k.misjudge_records)} / 排除首次后 ${num(k.misjudge_base)} 条；未标记 ${num(k.misjudge_unmarked)}</span></div>
        <div class="kpi" role="button" tabindex="0" data-kpi="feedback"><span class="k">工单反馈率</span><span class="v">${rate(k.feedback_rate)}</span>
          <span class="n">有反馈 ${num(k.feedback_orders)} / 工单 ${num(k.orders)} 条${k.feedback_unknown ? `；${num(k.feedback_unknown)} 条待同步` : ""}</span></div>
        <div class="kpi points-kpi" role="button" tabindex="0" data-kpi="handled"><span class="k">平均报警处理耗时</span><span class="v">${duration(k.avg_handling_minutes)}</span>
          <span class="n">${num(k.handling_samples)} 条有效样本；缺时间 ${num(k.handling_missing)}，时间异常 ${num(k.handling_invalid)}</span></div>
      </div>
    </div>
    <div class="sec">
      <h3>按创建日期的巡检批次</h3><p class="note">展示各日创建记录的当前状态；不代表当天完成量。</p>
      <div id="trend-content">${trendChart()}</div>
    </div>
    <div class="sec">
      <h3>场景分布</h3>
      ${bars(d.by_scene, "scene", "n")}
      ${k.scene_unmatched ? `<p class="note">${num(k.scene_unmatched)} 条历史记录未匹配到当前点位场景，未计入本图。</p>` : ""}
    </div>
    <div class="sec">
      <h3>告警升级层级</h3>
      <p class="note">按持续报警次数推导，2 次起逐级升到 6 次的职能负责人。</p>
      ${bars(d.by_level, "label", "n", "var(--orange)")}
    </div>`;

  bindChartTips($("#panel-right"));
  $("#site-search").addEventListener("submit", e => {
    e.preventDefault(); const fields = new FormData(e.target);
    state.siteSearch = String(fields.get("q") || "").trim();
    state.siteSort = String(fields.get("sort") || "alarm_records"); renderPanels();
  });
  $("#panel-right").querySelectorAll("[data-kpi]").forEach(el => {
    const open = () => {
      const kind = el.dataset.kpi;
      const site = d.sites.find(s => String(s.site_id) === String(state.filters.site_id)) ||
        { site_id: null, sub_site: "当前筛选范围", project: state.filters.std_site };
      openDrawer(site, kind === "points" ? "points" : ["orders","feedback"].includes(kind) ? "orders" : "records",
        kind === "misjudge" ? { misjudge_only: true } : kind === "feedback" ? { feedback_only: true } : kind === "alarms" ? { alarm_only: true } : kind === "handled" ? { alarm_only: true, std_review: "resolved" } : kind === "high" ? { min_level: "4" } : {});
    };
    el.addEventListener("click", open);
    el.addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); } });
  });
  const fb = $("#foldbtn");
  if (fb) fb.addEventListener("click", () => {
    state.listOpen = !state.listOpen;
    renderPanels();
  });

  $("#panel-left").querySelectorAll(".srow").forEach(el => {
    const id = +el.dataset.site;
    el.addEventListener("mouseenter", () => highlight(id));
    el.addEventListener("mouseleave", () => highlight(0));
    el.addEventListener("click", e => {
      if (e.target.closest("[data-loc]")) { focusSite(id); return; }
      openDrawer(d.sites.find(s => s.site_id === id));
    });
  });
}

/* ── 抽屉 ── */
async function openDrawer(site, tab = state.dtab, detail = {}) {
  if (!site) return;
  if (state.dataError) { toast("当前查询尚未成功，请先重新查询"); return; }
  state.drawer = site; state.page = 1; state.detail = detail; state.dtab = tab;
  $("#drawer-tabs").querySelectorAll("button").forEach(b => b.classList.toggle("on", b.dataset.dt === tab));
  $("#drawer").hidden = false;
  document.body.classList.add("drawer-open");
  $("#drawer-title").textContent = `${site.sub_site}　${site.district || site.project || ""}`;
  await renderDrawer();
}
function closeDrawer() {
  state.drawerAbort?.abort(); state.drawerSeq++;
  $("#drawer").hidden = true; state.drawer = null;
  document.body.classList.remove("drawer-open");
  $("#lightbox").hidden = true;
}
$("#drawer-close").addEventListener("click", () => {
  closeDrawer();
});
$("#drawer-tabs").addEventListener("click", e => {
  const b = e.target.closest("[data-dt]");
  if (!b) return;
  $("#drawer-tabs").querySelectorAll("button").forEach(x =>
    x.classList.toggle("on", x === b));
  state.dtab = b.dataset.dt; state.page = 1; state.detail = {};
  renderDrawer();
});

async function renderDrawer() {
  const body = $("#drawer-body"), site = state.drawer;
  if (!site) return;
  state.drawerAbort?.abort();
  const controller = new AbortController(); state.drawerAbort = controller;
  const seq = ++state.drawerSeq, tab = state.dtab;
  body.innerHTML = `<div class="loading">加载中…</div>`;
  const base = { site_id: site.site_id || state.filters.site_id, page: state.page,
                 size: 40, ...state.detail };
  const current = () => seq === state.drawerSeq && state.drawer === site;
  try {
    const d = await api(`/api/${tab}?${qs(base)}`, controller.signal);
    if (!current()) return;
    if (tab === "records") body.innerHTML = detailTools(tab, base) + tableRecords(d) + pager(d);
    else if (tab === "orders") body.innerHTML = detailTools(tab, base) + tableOrders(d) + pager(d);
    else body.innerHTML = tablePoints(d, site);
  } catch (e) {
    if (!current() || e.name === "AbortError") return;
    body.innerHTML = `<div class="empty">${esc(e.message)}</div>`;
  }
  if (!current()) return;
  body.querySelectorAll("[data-pg]").forEach(b => b.addEventListener("click", () => {
    state.page += b.dataset.pg === "next" ? 1 : -1; renderDrawer();
  }));
  body.querySelectorAll(".thumb").forEach(img => img.addEventListener("click", () => {
    $("#lb-img").src = img.src; $("#lightbox").hidden = false;
  }));
  body.querySelector("[data-detail-form]")?.addEventListener("submit", e => {
    e.preventDefault(); state.detail = { ...state.detail, ...Object.fromEntries(new FormData(e.target)) };
    state.page = 1; renderDrawer();
  });
}
function detailTools(tab, base) {
  const choices = tab === "records" ? REC_CN : STATUS_CN;
  const note = `${state.detail.misjudge_only ? "仅看非首次报警记录中标记为AI误判的记录。" : ""}${state.detail.feedback_only ? "仅看有工单反馈或AI误判反馈的工单。" : ""}${state.detail.alarm_only ? "仅看报警记录。" : ""}${state.detail.std_review === "resolved" ? "仅看已处理记录。" : ""}`;
  return `${note ? `<p class="note">${note}</p>` : ""}<form data-detail-form class="filters" style="padding:10px 0">
    <select name="std_status" aria-label="状态筛选"><option value="">全部状态</option>${
      Object.entries(choices).map(([k,v]) => `<option value="${k}"${state.detail.std_status === k ? " selected" : ""}>${esc(v)}</option>`).join("")}</select>
    ${tab === "records" ? `<input name="keyword" aria-label="搜索巡检记录" placeholder="位置、点位或 AI 结论" value="${esc(state.detail.keyword || "")}">` : ""}
    <select name="min_level" aria-label="最低升级层级"><option value="">全部层级</option>${
      LV_CN.slice(1).map((v,i) => `<option value="${i+1}"${String(state.detail.min_level) === String(i+1) ? " selected" : ""}>${esc(v)}及以上</option>`).join("")}</select>
    <button type="submit">筛选</button>
    <a class="detail-export" href="/api/export/${tab}?${esc(qs(base))}" title="最多导出 20,000 条">导出当前条件（最多2万条）</a>
  </form>`;
}

function thumbs(r) {
  let t = [];
  try { t = JSON.parse(r.photo_tokens || "[]"); } catch { /* 忽略 */ }
  return t.map((_, i) =>
    `<img class="thumb" loading="lazy" src="/api/photo/${encodeURIComponent(r.record_id)}/${i}?source_id=${encodeURIComponent(r.source_id)}" alt="截图">`
  ).join(" ") || "—";
}
function tableRecords(d) {
  if (!d.rows.length) return `<div class="empty">该条件下没有巡检记录</div>`;
  return `<table class="detail-table"><thead><tr><th>时间</th><th>位置</th><th>点位报警量</th><th>场景</th><th>截图</th>
    <th>AI 结论</th><th>状态</th><th>复核</th><th>AI误判</th><th>处理完成（修正）</th><th>处理耗时</th><th class="n">次数</th><th>层级</th><th>工单</th>
    </tr></thead><tbody>${d.rows.map(r => `<tr>
      <td data-label="时间">${fmtT(r.src_created_at)}</td>
      <td data-label="位置"><span class="trunc" title="${esc(r.location)}">${esc(r.location || "—")}</span></td>
      <td data-label="点位报警量" class="n">${num(r.point_alarm_records)}</td>
      <td data-label="场景">${esc(r.scene || "—")}</td><td data-label="截图">${thumbs(r)}</td>
      <td data-label="AI 结论"><span class="trunc" title="${esc(r.ai_conclusion)}">${esc(r.ai_conclusion || "—")}</span></td>
      <td data-label="状态">${esc(REC_CN[r.std_status] || r.raw_status || "—")}</td>
      <td data-label="复核">${esc(REVIEW_CN[r.std_review] || "—")}</td><td data-label="AI误判">${esc(r.is_misjudge || "未标记")}</td>
      <td data-label="处理完成（修正）">${fmtT(r.handled_at) || "—"}</td><td data-label="处理耗时">${duration(r.handling_minutes)}</td>
      <td data-label="次数" class="n">${r.alarm_times ?? "—"}</td>
      <td data-label="层级"><span class="tag lv${r.escalation_lv}">${esc(r.escalation_label)}</span></td>
      <td data-label="工单">${esc(r.order_nos || "—")}</td></tr>`).join("")}</tbody></table>`;
}
function tableOrders(d) {
  if (!d.rows.length) return `<div class="empty">该条件下没有工单</div>`;
  return `<table class="detail-table"><thead><tr><th>工单号</th><th>创建</th><th>处理完成（修正）</th><th>工单反馈</th><th>AI误判反馈</th><th>状态</th><th>位置</th>
    <th>场景</th><th class="n">次数</th><th>层级</th><th>责任人</th><th>地块主任</th>
    </tr></thead><tbody>${d.rows.map(r => `<tr>
      <td data-label="工单号">${esc(r.order_no || "—")}</td><td data-label="创建">${fmtT(r.src_created_at)}</td>
      <td data-label="处理完成（修正）">${fmtT(r.handled_at) || "—"}</td>
      <td data-label="工单反馈">${feedbackLabel(r.has_order_feedback)}</td><td data-label="AI误判反馈">${feedbackLabel(r.has_ai_feedback)}</td>
      <td data-label="状态"><span class="tag ${r.std_status}">${esc(STATUS_CN[r.std_status] || "—")}</span></td>
      <td data-label="位置"><span class="trunc" title="${esc(r.location)}">${esc(r.location || "—")}</span></td>
      <td data-label="场景">${esc(r.scene || "—")}</td><td data-label="次数" class="n">${r.alarm_times ?? "—"}</td>
      <td data-label="层级"><span class="tag lv${r.escalation_lv || 0}">${esc(r.escalation_label)}</span></td>
      <td data-label="责任人">${esc(r.owner || "—")}</td><td data-label="地块主任">${esc(r.director || "—")}</td></tr>`).join("")}</tbody></table>`;
}
function tablePoints(d, site) {
  const s = site.site_id ? d.sites.find(x => x.site_id === site.site_id) :
    { points: d.sites.flatMap(x => x.points.map(p => ({ ...p, name: `${x.sub_site} / ${p.name || p.code}` }))) };
  if (!s || !s.points.length) return `<div class="empty">该地块没有点位</div>`;
  const points = [...s.points].sort((a,b) => (b.point_alarm_records || 0) - (a.point_alarm_records || 0));
  const CN = { live: `近${d.days}天有告警`, idle: `近${d.days}天无告警`, fault: "取流失败", dead: "已停用" };
  const KIND = { auth: "账号密码", timeout: "取流超时", unreachable: "连不上",
    stream: "码流异常", other: "待确认" };
  const faulty = s.points.filter(p => p.state === "fault").length;
  return `<p class="note" style="padding:10px 0;color:var(--ink-3);font-size:12px">
      共 ${s.points.length} 个点位${faulty ? `，其中 <b style="color:var(--red)">${faulty} 个取流失败</b>，
      照「修复建议」那列处理即可` : ""}。
      「无告警」只表示这 ${d.days} 天没出违规，规则是「仅记录违规」，画面干净本来就不产生记录。</p>
    <table class="detail-table"><thead><tr><th>点位</th><th>点位报警量</th><th>场景</th><th>状态</th><th>类型</th><th>修复建议</th></tr></thead>
    <tbody>${points.map(p => `<tr>
      <td data-label="点位">${esc(p.name || p.code)}</td><td data-label="点位报警量" class="n">${num(p.point_alarm_records)}</td><td data-label="场景">${esc(p.scene || "—")}</td>
      <td data-label="状态"><span class="tag ${p.state === "fault" ? "lv5" : (p.state === "live" ? "open" : "unknown")}"
        >${CN[p.state]}</span></td>
      <td data-label="类型">${p.err_kind ? `<span class="tag unknown">${esc(KIND[p.err_kind] || p.err_kind)}</span>` : "—"}</td>
      <td data-label="修复建议">${p.err ? `<span title="${esc(p.err)}">${esc(p.err)}</span>` : "—"}</td>
      </tr>`).join("")}</tbody></table>`;
}
function pager(d) {
  const pages = Math.max(1, Math.ceil(d.total / d.size));
  return `<div class="pager">
    <button class="ghost" data-pg="prev" ${d.page <= 1 ? "disabled" : ""}>上一页</button>
    <span>第 ${d.page} / ${pages} 页　共 ${num(d.total)} 条</span>
    <button class="ghost" data-pg="next" ${d.page >= pages ? "disabled" : ""}>下一页</button>
  </div>`;
}
$("#lb-close").addEventListener("click", () => $("#lightbox").hidden = true);
$("#lightbox").addEventListener("click", e => {
  if (e.target.id === "lightbox") $("#lightbox").hidden = true;
});

/* ── 筛选 ── */
function applyDateLimit(value) {
  state.dateMax = value || "";
  for (const id of ["#f-from", "#f-to"]) {
    const input = $(id);
    input.max = state.dateMax;
    input.disabled = !state.dateMax;
    input.title = state.dateMax ? `数据更新至 ${state.dateMax}，该日之后暂不可选` : "暂无可筛选的已同步日期";
    if (input.value && (!state.dateMax || input.value > state.dateMax)) input.value = "";
  }
}
function datesWithinLimit() {
  const values = [$("#f-from").value, $("#f-to").value].filter(Boolean);
  if (values.some(value => !state.dateMax || value > state.dateMax)) {
    toast(state.dateMax ? `数据更新至 ${state.dateMax}，请选择该日或之前的日期` : "暂无可筛选的已同步日期");
    return false;
  }
  return true;
}
for (const id of ["#f-from", "#f-to"]) {
  $(id).addEventListener("change", () => {
    if (!datesWithinLimit()) $(id).value = "";
    refreshDateScenes();
  });
}
function dateOptionsKey() {
  const from = $("#f-from").value, to = $("#f-to").value;
  return from || to ? new URLSearchParams({ ...(from ? {from} : {}), ...(to ? {to} : {}) }).toString() : "";
}
async function refreshDateScenes() {
  if (!state.options || !datesWithinLimit()) return false;
  if ($("#f-from").value && $("#f-to").value && $("#f-from").value > $("#f-to").value) return false;
  const key = dateOptionsKey(), seq = ++state.sceneOptionsSeq;
  state.sceneOptionsAbort?.abort();
  const controller = new AbortController(); state.sceneOptionsAbort = controller;
  $("#apply").disabled = true; $("#f-scene").disabled = true;
  try {
    const options = key ? await api(`/api/filters?${key}`, controller.signal) : (state.baseOptions || state.options);
    if (seq !== state.sceneOptionsSeq || key !== dateOptionsKey()) return false;
    const scene = $("#f-scene").value, site = $("#f-sub").value;
    state.options = options; state.sceneOptionsKey = key;
    $("#f-scene").innerHTML = `<option value="">全部场景</option>` +
      options.scenes.map(v => `<option${v === scene ? " selected" : ""}>${esc(v)}</option>`).join("");
    if (scene && !options.scenes.includes(scene)) $("#f-scene").value = "";
    refreshSubs(site);
    return true;
  } catch (e) {
    if (seq === state.sceneOptionsSeq && e.name !== "AbortError") toast("场景选项加载失败，请点击查询重试");
    return false;
  } finally {
    if (seq === state.sceneOptionsSeq) { $("#apply").disabled = false; $("#f-scene").disabled = false; }
  }
}
function fillOptions() {
  const o = state.options, f = state.filters;
  applyDateLimit(o.max_date);
  $("#f-standard").innerHTML = `<option value="">全部标准地块</option>` +
    o.std_sites.map(v => `<option${v === f.std_site ? " selected" : ""}>${esc(v)}</option>`).join("");
  $("#f-scene").innerHTML = `<option value="">全部场景</option>` +
    o.scenes.map(v => `<option${v === f.scene ? " selected" : ""}>${esc(v)}</option>`).join("");
  refreshSubs();
}
function refreshSubs(selected = state.filters.site_id) {
  const o = state.options;
  let sites = o.sites;
  const standard = $("#f-standard").value, scene = $("#f-scene").value;
  if (standard) sites = sites.filter(s => s.std_site === standard);
  if (scene) sites = sites.filter(s => (s.scenes || []).includes(scene));
  $("#f-sub").innerHTML = `<option value="">全部子地块</option>` +
    sites.map(v => `<option value="${v.id}"${String(v.id) === String(selected) ? " selected" : ""}>${esc(v.sub_site)}${standard ? "" : `（${esc(v.std_site)}）`}</option>`).join("");
}
$("#f-scene").addEventListener("change", () => refreshSubs($("#f-sub").value));
$("#f-standard").addEventListener("change", () => {
  refreshSubs(); $("#f-sub").value = "";
});
$("#apply").addEventListener("click", async () => {
  if (!datesWithinLimit()) return;
  if ($("#f-from").value && $("#f-to").value && $("#f-from").value > $("#f-to").value) {
    toast("开始日期不能晚于结束日期"); return;
  }
  if (dateOptionsKey() !== state.sceneOptionsKey && !await refreshDateScenes()) return;
  closeDrawer();
  state.filters = {
    from: $("#f-from").value, to: $("#f-to").value,
    std_site: $("#f-standard").value, site_id: $("#f-sub").value,
    scene: $("#f-scene").value,
  };
  load();
});
$("#reset").addEventListener("click", () => {
  ["f-from", "f-to"].forEach(i => $("#" + i).value = "");
  state.filters = { from: "", to: "", std_site: "", site_id: "", scene: "" };
  state.sceneOptionsSeq++; state.sceneOptionsAbort?.abort(); state.sceneOptionsKey = "";
  if (state.baseOptions) state.options = state.baseOptions;
  $("#apply").disabled = false; $("#f-scene").disabled = false;
  closeDrawer(); fillOptions(); load();
});

/* ── 大屏 ── */
$("#screen-btn").addEventListener("click", () => {
  const on = !document.body.classList.contains("screen");
  document.body.classList.toggle("screen", on);
  $("#screen-btn").textContent = on ? "退出大屏" : "大屏";
  clearInterval(state.timer);
  if (on) {
    state.timer = setInterval(load, 120000);
    if (document.documentElement.requestFullscreen)
      document.documentElement.requestFullscreen().catch(() => { });
  } else if (document.fullscreenElement) {
    document.exitFullscreen().catch(() => {});
  }
});
document.addEventListener("fullscreenchange", () => {
  if (!document.fullscreenElement) {
    document.body.classList.remove("screen");
    $("#screen-btn").textContent = "大屏";
    clearInterval(state.timer);
  }
});

/* ── 新鲜度 ── */
async function loadFreshness() {
  const el = $("#fresh");
  try {
    const f = await api("/api/freshness");
    if (state.options) state.options.max_date = f.max_date;
    if (state.baseOptions) state.baseOptions.max_date = f.max_date;
    applyDateLimit(f.max_date);
    if (!f.source_count) { el.textContent = "暂无授权数据源"; el.className = "fresh warn"; return; }
    el.textContent = (state.dataError ? "查询未成功，当前为上次结果 · " : "") +
      `数据检查时间 ${fmtT(f.checked_at) || "尚未检查"}` +
      (f.stale ? " · 数据延迟/异常" : "") +
      (f.problem_sources.length ? ` · ${f.problem_sources.length} 源异常` : "");
    el.className = "fresh" + (f.stale || state.dataError ? " warn" : "");
    const registry = f.phases.registry;
    el.title = `所有授权源最近写入：${fmtT(f.synced_at) || "尚未同步"}\n` +
      `完整核对：${fmtT(f.full_sync_at) || "尚未核对"}\n` +
      `点位/责任人/授权：${fmtT(registry?.finished_at) || "尚未同步"}（${registry?.status || "未知"}）`;
  } catch (e) {
    el.textContent = "同步状态获取失败"; el.className = "fresh warn"; el.title = e.message;
  }
}

/* ── 装载 ── */
async function load() {
  state.loadAbort?.abort();
  const controller = new AbortController(); state.loadAbort = controller;
  const seq = ++state.loadSeq;
  state.dataError = true;
  $("#apply").textContent = "查询中…";
  try {
    const [data, geo] = await Promise.all([
      api(`/api/dashboard?${qs()}`, controller.signal),
      state.geo || fetch("data/kunming.geojson", { signal: controller.signal }).then(r => {
        if (!r.ok) throw new Error("地图加载失败"); return r.json();
      }),
    ]);
    if (seq !== state.loadSeq) return;
    state.data = data; state.geo = geo; state.dataError = false;
    renderPanels(); drawMap();
    loadFreshness();
  } catch (e) {
    if (seq !== state.loadSeq || e.name === "AbortError") return;
    // 区分请求失败和拿到数据后的绘制异常，避免误报旧数据。
    $("#fresh").textContent = state.dataError ? "查询失败，当前为上次成功结果" : "数据已更新，页面显示异常";
    $("#fresh").className = "fresh warn";
    toast(state.dataError ? e.message : "页面显示异常，请刷新后重试");
    if (!state.data) $("#panel-right").innerHTML = `<div class="empty">${esc(e.message)}</div>`;
  } finally {
    if (seq === state.loadSeq) $("#apply").textContent = "查询";
  }
}

async function boot() {
  $("#login").hidden = true; $("#app").hidden = true;
  $("#boot-screen").hidden = false; $("#boot-retry").hidden = true;
  $("#boot-message").textContent = "正在确认登录状态…";
  const me = await api("/api/me");
  state.user = me;
  $("#who").textContent = me.display_name?.trim() || (me.source === "feishu" ? "飞书用户" : me.username);
  $("#boot-message").textContent = "正在进入巡检看板…";
  state.options = await api("/api/filters");
  state.baseOptions = state.options;
  fillOptions();
  showApp();
  initPanelControls();
  await load();
  $("#boot-screen").hidden = true;
  if ($("#app").hidden) return;
  const url = new URL(location.href);
  if (url.searchParams.get("auth") === "complete") {
    url.searchParams.delete("auth"); history.replaceState(null, "", url.pathname + url.search + url.hash);
  }
  clearInterval(state.freshTimer);
  state.freshTimer = setInterval(loadFreshness, 300000);
}

let resizeFrame;
addEventListener("resize", () => {
  cancelAnimationFrame(resizeFrame);
  resizeFrame = requestAnimationFrame(() => { initPanelControls.fit?.(); if (state.data) { drawMap(); refreshPanelGeometry(); } });
});
addEventListener("keydown", e => {
  if (e.key === "Escape") {
    if (!$("#lightbox").hidden) $("#lightbox").hidden = true;
    else closeDrawer();
  }
});

async function handleBootError(error) {
  if (error.status !== 401) {
    $("#login").hidden = true; $("#app").hidden = true;
    $("#boot-screen").hidden = false; $("#boot-retry").hidden = false;
    $("#boot-message").textContent = "看板暂时加载失败，请重试。";
    return;
  }
  showLogin();
  const local = new URLSearchParams(location.search).has("local");
  $("#login-form").hidden = !local;
  try {
    const o = await (await fetch("/api/auth/options")).json();
    $("#feishu-go").hidden = !o.feishu;
    if (!o.feishu) $("#login-form").hidden = false;
  } catch { $("#login-form").hidden = false; }
}
$("#boot-retry").addEventListener("click", () => boot().catch(handleBootError));
boot().catch(handleBootError);
