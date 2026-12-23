'use strict';

/**
 * Embedded True-3D Kunming Map & Plot Drill-down Controller for「运行总览」.
 * Uses management platform porcelain-jade design tokens and reuses admin.js snapshot data.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  if (typeof window !== 'undefined') window.Overview3D = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const num = new Intl.NumberFormat('zh-CN');
  const fmtCount = v => v == null ? '—' : num.format(v);
  const fmtPct = (part, total, digits=1) => total ? `${(part / total * 100).toFixed(digits)}%` : '0.0%';

  const runtimeErrors = {
    stream_auth: '账号或密码校验失败',
    stream_path: '取流路径不存在',
    stream_timeout: '取流超时',
    stream_unreachable: '取流连接失败',
    capture_error: '截图处理失败',
    ai_error: '模型调用失败',
    ai_rate_limit: '模型限流',
    ai_provider_rate_limit: '模型服务限流',
    ai_timeout: '模型超时',
    ai_parse_error: '结果解析失败',
    ai_pending: '等待分析',
  };

  function projectLayer(sites, coords) {
    const groups = new Map(), positions = Object.create(null);
    for (const site of sites) {
      if (!site.plot) continue;
      const project = site.project || '';
      const key = project || '未归属 · '+site.plot;
      if (!groups.has(key)) groups.set(key, {plot:key, project, members:[], machines:[],
        lng:0, lat:0, mapped:0, success:0, rounds:0, districts:new Map()});
      const group = groups.get(key);
      group.members.push(site.plot);
      for (const field of ['total','healthy','offline','unknown','incomplete','unlaunched','offline_total','pending_events','missing']) {
        group[field] = (group[field] || 0) + Number(site[field] || 0);
      }
      group.success += site.daily_analysis?.success || 0;
      group.rounds += site.daily_analysis?.total || 0;
      for (const machine of site.machines || []) {
        if (!group.machines.some(m=>m.id===machine.id)) group.machines.push(machine);
      }
      const pos = coords[site.plot];
      if (+pos?.lng && +pos?.lat) {
        group.lng += +pos.lng;
        group.lat += +pos.lat;
        group.mapped++;
        if(pos.district) group.districts.set(pos.district,(group.districts.get(pos.district)||0)+1);
      }
    }
    for (const g of groups.values()) {
      const dominant = [...g.districts].sort((a,b)=>b[1]-a[1] || a[0].localeCompare(b[0],'zh'))[0];
      positions[g.plot] = {boundaryName:dominant?.[0], district:g.members.length+' 个地块 · '+g.mapped+' 个有坐标',
        ...(g.mapped ? {lng:g.lng/g.mapped, lat:g.lat/g.mapped} : {})};
    }
    return {sites:[...groups.values()], coords:positions};
  }

  function createController() {
    const $ = id => (typeof document !== 'undefined' ? document.getElementById(id) : null);
    const isHideHealth = () => !!(typeof window !== 'undefined' && window.TwinDisplay?.hideHealthMetrics);

    let stage = null;
    let callbacks = {};
    let initialized = false;
    let geoLoaded = false;
    let geoLoading = false;
    let visible = false;

    const state = {
      canManage: false,
      geo: null,
      coords: {},
      snapshot: null,
      statusFilter: 'all',
      search: '',
      sort: isHideHealth() ? 'total' : 'offline',
      selectedPlot: null,
      detailStatusFilter: '',
      detailCameras: [],
      detailSeq: 0,
      lastScopePlot: '',
    };

    async function fetchJson(url, signal) {
      const resp = await fetch(url, { credentials: 'same-origin', cache: 'no-store', signal });
      const body = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        const err = new Error(typeof body.detail === 'string' ? body.detail : `请求失败 (${resp.status})`);
        err.status = resp.status;
        throw err;
      }
      return body;
    }

    let layer = {sites:[], coords:{}}, project='', atProjects=false;
    function rebuildLayer(plot=state.lastScopePlot) {
      const sites=state.snapshot?.sites || [];
      atProjects=!project && !plot && sites.some(s=>s.project);
      layer=atProjects ? projectLayer(sites,state.coords) : {sites,coords:state.coords};
      const label=atProjects?'项目':'地块';
      if ($('ov3d-title')) $('ov3d-title').textContent=project ? project+' · 地块' : '昆明'+label+' 3D 实时态势';
      if ($('ov3d-list-title')) $('ov3d-list-title').textContent=label+'实时态势';
      if ($('ov3d-project-back')) $('ov3d-project-back').hidden=!project;
      if ($('ov3d-search')) {
        $('ov3d-search').placeholder=atProjects?'搜索项目或地块…':'搜索地块或区县…';
        $('ov3d-search').setAttribute('aria-label',$('ov3d-search').placeholder);
      }
    }

    function drill(name) {
      if (!atProjects) return selectPlot(name);
      const group=layer.sites.find(g=>g.plot===name);
      if (!group) return;
      if (!group.project) return selectPlot(group.members[0]);
      callbacks.onProject?.(group.project);
    }

    function filteredSites() {
      const all = (layer.sites || []).filter(s => s.plot);
      return all.filter(s => {
        if (state.statusFilter === 'healthy' && !s.healthy) return false;
        if (state.statusFilter === 'offline' && !s.offline_total) return false;
        if (state.statusFilter === 'unknown' && !s.unknown) return false;
        if (state.statusFilter === 'incomplete' && !(s.incomplete > 0)) return false;
        if (state.statusFilter === 'unlaunched' && !(s.unlaunched > 0)) return false;
        return true;
      });
    }

    function renderStackBar(el, counts, total) {
      if (!el) return;
      const denom = Math.max(1, total);
      const segs = [
        ['#2dd8aa', counts.healthy || 0],
        ['#f26c5c', counts.offline || 0],
        ['#f2b64a', counts.incomplete || 0],
        ['#9883db', counts.unknown || 0],
        ['#7ea8c6', counts.unlaunched || 0],
      ];
      el.innerHTML = segs
        .filter(([, c]) => c > 0)
        .map(([color, c]) => `<span style="width:${(c / denom * 100).toFixed(2)}%;background:${color}"></span>`)
        .join('');
    }

    function renderScopeSummary() {
      const sites = filteredSites();
      const mapped = sites.filter(s => layer.coords[s.plot]?.lng && layer.coords[s.plot]?.lat).length;
      const s = state.snapshot?.summary || {};
      const badge = $('ov3d-scope-badge');
      if (badge) {
        const unassigned = atProjects ? sites.filter(s=>!s.project).length : 0;
        const unit = atProjects ? (unassigned?'组':'项目') : '地块';
        badge.textContent = `${fmtCount(mapped)}/${fmtCount(sites.length)} ${unit}已落图 · ${atProjects?'项目':'地块'}列表 ›`;
        badge.title = (unassigned ? unassigned+' 个未归属地块单独展示。' : '')+'点击展开或收起列表';
      }
      const kpis = $('ov3d-kpis');
      if (kpis && state.snapshot) {
        const total = s.total || 0;
        const healthy = s.healthy || 0;
        const offline = s.offline_total || 0;
        const onTerm = s.machines_online || 0;
        const totTerm = onTerm + (s.machines_offline ?? Math.max(0, (s.machines || 0) - onTerm));
        kpis.innerHTML = isHideHealth()
          ? `
            <button type="button" class="ov3d-kpi" data-map-metric="total"><span>设备总数</span><b>${fmtCount(total)}</b></button>
            <button type="button" class="ov3d-kpi" data-map-metric="terminals"><span>终端在线</span><b class="ov3d-t-healthy">${onTerm}/${totTerm}</b></button>
          `
          : `
            <button type="button" class="ov3d-kpi" data-map-metric="total"><span>设备总数</span><b>${fmtCount(total)}</b></button>
            <button type="button" class="ov3d-kpi" data-map-metric="healthy"><span>在线率</span><b class="ov3d-t-healthy">${fmtPct(healthy, total,2)}</b></button>
            <button type="button" class="ov3d-kpi" data-map-metric="offline_total"><span>离线告警</span><b class="ov3d-t-offline">${fmtCount(offline)}</b></button>
            <button type="button" class="ov3d-kpi" data-map-metric="terminals"><span>终端在线</span><b class="ov3d-t-healthy">${onTerm}/${totTerm}</b></button>
          `;
      }
    }

    function renderPlotList() {
      const listEl = $('ov3d-plot-list');
      const countEl = $('ov3d-plot-count');
      if (!listEl) return;

      const hideHealth = isHideHealth();
      const sites = filteredSites();
      const q = state.search.trim().toLowerCase();
      const list = sites.filter(s => {
        if (!q) return true;
        const meta = layer.coords[s.plot] || {};
        return s.members?.some(name=>name.toLowerCase().includes(q)) || (s.plot || '').toLowerCase().includes(q) ||
          (meta.district || '').toLowerCase().includes(q) ||
          (meta.project || '').toLowerCase().includes(q);
      });

      list.sort((a, b) => {
        if (state.sort === 'total') return (b.total - a.total) || ((b.pending_events || 0) - (a.pending_events || 0));
        if (state.sort === 'events') return ((b.pending_events || 0) - (a.pending_events || 0)) || (b.total - a.total);
        if (state.sort === 'incomplete') return (b.incomplete - a.incomplete) || (b.total - a.total);
        if (state.sort === 'rate_asc') {
          const ra = a.total ? a.healthy / a.total : 1;
          const rb = b.total ? b.healthy / b.total : 1;
          return (ra - rb) || (b.total - a.total);
        }
        return (b.offline_total - a.offline_total) || (b.incomplete - a.incomplete) || (b.total - a.total);
      });

      if (countEl) countEl.textContent = `${list.length} 个`;
      const maxTotal = Math.max(1, ...list.map(x => x.total || 0));
      listEl.innerHTML = list.length
        ? list.map(s => {
          const meta = layer.coords[s.plot] || {};
          const rate = fmtPct(s.healthy, s.total);
          const onM = (s.machines || []).filter(m => m.online).length;
          const totM = (s.machines || []).length;
          const total = Math.max(1, s.total);
          const active = s.plot === state.selectedPlot ? ' active' : '';
          if (s.members) {
            return `<button type="button" class="ov3d-plot-row" data-ov3d-plot="${esc(s.plot)}">
              <div class="ov3d-plot-top"><span class="ov3d-plot-name">${esc(s.plot)}</span><b>${fmtCount(s.total)} 路</b></div>
              <div class="ov3d-plot-sub"><span>${esc(meta.district)}</span><span>待处置 ${fmtCount(s.pending_events)}</span></div>
              <div class="ov3d-plot-sub"><span>今日分析 ${s.rounds?fmtPct(s.success,s.rounds,2):'—'}</span><span>${fmtCount(s.rounds)} 轮</span></div>
              <div class="ov3d-mini-bar"><span style="width:${100*s.total/maxTotal}%;background:#2dd8aa"></span></div>
            </button>`;
          }
          if (hideHealth) {
            const subTag = s.pending_events
              ? `<b class="ov3d-t-incomplete">待处置 ${s.pending_events}</b>`
              : ((s.sub_plots || []).length ? `${s.sub_plots.length} 个子地块` : '');
            return `
              <button type="button" class="ov3d-plot-row${active}" data-ov3d-plot="${esc(s.plot)}">
                <div class="ov3d-plot-top">
                  <span class="ov3d-plot-name">${esc(s.plot)}</span>
                  <span class="ov3d-plot-nums"><b class="ov3d-t-healthy">${fmtCount(s.total)}</b> 路</span>
                </div>
                <div class="ov3d-plot-sub">
                  <span>${esc(meta.district || '昆明主城')}</span>
                  <span>${subTag}</span>
                </div>
                <div class="ov3d-mini-bar" aria-hidden="true">
                  <span style="width:${(s.total / maxTotal * 100).toFixed(1)}%;background:#2dd8aa"></span>
                </div>
              </button>
            `;
          }
          const statusTag = s.offline_total
            ? `<b class="ov3d-t-offline">离线 ${s.offline_total}</b>`
            : s.incomplete
              ? `<b class="ov3d-t-incomplete">缺失 ${s.incomplete}</b>`
              : s.unlaunched
                ? '<span class="ov3d-t-unlaunched">未上线</span>'
                : s.unknown ? '待确认 ' + s.unknown : '<b class="ov3d-t-healthy">正常</b>';
          return `
            <button type="button" class="ov3d-plot-row${active}" data-ov3d-plot="${esc(s.plot)}">
              <div class="ov3d-plot-top">
                <span class="ov3d-plot-name">${esc(s.plot)}</span>
                <span class="ov3d-plot-nums"><b class="ov3d-t-healthy">${s.healthy}</b>/${s.total} (${rate})</span>
              </div>
              <div class="ov3d-plot-sub">
                <span>${esc(meta.district || '昆明主城')} · 终端 ${onM}/${totM}</span>
                <span>${statusTag}</span>
              </div>
              <div class="ov3d-mini-bar" aria-hidden="true">
                ${s.healthy ? `<span style="width:${(s.healthy / total * 100).toFixed(1)}%;background:#2dd8aa"></span>` : ''}
                ${s.offline ? `<span style="width:${(s.offline / total * 100).toFixed(1)}%;background:#f26c5c"></span>` : ''}
                ${s.incomplete ? `<span style="width:${(s.incomplete / total * 100).toFixed(1)}%;background:#f2b64a"></span>` : ''}
                ${s.unknown ? `<span style="width:${(s.unknown / total * 100).toFixed(1)}%;background:#9883db"></span>` : ''}
                ${s.unlaunched ? `<span style="width:${(s.unlaunched / total * 100).toFixed(1)}%;background:#7ea8c6"></span>` : ''}
              </div>
            </button>
          `;
        }).join('')
        : '<p class="ov3d-empty">当前筛选下暂无地块</p>';
    }

    const mapTheme = () => $('overview-3d-panel').classList.contains('twin-light') ? 'light' : 'jade';
    function syncTheme() { stage?.setTheme(mapTheme()); window.EstateView?.syncTheme(); }

    function syncStageData() {
      renderScopeSummary();
      if (!stage || !geoLoaded || !state.snapshot) return;
      stage.setData(filteredSites(), layer.coords, project ? layer.sites : null);
      if(project && $('ov3d-title')){
        const districts=(stage.focusDistricts||[]).map(d=>d.shortName);
        const region=districts.length?districts.join('、'):'市域定位';
        $('ov3d-title').textContent=project+' · '+region;
        $('ov3d-title').title=project+' · '+region;
      }else if($('ov3d-title')) $('ov3d-title').removeAttribute('title');
    }

    let tipSite=null;
    function renderTooltip(plotName, clientX, clientY) {
      const tip = $('ov3d-tooltip');
      const wrap = $('ov3d-stage-wrap');
      if (!tip || !wrap || !plotName || !state.snapshot) {
        if (tip) tip.hidden = true;
        return;
      }
      const s = (layer.sites || []).find(x => x.plot === plotName);
      if (!s) { tip.hidden = true; return; }
      if(tipSite!==s){
        tipSite=s;
        showSiteStats(tip,s,layer.coords[plotName]||{});
      }
      placeTooltip(tip,wrap,clientX,clientY);
    }

    function showSiteStats(tip,s,meta){
      const onM = (s.machines || []).filter(m => m.online).length;
      const totM = (s.machines || []).length;
      if (s.members) {
        tip.innerHTML = `<div class="ov3d-tip-title">${esc(s.plot)}</div>
          <div class="ov3d-tip-sub">${esc(meta.district)} · 摄像头 ${fmtCount(s.total)} 路</div>
          <div class="ov3d-tip-grid"><div>在线 <b>${s.healthy}</b></div><div>离线 <b>${s.offline_total}</b></div><div>待确认 <b>${s.unknown}</b></div></div>
          <div class="ov3d-tip-foot">今日分析成功率 ${s.rounds?fmtPct(s.success,s.rounds,2):'—'} · 待处置 ${s.pending_events} 件</div>
          <div class="ov3d-tip-sub">点击查看${s.project?'所属地块':'地块详情'}</div>`;
      } else tip.innerHTML = isHideHealth()
        ? `
          <div class="ov3d-tip-title">${esc(s.plot)}</div>
          <div class="ov3d-tip-sub">${esc([meta.district, meta.project].filter(Boolean).join(' · ') || '昆明')}</div>
          <div class="ov3d-tip-foot">接入摄像头 ${fmtCount(s.total)} 路 · 点击查看点位明细</div>
        `
        : `
          <div class="ov3d-tip-title">${esc(s.plot)}</div>
          <div class="ov3d-tip-sub">${esc([meta.district, meta.project].filter(Boolean).join(' · ') || '昆明')} · 终端 ${onM}/${totM} 在线</div>
          <div class="ov3d-tip-grid">
            <div><span>在线</span><b class="ov3d-t-healthy">${fmtCount(s.healthy)}</b></div>
            <div><span>离线</span><b class="ov3d-t-offline">${fmtCount(s.offline_total)}</b></div>
            <div><span>其中缺失</span><b class="ov3d-t-incomplete">${fmtCount(s.incomplete)}</b></div>
            <div><span>待确认</span><b class="ov3d-t-unlaunched">${fmtCount(s.unknown || 0)}</b></div>
          </div>
          <div class="ov3d-tip-foot">在线率 ${fmtPct(s.healthy, s.total)} · 点击查看点位明细</div>
        `;
    }

    function placeTooltip(tip,wrap,clientX,clientY){
      tip.hidden = false;
      const rect = wrap.getBoundingClientRect();
      const pad = 14;
      const w = tip.offsetWidth || 224;
      const h = tip.offsetHeight || 116;
      const lx = clientX - rect.left + pad;
      const ly = clientY - rect.top + pad;
      tip.style.left = Math.max(8, Math.min(lx, rect.width - w - 8)) + 'px';
      tip.style.top = Math.max(8, Math.min(ly, rect.height - h - 8)) + 'px';
    }

    async function loadPlotCameras() {
      if (!state.selectedPlot) return;
      const listEl = $('ov3d-cam-list');
      if (!listEl) return;
      const seq = ++state.detailSeq;
      listEl.innerHTML = '<p class="ov3d-empty">正在读取点位明细…</p>';
      try {
        const q = new URLSearchParams({
          plot: state.selectedPlot,
          size: '30',
          page: '1',
          include_stats: 'false',
        });
        if (state.detailStatusFilter) q.set('status', state.detailStatusFilter);
        const res = await fetchJson('/api/manage/cameras?' + q);
        if (seq !== state.detailSeq) return;
        state.detailCameras = res.rows || [];
        renderDetailCameras(res.total || state.detailCameras.length);
      } catch (err) {
        if (seq !== state.detailSeq) return;
        listEl.innerHTML = `<p class="ov3d-empty ov3d-t-offline">${esc(err.message)}</p>`;
      }
    }

    function renderDetailCameras(total) {
      const listEl = $('ov3d-cam-list');
      if (!listEl) return;
      const rows = state.detailCameras;
      if (!rows.length) {
        listEl.innerHTML = '<p class="ov3d-empty">当前筛选下暂无点位</p>';
        return;
      }
      const items = rows.map(r => {
        const detail = r.status === 'unknown' ? r.runtime_detail : r.status === 'offline'
          ? (r.offline_reason || runtimeErrors[r.runtime_error] || '离线')
          : r.status === 'healthy'
            ? (r.analysis_status || '在线')
            : (r.status_label || '');
        return `
          <div class="ov3d-cam-item">
            <div class="ov3d-cam-top">
              <span class="ov3d-cam-name" title="${esc(r.name)}">${esc(r.name || '未命名')}</span>
              <span class="badge ${esc(r.status)}">${esc(r.status_label || r.status)}</span>
            </div>
            <div class="ov3d-cam-meta">
              <span>${esc(r.brand || '未登记')} · ${esc(detail)}</span>
              <div class="ov3d-cam-actions">
                <button type="button" class="ov3d-mini-btn" data-ov3d-cam-detail="${esc(r.id)}">${state.canManage && r.has_stream ? '详情 / 预览' : '详情'}</button>
              </div>
            </div>
          </div>
        `;
      }).join('');
      const tail = total > rows.length
        ? `<p class="ov3d-empty">仅展示前 ${rows.length} / ${total} 台，点下方查看完整台账</p>`
        : '';
      listEl.innerHTML = items + tail;
    }

    async function selectPlot(plotName, { fly = true } = {}) {
      if (fly && callbacks.onScope?.(plotName || '')) {
        window.EstateView?.cancel();
        return;
      }
      const changed = plotName !== state.selectedPlot;
      state.selectedPlot = plotName || null;
      if (changed) {
        state.detailStatusFilter = '';
        if ($('ov3d-cam-filter')) $('ov3d-cam-filter').value = '';
      }
      stage?.setSelectedPlot(state.selectedPlot, { fly });
      renderPlotList();

      const globalBox = $('ov3d-rail-list');
      const detailBox = $('ov3d-rail-detail');
      if (!globalBox || !detailBox) return;

      if (!state.selectedPlot) {
        window.EstateView?.close();
        if (changed && !$('ov3d-rail').classList.contains('collapsed')) $('ov3d-rail-toggle').click();
        stage?.setPaused(!visible);
        detailBox.hidden = true;
        globalBox.hidden = false;
        return;
      }

      const s = (state.snapshot?.sites || []).find(x => x.plot === state.selectedPlot);
      if (!s) {
        window.EstateView?.close();
        stage?.setPaused(!visible);
        detailBox.hidden = true;
        globalBox.hidden = false;
        return;
      }

      // The estate covers the rail. Avoid painting a hidden second camera view.
      if(window.EstateView){
        stage?.setPaused(true);
        if(visible)await window.EstateView.open(s,fetchJson,()=>selectPlot(null),callbacks,!changed);
        return;
      }

      // Ensure right rail expands when user selects a plot
      $('ov3d-rail')?.classList.remove('collapsed');
      const rToggle = $('ov3d-rail-toggle');
      if (rToggle) { rToggle.classList.remove('collapsed'); rToggle.textContent = '›'; }
      stage?.setOffsetX(-0.095);

      globalBox.hidden = true;
      detailBox.hidden = false;

      const meta = state.coords[s.plot] || {};
      $('ov3d-detail-name').textContent = s.plot;
      $('ov3d-detail-sub').textContent = [meta.district, meta.project, `${(s.sub_plots || []).length} 个子地块`].filter(Boolean).join(' · ');
      $('ov3d-detail-rate').textContent = fmtPct(s.healthy, s.total);
      renderStackBar($('ov3d-detail-stack'), s, s.total);
      $('ov3d-detail-stats').innerHTML = `
        <div class="ov3d-dstat"><b class="ov3d-t-healthy">${s.healthy}</b><span>在线</span></div>
        <div class="ov3d-dstat"><b class="ov3d-t-offline">${s.offline_total}</b><span>离线</span></div>
        <div class="ov3d-dstat"><b class="ov3d-t-incomplete">${s.incomplete}</b><span>其中缺失</span></div>
        <div class="ov3d-dstat"><b class="ov3d-t-unlaunched">${s.unknown || 0}</b><span>待确认</span></div>
      `;

      const machines = s.machines || [];
      $('ov3d-detail-machines').innerHTML = machines.length
        ? machines.map(m => `
          <span class="ov3d-term-pill ${m.online ? 'on' : 'off'}">
            <i></i>${esc(m.id)} · v${esc(m.version || '?')} · ${m.online ? '在线' : '离线'}
          </span>
        `).join('')
        : '<span class="muted">尚未接入现场终端</span>';

      await loadPlotCameras();
    }

    async function ensureGeography() {
      if (geoLoaded || geoLoading) return;
      const canvas = $('ov3d-canvas');
      if (!canvas || typeof window === 'undefined' || !window.CommandScreen3D) return;
      geoLoading = true;
      const overlay = $('ov3d-loading');
      if (overlay) {
        overlay.hidden = false;
        overlay.textContent = '正在加载昆明 3D 立体底图…';
      }
      try {
        const [geo, meta] = await Promise.all([
          fetchJson('/api/manage/map-geo'),
          fetchJson('/api/manage/map-meta'),
        ]);
        state.geo = geo;
        state.coords = meta.coords || {};
        rebuildLayer();
        geoLoaded = true;
        if (!stage) {
          stage = new window.CommandScreen3D.Kunming3DStage(canvas, {
            theme: mapTheme(),
            zoomBoost: 1.44,
            offsetX: 0,
            onHover: (plot, x, y) => renderTooltip(plot, x, y),
            onSelect: drill,
            onAutoOrbitChange: on => $('ov3d-orbit')?.classList.toggle('active', on),
          });
          stage.setPaused(!visible || !!state.selectedPlot);
          if (!state.selectedPlot) stage.setAutoOrbit(true);
        }
        stage.setGeography(geo);
        if(state.snapshot)window.TwinDisplay.update(state.snapshot,state.coords,p=>selectPlot(p.plot),callbacks.onMetric);
        syncStageData();
        renderPlotList();
        if (overlay) overlay.hidden = true;
      } catch (err) {
        if (overlay) {
          overlay.hidden = false;
          overlay.textContent = `3D 地图底图加载失败：${err.message}`;
        }
      } finally {
        geoLoading = false;
      }
    }

    function bindEvents() {
      $('ov3d-kpis').onclick=async e=>{
        const key=e.target.closest('[data-map-metric]')?.dataset.mapMetric;
        if(!key)return;
        if(document.fullscreenElement)await document.exitFullscreen();
        callbacks.onMetric?.(key);
      };
      $('ov3d-scope-badge').onclick=()=>{
        $('ov3d-rail-toggle').click();
        if(!$('ov3d-rail').classList.contains('collapsed')) $('ov3d-search').focus();
      };
      document.querySelectorAll('.ov3d-legend span').forEach((el,i)=>{
        const key=['healthy','offline','incomplete','unlaunched','unknown'][i];
        el.tabIndex=0;el.setAttribute('role','button');
        el.onclick=()=>$('ov3d-chips').querySelector('[data-ov3d-filter="'+(state.statusFilter===key?'all':key)+'"]')?.click();
        el.onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();el.click()}};
      });
      $('ov3d-chips')?.addEventListener('click', e => {
        const btn = e.target.closest('[data-ov3d-filter]');
        if (!btn) return;
        state.statusFilter = btn.dataset.ov3dFilter;
        $('ov3d-chips').querySelectorAll('button').forEach(b => b.classList.toggle('active', b === btn));
        renderPlotList();
        syncStageData();
      });

      $('ov3d-search')?.addEventListener('input', e => {
        state.search = e.target.value;
        renderPlotList();
      });

      const sortEl = $('ov3d-sort');
      if (sortEl && isHideHealth()) {
        sortEl.innerHTML = '<option value="total">设备最多</option><option value="events">事件最多</option>';
        state.sort = 'total';
        sortEl.value = 'total';
      }
      sortEl?.addEventListener('change', e => {
        state.sort = e.target.value;
        renderPlotList();
      });

      $('ov3d-plot-list')?.addEventListener('click', e => {
        const row = e.target.closest('[data-ov3d-plot]');
        if (row) drill(row.dataset.ov3dPlot);
      });

      $('ov3d-project-back')?.addEventListener('click', () => callbacks.onProject?.(''));
      $('ov3d-detail-back')?.addEventListener('click', () => selectPlot(null));

      $('ov3d-cam-filter')?.addEventListener('change', e => {
        state.detailStatusFilter = e.target.value;
        loadPlotCameras();
      });

      $('ov3d-open-ledger')?.addEventListener('click', () => {
        if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
        callbacks.onNavigateToCameras?.({
          plot: state.selectedPlot || '',
          status: state.detailStatusFilter || '',
        });
      });

      $('ov3d-cam-list')?.addEventListener('click', e => {
        const btn = e.target.closest('[data-ov3d-cam-detail]');
        if (!btn) return;
        if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
        callbacks.onNavigateToCameras?.({
          plot: state.selectedPlot || '',
          cameraId: btn.dataset.ov3dCamDetail,
        });
      });

      const setPresetBtn = id => {
        for (const bid of ['ov3d-mode-3d', 'ov3d-mode-top']) $(bid)?.classList.toggle('active', bid === id);
      };
      $('ov3d-mode-3d')?.addEventListener('click', () => { stage?.setPreset('3d'); setPresetBtn('ov3d-mode-3d'); });
      $('ov3d-mode-top')?.addEventListener('click', () => { stage?.setPreset('top'); setPresetBtn('ov3d-mode-top'); });
      $('ov3d-orbit')?.addEventListener('click', () => { if (stage) stage.setAutoOrbit(!stage.autoOrbit); });
      $('ov3d-reset')?.addEventListener('click', () => {
        selectPlot(null);
        stage?.setPreset('reset');
        setPresetBtn('ov3d-mode-3d');
      });
      $('ov3d-zin')?.addEventListener('click', () => stage?.zoomBy(1.22));
      $('ov3d-zout')?.addEventListener('click', () => stage?.zoomBy(1 / 1.22));

      $('ov3d-rail-toggle')?.addEventListener('click', () => {
        const collapsed = $('ov3d-rail')?.classList.toggle('collapsed');
        const btn = $('ov3d-rail-toggle');
        if (btn) {
          btn.classList.toggle('collapsed', collapsed);
          btn.textContent = collapsed ? '‹' : '›';
        }
        stage?.setOffsetX(collapsed ? 0 : -0.095);
      });

      $('ov3d-fullscreen')?.addEventListener('click', async () => {
        const panel = $('overview-3d-panel');
        if (!panel) return;
        try {
          if (!document.fullscreenElement) await panel.requestFullscreen();
          else await document.exitFullscreen();
        } catch (_) {
          // Fallback: open standalone page if browser blocks element fullscreen
          window.open('./command-screen.html', '_blank', 'noopener');
        }
      });

      document.addEventListener('fullscreenchange', () => {
        const panel = $('overview-3d-panel');
        const btn = $('ov3d-fullscreen');
        const isFs = document.fullscreenElement === panel;
        if (btn) btn.textContent = isFs ? '退出全屏' : '全屏';
        setTimeout(() => stage?.resize(), 80);
      });
    }

    function init(opts = {}) {
      callbacks = opts;
      if (initialized) return;
      initialized = true;
      bindEvents();
    }

    function setVisible(nextVisible) {
      visible = !!nextVisible;
      if (!visible) window.EstateView?.close();
      stage?.setPaused(!visible || !!state.selectedPlot);
      if (visible) {
        ensureGeography();
        setTimeout(() => stage?.resize(), 30);
      }
    }

    function update(snapshot, { canManage = false, selectedProject = '', selectedPlot = '' } = {}) {
      const changedProject=project!==selectedProject;
      project=selectedProject;
      if (changedProject) {
        state.search='';
        if ($('ov3d-search')) $('ov3d-search').value='';
        if ($('ov3d-tooltip')) $('ov3d-tooltip').hidden=true;
      }
      state.snapshot = snapshot;
      rebuildLayer(selectedPlot);
      window.TwinDisplay.update(snapshot,state.coords,p=>selectPlot(p.plot),callbacks.onMetric);
      state.canManage = !!canManage;
      if (visible) ensureGeography();

      renderPlotList();
      syncStageData();

      if (changedProject && !selectedPlot) {
        if (project && !$('ov3d-rail').classList.contains('collapsed')) $('ov3d-rail-toggle').click();
        stage?.fitToData();
      }
      if (selectedPlot && selectedPlot !== state.lastScopePlot) {
        state.lastScopePlot = selectedPlot;
        selectPlot(selectedPlot, { fly: true });
      } else if (!selectedPlot && state.lastScopePlot) {
        state.lastScopePlot = '';
        if (state.selectedPlot) selectPlot(null);
        stage?.fitToData();
      } else if (state.selectedPlot) {
        const exists = (snapshot?.sites || []).some(s => s.plot === state.selectedPlot);
        if (exists) selectPlot(state.selectedPlot, { fly: false });
        else selectPlot(null);
      }
    }

    return { init, setVisible, update, selectPlot, syncTheme, projectLayer };
  }

  return createController();
});
