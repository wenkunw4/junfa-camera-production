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

    async function fetchJson(url) {
      const resp = await fetch(url, { credentials: 'same-origin', cache: 'no-store' });
      const body = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        const err = new Error(typeof body.detail === 'string' ? body.detail : `请求失败 (${resp.status})`);
        err.status = resp.status;
        throw err;
      }
      return body;
    }

    function filteredSites() {
      const all = (state.snapshot?.sites || []).filter(s => s.plot);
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
      const mapped = sites.filter(s => state.coords[s.plot]?.lng && state.coords[s.plot]?.lat).length;
      const s = state.snapshot?.summary || {};
      const badge = $('ov3d-scope-badge');
      if (badge) {
        badge.textContent = `${fmtCount(mapped)}/${fmtCount(sites.length)} 地块已落图`;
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
        const meta = state.coords[s.plot] || {};
        return (s.plot || '').toLowerCase().includes(q) ||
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
          const meta = state.coords[s.plot] || {};
          const rate = fmtPct(s.healthy, s.total);
          const onM = (s.machines || []).filter(m => m.online).length;
          const totM = (s.machines || []).length;
          const total = Math.max(1, s.total);
          const active = s.plot === state.selectedPlot ? ' active' : '';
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
    function syncTheme() { stage?.setTheme(mapTheme()); }

    function syncStageData() {
      renderScopeSummary();
      if (!stage || !geoLoaded || !state.snapshot) return;
      stage.setData(filteredSites(), state.coords);
    }

    function renderTooltip(plotName, clientX, clientY) {
      const tip = $('ov3d-tooltip');
      const wrap = $('ov3d-stage-wrap');
      if (!tip || !wrap || !plotName || !state.snapshot) {
        if (tip) tip.hidden = true;
        return;
      }
      const s = (state.snapshot.sites || []).find(x => x.plot === plotName);
      if (!s) { tip.hidden = true; return; }
      const meta = state.coords[plotName] || {};
      const onM = (s.machines || []).filter(m => m.online).length;
      const totM = (s.machines || []).length;
      tip.innerHTML = isHideHealth()
        ? `
          <div class="ov3d-tip-title">${esc(s.plot)}</div>
          <div class="ov3d-tip-sub">${esc([meta.district, meta.project].filter(Boolean).join(' · ') || '昆明')}</div>
          <div class="ov3d-tip-foot">接入摄像头 ${fmtCount(s.total)} 路 · 点击光柱查看点位明细</div>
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
          <div class="ov3d-tip-foot">在线率 ${fmtPct(s.healthy, s.total)} · 点击光柱查看点位明细</div>
        `;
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
      if (fly && callbacks.onScope?.(plotName || '')) return;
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
        detailBox.hidden = true;
        globalBox.hidden = false;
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

      if (window.EstateView && visible) {
        stage?.setPaused(true);
        await window.EstateView.open(s, fetchJson, () => selectPlot(null), callbacks, !changed);
      } else await loadPlotCameras();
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
        geoLoaded = true;
        if (!stage) {
          stage = new window.CommandScreen3D.Kunming3DStage(canvas, {
            theme: mapTheme(),
            zoomBoost: 1.44,
            offsetX: 0,
            onHover: (plot, x, y) => renderTooltip(plot, x, y),
            onSelect: plot => selectPlot(plot, { fly: true }),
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
        if($('ov3d-rail').classList.contains('collapsed'))$('ov3d-rail-toggle').click();
        $('ov3d-search').focus();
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
        if (row) selectPlot(row.dataset.ov3dPlot, { fly: true });
      });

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

    function update(snapshot, { canManage = false, selectedPlot = '' } = {}) {
      state.snapshot = snapshot;
      window.TwinDisplay.update(snapshot,state.coords,p=>selectPlot(p.plot),callbacks.onMetric);
      state.canManage = !!canManage;
      if (visible) ensureGeography();

      renderPlotList();
      syncStageData();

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

    return { init, setVisible, update, selectPlot, syncTheme };
  }

  return createController();
});
