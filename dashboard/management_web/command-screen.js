'use strict';

(() => {
  const $ = id => document.getElementById(id);
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const num = new Intl.NumberFormat('zh-CN');
  const fmtCount = v => v == null ? '—' : num.format(v);
  const fmtPct = (part, total) => total ? `${(part / total * 100).toFixed(1)}%` : '—';
  const fmtTime = v => v ? new Date(v).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false }) : '暂无';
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
  const previewPilotPoints = new Set(['202609212817', '202609212815', '202611275631']);

  const state = {
    canManage: false,
    geo: null,
    coords: {},
    snapshot: null,
    project: '',
    statusFilter: 'all',
    search: '',
    sort: 'offline',
    selectedPlot: null,
    detailStatusFilter: '',
    detailCameras: [],
    detailSeq: 0,
    refreshTimer: null,
  };

  let stage = null;
  let stopPreview = () => {};

  function toast(msg) {
    const el = $('toast-msg');
    el.textContent = msg;
    el.hidden = false;
    clearTimeout(toast._t);
    toast._t = setTimeout(() => { el.hidden = true; }, 3200);
  }

  async function api(url, options = {}) {
    const resp = await fetch(url, { credentials: 'same-origin', cache: 'no-store', ...options });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const err = new Error(typeof data.detail === 'string' ? data.detail : `请求失败 (${resp.status})`);
      err.status = resp.status;
      throw err;
    }
    return data;
  }

  function filteredSites() {
    const all = (state.snapshot?.sites || []).filter(s => s.plot);
    return all.filter(s => {
      if (state.statusFilter === 'offline' && !s.offline_total) return false;
      if (state.statusFilter === 'incomplete' && !(s.incomplete > 0)) return false;
      if (state.statusFilter === 'unlaunched' && !(s.never_online > 0)) return false;
      return true;
    });
  }

  function renderStackBar(el, counts, total) {
    const denom = Math.max(1, total);
    const segs = [
      ['#16e0b4', counts.healthy || 0],
      ['#ff566b', counts.offline_total || 0],
      ['#6892bc', counts.never_online || 0],
    ];
    el.innerHTML = segs
      .filter(([, c]) => c > 0)
      .map(([color, c]) => `<span style="width:${(c / denom * 100).toFixed(2)}%;background:${color}"></span>`)
      .join('');
  }

  function renderSummary() {
    const snap = state.snapshot;
    if (!snap) return;
    const s = snap.summary || {};
    const total = s.total || 0;
    $('scope-count').textContent = `${fmtCount(s.sites)} 地块 · ${fmtCount(total)} 台`;
    $('overall-rate').textContent = fmtPct(s.healthy || 0, (s.healthy || 0) + (s.offline_total || 0));
    renderStackBar($('overall-stack'), s, total);

    const kpis = [
      ['healthy', '在线摄像头', s.healthy || 0, 'all'],
      ['offline', '掉线摄像头', s.offline_total || 0, 'offline'],
      ['incomplete', '其中资料不全', s.incomplete || 0, 'incomplete'],
      ['unlaunched', '未上线', s.never_online || 0, 'unlaunched'],
    ];
    $('kpi-grid').innerHTML = kpis.map(([cls, label, val, filter]) => `
      <button type="button" class="kpi-tile ${cls}" data-kpi-filter="${filter}">
        <span class="k-label"><i></i>${label}</span>
        <div class="k-val">${fmtCount(val)}</div>
        <div class="k-pct">占比 ${fmtPct(val, total)}</div>
      </button>
    `).join('');

    // Offline reasons breakdown
    const offMap = s.dropped_reasons || {};
    const offItems = Object.entries(offMap)
      .filter(([, cnt]) => cnt > 0)
      .sort((a, b) => b[1] - a[1]);
    const offSum = offItems.reduce((acc, [, c]) => acc + c, 0);
    const offMax = Math.max(1, offItems[0]?.[1] || 1);
    $('offline-total-sub').textContent = `${fmtCount(s.offline_total || 0)} 台掉线`;
    $('offline-reasons').innerHTML = offItems.length
      ? offItems.slice(0, 5).map(([name, cnt]) => `
        <div class="bar-item">
          <div class="bar-row-top"><span>${esc(name)}</span><b>${fmtCount(cnt)} (${fmtPct(cnt, Math.max(1, offSum))})</b></div>
          <div class="bar-track"><div class="bar-fill offline" style="width:${(cnt / offMax * 100).toFixed(1)}%"></div></div>
        </div>
      `).join('')
      : '<span class="card-sub">当前范围内无掉线摄像头</span>';

    // Terminal donut & stats
    const onTerm = s.machines_online || 0;
    const offTerm = s.machines_offline ?? Math.max(0, (s.machines || 0) - onTerm);
    const totalTerm = s.machines || 0;
    const offEnd = totalTerm ? (onTerm+offTerm)*360/totalTerm : 0;
    const onDeg = totalTerm ? (onTerm / totalTerm * 360).toFixed(1) : 0;
    $('term-donut').style.background = totalTerm
      ? `conic-gradient(#16e0b4 0deg ${onDeg}deg, #ff566b ${onDeg}deg ${offEnd}deg, #6892bc ${offEnd}deg 360deg)`
      : 'rgba(255,255,255,0.08)';
    $('term-rate').textContent = fmtPct(onTerm, onTerm + offTerm);
    $('terminal-ratio-sub').textContent = `${onTerm}/${totalTerm} 地块在线`;
    $('term-stats').innerHTML = `
      <div class="term-stat-line"><span>在线地块</span><b style="color:#16e0b4">${fmtCount(onTerm)} 个</b></div>
      <div class="term-stat-line"><span>掉线地块</span><b style="color:${offTerm ? '#ff566b' : '#9ec0de'}">${fmtCount(offTerm)} 个</b></div>
      <div class="term-stat-line"><span>未上线地块</span><b style="color:#8cb5df">${fmtCount(s.unlaunched_plots || 0)} 个</b></div>
    `;

    // AI analysis status on healthy cameras
    const okMap = (s.runtime_details && s.runtime_details.healthy) || {};
    const aiSuccess = okMap['分析成功'] || 0;
    const aiFail = okMap['分析失败'] || 0;
    const aiWait = (okMap['等待分析结果'] || 0) + (okMap['等待截图结果'] || 0) + (okMap['待上报'] || 0);
    $('ai-mini-grid').innerHTML = `
      <div class="ai-mini-cell"><strong style="color:#16e0b4">${fmtCount(aiSuccess)}</strong><span>分析成功</span></div>
      <div class="ai-mini-cell"><strong style="color:${aiFail ? '#f7b742' : '#9ec0de'}">${fmtCount(aiFail)}</strong><span>限流/失败</span></div>
      <div class="ai-mini-cell"><strong style="color:#7ac8f4">${fmtCount(aiWait)}</strong><span>待上报/中</span></div>
    `;

    // Brands
    const brands = (snap.brands || []).slice(0, 5);
    const bMax = Math.max(1, brands[0]?.count || 1);
    $('brand-bars').innerHTML = brands.length
      ? brands.map(b => `
        <div class="bar-item">
          <div class="bar-row-top"><span>${esc(b.name)}</span><b>${fmtCount(b.count)}</b></div>
          <div class="bar-track"><div class="bar-fill" style="width:${(b.count / bMax * 100).toFixed(1)}%"></div></div>
        </div>
      `).join('')
      : '<span class="card-sub">暂无品牌统计</span>';

    // Offline terminals list
    const offTerminals = (snap.terminals || []).filter(t => t.heartbeat && !t.online);
    $('offline-term-count').textContent = `${offTerminals.length} 个地块`;
    $('offline-term-list').innerHTML = offTerminals.length
      ? offTerminals.map(t => `
        <button type="button" class="term-alert-row" data-jump-plot="${esc(t.plot)}">
          <strong>${esc(t.plot || t.id)} · ${esc(t.id)}</strong>
          <small>v${esc(t.version || '?')} · 末次心跳 ${esc(fmtTime(t.heartbeat))}</small>
        </button>
      `).join('')
      : '<span class="card-sub" style="padding:6px 2px">全部已上线终端心跳正常</span>';

    // Sync badge & project selector
    const genTime = snap.generated_at ? fmtTime(snap.generated_at).slice(-8) : '';
    $('sync-badge').textContent = snap.demo
      ? `演示数据 · ${genTime}`
      : `实时同步 · ${genTime || '在线'}`;

    const projSel = $('filter-project');
    const prevProj = projSel.value;
    const projects = snap.options?.projects || [];
    projSel.innerHTML = '<option value="">全部项目</option>' +
      projects.map(p => `<option value="${esc(p)}">${esc(p)}</option>`).join('');
    if (projects.includes(prevProj)) projSel.value = prevProj;
    const plotFilter = $('filter-plot');
    const previous = plotFilter.value;
    plotFilter.replaceChildren(new Option('全部标准地块',''), ...(snap.options?.plots || []).map(p=>new Option(p,p)));
    plotFilter.value = snap.options?.plots?.includes(previous) ? previous : '';
  }

  function renderPlotList() {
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
      if (state.sort === 'total') return (b.total - a.total) || (b.offline_total - a.offline_total);
      if (state.sort === 'incomplete') return (b.incomplete - a.incomplete) || (b.total - a.total);
      if (state.sort === 'rate_asc') {
        const ra = a.healthy + a.offline_total ? a.healthy / (a.healthy + a.offline_total) : 1;
        const rb = b.healthy + b.offline_total ? b.healthy / (b.healthy + b.offline_total) : 1;
        return (ra - rb) || (b.total - a.total);
      }
      return (b.offline_total - a.offline_total) || (b.incomplete - a.incomplete) || (b.total - a.total);
    });

    $('plot-list-count').textContent = `${list.length} 个`;
    $('plot-list').innerHTML = list.length
      ? list.map(s => {
        const meta = state.coords[s.plot] || {};
        const rate = fmtPct(s.healthy, s.healthy + s.offline_total);
        const plots = s.members || [s];
        const onM = plots.filter(p => p.machines?.some(m => m.online)).length;
        const totM = plots.length;
        const total = Math.max(1, s.total);
        const active = s.plot === state.selectedPlot ? ' active' : '';
        return `
          <button type="button" class="plot-row${active}" data-plot-item="${esc(s.plot)}">
            <div class="plot-row-top">
              <span class="plot-name">${esc(s.plot)}</span>
              <span class="plot-nums"><b style="color:#16e0b4">${s.healthy}</b>/${s.healthy + s.offline_total} (${rate})</span>
            </div>
            <div class="plot-row-sub">
              <span>${esc(meta.district || '昆明主城')} · 终端在线地块 ${onM}/${totM}</span>
              <span>${s.offline_total ? `<b style="color:#ff566b">掉线 ${s.offline_total}</b>` : s.incomplete ? `<b style="color:#f7b742">缺失 ${s.incomplete}</b>` : s.never_online ? '未上线' : '<b style="color:#16e0b4">正常</b>'}</span>
            </div>
            <div class="plot-mini-bar">
              ${s.healthy ? `<span style="width:${(s.healthy / total * 100).toFixed(1)}%;background:#16e0b4"></span>` : ''}
              ${s.offline_total ? `<span style="width:${(s.offline_total / total * 100).toFixed(1)}%;background:#ff566b"></span>` : ''}
              ${s.never_online ? `<span style="width:${(s.never_online / total * 100).toFixed(1)}%;background:#6892bc"></span>` : ''}
            </div>
          </button>
        `;
      }).join('')
      : '<span class="card-sub" style="padding:8px 2px">没有匹配的地块</span>';
  }

  function updateStageData() {
    if (!stage || !state.snapshot) return;
    stage.setData(filteredSites(), state.coords);
  }

  function renderTooltip(plotName, clientX, clientY) {
    const tip = $('map-tooltip');
    if (!plotName || !state.snapshot) {
      tip.hidden = true;
      return;
    }
    const s = (state.snapshot.sites || []).find(x => x.plot === plotName);
    if (!s) { tip.hidden = true; return; }
    const meta = state.coords[plotName] || {};
    const plots = s.members || [s];
    const onM = plots.filter(p => p.machines?.some(m => m.online)).length;
    const totM = plots.length;
    tip.innerHTML = `
      <div class="tip-title">${esc(s.plot)}</div>
      <div class="tip-sub">${esc([meta.district, meta.project].filter(Boolean).join(' · ') || '昆明')} · 终端在线地块 ${onM}/${totM}</div>
      <div class="tip-grid">
        <div><span>在线</span><b style="color:#16e0b4">${fmtCount(s.healthy)}</b></div>
        <div><span>掉线</span><b style="color:#ff566b">${fmtCount(s.offline_total)}</b></div>
        <div><span>资料缺失</span><b style="color:#f7b742">${fmtCount(s.incomplete)}</b></div>
        <div><span>未上线</span><b style="color:#8cb5df">${fmtCount(s.never_online || 0)}</b></div>
      </div>
      <div class="tip-foot">在线率 ${fmtPct(s.healthy, s.healthy + s.offline_total)} · 点击飞镜查看明细</div>
    `;
    tip.hidden = false;
    const pad = 16;
    const w = tip.offsetWidth || 220;
    const h = tip.offsetHeight || 120;
    tip.style.left = Math.min(clientX + pad, window.innerWidth - w - pad) + 'px';
    tip.style.top = Math.min(clientY + pad, window.innerHeight - h - pad) + 'px';
  }

  async function selectPlot(plotName, { fly = true } = {}) {
    const changed = plotName !== state.selectedPlot;
    state.selectedPlot = plotName || null;
    if (changed) {
      state.detailStatusFilter = '';
      $('detail-cam-filter').value = '';
    }
    stage?.setSelectedPlot(state.selectedPlot, { fly });
    renderPlotList();

    if (!state.selectedPlot) {
      $('right-detail').hidden = true;
      $('right-global').hidden = false;
      return;
    }

    // Expand right panel if collapsed
    $('panel-right').classList.remove('collapsed');
    $('toggle-right').classList.remove('collapsed');
    $('toggle-right').textContent = '›';
    $('right-global').hidden = true;
    $('right-detail').hidden = false;

    const s = (state.snapshot?.sites || []).find(x => x.plot === state.selectedPlot);
    if (!s) return;
    const meta = state.coords[s.plot] || {};
    $('detail-plot-name').textContent = s.plot;
    $('detail-plot-sub').textContent = [meta.district, meta.project, `${(s.sub_plots || []).length} 个子地块`].filter(Boolean).join(' · ');
    $('detail-rate').textContent = fmtPct(s.healthy, s.healthy + s.offline_total);
    renderStackBar($('detail-stack'), s, s.total);
    $('detail-4stats').innerHTML = `
      <div class="d-stat"><b style="color:#16e0b4">${s.healthy}</b><span>在线</span></div>
      <div class="d-stat"><b style="color:#ff566b">${s.offline_total}</b><span>掉线</span></div>
      <div class="d-stat"><b style="color:#f7b742">${s.incomplete}</b><span>资料缺失</span></div>
      <div class="d-stat"><b style="color:#8cb5df">${s.never_online || 0}</b><span>未上线</span></div>
    `;

    const machines = s.machines || [];
    $('detail-term-count').textContent = `${machines.length} 台`;
    $('detail-machines').innerHTML = machines.length
      ? machines.map(m => `
        <div class="machine-pill">
          <span><i class="machine-dot ${m.online ? 'on' : 'off'}"></i>${esc(m.id)}</span>
          <span style="color:#9ec0de;font-family:var(--mono)">v${esc(m.version || '?')} · ${m.online ? '在线' : m.heartbeat ? '掉线' : '未上线'}</span>
        </div>
      `).join('')
      : '<span class="card-sub">尚未接入现场终端</span>';

    await loadPlotCameras();
  }

  async function loadPlotCameras() {
    if (!state.selectedPlot) return;
    const seq = ++state.detailSeq;
    $('detail-cam-list').innerHTML = '<span class="card-sub" style="padding:8px 2px">正在读取点位明细…</span>';
    try {
      const q = new URLSearchParams({
        plot: state.selectedPlot,
        size: '30',
        page: '1',
        include_stats: 'false',
      });
      if (state.detailStatusFilter) q.set('status', state.detailStatusFilter);
      const res = await api('/api/manage/cameras?' + q);
      if (seq !== state.detailSeq) return;
      state.detailCameras = res.rows || [];
      renderDetailCameras(res.total || state.detailCameras.length);
    } catch (err) {
      if (seq !== state.detailSeq) return;
      $('detail-cam-list').innerHTML = `<span class="card-sub" style="color:#ff8a98">${esc(err.message)}</span>`;
    }
  }

  function renderDetailCameras(total) {
    const rows = state.detailCameras;
    if (!rows.length) {
      $('detail-cam-list').innerHTML = '<span class="card-sub" style="padding:8px 2px">当前筛选下暂无点位</span>';
      return;
    }
    const items = rows.map(r => {
      const detail = r.status === 'unknown' ? r.runtime_detail : r.status === 'offline'
        ? (r.offline_reason || runtimeErrors[r.runtime_error] || '掉线')
        : r.status === 'healthy'
          ? (r.analysis_status || '在线')
          : (r.status_label || '');
      const canPreview = state.canManage && r.has_stream && r.id && r.status !== 'unlaunched';
      return `
        <div class="cam-item">
          <div class="cam-item-top">
            <span class="cam-name" title="${esc(r.name)}">${esc(r.name || '未命名')}</span>
            <span class="cam-badge ${esc(r.connection_status || r.status)}">${esc(r.connection_label || r.status_label || r.status)}</span>
          </div>
          <div class="cam-meta">
            <span>${esc(r.brand || '未登记')} · ${esc(detail)}</span>
            <div class="cam-actions">
              ${canPreview ? `<button type="button" class="mini-btn" data-preview-id="${esc(r.id)}">实时预览</button>` : ''}
              <button type="button" class="mini-btn" data-ledger-cam="${esc(r.id)}">台账</button>
            </div>
          </div>
        </div>
      `;
    }).join('');
    const tail = total > rows.length
      ? `<span class="card-sub" style="text-align:center;padding:4px 0">仅展示前 ${rows.length} / ${total} 台，点下方进入完整台账</span>`
      : '';
    $('detail-cam-list').innerHTML = items + tail;
  }

  function navigateToManagement({ plot = '', status = '', cameraId = '' } = {}) {
    if (window.parent && window.parent !== window) {
      window.parent.postMessage({
        type: 'command-screen:navigate',
        view: 'cameras',
        plot,
        status,
        cameraId,
      }, location.origin);
      return;
    }
    const q = new URLSearchParams({ view: 'cameras' });
    if (plot) q.set('plot', plot);
    if (status) q.set('status', status);
    if (cameraId) q.set('camera', cameraId);
    location.href = './?' + q.toString();
  }

  /* ── Inline Live Video Preview (reusing /api/manage/preview/{point}) ── */
  function openLivePreview(row) {
    stopPreview();
    const dialog = $('preview-dialog');
    const title = $('preview-title');
    const status = $('preview-status');
    const video = $('preview-video');
    title.textContent = `${row.plot} · ${row.name || row.id}`;
    video.hidden = true;
    dialog.showModal();

    if (!window.MediaSource) {
      status.textContent = '当前浏览器不支持 MediaSource 实时预览。';
      return;
    }
    const a15Pilot = row.plot === '伊顿庄园A15' && row.sub_plot === '伊顿庄园A15' && previewPilotPoints.has(String(row.code));
    const pointKey = a15Pilot ? row.code : row.id;
    const endpoint = '/api/manage/preview/' + encodeURIComponent(pointKey);

    const controller = new AbortController();
    const { signal } = controller;
    stopPreview = () => {
      controller.abort();
      stopPreview = () => {};
    };

    const source = new MediaSource();
    const objectUrl = URL.createObjectURL(source);
    const opened = new Promise(resolve => source.addEventListener('sourceopen', resolve, { once: true }));
    const pause = () => new Promise(resolve => setTimeout(resolve, 1000));
    const append = async (buffer, bytes) => {
      signal.throwIfAborted();
      await new Promise((resolve, reject) => {
        const cleanup = () => {
          buffer.removeEventListener('updateend', done);
          buffer.removeEventListener('error', fail);
          signal.removeEventListener('abort', fail);
        };
        const done = () => { cleanup(); resolve(); };
        const fail = () => { cleanup(); reject(new Error('视频分片无法播放')); };
        buffer.addEventListener('updateend', done);
        buffer.addEventListener('error', fail);
        signal.addEventListener('abort', fail);
        try { buffer.appendBuffer(bytes); } catch (_) { fail(); }
      });
    };
    const readPart = async (sid, part) => {
      const resp = await fetch(`${endpoint}/${sid}/${part}`, { signal, cache: 'no-store' });
      if (!resp.ok) throw new Error('媒体分片未就绪，请重试');
      return resp.arrayBuffer();
    };

    (async () => {
      let buffer, sessionId, lastPart = -1, stalledSince = Date.now();
      status.textContent = '正在向现场终端请求实时画面…';
      video.src = objectUrl;
      try {
        while (!signal.aborted) {
          const session = await api(endpoint, { method: 'POST', headers: { 'X-Admin-Intent': 'preview' }, signal });
          if (session.error) throw new Error(session.error);
          if (sessionId && sessionId !== session.id) throw new Error('预览会话已结束，请重新打开');
          sessionId = session.id;
          if (session.ready && session.parts.length && !buffer) {
            const init = await readPart(sessionId, 'init');
            const bytes = new Uint8Array(init);
            const offset = bytes.findIndex((v, i) => v === 97 && bytes[i + 1] === 118 && bytes[i + 2] === 99 && bytes[i + 3] === 67);
            if (offset < 0 || offset + 7 >= bytes.length) throw new Error('此点位实时预览需要 H.264 视频流');
            const codec = Array.from(bytes.slice(offset + 5, offset + 8), v => v.toString(16).padStart(2, '0')).join('');
            await opened;
            signal.throwIfAborted();
            buffer = source.addSourceBuffer('video/mp4; codecs="avc1.' + codec + '"');
            if (session.transcoded) buffer.mode = 'sequence';
            await append(buffer, init);
          }
          for (const part of (session.parts || []).filter(n => Number(n) > lastPart)) {
            await append(buffer, await readPart(sessionId, part));
            lastPart = Number(part);
            stalledSince = Date.now();
          }
          if (buffer?.buffered.length) {
            video.hidden = false;
            const end = buffer.buffered.end(buffer.buffered.length - 1);
            const start = buffer.buffered.start(buffer.buffered.length - 1);
            if (video.currentTime < start || end - video.currentTime > 8) video.currentTime = Math.max(start, end - 2);
            if (video.currentTime > 15) {
              buffer.remove(0, video.currentTime - 12);
              await new Promise(resolve => buffer.addEventListener('updateend', resolve, { once: true }));
            }
            if (status.textContent) video.play().catch(() => {});
            status.textContent = '';
          }
          if (Date.now() - stalledSince > 20000) throw new Error('等待现场视频超时');
          await pause();
        }
      } catch (err) {
        if (!signal.aborted) status.textContent = err.message;
      } finally {
        video.removeAttribute('src');
        video.load();
        video.hidden = true;
        URL.revokeObjectURL(objectUrl);
      }
    })();
  }

  async function refreshData({ silent = false } = {}) {
    if (!silent) $('btn-refresh').disabled = true;
    try {
      const q = new URLSearchParams({ size: '1', include_stats: 'true' });
      if (state.project) q.set('project', state.project);
      if ($('filter-plot').value) q.set('plot', $('filter-plot').value);
      const snap = await api('/api/manage/cameras?' + q);
      state.snapshot = snap;
      renderSummary();
      renderPlotList();
      updateStageData();
      if (state.selectedPlot) {
        const stillExists = (snap.sites || []).some(s => s.plot === state.selectedPlot);
        if (stillExists) selectPlot(state.selectedPlot, { fly: false });
        else selectPlot(null);
      }
    } catch (err) {
      if (!silent) toast(err.message);
      throw err;
    } finally {
      $('btn-refresh').disabled = false;
    }
  }

  function bindUI() {
    $('filter-project').onchange = $('filter-plot').onchange = event => {
      if (event.target.id === 'filter-project') $('filter-plot').value = '';
      state.project = $('filter-project').value;
      state.selectedPlot = null;
      selectPlot(null);
      refreshData().then(() => stage?.fitToData()).catch(() => {});
    };

    $('status-chips').addEventListener('click', e => {
      const btn = e.target.closest('[data-filter]');
      if (!btn) return;
      state.statusFilter = btn.dataset.filter;
      $('status-chips').querySelectorAll('.chip').forEach(c => c.classList.toggle('active', c === btn));
      renderPlotList();
      updateStageData();
    });

    $('kpi-grid').addEventListener('click', e => {
      const tile = e.target.closest('[data-kpi-filter]');
      if (!tile) return;
      const f = tile.dataset.kpiFilter;
      state.statusFilter = f;
      $('status-chips').querySelectorAll('.chip').forEach(c => c.classList.toggle('active', c.dataset.filter === f));
      renderPlotList();
      updateStageData();
    });

    $('plot-search').oninput = e => {
      state.search = e.target.value;
      renderPlotList();
    };
    $('plot-sort').onchange = e => {
      state.sort = e.target.value;
      renderPlotList();
    };

    $('plot-list').addEventListener('click', e => {
      const row = e.target.closest('[data-plot-item]');
      if (row) selectPlot(row.dataset.plotItem, { fly: true });
    });

    $('offline-term-list').addEventListener('click', e => {
      const row = e.target.closest('[data-jump-plot]');
      if (row && row.dataset.jumpPlot) selectPlot(row.dataset.jumpPlot, { fly: true });
    });

    $('detail-close').onclick = () => selectPlot(null);
    $('detail-cam-filter').onchange = e => {
      state.detailStatusFilter = e.target.value;
      loadPlotCameras();
    };
    $('btn-open-ledger').onclick = () => navigateToManagement({
      plot: state.selectedPlot || '',
      status: state.detailStatusFilter || '',
    });

    $('detail-cam-list').addEventListener('click', e => {
      const prevBtn = e.target.closest('[data-preview-id]');
      if (prevBtn) {
        const row = state.detailCameras.find(r => r.id === prevBtn.dataset.previewId);
        if (row) openLivePreview(row);
        return;
      }
      const ledBtn = e.target.closest('[data-ledger-cam]');
      if (ledBtn) {
        navigateToManagement({ plot: state.selectedPlot || '', cameraId: ledBtn.dataset.ledgerCam });
      }
    });

    $('preview-close').onclick = () => { stopPreview(); $('preview-dialog').close(); };
    $('preview-dialog').addEventListener('cancel', () => stopPreview());

    // 3D camera controls
    const setActivePreset = id => {
      for (const bid of ['btn-3d', 'btn-top']) $(bid).classList.toggle('active', bid === id);
    };
    $('btn-3d').onclick = () => { stage?.setPreset('3d'); setActivePreset('btn-3d'); };
    $('btn-top').onclick = () => { stage?.setPreset('top'); setActivePreset('btn-top'); };
    $('btn-reset').onclick = () => {
      selectPlot(null);
      stage?.setPreset('reset');
      setActivePreset('btn-3d');
    };
    $('btn-orbit').onclick = () => {
      if (!stage) return;
      stage.setAutoOrbit(!stage.autoOrbit);
    };
    $('btn-zin').onclick = () => stage?.zoomBy(1.22);
    $('btn-zout').onclick = () => stage?.zoomBy(1 / 1.22);
    $('btn-refresh').onclick = () => refreshData().then(() => toast('已刷新最新实时态势')).catch(() => {});

    // Fullscreen toggle (works both inside iframe and standalone)
    $('btn-fullscreen').onclick = async () => {
      try {
        if (!document.fullscreenElement) {
          await document.documentElement.requestFullscreen();
        } else {
          await document.exitFullscreen();
        }
      } catch (_) {
        toast('浏览器限制了当前窗口全屏，请点击右侧「独立窗口」全屏展示');
      }
    };
    document.addEventListener('fullscreenchange', () => {
      $('btn-fullscreen').textContent = document.fullscreenElement ? '退出全屏' : '全屏投屏';
      setTimeout(() => stage?.resize(), 80);
    });

    // When opened standalone, repurpose popout link as return-to-management link
    if (window.parent === window) {
      const pop = $('btn-popout');
      pop.href = './';
      pop.removeAttribute('target');
      pop.removeAttribute('rel');
      pop.textContent = '返回管理台';
      pop.title = '返回设备管理工作台';
    }

    // Collapsible left/right panels
    $('toggle-left').onclick = () => {
      const c = $('panel-left').classList.toggle('collapsed');
      $('toggle-left').classList.toggle('collapsed', c);
      $('toggle-left').textContent = c ? '›' : '‹';
    };
    $('toggle-right').onclick = () => {
      const c = $('panel-right').classList.toggle('collapsed');
      $('toggle-right').classList.toggle('collapsed', c);
      $('toggle-right').textContent = c ? '‹' : '›';
    };
  }

  async function boot() {
    $('loading-overlay').hidden = false;
    $('loading-retry').hidden = true;
    $('loading-text').textContent = '正在加载昆明 3D 底图与实时设备态势…';
    try {
      const [me, geo, meta, snap] = await Promise.all([
        api('/api/manage/me'),
        api('/api/manage/map-geo'),
        api('/api/manage/map-meta'),
        api('/api/manage/cameras?size=1&include_stats=true'),
      ]);
      state.canManage = !!me.can_manage;
      state.geo = geo;
      state.coords = meta.coords || {};
      state.snapshot = snap;

      if (!stage) {
        stage = new window.CommandScreen3D.Kunming3DStage($('stage-canvas'), {
          theme: 'jade',
          onHover: (plot, x, y) => renderTooltip(plot, x, y),
          onSelect: plot => selectPlot(plot, { fly: true }),
          onAutoOrbitChange: on => $('btn-orbit').classList.toggle('active', on),
        });
      }
      stage.setGeography(geo);
      renderSummary();
      renderPlotList();
      updateStageData();
      $('loading-overlay').hidden = true;

      clearInterval(state.refreshTimer);
      state.refreshTimer = setInterval(() => {
        if (!document.hidden) refreshData({ silent: true }).catch(() => {});
      }, 60000);
    } catch (err) {
      $('loading-text').textContent = err.status === 401 || err.status === 403
        ? '请先在管理平台登录后访问 3D 态势大屏。'
        : `加载失败：${err.message}`;
      $('loading-retry').hidden = false;
    }
  }

  $('loading-retry').onclick = boot;
  bindUI();
  boot();
})();
