/* AI 巡检业务看板 · 单页深色版
   地图铺满视口，两侧浮动面板，点地块出抽屉看明细。
   不用任何框架和图表库：内容就是一张地图加几个表，引构建链不划算。 */
"use strict";

const $ = (s, r = document) => r.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const num = n => (n ?? 0).toLocaleString("zh-CN");
const pct = (a, b) => b ? Math.round(a / b * 100) : 0;
const fmtT = s => s ? String(s).slice(0, 16).replace("T", " ") : "";

const STATUS_CN = { open: "待整改", reviewing: "待复核", done: "已完成", rejected: "AI误判", unknown: "未知" };
const REC_CN = { first_alarm: "首次报警", repeat_alarm: "多次报警", auto_cleared: "AI判断正常", unknown: "未知" };
const REVIEW_CN = { confirmed: "确认违规", false_positive: "复核正常", auto_cleared: "AI恢复正常",
  escalated: "已派单", resolved: "已处理", none: "未复核", unknown: "未知" };
const LV_CN = ["未升级", "地块责任人", "项目责任人", "地块主任", "项目总", "职能负责人"];

const state = {
  user: null, options: null, data: null, geo: null, proj: null,
  filters: { from: "", to: "", project: "", sub_site: "", scene: "" },
  view: { k: 1, x: 0, y: 0 }, tilt: true,
  drawer: null, dtab: "records", page: 1, timer: null,
};

/* ── 请求 ── */
async function api(path) {
  const r = await fetch(path, { credentials: "same-origin" });
  if (r.status === 401) { showLogin(); throw new Error("未登录"); }
  if (!r.ok) {
    let m = `请求失败 ${r.status}`;
    try { m = (await r.json()).detail || m; } catch { /* 非 JSON */ }
    throw new Error(m);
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
function showLogin() { $("#login").hidden = false; $("#app").hidden = true; }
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
    await boot();
  } catch (ex) { err.textContent = ex.message; err.hidden = false; }
});
$("#logout").addEventListener("click", async () => {
  await fetch("/api/logout", { method: "POST", credentials: "same-origin" });
  location.reload();
});

/* ── 投影 ──
   等距圆柱。昆明跨度约 1.5°×2.2°，用墨卡托和等距的差别肉眼看不出，
   不值得为此引投影库。按有数据的地块取景而不是整个昆明——
   地块几乎全在主城区，按全市取景郊县会占掉大半画面。 */
function makeProj(geo, W, H, focus) {
  let x0 = 1e9, y0 = 1e9, x1 = -1e9, y1 = -1e9;
  if (focus && focus.length) {
    focus.forEach(p => {
      x0 = Math.min(x0, p.lng); x1 = Math.max(x1, p.lng);
      y0 = Math.min(y0, p.lat); y1 = Math.max(y1, p.lat);
    });
    const mx = Math.max((x1 - x0) * .42, .06), my = Math.max((y1 - y0) * .42, .06);
    x0 -= mx; x1 += mx; y0 -= my; y1 += my;
  } else {
    const walk = c => {
      if (typeof c[0] === "number") {
        x0 = Math.min(x0, c[0]); x1 = Math.max(x1, c[0]);
        y0 = Math.min(y0, c[1]); y1 = Math.max(y1, c[1]);
      } else c.forEach(walk);
    };
    geo.features.forEach(f => walk(f.geometry.coordinates));
  }
  const pad = 20;
  const k = Math.min((W - pad * 2) / (x1 - x0), (H - pad * 2) / (y1 - y0));
  const ox = pad + ((W - pad * 2) - (x1 - x0) * k) / 2;
  const oy = pad + ((H - pad * 2) - (y1 - y0) * k) / 2;
  return { to: (lng, lat) => [ox + (lng - x0) * k, oy + (y1 - lat) * k], k };
}

/* 确定性伪随机：同一个点位每次渲染落在同一处。
   点位本身没有经纬度，只能围着地块中心散布——这是示意不是实测位置。 */
function hash01(str, salt) {
  let h = 2166136261 ^ salt;
  for (let i = 0; i < str.length; i++) { h ^= str.charCodeAt(i); h = Math.imul(h, 16777619); }
  h = (h >>> 0) / 4294967295;
  return h;
}

function drawMap() {
  const svg = $("#map"), st = $("#stage");
  const W = st.clientWidth, H = st.clientHeight;
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  const d = state.data, geo = state.geo;
  const placed = d.sites.filter(s => s.lng && s.lat);
  const proj = makeProj(geo, W, H, placed);
  state.proj = proj;

  // 地址表只到楼盘一级，同一楼盘的多个子地块共用一个坐标——实测 37 个地块
  // 聚成 7 簇，最大一簇 11 个，俊发城紫薇苑 N5A/N4B 坐标完全相同。
  // 不散开的话命中圈互相覆盖，33/37 个地块点不到。
  // 这里把重叠的按圆周摊开，位置不再是真实坐标，但本来也只精确到楼盘。
  const spreadOf = s => 9 + Math.sqrt(s.p_total || 0) * 3.4;
  const pos = new Map();
  placed.forEach(s => pos.set(s.site_id, proj.to(s.lng, s.lat)));
  (function separate() {
    const groups = [];
    const used = new Set();
    placed.forEach(a => {
      if (used.has(a.site_id)) return;
      const g = [a]; used.add(a.site_id);
      placed.forEach(b => {
        if (used.has(b.site_id)) return;
        const [ax, ay] = pos.get(a.site_id), [bx, by] = pos.get(b.site_id);
        if (Math.hypot(ax - bx, ay - by) < 26) { g.push(b); used.add(b.site_id); }
      });
      groups.push(g);
    });
    groups.forEach(g => {
      if (g.length < 2) return;
      // 大的放中间，小的绕一圈，半径按成员数长，保证彼此不重叠
      g.sort((x, y) => (y.p_total || 0) - (x.p_total || 0));
      const [cx, cy] = pos.get(g[0].site_id);
      const ring = g.slice(1);
      const R = 22 + ring.length * 6.5;
      ring.forEach((s, i) => {
        const a = (i / ring.length) * Math.PI * 2 - Math.PI / 2;
        pos.set(s.site_id, [cx + Math.cos(a) * R, cy + Math.sin(a) * R * .78]);
      });
    });
  })();
  state.pos = pos;

  const ring = r => r.map(([a, b]) => proj.to(a, b).map(v => v.toFixed(1)).join(",")).join(" ");
  const districts = geo.features.map(f => {
    const polys = f.geometry.type === "Polygon" ? [f.geometry.coordinates] : f.geometry.coordinates;
    const path = polys.map(p => p.map(r => "M" + ring(r) + "Z").join("")).join("");
    return `<path class="district" d="${path}"><title>${esc(f.properties.name)}</title></path>`;
  }).join("");

  const labels = geo.features.map(f => {
    const polys = f.geometry.type === "Polygon" ? [f.geometry.coordinates] : f.geometry.coordinates;
    let best = null, n = 0;
    polys.forEach(p => { if (p[0].length > n) { n = p[0].length; best = p[0]; } });
    if (!best) return "";
    let sx = 0, sy = 0;
    best.forEach(([a, b]) => { sx += a; sy += b; });
    const [x, y] = proj.to(sx / best.length, sy / best.length);
    return `<text class="dlabel" x="${x.toFixed(0)}" y="${y.toFixed(0)}" text-anchor="middle"
      >${esc(f.properties.name.replace(/(彝族|苗族|回族|自治县|自治州)/g, ""))}</text>`;
  }).join("");

  // 热力点：一个点位一格。颜色按四态，散布半径随点位数增长。
  const COLOR = { live: "#3ddc97", idle: "#f5a623", fault: "#ff5f6d", dead: "#44586f" };
  let heat = "", rings = "", names = "";
  // 标签避让：主城区十几个地块挤在一起，全标出来会叠成一团谁也看不清。
  // 按业务量从高到低放，撞上已放的就跳过——重要的地块优先拿到名字，
  // 被跳过的悬停仍能看到。
  const boxes = [];
  const placeLabel = (x, y, text) => {
    const w = text.length * 10.5, h = 13;
    const box = [x - w / 2, y - h, x + w / 2, y];
    if (boxes.some(b => !(box[2] < b[0] || box[0] > b[2] || box[3] < b[1] || box[1] > b[3])))
      return false;
    boxes.push(box);
    return true;
  };
  const ordered = [...placed].sort((a, b) =>
    (b.records || 0) - (a.records || 0) || (b.p_total || 0) - (a.p_total || 0));
  placed.forEach(s => {
    const [cx, cy] = pos.get(s.site_id);
    const total = s.p_total || 0;
    const spread = spreadOf(s);
    const buckets = [["fault", s.p_fault], ["live", s.p_live], ["idle", s.p_idle], ["dead", s.p_dead]];
    let i = 0;
    buckets.forEach(([kind, cnt]) => {
      for (let j = 0; j < (cnt || 0); j++, i++) {
        const a = hash01(s.sub_site + i, 7) * Math.PI * 2;
        const rr = Math.sqrt(hash01(s.sub_site + i, 13)) * spread;
        const x = cx + Math.cos(a) * rr, y = cy + Math.sin(a) * rr * .72;
        heat += `<circle class="hp" cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="1.9"
          fill="${COLOR[kind]}" fill-opacity="${kind === "dead" ? .45 : .9}"/>`;
      }
    });
    const bad = (s.p_fault || 0) > 0;
    const hot = (s.orders || 0) - (s.order_closed || 0);
    const col = bad ? COLOR.fault : (hot > 0 ? COLOR.idle : COLOR.live);
    rings += `<circle class="sitering" data-ring="${s.site_id}" cx="${cx.toFixed(1)}"
      cy="${cy.toFixed(1)}" r="${(spread + 6).toFixed(1)}" stroke="${col}" stroke-width="1.1"/>`;
  });

  // 标签单独一轮，按重要性排序后做避让
  ordered.forEach(s => {
    const [cx, cy] = pos.get(s.site_id);
    const spread = spreadOf(s);
    const ly = cy + spread + 15;
    if (!placeLabel(cx, ly, s.sub_site)) return;
    names += `<text class="sitelbl" x="${cx.toFixed(0)}" y="${ly.toFixed(0)}"
      text-anchor="middle">${esc(s.sub_site)}</text>`;
  });

  const cells = voronoiCells([...pos].map(([id, p]) => [id, p[0], p[1]]), W, H);
  let hits = "";
  cells.forEach((poly, id) => {
    hits += `<polygon class="sitehit" data-site="${id}" points="${
      poly.map(p => p.map(v => v.toFixed(1)).join(",")).join(" ")}"/>`;
  });

  svg.innerHTML = `
    <defs>
      <filter id="g" x="-60%" y="-60%" width="220%" height="220%">
        <feGaussianBlur stdDeviation="3.4" result="b"/>
        <feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge>
      </filter>
    </defs>
    <g id="cam">
      <g class="districts">${districts}</g>
      <g class="labels">${labels}</g>
      <g class="rings">${rings}</g>
      <g class="heat" filter="url(#g)">${heat}</g>
      <g class="names">${names}</g>
      <g class="hits">${hits}</g>
    </g>`;
  applyView();
  bindMapEvents();
}

function applyView() {
  const g = $("#cam");
  if (!g) return;
  const v = state.view;
  g.setAttribute("transform", `translate(${v.x},${v.y}) scale(${v.k})`);
  $("#map").classList.toggle("tilt", state.tilt);
}

function highlight(id) {
  document.querySelectorAll(".sitering").forEach(r =>
    r.classList.toggle("on", +r.dataset.ring === id));
  document.querySelectorAll(".srow").forEach(r =>
    r.classList.toggle("on", +r.dataset.site === id));
}

/* 命中区域用 Voronoi 划分。

   画圆做命中区在密集簇里必然互相覆盖——实测 37 个地块有 33 个的圆
   盖住了邻居中心，点上去永远是同一个；把圆缩到不重叠又只剩 11px，
   小得点不中。

   反过来按光标找最近中心也不行：地图带 CSS perspective 3D 变换，
   getScreenCTM() 拿不到这层变换，屏幕坐标反算回去是错的（实测 13/37）。

   Voronoi 同时解决两个问题：图上每一点都归属唯一地块，区域尽可能大，
   而且是真实 DOM 元素，3D 变换下的命中判定交给浏览器，不用自己算。 */
function voronoiCells(pts, W, H) {
  const cells = new Map();
  pts.forEach(([id, px, py]) => {
    // 从整张图开始，被每个邻居的中垂线切一刀，剩下的就是这个点的领域
    let poly = [[0, 0], [W, 0], [W, H], [0, H]];
    pts.forEach(([oid, ox, oy]) => {
      if (oid === id || !poly.length) return;
      const mx = (px + ox) / 2, my = (py + oy) / 2;
      const nx = ox - px, ny = oy - py;          // 指向邻居的法向
      const keep = p => (p[0] - mx) * nx + (p[1] - my) * ny <= 0;
      const cut = (a, b) => {
        const da = (a[0] - mx) * nx + (a[1] - my) * ny;
        const db = (b[0] - mx) * nx + (b[1] - my) * ny;
        const t = da / (da - db);
        return [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t];
      };
      const out = [];
      for (let i = 0; i < poly.length; i++) {
        const a = poly[i], b = poly[(i + 1) % poly.length];
        const ka = keep(a), kb = keep(b);
        if (ka) out.push(a);
        if (ka !== kb) out.push(cut(a, b));
      }
      poly = out;
    });
    if (poly.length > 2) cells.set(id, poly);
  });
  return cells;
}

function bindMapEvents() {
  const svg = $("#map");
  svg.querySelectorAll(".sitehit").forEach(el => {
    const id = +el.dataset.site;
    const s = state.data.sites.find(x => x.site_id === id);
    el.addEventListener("mousemove", e => { showTip(e, s); highlight(id); });
    el.addEventListener("mouseleave", () => { $("#tip").hidden = true; highlight(0); });
    el.addEventListener("click", () => {
      // 拖动地图时不要误开抽屉
      if (svg.dataset.dragged === "1") { svg.dataset.dragged = "0"; return; }
      openDrawer(s);
    });
  });
}

/* 把某个地块挪到视野中心并放大，左侧列表点「定位」用。
   密集簇里靠肉眼找不到具体哪个圈是它，这个比什么高亮都直接。 */
function focusSite(id, k = 3) {
  const p = state.pos && state.pos.get(id);
  if (!p) return;
  const st = $("#stage");
  state.view.k = k;
  state.view.x = st.clientWidth / 2 - p[0] * k;
  state.view.y = st.clientHeight / 2 - p[1] * k;
  applyView();
  highlight(id);
}

function showTip(e, s) {
  const t = $("#tip");
  const openOrders = (s.orders || 0) - (s.order_closed || 0);
  t.innerHTML = `<b>${esc(s.sub_site)}</b>
    <div class="g">
      <span>点位</span><span>${num(s.p_total)}</span>
      <span>巡检记录</span><span>${num(s.records)}</span>
      <span>工单</span><span>${num(s.orders)}</span>
      <span>完结（AI判断）</span><span style="color:var(--green)">${num(s.order_closed)}</span>
      <span>未完结</span><span style="color:${openOrders ? "var(--orange)" : "var(--ink-3)"}">${num(openOrders)}</span>
      <span>点位故障</span><span style="color:${s.p_fault ? "var(--red)" : "var(--ink-3)"}">${num(s.p_fault)}</span>
    </div>
    <div class="foot">${esc(s.district || s.project || "")}${
      s.cur_version ? `　v${esc(s.cur_version)}` : ""}${
      s.reported_at ? `　上报 ${fmtT(s.reported_at)}` : ""}　点击看明细</div>`;
  t.hidden = false;
  const pad = 16, w = t.offsetWidth, h = t.offsetHeight;
  t.style.left = Math.min(e.clientX + pad, innerWidth - w - pad) + "px";
  t.style.top = Math.min(e.clientY + pad, innerHeight - h - pad) + "px";
}

/* 拖拽与缩放 */
(function () {
  const svg = $("#map");
  let dragging = false, sx = 0, sy = 0, ox = 0, oy = 0;
  svg.addEventListener("mousedown", e => {
    dragging = true; sx = e.clientX; sy = e.clientY;
    svg.dataset.dragged = "0";
    ox = state.view.x; oy = state.view.y;
    svg.classList.add("grabbing");
  });
  addEventListener("mousemove", e => {
    if (!dragging) return;
    if (Math.hypot(e.clientX - sx, e.clientY - sy) > 4) svg.dataset.dragged = "1";
    state.view.x = ox + (e.clientX - sx);
    state.view.y = oy + (e.clientY - sy);
    applyView();
  });
  addEventListener("mouseup", () => { dragging = false; svg.classList.remove("grabbing"); });
  svg.addEventListener("wheel", e => {
    e.preventDefault();
    zoomAt(e.clientX, e.clientY, e.deltaY < 0 ? 1.16 : 1 / 1.16);
  }, { passive: false });
  $("#zin").addEventListener("click", () => zoomAt(innerWidth / 2, innerHeight / 2, 1.25));
  $("#zout").addEventListener("click", () => zoomAt(innerWidth / 2, innerHeight / 2, .8));
  $("#zreset").addEventListener("click", () => {
    state.view = { k: 1, x: 0, y: 0 }; applyView();
  });
  $("#tilt").addEventListener("click", () => {
    state.tilt = !state.tilt;
    $("#tilt").classList.toggle("ghost", !state.tilt);
    applyView();
  });
})();

function zoomAt(px, py, f) {
  const v = state.view, nk = Math.min(8, Math.max(.5, v.k * f));
  const r = $("#map").getBoundingClientRect();
  const mx = px - r.left, my = py - r.top;
  v.x = mx - (mx - v.x) * (nk / v.k);
  v.y = my - (my - v.y) * (nk / v.k);
  v.k = nk;
  applyView();
}

/* ── 图表 ── */
function lineChart(data, series, H = 132) {
  if (!data.length) return `<div class="empty">该条件下没有数据</div>`;
  const W = 280, padL = 30, padR = 8, padT = 8, padB = 20;
  const maxV = Math.max(1, ...data.flatMap(d => series.map(s => d[s.key] || 0)));
  const step = data.length > 1 ? (W - padL - padR) / (data.length - 1) : 0;
  const x = i => padL + i * step, y = v => H - padB - (v / maxV) * (H - padT - padB);
  const grid = [0, maxV].map(t =>
    `<line x1="${padL}" y1="${y(t)}" x2="${W - padR}" y2="${y(t)}"
      stroke="rgba(255,255,255,.08)"/>
     <text x="${padL - 5}" y="${y(t) + 3.5}" text-anchor="end" font-size="9.5"
      fill="#5a6e88">${t}</text>`).join("");
  const every = Math.ceil(data.length / 5);
  const xl = data.map((d, i) => (i % every === 0 || i === data.length - 1)
    ? `<text x="${x(i)}" y="${H - 6}" text-anchor="middle" font-size="9.5"
        fill="#5a6e88">${esc(String(d.d).slice(5))}</text>` : "").join("");
  const paths = series.map(s => {
    const pts = data.map((d, i) => `${x(i)},${y(d[s.key] || 0)}`).join(" ");
    return `<polyline points="${pts}" fill="none" stroke="${s.color}" stroke-width="1.8"
      stroke-linejoin="round" style="filter:drop-shadow(0 0 4px ${s.color})"/>`;
  }).join("");
  const legend = series.map(s =>
    `<span style="color:${s.color}">■</span> ${esc(s.label)}`).join("　");
  return `<div style="font-size:11px;color:var(--ink-2);margin-bottom:4px">${legend}</div>
    <svg class="chart" viewBox="0 0 ${W} ${H}">${grid}${paths}${xl}</svg>`;
}

function bars(rows, label, value, color = "var(--cyan)") {
  if (!rows.length) return `<div class="empty">无数据</div>`;
  const max = Math.max(1, ...rows.map(r => r[value] || 0));
  return `<div class="bars">` + rows.map(r => `
    <div class="bar-row"><span class="lbl" title="${esc(r[label])}">${esc(r[label])}</span>
      <span class="bar-track"><span class="bar-fill"
        style="width:${Math.max(2, Math.round((r[value] || 0) / max * 100))}%;background:${color}"></span></span>
      <span class="num">${num(r[value])}</span></div>`).join("") + `</div>`;
}

/* ── 面板 ── */
function renderPanels() {
  const d = state.data, k = d.kpi;
  const openOrders = (k.orders || 0) - (k.order_closed || 0);

  $("#panel-left").innerHTML = `
    <div class="sec">
      <h3>地块总览</h3>
      <p class="note">${d.sites.length} 个已上线地块（版本发布表里有上报记录）。
        右侧数字为 巡检/工单/完结，点一行看明细。
        同一楼盘的子地块共用一个坐标，图上已自动摊开，点 ◎ 可定位。</p>
      <div class="slist">${d.sites.map(s => `
        <div class="srow" data-site="${s.site_id}">
          <span class="nm">${esc(s.sub_site)}<small>${esc(s.district || s.project || "")}　点位 ${s.p_total}</small></span>
          <span class="st"><i>${num(s.records)}</i><i class="a">${num(s.orders)}</i><i class="c">${num(s.order_closed)}</i>${
            s.p_fault ? `<i class="f">⚠${s.p_fault}</i>` : ""}<i class="loc" data-loc title="在地图上定位">◎</i></span>
        </div>`).join("")}</div>
    </div>`;

  $("#panel-right").innerHTML = `
    <div class="sec">
      <h3>总览</h3>
      <div class="kpis">
        <div class="kpi"><span class="k">巡检记录</span><span class="v">${num(k.records)}</span>
          <span class="n">${k.sites || 0} 个地块产生</span></div>
        <div class="kpi ok"><span class="k">AI 判断完结</span><span class="v">${num(k.closed)}</span>
          <span class="n">占 ${pct(k.closed, k.records)}%</span></div>
        <div class="kpi alert"><span class="k">已派工单</span><span class="v">${num(k.orders)}</span>
          <span class="n">完结 ${num(k.order_closed)}，未完结 ${num(openOrders)}</span></div>
        <div class="kpi bad"><span class="k">升至项目总+</span><span class="v">${num(k.high_escalation)}</span>
          <span class="n">报警 5 次以上</span></div>
      </div>
    </div>
    <div class="sec">
      <h3>每日趋势</h3>
      ${lineChart(d.by_day, [
        { key: "n", label: "巡检", color: "#2fd3e1" },
        { key: "escalated", label: "派单", color: "#f5a623" },
        { key: "closed", label: "完结", color: "#3ddc97" }])}
    </div>
    <div class="sec">
      <h3>场景分布</h3>
      ${bars(d.by_scene, "scene", "n")}
    </div>
    <div class="sec">
      <h3>告警升级层级</h3>
      <p class="note">按持续报警次数推导，2 次起逐级升到 6 次的职能负责人。</p>
      ${bars(d.by_level, "label", "n", "var(--orange)")}
    </div>`;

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
async function openDrawer(site) {
  if (!site) return;
  state.drawer = site; state.page = 1;
  $("#drawer").hidden = false;
  $("#drawer-title").textContent = `${site.sub_site}　${site.district || site.project || ""}`;
  await renderDrawer();
}
$("#drawer-close").addEventListener("click", () => {
  $("#drawer").hidden = true; state.drawer = null;
});
$("#drawer-tabs").addEventListener("click", e => {
  const b = e.target.closest("[data-dt]");
  if (!b) return;
  $("#drawer-tabs").querySelectorAll("button").forEach(x =>
    x.classList.toggle("on", x === b));
  state.dtab = b.dataset.dt; state.page = 1;
  renderDrawer();
});

async function renderDrawer() {
  const body = $("#drawer-body"), s = state.drawer;
  body.innerHTML = `<div class="loading">加载中…</div>`;
  const base = { sub_site: s.sub_site, page: state.page, size: 40 };
  try {
    if (state.dtab === "records") {
      const d = await api(`/api/records?${qs(base)}`);
      body.innerHTML = tableRecords(d) + pager(d);
    } else if (state.dtab === "orders") {
      const d = await api(`/api/orders?${qs(base)}`);
      body.innerHTML = tableOrders(d) + pager(d);
    } else {
      const d = await api(`/api/points?${qs({ sub_site: s.sub_site })}`);
      body.innerHTML = tablePoints(d, s);
    }
  } catch (e) {
    body.innerHTML = `<div class="empty">${esc(e.message)}</div>`;
  }
  body.querySelectorAll("[data-pg]").forEach(b => b.addEventListener("click", () => {
    state.page += b.dataset.pg === "next" ? 1 : -1; renderDrawer();
  }));
  body.querySelectorAll(".thumb").forEach(img => img.addEventListener("click", () => {
    $("#lb-img").src = img.src; $("#lightbox").hidden = false;
  }));
}

function thumbs(r) {
  let t = [];
  try { t = JSON.parse(r.photo_tokens || "[]"); } catch { /* 忽略 */ }
  return t.map((_, i) =>
    `<img class="thumb" loading="lazy" src="/api/photo/${encodeURIComponent(r.record_id)}/${i}" alt="截图">`
  ).join(" ") || "—";
}
function tableRecords(d) {
  if (!d.rows.length) return `<div class="empty">该条件下没有巡检记录</div>`;
  return `<table><thead><tr><th>时间</th><th>位置</th><th>场景</th><th>截图</th>
    <th>AI 结论</th><th>状态</th><th>复核</th><th class="n">次数</th><th>层级</th><th>工单</th>
    </tr></thead><tbody>${d.rows.map(r => `<tr>
      <td>${fmtT(r.src_created_at)}</td>
      <td><span class="trunc" title="${esc(r.location)}">${esc(r.location || "—")}</span></td>
      <td>${esc(r.scene || "—")}</td><td>${thumbs(r)}</td>
      <td><span class="trunc" title="${esc(r.ai_conclusion)}">${esc(r.ai_conclusion || "—")}</span></td>
      <td>${esc(REC_CN[r.std_status] || r.raw_status || "—")}</td>
      <td>${esc(REVIEW_CN[r.std_review] || "—")}</td>
      <td class="n">${r.alarm_times ?? "—"}</td>
      <td><span class="tag lv${r.escalation_lv}">${esc(r.escalation_label)}</span></td>
      <td>${esc(r.order_nos || "—")}</td></tr>`).join("")}</tbody></table>`;
}
function tableOrders(d) {
  if (!d.rows.length) return `<div class="empty">该条件下没有工单</div>`;
  return `<table><thead><tr><th>工单号</th><th>创建</th><th>状态</th><th>位置</th>
    <th>场景</th><th class="n">次数</th><th>层级</th><th>责任人</th><th>地块主任</th>
    </tr></thead><tbody>${d.rows.map(r => `<tr>
      <td>${esc(r.order_no || "—")}</td><td>${fmtT(r.src_created_at)}</td>
      <td><span class="tag ${r.std_status}">${esc(STATUS_CN[r.std_status] || "—")}</span></td>
      <td><span class="trunc" title="${esc(r.location)}">${esc(r.location || "—")}</span></td>
      <td>${esc(r.scene || "—")}</td><td class="n">${r.alarm_times ?? "—"}</td>
      <td><span class="tag lv${r.escalation_lv || 0}">${esc(r.escalation_label)}</span></td>
      <td>${esc(r.owner || "—")}</td><td>${esc(r.director || "—")}</td></tr>`).join("")}</tbody></table>`;
}
function tablePoints(d, site) {
  const s = d.sites.find(x => x.site_id === site.site_id) || d.sites[0];
  if (!s) return `<div class="empty">该地块没有点位</div>`;
  const CN = { live: "近7天有告警", idle: "近7天无告警", fault: "有报错", dead: "已停用" };
  return `<p class="note" style="padding:10px 0;color:var(--ink-3);font-size:12px">
      共 ${s.points.length} 个点位。<b style="color:var(--red)">有报错</b>是确凿故障；
      「无告警」只表示这 7 天没出违规，规则是「仅记录违规」，画面干净本来就不产生记录。</p>
    <table><thead><tr><th>点位</th><th>场景</th><th>状态</th><th>报错</th></tr></thead>
    <tbody>${s.points.map(p => `<tr>
      <td>${esc(p.name || p.code)}</td><td>${esc(p.scene || "—")}</td>
      <td><span class="tag ${p.state === "fault" ? "lv5" : (p.state === "live" ? "done" : "unknown")}"
        >${CN[p.state]}</span></td>
      <td><span class="trunc" title="${esc(p.err || "")}">${esc(p.err || "—")}</span></td>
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
function fillOptions() {
  const o = state.options, f = state.filters;
  $("#f-project").innerHTML = `<option value="">全部项目</option>` +
    o.projects.map(v => `<option${v === f.project ? " selected" : ""}>${esc(v)}</option>`).join("");
  $("#f-scene").innerHTML = `<option value="">全部场景</option>` +
    o.scenes.map(v => `<option${v === f.scene ? " selected" : ""}>${esc(v)}</option>`).join("");
  refreshSubs();
}
function refreshSubs() {
  const o = state.options, f = state.filters;
  let sites = o.sites;
  if (f.project) sites = sites.filter(s => s.project === f.project);
  $("#f-sub").innerHTML = `<option value="">全部地块</option>` +
    [...new Set(sites.map(s => s.sub_site))]
      .map(v => `<option${v === f.sub_site ? " selected" : ""}>${esc(v)}</option>`).join("");
}
$("#f-project").addEventListener("change", () => {
  state.filters.project = $("#f-project").value;
  state.filters.sub_site = ""; refreshSubs();
});
$("#apply").addEventListener("click", () => {
  state.filters = {
    from: $("#f-from").value, to: $("#f-to").value,
    project: $("#f-project").value, sub_site: $("#f-sub").value,
    scene: $("#f-scene").value,
  };
  load();
});
$("#reset").addEventListener("click", () => {
  ["f-from", "f-to"].forEach(i => $("#" + i).value = "");
  state.filters = { from: "", to: "", project: "", sub_site: "", scene: "" };
  fillOptions(); load();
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
  }
});

/* ── 新鲜度 ── */
async function loadFreshness() {
  try {
    const f = await api("/api/freshness"), j = f.last_job, el = $("#fresh");
    if (!j) { el.textContent = "尚未同步"; el.className = "fresh warn"; return; }
    const bad = f.problem_sources.length;
    el.textContent = `更新于 ${fmtT(j.finished_at || j.started_at)}` + (bad ? `　${bad} 源异常` : "");
    el.className = "fresh" + (bad || j.status !== "success" ? " warn" : "");
    el.title = bad ? f.problem_sources.map(s => `${s.site || s.app_token}: ${s.last_error || ""}`).join("\n") : "";
  } catch { /* 静默 */ }
}

/* ── 装载 ── */
async function load() {
  try {
    state.data = await api(`/api/dashboard?${qs()}`);
    if (!state.geo) state.geo = await (await fetch("data/kunming.geojson")).json();
    renderPanels();
    drawMap();
  } catch (e) {
    $("#panel-right").innerHTML = `<div class="empty">${esc(e.message)}</div>`;
  }
}

async function boot() {
  const me = await api("/api/me");
  state.user = me;
  $("#who").textContent = `${me.username}（${me.all_sites ? "全部地块" : me.site_count + " 个地块"}）`;
  state.options = await api("/api/filters");
  fillOptions();
  showApp();
  await Promise.all([load(), loadFreshness()]);
  setInterval(loadFreshness, 300000);
  addEventListener("resize", () => { if (state.data) drawMap(); });
}

boot().catch(async () => {
  showLogin();
  const local = new URLSearchParams(location.search).has("local");
  $("#login-form").hidden = !local;
  try {
    const o = await (await fetch("/api/auth/options")).json();
    $("#feishu-go").hidden = !o.feishu;
    if (!o.feishu) $("#login-form").hidden = false;
  } catch { $("#login-form").hidden = false; }
});
