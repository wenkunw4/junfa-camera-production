"use strict";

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
  const COLOR = { live: "#f5a623", idle: "#8fa5c0", fault: "#ff5f6d", dead: "#44586f" };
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
    const hot = (s.order_pending || 0);
    const col = bad ? COLOR.fault : (hot > 0 ? COLOR.live : COLOR.idle);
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
  const openOrders = (s.order_pending || 0);
  t.innerHTML = `<b>${esc(s.sub_site)}</b>
    <div class="g">
      <span>点位</span><span>${num(s.p_total)}</span>
      <span>巡检记录</span><span>${num(s.records)}</span>
      <span>工单</span><span>${num(s.orders)}</span>
      <span>工单已完成</span><span style="color:var(--green)">${num(s.order_done)}</span>
      <span>待整改/复核</span><span style="color:${openOrders ? "var(--orange)" : "var(--ink-3)"}">${num(openOrders)}</span>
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
function initMapControls() {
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
}

function zoomAt(px, py, f) {
  const v = state.view, nk = Math.min(8, Math.max(.5, v.k * f));
  const r = $("#map").getBoundingClientRect();
  const mx = px - r.left, my = py - r.top;
  v.x = mx - (mx - v.x) * (nk / v.k);
  v.y = my - (my - v.y) * (nk / v.k);
  v.k = nk;
  applyView();
}
