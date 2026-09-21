/* AI 巡检业务看板前端。不依赖框架，图表用内联 SVG 手绘。 */
"use strict";

const $ = (s, r = document) => r.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const num = n => (n ?? 0).toLocaleString("zh-CN");
const pct = (a, b) => b ? Math.round(a / b * 100) : 0;
const fmtDate = s => s ? String(s).slice(0, 10) : "";
const fmtTime = s => s ? String(s).slice(0, 16).replace("T", " ") : "";

const STATUS_CN = { open: "待整改", reviewing: "待复核", done: "已完成", rejected: "AI误判", unknown: "未知" };
const REC_STATUS_CN = { first_alarm: "首次报警", repeat_alarm: "多次报警", auto_cleared: "AI判断正常", unknown: "未知" };
const REVIEW_CN = {
  confirmed: "确认违规", false_positive: "复核正常", auto_cleared: "AI恢复正常",
  escalated: "已派单", resolved: "已处理", none: "未复核", unknown: "未知"
};

const state = {
  view: "overview", user: null, options: null,
  filters: { from: "", to: "", project: "", std_site: "", sub_site: "", scene: "" },
  page: { records: 1, orders: 1 },
  siteId: null, screen: false, timer: null,
};

/* ── 请求 ── */
async function api(path, opts = {}) {
  const r = await fetch(path, { credentials: "same-origin", ...opts });
  if (r.status === 401) { showLogin(); throw new Error("未登录"); }
  if (!r.ok) {
    let msg = `请求失败 ${r.status}`;
    try { msg = (await r.json()).detail || msg; } catch { /* 非 JSON */ }
    throw new Error(msg);
  }
  return r.json();
}
function qs(extra = {}) {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries({ ...state.filters, ...extra })) {
    if (v !== "" && v != null) p.set(k, v);
  }
  return p.toString();
}
function toast(msg) {
  const t = $("#toast"); t.textContent = msg; t.hidden = false;
  clearTimeout(toast._t); toast._t = setTimeout(() => t.hidden = true, 3200);
}

/* ── 登录 ── */
function showLogin() { $("#login").hidden = false; $("#app").hidden = true; }
function showApp() { $("#login").hidden = true; $("#app").hidden = false; }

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
    await boot();
  } catch (ex) { err.textContent = ex.message; err.hidden = false; }
});

$("#logout").addEventListener("click", async () => {
  await fetch("/api/logout", { method: "POST", credentials: "same-origin" });
  location.reload();
});

/* ── 图表 ── */
function lineChart(data, { xKey, series, height = 200 }) {
  if (!data.length) return `<div class="empty">该条件下没有数据</div>`;
  // padR 要留得下最右边那个日期标签，否则末日会被裁掉半截
  const W = 760, H = height, padL = 44, padR = 34, padT = 12, padB = 26;
  const maxV = Math.max(1, ...data.flatMap(d => series.map(s => d[s.key] || 0)));
  const step = data.length > 1 ? (W - padL - padR) / (data.length - 1) : 0;
  const x = i => padL + i * step;
  const y = v => H - padB - (v / maxV) * (H - padT - padB);
  const ticks = [0, Math.round(maxV / 2), maxV];
  const grid = ticks.map(t =>
    `<line x1="${padL}" y1="${y(t)}" x2="${W - padR}" y2="${y(t)}" stroke="var(--line-2)"/>` +
    `<text x="${padL - 7}" y="${y(t) + 4}" text-anchor="end" font-size="11" fill="var(--ink-3)">${t}</text>`
  ).join("");
  const labelEvery = Math.ceil(data.length / 9);
  const xlab = data.map((d, i) => i % labelEvery === 0 || i === data.length - 1
    ? `<text x="${x(i)}" y="${H - 8}" text-anchor="middle" font-size="11" fill="var(--ink-3)">${esc(String(d[xKey]).slice(5))}</text>` : "").join("");
  const paths = series.map(s => {
    const pts = data.map((d, i) => `${x(i)},${y(d[s.key] || 0)}`).join(" ");
    const dots = data.map((d, i) =>
      `<circle cx="${x(i)}" cy="${y(d[s.key] || 0)}" r="3.5" fill="${s.color}"><title>${esc(d[xKey])} ${s.label} ${d[s.key] || 0}</title></circle>`).join("");
    return `<polyline points="${pts}" fill="none" stroke="${s.color}" stroke-width="2"
      stroke-linejoin="round"/>${dots}`;
  }).join("");
  // 图例放在 SVG 外面。画在里面会压住 Y 轴最大值刻度和最靠上的数据点。
  const legend = `<div class="chart-legend">` + series.map(s =>
    `<span><i style="background:${s.color}"></i>${esc(s.label)}</span>`).join("") + `</div>`;
  return legend + `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="每日趋势">
    ${grid}${paths}${xlab}</svg>`;
}

function barList(rows, { label, value, extra, color = "var(--blue)" }) {
  if (!rows.length) return `<div class="empty">该条件下没有数据</div>`;
  const max = Math.max(1, ...rows.map(r => r[value] || 0));
  return `<div class="bars">` + rows.map(r => {
    const v = r[value] || 0;
    const w = Math.max(2, Math.round(v / max * 100));
    const sub = extra ? `<span style="color:var(--ink-3)"> / ${num(r[extra] || 0)}</span>` : "";
    return `<div class="bar-row">
      <span class="lbl" title="${esc(r[label])}">${esc(r[label])}</span>
      <span class="bar-track"><span class="bar-fill" style="width:${w}%;background:${color}"></span></span>
      <span class="num">${num(v)}${sub}</span></div>`;
  }).join("") + `</div>`;
}

/* ── 业务总览 ── */
async function viewOverview() {
  const main = $("#main");
  main.innerHTML = `<div class="loading">加载中…</div>`;
  const d = await api(`/api/overview?${qs()}`);
  const k = d.kpi;
  const kpis = [
    ["巡检记录", num(k.records), "", `${k.sites || 0} 个地块产生`, { view: "records" }],
    ["AI 自动复判正常", num(k.auto_cleared), "ok",
      `占 ${pct(k.auto_cleared, k.records)}%，无需人工介入`, { view: "records", std_status: "auto_cleared" }],
    ["持续异常", num(k.persisting), "alert",
      `首次 ${num(k.first_alarm)} + 多次 ${num(k.repeat_alarm)}`, { view: "records", std_status: "repeat_alarm" }],
    ["已派工单", num(k.orders), "alert",
      `待整改 ${num(k.open_cnt)}，已完成 ${num(k.done_cnt)}`, { view: "orders" }],
    ["升级到项目总及以上", num(k.high_escalation), "bad",
      `报警 5 次以上，需管理层介入`, { view: "orders", min_level: 4 }],
  ];
  main.innerHTML = `
    <div class="kpis">${kpis.map(([t, v, c, n, drill]) => `
      <div class="kpi ${c}" data-drill='${esc(JSON.stringify(drill))}'>
        <span class="k">${t}</span><span class="v">${v}</span><span class="n">${n}</span>
      </div>`).join("")}</div>

    <div class="card">
      <h2>每日趋势</h2>
      <p class="note">巡检记录与派单量按天统计。派单意味着异常持续到第二次报警。</p>
      ${lineChart(d.by_day, {
    xKey: "d", series: [
      { key: "n", label: "巡检记录", color: "var(--blue)" },
      { key: "escalated", label: "派单", color: "var(--orange)" }],
  })}
    </div>

    <div class="grid2">
      <div class="card"><h2>场景分布</h2>
        <p class="note">右侧为该场景下的派单数。</p>
        ${barList(d.by_scene, { label: "scene", value: "n", extra: "escalated" })}</div>
      <div class="card"><h2>告警升级层级</h2>
        <p class="note">按持续报警次数推导：2次→地块责任人，逐级升到 6次→职能负责人。</p>
        ${barList(d.by_level, { label: "label", value: "n", color: "var(--orange)" })}</div>
    </div>

    <div class="card">
      <h2>待办最多的地块</h2>
      <p class="note">按派单量排序。点击行进入该地块详情。</p>
      <div class="tablewrap"><table>
        <thead><tr><th>项目</th><th>标准地块</th><th>子地块</th>
          <th class="n">巡检记录</th><th class="n">派单</th><th class="n">派单率</th></tr></thead>
        <tbody>${d.top_sites.map(r => `
          <tr class="clickable" data-site="${r.site_id}">
            <td>${esc(r.project)}</td><td>${esc(r.std_site)}</td><td>${esc(r.sub_site)}</td>
            <td class="n">${num(r.n)}</td><td class="n">${num(r.escalated)}</td>
            <td class="n">${pct(r.escalated, r.n)}%</td></tr>`).join("")}</tbody>
      </table></div>
    </div>`;

  main.querySelectorAll(".kpi[data-drill]").forEach(el => {
    el.addEventListener("click", () => {
      const d = JSON.parse(el.dataset.drill || "{}");
      if (!d.view) return;
      state.drill = d;
      switchView(d.view);
    });
  });
  main.querySelectorAll("tr[data-site]").forEach(tr =>
    tr.addEventListener("click", () => openSite(+tr.dataset.site)));
}

/* ── 地块对比 ── */
async function viewSites() {
  const main = $("#main");
  main.innerHTML = `<div class="loading">加载中…</div>`;
  const { rows } = await api(`/api/sites?${qs()}`);
  const ownerTag = r => {
    if (!r.owner_scenes) return `<span class="tag unknown">未配置</span>`;
    const cls = r.owner_full === r.owner_scenes ? "full" : "gap";
    return `<span class="tag ${cls}">${r.owner_full}/${r.owner_scenes}</span>`;
  };
  main.innerHTML = `
    <div class="card">
      <h2>地块对比</h2>
      <p class="note">「升至…」三列是报警次数达到该层级的记录数，数字越大说明问题拖得越久。
        责任人列是「升级链 5 个角色全部配齐的场景数 / 该地块场景数」，配不齐的地块告警升上去找不到人。
        接入日期取该地块第一条巡检记录的日期。点击行进入详情。</p>
      <div class="tablewrap"><table>
        <thead><tr>
          <th>项目</th><th>子地块</th><th class="n">点位</th><th class="n">巡检记录</th>
          <th class="n">自动复判</th><th class="n">派单</th>
          <th class="n">升至主任</th><th class="n">升至项目总</th><th class="n">升至职能</th>
          <th>责任人</th><th>接入</th><th class="n">观察天数</th>
        </tr></thead>
        <tbody>${rows.map(r => `
          <tr class="clickable" data-site="${r.site_id}">
            <td>${esc(r.project)}</td><td>${esc(r.sub_site)}</td>
            <td class="n">${num(r.point_count)}</td>
            <td class="n">${num(r.records)}</td>
            <td class="n">${num(r.auto_cleared)}</td>
            <td class="n">${num(r.escalated)}</td>
            <td class="n">${num(r.lv3)}</td><td class="n">${num(r.lv4)}</td>
            <td class="n">${num(r.lv5)}</td>
            <td>${ownerTag(r)}</td>
            <td>${fmtDate(r.onboard_date) || "—"}</td>
            <td class="n">${r.observed_days ?? "—"}</td>
          </tr>`).join("")}</tbody>
      </table></div>
    </div>`;
  main.querySelectorAll("tr[data-site]").forEach(tr =>
    tr.addEventListener("click", () => openSite(+tr.dataset.site)));
}

/* ── 地块详情 ── */
async function openSite(siteId) {
  state.siteId = siteId;
  const main = $("#main");
  main.innerHTML = `<div class="loading">加载中…</div>`;
  const d = await api(`/api/sites/${siteId}?${qs()}`);
  const s = d.site || {};
  const roleCell = v => v ? esc(v) : `<span class="tag gap">缺</span>`;
  main.innerHTML = `
    <div class="card">
      <h2>${esc(s.std_site)} / ${esc(s.sub_site)}</h2>
      <p class="note">${esc(s.project)}　点位 ${num(s.point_count)}　
        接入 ${fmtDate(s.onboard_date) || "未记录"}</p>
      <button class="ghost" id="back">返回地块对比</button>
    </div>
    <div class="card"><h2>每日趋势</h2>
      ${lineChart(d.by_day, {
    xKey: "d", series: [
      { key: "n", label: "巡检记录", color: "var(--blue)" },
      { key: "escalated", label: "派单", color: "var(--orange)" }], height: 180,
  })}</div>
    <div class="grid2">
      <div class="card"><h2>场景分布</h2>
        ${barList(d.by_scene, { label: "scene", value: "n" })}</div>
      <div class="card"><h2>责任人配置</h2>
        <p class="note">升级链：责任人 → 专业经理 → 地块主任 → 项目总 → 职能责任人。</p>
        <div class="tablewrap"><table>
          <thead><tr><th>场景</th><th>责任人</th><th>专业经理</th><th>地块主任</th>
            <th>项目总</th><th>职能</th></tr></thead>
          <tbody>${(d.owners || []).map(o => `<tr>
            <td>${esc(o.scene)}</td><td>${roleCell(o.owner)}</td>
            <td>${roleCell(o.manager)}</td><td>${roleCell(o.director)}</td>
            <td>${roleCell(o.proj_head)}</td><td>${roleCell(o.func_head)}</td>
          </tr>`).join("") || `<tr><td colspan="6" class="empty">未配置</td></tr>`}</tbody>
        </table></div></div>
    </div>
    <div class="card"><h2>问题点位 TOP 20</h2>
      <p class="note">同一位置反复报警，通常是环境本身需要整改，而不是偶发。</p>
      <div class="tablewrap"><table>
        <thead><tr><th>位置</th><th>场景</th><th class="n">记录</th>
          <th class="n">派单</th><th>最高层级</th></tr></thead>
        <tbody>${d.top_points.map(p => `<tr>
          <td>${esc(p.location)}</td><td>${esc(p.scene)}</td>
          <td class="n">${num(p.n)}</td><td class="n">${num(p.escalated)}</td>
          <td><span class="tag lv${p.max_lv}">${["未升级", "地块责任人", "项目责任人", "地块主任", "项目总", "职能负责人"][p.max_lv] || "—"}</span></td>
        </tr>`).join("")}</tbody>
      </table></div></div>`;
  $("#back").addEventListener("click", () => switchView("sites"));
}

/* ── 违规明细 ── */
async function viewRecords() {
  const main = $("#main");
  main.innerHTML = `<div class="loading">加载中…</div>`;
  const extra = { page: state.page.records, size: 50 };
  if (state.drill?.std_status) extra.std_status = state.drill.std_status;
  const d = await api(`/api/records?${qs(extra)}`);
  const thumbs = r => {
    let toks = [];
    try { toks = JSON.parse(r.photo_tokens || "[]"); } catch { /* 忽略 */ }
    return toks.map((_, i) =>
      `<img class="thumb" loading="lazy" src="/api/photo/${encodeURIComponent(r.record_id)}/${i}" alt="截图">`
    ).join(" ") || "—";
  };
  main.innerHTML = `
    <div class="card">
      <h2>违规明细 <span style="color:var(--ink-3);font-weight:400">共 ${num(d.total)} 条</span></h2>
      <p class="note">点击缩略图查看大图。${state.drill?.std_status ? `已按「${REC_STATUS_CN[state.drill.std_status] || state.drill.std_status}」筛选。` : ""}</p>
      <div class="tablewrap"><table>
        <thead><tr><th>时间</th><th>地块</th><th>位置</th><th>场景</th><th>截图</th>
          <th>AI 结论</th><th>状态</th><th>复核</th><th class="n">次数</th>
          <th>层级</th><th>工单</th></tr></thead>
        <tbody>${d.rows.map(r => `<tr>
          <td>${fmtTime(r.src_created_at)}</td>
          <td>${esc(r.sub_site || "—")}</td>
          <td><span class="trunc" title="${esc(r.location)}">${esc(r.location || "—")}</span></td>
          <td>${esc(r.scene)}</td>
          <td>${thumbs(r)}</td>
          <td><span class="trunc" title="${esc(r.ai_conclusion)}">${esc(r.ai_conclusion || "—")}</span></td>
          <td>${esc(REC_STATUS_CN[r.std_status] || r.raw_status || "—")}</td>
          <td>${esc(REVIEW_CN[r.std_review] || r.review_verdict || "—")}</td>
          <td class="n">${r.alarm_times ?? "—"}</td>
          <td><span class="tag lv${r.escalation_lv}">${esc(r.escalation_label)}</span></td>
          <td>${esc(r.order_nos || "—")}</td>
        </tr>`).join("")}</tbody>
      </table></div>
      ${pager(d, "records")}
    </div>`;
  bindPager("records");
  bindThumbs();
}

/* ── 工单进度 ── */
async function viewOrders() {
  const main = $("#main");
  main.innerHTML = `<div class="loading">加载中…</div>`;
  const extra = { page: state.page.orders, size: 50 };
  if (state.drill?.min_level) extra.min_level = state.drill.min_level;
  const d = await api(`/api/orders?${qs(extra)}`);
  main.innerHTML = `
    <div class="card">
      <h2>工单进度 <span style="color:var(--ink-3);font-weight:400">共 ${num(d.total)} 条</span></h2>
      <p class="note">按升级层级降序。层级由持续报警次数推导，层级越高说明问题拖得越久。
        ${state.drill?.min_level ? "已筛选项目总及以上。" : ""}</p>
      <div class="tablewrap"><table>
        <thead><tr><th>工单号</th><th>创建时间</th><th>状态</th><th>地块</th><th>位置</th>
          <th>场景</th><th class="n">次数</th><th>层级</th>
          <th>责任人</th><th>地块主任</th><th>项目总</th></tr></thead>
        <tbody>${d.rows.map(r => `<tr>
          <td>${esc(r.order_no || "—")}</td>
          <td>${fmtTime(r.src_created_at)}</td>
          <td><span class="tag ${r.std_status}">${esc(STATUS_CN[r.std_status] || r.raw_status || "—")}</span></td>
          <td>${esc(r.sub_site || "—")}</td>
          <td><span class="trunc" title="${esc(r.location)}">${esc(r.location || "—")}</span></td>
          <td>${esc(r.scene || "—")}</td>
          <td class="n">${r.alarm_times ?? "—"}</td>
          <td><span class="tag lv${r.escalation_lv || 0}">${esc(r.escalation_label)}</span></td>
          <td>${esc(r.owner || "—")}</td><td>${esc(r.director || "—")}</td>
          <td>${esc(r.proj_head || "—")}</td>
        </tr>`).join("")}</tbody>
      </table></div>
      ${pager(d, "orders")}
    </div>`;
  bindPager("orders");
}

function pager(d, key) {
  const pages = Math.max(1, Math.ceil(d.total / d.size));
  return `<div class="pager">
    <button class="ghost" data-pg="prev" ${d.page <= 1 ? "disabled" : ""}>上一页</button>
    <span>第 ${d.page} / ${pages} 页</span>
    <button class="ghost" data-pg="next" ${d.page >= pages ? "disabled" : ""}>下一页</button>
  </div>`;
}
function bindPager(key) {
  document.querySelectorAll("[data-pg]").forEach(b => b.addEventListener("click", () => {
    state.page[key] += b.dataset.pg === "next" ? 1 : -1;
    render();
  }));
}
function bindThumbs() {
  document.querySelectorAll(".thumb").forEach(img => img.addEventListener("click", () => {
    $("#lb-img").src = img.src;
    $("#lightbox").hidden = false;
  }));
}
$("#lb-close").addEventListener("click", () => $("#lightbox").hidden = true);
$("#lightbox").addEventListener("click", e => {
  if (e.target.id === "lightbox") $("#lightbox").hidden = true;
});


/* ── 点位状态 ── */
async function viewPoints() {
  const main = $("#main");
  main.innerHTML = `<div class="loading">加载中…</div>`;
  const d = await api(`/api/points?${qs({ days: 7 })}`);
  const t = d.total;
  const kpis = [
    ["点位总数", num(t.points), "", `${t.sites} 个地块`],
    ["近 7 天有记录", num(t.live), "ok", `占 ${pct(t.live, t.points)}%，确认在工作`],
    ["配了没动静", num(t.idle), "alert", `状态有效但 7 天零记录，多半是摄像头不通或规则没配`],
    ["已标为无效", num(t.dead), "", `点位表里主动停用的`],
  ];
  main.innerHTML = `
    <div class="kpis">${kpis.map(([k, v, c, n]) => `
      <div class="kpi ${c}"><span class="k">${k}</span>
        <span class="v">${v}</span><span class="n">${esc(n)}</span></div>`).join("")}</div>

    <div class="card">
      <h2>点位点亮</h2>
      <p class="note">一格一个点位，鼠标悬停看名称。
        「配了没动静」是最值得追的一类——点位配好了、状态是有效，但没产生过任何巡检记录。
        只看有效/无效的话，这批会被算进正常，问题就藏住了。</p>
      <div class="grid-legend">
        <span><i class="dot live"></i>近 7 天有记录</span>
        <span><i class="dot idle"></i>有效但无记录</span>
        <span><i class="dot dead"></i>已标为无效</span>
      </div>
      <div class="site-grid">${d.sites.map(s => `
        <div class="site-row">
          <div class="meta">
            <b title="${esc(s.sub_site)}">${esc(s.sub_site)}</b>
            <em>${s.live}/${s.idle}/${s.dead}</em>
          </div>
          <div class="cells">${s.points.map(p => `
            <i class="cell ${p.state}" title="${esc(p.name || p.code)}　${esc(p.scene || "未分类")}　${
              { live: "近7天有记录", idle: "有效但无记录", dead: "已标为无效" }[p.state]}"></i>`).join("")}</div>
        </div>`).join("")}</div>
    </div>`;
}

/* ── 筛选与导航 ── */
function fillOptions() {
  const o = state.options;
  const fill = (sel, items, cur) => {
    sel.innerHTML = `<option value="">全部</option>` +
      items.map(v => `<option${v === cur ? " selected" : ""}>${esc(v)}</option>`).join("");
  };
  fill($("#f-project"), o.projects, state.filters.project);
  fill($("#f-scene"), o.scenes, state.filters.scene);
  refreshSiteSelects();
}
function refreshSiteSelects() {
  const o = state.options, f = state.filters;
  let sites = o.sites;
  if (f.project) sites = sites.filter(s => s.project === f.project);
  const stds = [...new Set(sites.map(s => s.std_site))];
  $("#f-std").innerHTML = `<option value="">全部</option>` +
    stds.map(v => `<option${v === f.std_site ? " selected" : ""}>${esc(v)}</option>`).join("");
  let subs = sites;
  if (f.std_site) subs = subs.filter(s => s.std_site === f.std_site);
  $("#f-sub").innerHTML = `<option value="">全部</option>` +
    [...new Set(subs.map(s => s.sub_site))]
      .map(v => `<option${v === f.sub_site ? " selected" : ""}>${esc(v)}</option>`).join("");
}
function readFilters() {
  state.filters = {
    from: $("#f-from").value, to: $("#f-to").value,
    project: $("#f-project").value, std_site: $("#f-std").value,
    sub_site: $("#f-sub").value, scene: $("#f-scene").value,
  };
}
$("#f-project").addEventListener("change", () => {
  state.filters.project = $("#f-project").value;
  state.filters.std_site = ""; state.filters.sub_site = "";
  refreshSiteSelects();
});
$("#f-std").addEventListener("change", () => {
  state.filters.std_site = $("#f-std").value;
  state.filters.sub_site = "";
  refreshSiteSelects();
});
$("#apply").addEventListener("click", () => {
  readFilters(); state.page = { records: 1, orders: 1 }; render();
});
$("#reset").addEventListener("click", () => {
  ["f-from", "f-to"].forEach(id => $("#" + id).value = "");
  state.filters = { from: "", to: "", project: "", std_site: "", sub_site: "", scene: "" };
  state.drill = null;
  fillOptions(); state.page = { records: 1, orders: 1 }; render();
});
$("#export-btn").addEventListener("click", () => {
  const kind = state.view === "orders" ? "orders" : "records";
  location.href = `/api/export/${kind}?${qs()}`;
});
$("#tabs").addEventListener("click", e => {
  const b = e.target.closest("button[data-view]");
  if (b) { state.drill = null; switchView(b.dataset.view); }
});
function switchView(v) {
  state.view = v; state.siteId = null;
  document.querySelectorAll("#tabs button").forEach(b =>
    b.classList.toggle("on", b.dataset.view === v));
  $("#export-btn").hidden = !(v === "records" || v === "orders");
  render();
}


/* ── 主题 ── */
function applyTheme(tech) {
  document.body.classList.toggle("tech", tech);
  $("#theme-btn").textContent = tech ? "◑" : "◐";
  $("#theme-btn").title = tech ? "切回浅色" : "切换深色科技风";
  try { localStorage.setItem("dash_theme", tech ? "tech" : "light"); } catch { /* 隐私模式 */ }
}
$("#theme-btn").addEventListener("click", () =>
  applyTheme(!document.body.classList.contains("tech")));
try { applyTheme(localStorage.getItem("dash_theme") === "tech"); } catch { /* 忽略 */ }

/* ── 大屏 ── */
$("#screen-btn").addEventListener("click", () => {
  state.screen = !state.screen;
  document.body.classList.toggle("screen", state.screen);
  $("#screen-btn").textContent = state.screen ? "退出大屏" : "大屏";
  clearInterval(state.timer);
  if (state.screen) {
    applyTheme(true);           // 大屏默认深色，投屏更显眼
    const views = ["overview", "sites", "points"];
    let i = 0;
    state.timer = setInterval(() => { i = (i + 1) % views.length; switchView(views[i]); }, 20000);
    switchView("overview");
    if (document.documentElement.requestFullscreen) {
      document.documentElement.requestFullscreen().catch(() => { });
    }
  }
});

/* ── 新鲜度 ── */
async function loadFreshness() {
  try {
    const f = await api("/api/freshness");
    const j = f.last_job;
    const el = $("#fresh");
    if (!j) { el.textContent = "尚未同步"; el.className = "fresh warn"; return; }
    const when = fmtTime(j.finished_at || j.started_at);
    const bad = f.problem_sources.length;
    el.textContent = `数据更新于 ${when}` + (bad ? `　${bad} 个源异常` : "");
    el.className = "fresh" + (bad || j.status !== "success" ? " warn" : "");
    el.title = bad ? f.problem_sources.map(s => `${s.site || s.app_token}: ${s.last_error || "未同步"}`).join("\n") : "";
  } catch { /* 静默 */ }
}

/* ── 渲染调度 ── */
async function render() {
  try {
    if (state.siteId) return await openSite(state.siteId);
    if (state.view === "overview") return await viewOverview();
    if (state.view === "sites") return await viewSites();
    if (state.view === "records") return await viewRecords();
    if (state.view === "orders") return await viewOrders();
    if (state.view === "points") return await viewPoints();
  } catch (e) {
    $("#main").innerHTML = `<div class="card"><div class="banner">${esc(e.message)}</div></div>`;
  }
}

async function boot() {
  const me = await api("/api/me");
  state.user = me;
  const scope = me.all_sites ? "全部地块"
    : `${me.site_count} 个地块 / ${me.grant_count} 条授权`;
  $("#who").textContent = `${me.username}（${scope}）`;
  $("#who").title = me.source === "feishu" ? "飞书账号，权限来自责任人配置" : "本地账号";
  state.options = await api("/api/filters");
  fillOptions();
  showApp();
  await Promise.all([render(), loadFreshness()]);
  setInterval(loadFreshness, 300000);
}

boot().catch(async () => {
  showLogin();
  // 默认只给飞书入口。密码登录是应急手段：飞书侧配置出问题时，
  // 地址栏加 ?local=1 就能拿到表单，否则没人能进来排障。
  const local = new URLSearchParams(location.search).has("local");
  $("#login-form").hidden = !local;
  try {
    const o = await (await fetch("/api/auth/options")).json();
    $("#feishu-go").hidden = !o.feishu;
    if (!o.feishu) $("#login-form").hidden = false;   // 飞书没配就只能用密码
  } catch { $("#login-form").hidden = false; }
});
