"use strict";

// 仅裁减底图行政区图层，不改变业务数据、筛选项和用户权限。
const HIDDEN_DISTRICTS = new Set([530113, 530115, 530125, 530126, 530128, 530129]);
function mapGeography(geo) {
  return { ...geo, features: geo.features.filter(f => !HIDDEN_DISTRICTS.has(Number(f.properties.adcode))) };
}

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
  // 打散相邻编号的相关性，避免点位叠成几条短线。
  h = Math.imul(h ^ (h >>> 16), 0x85ebca6b);
  h = Math.imul(h ^ (h >>> 13), 0xc2b2ae35);
  h ^= h >>> 16;
  h = (h >>> 0) / 4294967295;
  return h;
}

// 按屏幕尺寸避让，缩放只拉开地块之间的距离，不放大文字和点位。
// 地块下方始终展示配置有效/无效数量，报错点位仍属于有效配置。
function siteFootprint(s) {
  const radius = Math.min(38, 12 + Math.sqrt(s.p_total || 0) * 2);
  const name = Array.from(String(s.sub_site || ""));
  const label = name.length > 18 ? name.slice(0, 17).join("") + "…" : name.join("");
  const invalid = s.p_dead || 0, valid = Math.max(0, (s.p_total || 0) - invalid);
  const detail = `有效点位 ${num(valid)} · 无效点位 ${num(invalid)}`;
  const width = Math.max(radius * 2 + 12, Array.from(label).length * 12 + 16,
    detail.length * 8 + 16);
  return { radius, width, top: radius + 8, bottom: radius + 40, detail, label };
}

function layoutSites(sites, positions, view, bounds, focusedId = null) {
  const boxes = [], visible = [];
  const ordered = [...sites].sort((a, b) =>
    Number(b.site_id === focusedId) - Number(a.site_id === focusedId) ||
    (b.alarm_records ?? b.records ?? 0) - (a.alarm_records ?? a.records ?? 0) ||
    (b.p_total || 0) - (a.p_total || 0) || a.site_id - b.site_id);
  for (const site of ordered) {
    const p = positions.get(site.site_id);
    if (!p) continue;
    const x = p[0] * view.k + view.x, y = p[1] * view.k + view.y;
    const f = siteFootprint(site);
    const box = [x - f.width / 2, y - f.top, x + f.width / 2, y + f.bottom];
    if (box[0] < bounds.left || box[1] < bounds.top ||
        box[2] > bounds.right || box[3] > bounds.bottom) continue;
    if (boxes.some(b => !(box[2] + 8 < b[0] || box[0] - 8 > b[2] ||
        box[3] + 8 < b[1] || box[1] - 8 > b[3]))) continue;
    boxes.push(box);
    visible.push({ site, x, y, box });
  }
  return visible;
}

function mapBounds() {
  const st = $("#stage"), W = st.clientWidth, H = st.clientHeight;
  const stage = st.getBoundingClientRect();
  const header = $(".topbar").getBoundingClientRect();
  const bounds = { left: 12, top: Math.max(12, header.bottom - stage.top + 12),
    right: W - 12, bottom: H - 64 };
  // 桌面地图信息只放在两侧面板之间，手机面板在下方时避开其顶部。
  for (const selector of ["#panel-left", "#panel-right"]) {
    const el = $(selector), r = el.getBoundingClientRect();
    if (!r.width || !r.height || r.top >= stage.bottom || r.bottom <= stage.top) continue;
    if (r.width > W * .6) bounds.bottom = Math.min(bounds.bottom, r.top - stage.top - 12);
    else if (selector === "#panel-left") bounds.left = Math.max(bounds.left, r.right - stage.left + 12);
    else bounds.right = Math.min(bounds.right, r.left - stage.left - 12);
  }
  return bounds;
}

// 老版移动 WebView 只接受 createSVGPoint() 返回的 SVGPoint。
// 若原生命中检测缺失或抛错，直接使用投影后的行政区边界判断。
function pointInRing(x, y, ring) {
  let inside = false;
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const [ax, ay] = ring[j], [bx, by] = ring[i];
    const cross = (x - ax) * (by - ay) - (y - ay) * (bx - ax);
    if (Math.abs(cross) < 1e-8 && x >= Math.min(ax, bx) && x <= Math.max(ax, bx) &&
        y >= Math.min(ay, by) && y <= Math.max(ay, by)) return true;
    if ((ay > y) !== (by > y) && x < (bx - ax) * (y - ay) / (by - ay) + ax) inside = !inside;
  }
  return inside;
}
function districtContains(district, x, y) {
  const { path, polygons } = district;
  if (!district.nativeHitTestFailed && typeof path.isPointInFill === "function") {
    try {
      const point = district.hitPoint || (district.hitPoint = path.ownerSVGElement.createSVGPoint());
      point.x = x; point.y = y;
      return path.isPointInFill(point);
    } catch { district.nativeHitTestFailed = true; }
  }
  return polygons.some(rings => pointInRing(x, y, rings[0]) &&
    !rings.slice(1).some(hole => pointInRing(x, y, hole)));
}

function placeDistrictLabels(view, bounds, siteBoxes) {
  const occupied = [...siteBoxes];
  for (const district of state.districtLabels) {
    const { label, box, anchor } = district;
    const width = label.textContent.trim().length * 16 + 12, half = width / 2;
    const left = Math.max(bounds.left + half, box.x * view.k + view.x + half);
    const right = Math.min(bounds.right - half, (box.x + box.width) * view.k + view.x - half);
    const top = Math.max(bounds.top + 14, box.y * view.k + view.y + 14);
    const bottom = Math.min(bounds.bottom - 14, (box.y + box.height) * view.k + view.y - 14);
    label.style.display = "none";
    if (left > right || top > bottom) continue;
    const candidates = [];
    for (let y = 0; y < 7; y++) for (let x = 0; x < 7; x++) {
      candidates.push([left + (right - left) * x / 6, top + (bottom - top) * y / 6]);
    }
    const cx = (left + right) / 2, cy = (top + bottom) / 2;
    candidates.sort((a, b) => Math.hypot(a[0] - cx, a[1] - cy) - Math.hypot(b[0] - cx, b[1] - cy));
    candidates.unshift([anchor[0] * view.k + view.x, anchor[1] * view.k + view.y]);
    for (const [x, y] of candidates) {
      if (x < left || x > right || y < top || y > bottom) continue;
      const rect = [x - half, y - 14, x + half, y + 14];
      if (occupied.some(b => !(rect[2] + 8 < b[0] || rect[0] - 8 > b[2] ||
          rect[3] + 8 < b[1] || rect[1] - 8 > b[3]))) continue;
      // 中心和四角都在行政区内，避免凹形边界或飞地将区名放进邻区。
      if (![[x, y], [rect[0], rect[1]], [rect[2], rect[1]], [rect[0], rect[3]], [rect[2], rect[3]]]
        .every(([px, py]) => districtContains(district, (px - view.x) / view.k, (py - view.y) / view.k))) continue;
      label.setAttribute("x", x); label.setAttribute("y", y);
      label.style.display = "";
      occupied.push(rect);
      break;
    }
  }
}

function drawMap() {
  const svg = $("#map"), st = $("#stage");
  const W = st.clientWidth, H = st.clientHeight;
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  const d = state.data, geo = mapGeography(state.geo);
  const placed = d.sites.filter(s => s.lng && s.lat);
  const proj = makeProj(geo, W, H, placed);
  state.proj = proj;

  // 地址表只到楼盘一级，同一楼盘的多个子地块共用一个坐标——实测 37 个地块
  // 聚成 7 簇，最大一簇 11 个，俊发城紫薇苑 N5A/N4B 坐标完全相同。
  // 不散开的话命中圈互相覆盖，33/37 个地块点不到。
  // 这里把重叠的按圆周摊开，位置不再是真实坐标，但本来也只精确到楼盘。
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
      g.sort((x, y) => (y.alarm_records ?? y.records ?? 0) - (x.alarm_records ?? x.records ?? 0) || (y.p_total || 0) - (x.p_total || 0) || x.site_id - y.site_id);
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
    return `<path class="district" data-district="${f.properties.adcode}" d="${path}"><title>${esc(f.properties.name)}</title></path>`;
  }).join("");

  const labels = geo.features.map(f => {
    const polys = f.geometry.type === "Polygon" ? [f.geometry.coordinates] : f.geometry.coordinates;
    let best = null, n = 0;
    polys.forEach(p => { if (p[0].length > n) { n = p[0].length; best = p[0]; } });
    if (!best) return "";
    let sx = 0, sy = 0;
    best.forEach(([a, b]) => { sx += a; sy += b; });
    const [x, y] = proj.to(sx / best.length, sy / best.length);
    return `<text class="dlabel" data-district="${f.properties.adcode}" x="${x.toFixed(0)}" y="${y.toFixed(0)}" text-anchor="middle"
      >${esc(f.properties.name.replace(/(彝族|苗族|回族|自治县|自治州)/g, ""))}</text>`;
  }).join("");

  const COLOR = { live: "#f5a623", idle: "#8fa5c0", fault: "#ff5f6d", dead: "#44586f" };
  const markers = placed.map(s => {
    const f = siteFootprint(s), spread = f.radius - 6;
    const buckets = [["fault", s.p_fault], ["live", s.p_live], ["idle", s.p_idle], ["dead", s.p_dead]];
    let heat = "", i = 0;
    buckets.forEach(([kind, cnt]) => {
      for (let j = 0; j < (cnt || 0); j++, i++) {
        const a = hash01(String(s.site_id) + ":" + i, 7) * Math.PI * 2;
        const rr = Math.sqrt(hash01(String(s.site_id) + ":" + i, 13)) * spread;
        heat += `<circle class="hp" cx="${(Math.cos(a) * rr).toFixed(1)}"
          cy="${(Math.sin(a) * rr * .72).toFixed(1)}" r="1.7"
          fill="${COLOR[kind]}" fill-opacity="${kind === "dead" ? .45 : .9}"/>`;
      }
    });
    const col = s.p_fault ? COLOR.fault : (s.order_pending ? COLOR.live : COLOR.idle);
    return `<g class="site-marker" data-marker="${s.site_id}" style="display:none">
      <circle class="sitering" data-ring="${s.site_id}" r="${f.radius}" stroke="${col}"/>
      <g class="site-summary"><circle r="5" fill="${col}"/></g>
      <g class="site-heat">${heat}</g>
      <text class="sitelbl" y="${f.radius + 17}" text-anchor="middle">${esc(f.label)}</text>
      <text class="site-detail" y="${f.radius + 33}" text-anchor="middle">${esc(f.detail)}</text>
      <rect class="sitehit" data-site="${s.site_id}" x="${-f.width / 2}" y="${-f.top}"
        width="${f.width}" height="${f.top + f.bottom}" rx="8"/>
    </g>`;
  }).join("");

  svg.innerHTML = `<g id="cam">
      <g class="districts">${districts}</g>
    </g><g class="labels">${labels}</g><g id="site-markers">${markers}</g>`;
  const districtPolygons = new Map(geo.features.map(f => {
    const polygons = f.geometry.type === "Polygon" ? [f.geometry.coordinates] : f.geometry.coordinates;
    return [String(f.properties.adcode), polygons.map(rings => rings.map(ring => ring.map(([x, y]) => proj.to(x, y))))];
  }));
  state.districtLabels = [...svg.querySelectorAll(".district")].map(path => {
    const label = svg.querySelector(`.dlabel[data-district="${path.dataset.district}"]`);
    return { path, label, polygons: districtPolygons.get(path.dataset.district), box: path.getBBox(), anchor: [+label.getAttribute("x"), +label.getAttribute("y")] };
  });
  state.mapNodes = new Map([...svg.querySelectorAll("[data-marker]")]
    .map(el => [+el.dataset.marker, el]));
  applyView();
  bindMapEvents();
}

function applyView() {
  const g = $("#cam");
  if (!g) return;
  const v = state.view, svg = $("#map");
  g.setAttribute("transform", `translate(${v.x},${v.y}) scale(${v.k})`);
  svg.classList.toggle("tilt", state.tilt);
  svg.classList.toggle("show-heat", v.k >= 1.6);
  const sites = state.data.sites.filter(s => state.pos.has(s.site_id));
  const bounds = mapBounds();
  const visible = layoutSites(sites, state.pos, v, bounds, state.focusedSite);
  const shown = new Map(visible.map(item => [item.site.site_id, item]));
  state.mapNodes.forEach((node, id) => {
    const item = shown.get(id);
    node.style.display = item ? "" : "none";
    if (item) node.setAttribute("transform", `translate(${item.x},${item.y})`);
  });
  placeDistrictLabels(v, bounds, visible.map(item => item.box));
  $("#map-scale").textContent = `${Math.round(v.k * 100)}% · 当前显示 ${visible.length} 个地块`;
  $("#zin").disabled = v.k >= 16;
  $("#zout").disabled = v.k <= .5;
  $("#tip").hidden = true;
}

function highlight(id) {
  document.querySelectorAll(".sitering").forEach(r =>
    r.classList.toggle("on", +r.dataset.ring === id));
  document.querySelectorAll(".srow").forEach(r =>
    r.classList.toggle("on", +r.dataset.site === id));
}

function bindMapEvents() {
  const svg = $("#map");
  svg.querySelectorAll(".sitehit").forEach(el => {
    const id = +el.dataset.site;
    const s = state.data.sites.find(x => x.site_id === id);
    el.addEventListener("pointermove", e => {
      if (e.pointerType === "mouse" && !e.buttons) { showTip(e, s); highlight(id); }
    });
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
  const b = mapBounds();
  state.focusedSite = id;
  state.view.k = k;
  state.view.x = (b.left + b.right) / 2 - p[0] * k;
  state.view.y = (b.top + b.bottom) / 2 - p[1] * k;
  applyView();
  highlight(id);
}

function showTip(e, s) {
  const t = $("#tip");
  const openOrders = (s.order_pending || 0);
  t.innerHTML = `<b>${esc(s.sub_site)}</b>
    <div class="g">
      <span>点位</span><span>${num(s.p_total)}</span>
      <span>报警记录</span><span>${num(s.alarm_records ?? s.records)}</span>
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
function mapPoint(clientX, clientY) {
  const rect = $("#stage").getBoundingClientRect();
  const style = getComputedStyle($("#map"));
  const [ox, oy] = style.transformOrigin.split(" ").map(parseFloat);
  const m = new DOMMatrix(style.transform === "none" ? undefined : style.transform);
  const sx = clientX - rect.left - ox, sy = clientY - rect.top - oy;
  // 将 CSS 透视后的屏幕点还原到 SVG 平面，避免倾斜模式滚轮缩放偏移。
  const a = m.m11 - sx * m.m14, b = m.m21 - sx * m.m24;
  const c = sx * m.m44 - m.m41, d = m.m12 - sy * m.m14;
  const e = m.m22 - sy * m.m24, f = sy * m.m44 - m.m42;
  const det = a * e - b * d;
  return [(c * e - b * f) / det + ox, (a * f - c * d) / det + oy];
}

function initMapControls() {
  const svg = $("#map");
  const pointers = new Map();
  let gesture = null, frame = null;
  const sample = () => {
    const points = [...pointers.values()].slice(0, 2);
    const a = points[0], b = points[1] || a;
    const center = [(a.x + b.x) / 2, (a.y + b.y) / 2];
    return { center, point: mapPoint(...center),
      distance: points.length === 2 ? Math.hypot(a.x - b.x, a.y - b.y) : 0 };
  };
  const rebase = () => {
    gesture = pointers.size ? { ...sample(), view: { ...state.view } } : null;
    svg.classList.toggle("grabbing", pointers.size > 0);
  };
  svg.addEventListener("pointerdown", e => {
    if (e.pointerType === "mouse" && e.button !== 0) return;
    if (!pointers.size) svg.dataset.dragged = "0";
    pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
    // 在原命中元素上捕获，单击仍能打开地块；拖出元素后继续接收移动/抬手。
    e.target.setPointerCapture(e.pointerId);
    if (pointers.size > 1) svg.dataset.dragged = "1";
    rebase();
    $("#tip").hidden = true;
  });
  svg.addEventListener("pointermove", e => {
    if (!pointers.has(e.pointerId)) return;
    pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
    const now = sample(), start = gesture;
    if (pointers.size === 1 && svg.dataset.dragged !== "1" &&
        Math.hypot(now.center[0] - start.center[0], now.center[1] - start.center[1]) < 5) return;
    svg.dataset.dragged = "1";
    const ratio = start.distance > 0 ? now.distance / start.distance : 1;
    const k = Math.min(16, Math.max(.5, start.view.k * ratio));
    state.view = { k,
      x: now.point[0] - (start.point[0] - start.view.x) * k / start.view.k,
      y: now.point[1] - (start.point[1] - start.view.y) * k / start.view.k };
    if (frame === null) frame = requestAnimationFrame(() => { frame = null; applyView(); });
  });
  const end = e => {
    if (!pointers.delete(e.pointerId)) return;
    if (e.type !== "pointerup") svg.dataset.dragged = "1";
    rebase(); // 双指变单指时重新取锚点，避免地图跳动。
    if (frame !== null) { cancelAnimationFrame(frame); frame = null; applyView(); }
  };
  for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) svg.addEventListener(type, end);
  addEventListener("blur", () => { pointers.clear(); rebase(); });
  svg.addEventListener("click", e => {
    if (svg.dataset.dragged === "1") { e.preventDefault(); e.stopPropagation(); }
  }, true);
  svg.addEventListener("wheel", e => {
    e.preventDefault();
    zoomAt(e.clientX, e.clientY, e.deltaY < 0 ? 1.16 : 1 / 1.16);
  }, { passive: false });
  const zoomCenter = factor => {
    const b = mapBounds(), r = $("#stage").getBoundingClientRect();
    zoomAt(r.left + (b.left + b.right) / 2, r.top + (b.top + b.bottom) / 2, factor);
  };
  $("#zin").addEventListener("click", () => zoomCenter(1.25));
  $("#zout").addEventListener("click", () => zoomCenter(.8));
  $("#zreset").addEventListener("click", () => {
    state.focusedSite = null;
    state.view = { k: 1, x: 0, y: 0 }; applyView();
  });
  $("#tilt").addEventListener("click", () => {
    state.tilt = !state.tilt;
    $("#tilt").classList.toggle("ghost", !state.tilt);
    applyView();
  });
}

function zoomAt(px, py, f) {
  const v = state.view, nk = Math.min(16, Math.max(.5, v.k * f));
  const [mx, my] = mapPoint(px, py);
  v.x = mx - (mx - v.x) * (nk / v.k);
  v.y = my - (my - v.y) * (nk / v.k);
  v.k = nk;
  applyView();
}
