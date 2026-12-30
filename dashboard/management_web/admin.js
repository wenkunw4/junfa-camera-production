'use strict';
const escapeHTML = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const csvCell = v => '"' + String(v ?? '').replace(/^[\s]*[=+@-]/, m => "'" + m).replace(/"/g, '""') + '"';
if (typeof module !== 'undefined') module.exports = {escapeHTML, csvCell};
if (typeof document !== 'undefined') (() => {
  const $ = id => document.getElementById(id), e = escapeHTML;
  const labels = {healthy:'在线',offline_total:'掉线',never_online:'未上线',unknown:'待确认',incomplete:'信息缺失',unlaunched:'未上线'};
  const orderLabels = {completed_orders:'已完成',in_progress_orders:'进行中',ai_misjudged:'AI 误判'};
  const colors = {healthy:'#138770',offline:'#cf6658',fault:'#cf6658',disabled:'#b3bdba',host_offline:'#bb8b37',unknown:'#6086ad',incomplete:'#bb8b37',unlaunched:'#81959e'};
  const missingLabels = {brand:'品牌',ip:'IP',username:'账号',password:'密码',plot:'标准地块',sub_plot:'子地块',stream:'摄像头链接',configured_status:'有效/无效状态'};
  const titles = {overview:'设备运行总览',cameras:'摄像头台账',sites:'地块运行情况',quality:'信息缺失',misjudge:'AI 误判分析'};
  let detailRequest, statsRequest, statsUntil=0;
  let statsKey=null, statsPromise=null, overviewOnly=false;
  let view = 'overview', page = 1, data, sequence = 0, detailId = null, secretTimer, secretEpoch = 0, searchTimer;
  const time = v => v ? new Date(v).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}) : '暂无上报';
  const runtimeErrors = {ai_unchanged:'画面未变，跳过 AI 分析',stream_auth:'账号或密码校验失败',stream_path:'取流路径不存在',stream_timeout:'取流超时',stream_unreachable:'摄像头 IP 或端口不通',capture_error:'截图处理失败',ai_error:'模型调用失败',ai_rate_limit:'模型限流或并发已满',ai_provider_rate_limit:'模型服务限流',ai_local_qpm:'客户端分钟配额等待超时',ai_local_concurrency:'客户端并发等待超时',ai_timeout:'模型请求超时',ai_parse_error:'模型结果解析失败',ai_pending:'等待分析结果'};
  function latestInspection(r) {
    if (r.offline_reason === '客户端离线') return '终端心跳超时，点位当前状态待确认';
    if (!r.runtime_at) return '暂无点位巡检上报';
    const result = (r.runtime_error==='capture_error' && r.runtime_detail) || runtimeErrors[r.runtime_error] || r.runtime_detail || r.analysis_status || '结果待确认';
    return time(r.runtime_at) + ' · ' + result + (r.runtime_error_detail ? ' · ' + r.runtime_error_detail : r.runtime_error === 'capture_error' ? '（本次未上报具体原因）' : '');
  }
  const badge = r => `<span class="badge ${e(r.connection_status||r.status)}">${e(r.connection_label||r.status_label)}</span>${r.status==='offline'?'<small>'+e(r.offline_reason === '客户端离线' ? '所属终端心跳超时，摄像头当前连接待确认' : r.offline_reason || '原因待上报')+'</small>':['healthy','unknown'].includes(r.status)?'<small>'+e(r.analysis_status || '待上报')+(r.analysis_status==='分析失败'?' · '+e(runtimeErrors[r.runtime_error] || '原因待上报'):'')+'</small>':''}`;
  function message(s) { $('status-message').textContent=s; $('status-message').hidden=!s; }
  function toast(s) { $('toast').textContent=s; $('toast').hidden=false; setTimeout(()=>$('toast').hidden=true,3500); }
  async function api(url, options={}) {
    const response = await fetch(url,{credentials:'same-origin',cache:'no-store',...options});
    const result = await response.json().catch(()=>({}));
    if (!response.ok) { const error=new Error(typeof result.detail==='string'?result.detail:'请求失败，请稍后重试'); error.status=response.status; throw error; }
    return result;
  }
  async function sessionApi(url, options={}) {
    const controller=new AbortController();
    const timeout=setTimeout(()=>controller.abort(),15000);
    try {
      return await api(url,{...options,signal:controller.signal});
    } catch(err) {
      if(controller.signal.aborted) throw new Error('连接管理后台超时，请重试。');
      throw err;
    } finally {
      clearTimeout(timeout);
    }
  }
  function params(size=25,p=page) {
    const q=new URLSearchParams({page:p,size,incomplete:view==='quality',include_stats:false});
    for(const [id,key] of [['search','q'],['project','project'],['plot','plot'],['brand','brand'],['scene','scene'],['status-filter','status']]) if($(id).value) q.set(key,$(id).value);
    if($('sub-plot').value) q.set('sub_plot',$('sub-plot').value==='__none__'?'':$('sub-plot').value);
    return q;
  }
  function options(id,items,title) {
    const old=$(id).value;
    $(id).innerHTML=`<option value="">${title}</option>`+items.map(v=>`<option value="${e(v || '__none__')}">${e(v || '未分子地块')}</option>`).join('');
    $(id).value=old;
  }
  async function load() {
    placeFilters();
    const current=++sequence;
    detailRequest?.abort();
    if(Date.now()>=statsUntil)statsPromise=null;
    if(view==='overview' && data?.summary?.daily_analysis?.day &&
       data.summary.daily_analysis.day!==new Date(Date.now()+28800000).toISOString().slice(0,10)) statsPromise=null;
    message('');
    const loader=$('loading');
    const target=document.fullscreenElement||$('report-workspace');
    if(loader.parentNode && loader.parentNode!==target)target.append(loader);
    loader.hidden=!!data;
    const wait=setTimeout(()=>{if(sequence===current)loader.hidden=false},140);
     $('content').hidden=view!=='overview' || !data; $('refresh').disabled=true; $('export').disabled=true;
    try {
      const scope=new URLSearchParams();
      if($('project').value) scope.set('project',$('project').value);
      if($('plot').value) scope.set('plot',$('plot').value);
      if($('sub-plot').value) scope.set('sub_plot',$('sub-plot').value==='__none__'?'':$('sub-plot').value);
      const key=scope.toString();
      const detailParams=params();
      let detailPromise;
      if(statsKey!==key || !statsPromise) {
        statsKey=key;
        detailParams.set('include_stats','true');
        statsRequest?.abort();
        statsRequest=new AbortController();
        statsUntil=Date.now()+30000;
        const pending=api('/api/manage/cameras?'+detailParams,{signal:statsRequest.signal});
        detailPromise=pending;
        statsPromise=pending;
        pending.catch(()=>{if(statsPromise===pending) statsPromise=null;});
      }
      if(!detailPromise){
        detailRequest=new AbortController();
        detailPromise=api('/api/manage/cameras?'+detailParams,{signal:detailRequest.signal});
      }
      const [result,statistics]=await Promise.all([detailPromise,statsPromise]);
      Object.assign(result,{summary:statistics.summary,brands:statistics.brands,sites:statistics.sites,order_sites:statistics.order_sites,terminals:statistics.terminals,unlaunched_plots:statistics.unlaunched_plots,misjudge_analysis:statistics.misjudge_analysis});
      if(current!==sequence) return;
      data=result;
      if(page>1 && (page-1)*25>=data.total) { page=Math.max(1,Math.ceil(data.total/25)); return load(); }
      render(); $('content').hidden=false;
      if(view==='overview' && typeof Overview3D!=='undefined') Overview3D.setVisible(true);
    } catch(err) { if(current===sequence) { message(err.message); if(err.status===401) showAuth('登录已过期，请重新登录'); } }
    finally { clearTimeout(wait); if(current===sequence) { $('loading').hidden=true; $('refresh').disabled=false; $('export').disabled=!data || $('content').hidden; $('export').hidden=overviewOnly || view==='misjudge'; } }
  }
  const formatCount = new Intl.NumberFormat('zh-CN');
  function renderTrend(days=[]) {
    const max = Math.max(1, ...days.map(day => day.dispatched));
    const totals = days.reduce((total, day) => [total[0]+day.dispatched,total[1]+day.misjudged], [0,0]);
    const chart = days.map((day, index) => {
      const label = `${day.day} · 派单 ${day.dispatched} · 误判 ${day.misjudged}`;
      const percent = count => (count / max * 100).toFixed(2);
      return `<button type="button" class="trend-day" data-trend-label="${e(label)}" aria-label="${e(label)}" title="${e(label)}"><span class="trend-slot"><i style="height:${percent(day.dispatched)}%"></i><b style="height:${percent(day.misjudged)}%"></b></span><small>${index%7===0?e(day.day.slice(5)):''}</small></button>`;
    }).join('');
    $('order-trend').innerHTML = `<div class="trend-readout" aria-live="polite">近 30 天派单 ${formatCount.format(totals[0])} 条 · 误判 ${formatCount.format(totals[1])} 条</div><div class="trend-scroll"><div class="trend-chart">${chart}</div></div>`;
    $('order-trend').querySelectorAll('[data-trend-label]').forEach(button => {
      const inspect = () => $('order-trend').querySelector('.trend-readout').textContent = button.dataset.trendLabel;
      button.addEventListener('click', inspect);
      button.addEventListener('focus', inspect);
    });
  }
  function renderMisjudge(analysis={}) {
    renderTrend(analysis.trend);
    const noOrders = '<tr><td colspan="4">当前地块范围内暂无已回传的误判工单</td></tr>';
    const numbers = r => `<td><strong>${e(r.misjudged)}</strong></td><td>${e(r.dispatched)}</td><td>${(r.misjudged / r.dispatched * 100).toFixed(2)}%</td>`;
    $('misjudge-plots').innerHTML = (analysis.plots || []).map(r =>
      `<tr><td>${r.plot?`<button class="detail-link" data-analysis-plot="${e(r.plot)}">${e(r.plot)}</button>`:'未登记标准地块'}</td>${numbers(r)}</tr>`).join('') || noOrders;
    $('misjudge-points').innerHTML = (analysis.points || []).map(r =>
      `<tr><td><button class="detail-link" data-analysis-point="${e(r.point_record_id)}">${e(r.name || r.point_key || r.point_record_id)}</button><small>${e([r.plot,r.sub_plot].filter(Boolean).join(' / '))} · ${e(r.point_key || r.point_record_id)}</small></td>${numbers(r)}</tr>`).join('') || noOrders;
    const scenes = analysis.scenes || [];
    const highest = Math.max(1, ...scenes.map(row => Number(row.misjudged)));
    $('misjudge-scenes').innerHTML = scenes.map(row => {
      const name = row.scene || '未记录场景';
      const count = Number(row.misjudged);
      const rate = (count / row.dispatched * 100).toFixed(2);
      return `<div class="scene-chart-row"><div class="scene-chart-label"><strong>${e(name)}</strong><span>${formatCount.format(count)} 条误判</span></div><div class="scene-chart-track" aria-hidden="true"><span style="width:${count / highest * 100}%"></span></div><small>已派 ${formatCount.format(row.dispatched)} 条 · 误判率 ${rate}%</small></div>`;
    }).join('') || '<p class="muted">当前地块范围内暂无已回传的误判工单</p>';
    $('misjudge-rules').innerHTML = (analysis.rules || []).map(r =>
      `<tr><td>${e(r.name || r.rule_code || '未记录规则')}${r.name && r.rule_code ? `<small>${e(r.rule_code)}</small>` : ''}</td>${numbers(r)}</tr>`).join('') || noOrders;
    const reasons = analysis.reasons || [];
    $('misjudge-notes-count').textContent = `${reasons.length} 种说明 · ${analysis.missing_notes || 0} 条工单无说明`;
    $('misjudge-reasons').innerHTML = reasons.map(r => `<tr><td>${e(r.note)}</td><td>${e(r.count)}</td></tr>`).join('') || '<tr><td colspan="2">暂无误判说明</td></tr>';
  }
  function renderDistribution(donut, center, legend, total, segments) {
    const percent = count => total ? `${(count / total * 100).toFixed(2)}%` : '—';
    let cumulative = 0;
    $(donut).style.background = total ? `conic-gradient(${segments.map(segment => {
      const start = cumulative / total * 100;
      cumulative += segment.count;
      return `${segment.color} ${start}% ${cumulative / total * 100}%`;
    }).join(',')})` : '#e5eceb';
    $(center).textContent = percent(segments[0].count);
    $(legend).innerHTML = segments.map(({label,count,color,cameraStatus,terminalStatus}) => {
      const content = `<span style="color:${color}" aria-hidden="true">●</span><span>${label}</span><strong>${formatCount.format(count)}</strong><span class="distribution-percent">${percent(count)}</span>`;
      if (terminalStatus) return `<button class="legend-item distribution-row" data-terminal-status="${terminalStatus}" aria-haspopup="dialog">${content}</button>`;
      return cameraStatus ? `<button type="button" class="legend-item distribution-row" data-camera-status="${cameraStatus}" aria-haspopup="dialog">${content}</button>` : `<div class="distribution-row">${content}</div>`;
    }).join('');
  }
  function renderOrderQuality(summary, showCategories) {
    const total = summary.dispatched_orders ?? 0;
    const completed = summary.completed_orders ?? 0;
    const inProgress = summary.in_progress_orders ?? 0;
    const misjudged = summary.ai_misjudged ?? 0;
    const recorded = completed + misjudged;
    const share = value => total ? Math.min(1, Math.max(0, value / total)) : 0;
    const percent = rate => rate == null ? '—' : `${(rate * 100).toFixed(2)}%`;
    const count = value => value == null ? '—' : formatCount.format(value);
    const statuses = [
      ['completed_orders', completed, 'done'],
      ['in_progress_orders', inProgress, 'pending'],
      ['ai_misjudged', misjudged, 'misjudged'],
    ];
    const progress = statuses.map(([,value,tone]) =>
      `<span class="order-tone-${tone}" style="width:${share(value)*100}%"></span>`).join('');
    const legend = statuses.map(([key,value,tone]) => `<button type="button" class="order-stage" data-order-status="${key}" aria-haspopup="dialog">
      <span class="order-stage-label"><span class="order-dot order-tone-${tone}" aria-hidden="true"></span>${orderLabels[key]}</span>
      <strong>${tone==='misjudged' && total && !summary.feedback_available ? '待回传' : count(value)}</strong>
    </button>`).join('');
    const categoryCounts = summary.dispatched_by_category;
    const categories = showCategories && categoryCounts ? `<dl class="order-categories" aria-label="派单分类">
      ${[['秩序类','秩序'],['环境类','保洁'],['绿化类','绿化']].map(([label,key]) =>
        `<div><dt>${label}</dt><dd>${count(categoryCounts[key])}</dd></div>`).join('')}
    </dl>` : '';
    const misjudgeRate = summary.ai_misjudge_rate ?? null;
    const rateNote = misjudgeRate != null
      ? `${count(misjudged)} 条已回传误判 / ${count(total)} 条已派工单`
      : (total ? '等待天问回传处理结果' : '暂无已派工单');
    return `<section class="panel order-quality" aria-labelledby="order-quality-title">
      <header class="order-quality-header">
        <h2 id="order-quality-title">工单质量</h2>
        <span>当前地块范围 · 累计</span>
      </header>
      <div class="order-quality-layout">
        <div class="order-progress">
          <div class="order-total"><span>已派工单</span><strong>${count(total)}<small>条</small></strong></div>
          <div class="order-stack" aria-hidden="true">${progress}</div>
          <div class="order-stages" aria-label="工单状态明细">${legend}</div>
          ${categories}
        </div>
        <dl class="order-rates">
          <div>
            <dt>AI 误判率</dt><dd><strong>${percent(misjudgeRate)}</strong>
            <div class="order-rate-track" aria-hidden="true"><span class="order-tone-misjudged" style="width:${share(misjudged)*100}%"></span></div>
            <small class="order-rate-note">${rateNote}</small></dd>
          </div>
          <div>
            <dt>已记录处理结果</dt><dd><strong>${count(recorded)}<small>条</small></strong>
            <div class="order-rate-track" aria-hidden="true"><span class="order-tone-done" style="width:${share(recorded)*100}%"></span></div>
            <small class="order-rate-note">占已派工单 ${percent(total ? share(recorded) : null)} · 含已完成及已确认误判</small></dd>
          </div>
        </dl>
      </div>
    </section>`;
  }
  function placeFilters() {
    const form=$('inventory-filters');
    const slot=$(view==='overview'?'twin-filters':'filter-home');
    if(form && slot && form.parentElement!==slot) slot.replaceChildren(form);
  }

  function renderTwinStats(s) {
    const root=$('twin-stats');
    if(!root) return;

    const count=n=>n==null?'—':formatCount.format(n);
    const pct=(a,b)=>b?(100*a/b).toFixed(2)+'%':'—';

    const orders=s.dispatched_orders||0, recorded=(s.completed_orders||0)+(s.ai_misjudged||0);
    const distribution=(title,ring,legend,total)=>`<article>
      <header>${title}<small>${count(total)} 台</small></header>
      <div class="ts-distribution"><div class="ts-ring" id="ts-${ring}"><b>${$(ring).querySelector('strong').textContent}</b></div>
      <div id="ts-${legend}"></div></div></article>`;
    root.innerHTML=`<article><header>工单质量<small>累计派单 <b>${count(orders)}</b></small></header>
      <div id="ts-orders"></div>
      <div class="ts-notes"><span>AI 误判率 <b>${s.ai_misjudge_rate==null?'—':(100*s.ai_misjudge_rate).toFixed(2)+'%'}</b></span>
      <span>已记录处理结果 <b>${count(recorded)}</b> · ${pct(recorded,orders)}</span></div>
    </article>
    ${distribution('设备状态分布','health-donut','status-legend',s.total)}
    ${distribution('终端状态分布','terminal-donut','terminal-legend',s.machines)}`;
    // Reuse the original chart labels and drilldowns without duplicating element IDs.
    function mirror(source,target){
      const copy=source.cloneNode(true);
      copy.removeAttribute('id');
      const actions=source.querySelectorAll('button');
      copy.querySelectorAll('button').forEach((button,i)=>{
        button.onclick=async event=>{
          event.stopPropagation();
          if(document.fullscreenElement && source.id==='runtime-tags') await document.exitFullscreen();
          actions[i].click();
        };
      });
      target.append(copy);
    }
    for(const ring of ['health-donut','terminal-donut']) $('ts-'+ring).style.background=$(ring).style.background;
    for(const legend of ['status-legend','terminal-legend']) mirror($(legend),$('ts-'+legend));
    const unlaunched=document.createElement('button');
    unlaunched.className='ts-unlaunched';
    unlaunched.disabled=$('unlaunched-link').disabled;
    unlaunched.textContent='未上线地块  '+$('unlaunched-count').textContent+'  ›';
    unlaunched.onclick=()=>$('unlaunched-link').click();
    $('ts-terminal-legend').append(unlaunched);
    for(const el of $('metrics').querySelectorAll('.order-stack,.order-stages,.order-categories')) mirror(el,$('ts-orders'));
    $('twin-tags').replaceChildren();
    mirror($('runtime-tags'),$('twin-tags'));
  }
  function render() {
    $('demo-banner').hidden=!data.demo && data.source!=='production_mysql_readonly';
    $('demo-banner').textContent=data.demo?'本地设计预览 · 以下均为合成演示数据，不连接生产系统。':'数据来源 · MySQL';
    if(view==='misjudge') renderMisjudge(data.misjudge_analysis);
    const s=data.summary;

    const count = value => value == null ? '—' : formatCount.format(value);
    const scope = [$('plot').selectedOptions[0]?.textContent, $('sub-plot').value && $('sub-plot').selectedOptions[0]?.textContent].filter(Boolean).join(' / ');
    $('analysis-scope').textContent = `${scope || '全部标准地块'} · 累计统计`;
    const equipment = [
      ['设备总数',count(s.total),`覆盖 ${count(s.sites)} 个标准地块`,''],
      ['在线',count(s.healthy),'已取图或已确认连接','highlight'],
      ['掉线',count(s.offline_total),'曾上线，当前未确认在线','alert'],
      ['未上线',count(s.never_online),'尚无成功连接或分析记录',''],
    ];
    $('metrics').innerHTML = view==='overview' || view==='misjudge'
      ? renderOrderQuality(s, view==='overview')
      : `<section class="metric-group"><h2>设备运行</h2><div class="metric-grid camera-status-grid">
          ${equipment.map(([title,value,note,tone])=>`<article class="metric ${tone}"><div class="metric-top">${e(title)}</div><strong>${e(value)}</strong><p>${e(note)}</p></article>`).join('')}
        </div></section>`;
    $('health-scope-summary').textContent = `共 ${count(s.total)} 台设备 · 覆盖 ${count(s.sites)} 个标准地块`;
    renderDistribution('health-donut', 'health-rate', 'status-legend', s.total,
      [['healthy','healthy'],['offline_total','offline'],['never_online','unlaunched']].map(([key,color]) => ({label:labels[key], count:s[key] ?? 0, color:colors[color], cameraStatus:key})));
    renderRuntimeFilters($('runtime-tags'), $('status-filter'), s.runtime_details, $('status-filter').value, value => {
      for (const id of ['brand','scene','search']) $(id).value = '';
      if (view === 'overview') {
        switchView('cameras',value);
        return;
      }
      $('status-filter').value = value;
      page = 1;
      load().then(() => $('inventory-panel').scrollIntoView({block:'start'}));
    });
    const offlineTerminals = s.machines_offline ?? s.machines-s.machines_online;
    renderDistribution('terminal-donut', 'terminal-rate', 'terminal-legend', s.machines, [
      {label:'在线', count:s.machines_online, color:colors.healthy, terminalStatus:overviewOnly?null:'online'},
      {label:'掉线', count:offlineTerminals, color:colors.offline, terminalStatus:overviewOnly?null:'offline'},
      {label:'未上线', count:s.machines_unlaunched??0, color:colors.unlaunched, terminalStatus:overviewOnly?null:'unlaunched'},
    ]);
    $('unlaunched-count').textContent = s.unlaunched_plots == null ? '—' : formatCount.format(s.unlaunched_plots) + ' 个';
    $('unlaunched-link').disabled = overviewOnly || !data.unlaunched_plots?.length;
    if(view==='overview') renderTwinStats(s);
    $('brands').innerHTML=data.brands.slice(0,5).map(b=>`<button class="bar-row text-button" data-brand="${e(b.name)}"><div class="bar-title"><span>${e(b.name)}</span><b>${b.count}</b></div><div class="bar-track"><div class="bar-fill" style="width:${s.total?b.count/s.total*100:0}%"></div></div></button>`).join('') || '<p class="muted">暂无设备</p>';
    $('focus-items').innerHTML=`<button class="focus-item" data-status="offline_total">掉线摄像头 <b>${s.offline_total} →</b></button><button class="focus-item" data-view="sites">掉线客户端 <b>${offlineTerminals} →</b></button><button class="focus-item" data-quality="1">资料待补全 <b>${s.incomplete} →</b></button>`;
    $('site-cards').innerHTML=data.sites.filter(s=>s.plot).map((s)=>`<button class="site-card" data-site="${data.sites.indexOf(s)}"><h3>${e(s.plot)}</h3><p>标准地块 · ${s.sub_plots?.length || 0} 个已登记子地块</p><div class="site-numbers"><span>设备 <b>${s.total}</b></span><span>在线 <b>${s.healthy}</b></span><span>掉线 <b>${s.offline_total}</b></span><span>未上线 <b>${s.never_online}</b></span></div><small>客户端在线 ${s.machines.filter(m=>m.online).length} / ${s.machines.length} · 待确认 ${s.unknown} · 缺资料 ${s.missing}</small></button>`).join('') || '<p class="muted">暂无符合条件的地块</p>';
    $('camera-rows').innerHTML=data.rows.map(r=>`<tr><td><button class="detail-link" data-detail="${e(r.id)}">${e(r.name || '未命名')}</button><small>${e(r.code || r.id)}</small></td><td>${e(r.plot || '未登记标准地块')}${r.sub_plot?'<small>子地块：'+e(r.sub_plot)+'</small>':''}</td><td>${e(r.brand)}<small>${e(r.ip || '未登记 IP')}</small></td><td>${badge(r)}</td><td>${e(r.scene)}<small>${e(r.tags?.join('、')??'')}</small></td><td><span class="${r.missing.length?'muted':''}">${r.fields_unreadable?'字段解密异常':r.missing.length?'缺 '+r.missing.map(k=>missingLabels[k]).join(' / '):'资料齐全'}</span></td><td><small>${e(r.heartbeat_at?time(r.heartbeat_at):'无')}</small></td><td><small>${e(r.last_dispatch_at?time(r.last_dispatch_at):'无')}</small></td><td>${e(r.ai_misjudged ?? 0)}</td><td>${e(latestInspection(r))}</td><td><button class="detail-link" data-detail="${e(r.id)}" aria-label="查看设备详情">→</button></td></tr>`).join('');
    $('total-badge').textContent=data.total; $('empty').hidden=!!data.total;
    $('pagination-info').textContent=`共 ${data.total} 台 · 本页 ${data.rows.length} 台`;
    $('page-number').textContent=`${page} / ${Math.max(1,Math.ceil(data.total/25))}`;
    $('prev').disabled=page<=1; $('next').disabled=page*25>=data.total;
    options('project',data.options.projects || [],'所有项目');
    options('plot',data.options.plots,'全部标准地块'); options('sub-plot',data.options.sub_plots,'全部子地块'); const oldBrand=$('brand').value,oldScene=$('scene').value,oldSceneLabel=$('scene').selectedOptions?.[0]?.textContent;
    options('brand',data.options.brands,'全部品牌');
    if(oldBrand&&!$('brand').value)$('brand').add(new Option(oldBrand,oldBrand,true,true));
    options('scene',data.options.scenes,'全部场景与标签');
    for(const [code,name] of Object.entries(data.options.tags||{}))$('scene').add(new Option('标签 · '+name,'tag:'+code));
    $('scene').value=oldScene;
    if($('scene').selectedIndex<0&&oldScene)$('scene').add(new Option(oldSceneLabel||oldScene,oldScene,true,true));
    $('sync-time').textContent=data.sync?`飞书最近同步成功 ${time(data.sync.last_ok)}${data.sync.errors?' · 连续同步失败 '+data.sync.errors+' 次':''}`:'暂无同步记录';
    if(data.sync?.errors) message('飞书同步近期失败，当前展示上次成功同步的数据，请检查中台同步任务。');
    if(view==='overview' && typeof Overview3D!=='undefined') {
      Overview3D.update(data, {canManage:!overviewOnly, selectedProject:$('project').value,selectedPlot:$('plot').value});
    }
  }
  function setSelectValue(id, val) {
    const sel = $(id);
    if (!val) { sel.value = ''; return; }
    if (sel.options && !Array.from(sel.options).some(o => o.value === val)) {
      const opt = document.createElement('option');
      opt.value = val;
      opt.textContent = val;
      sel.appendChild(opt);
    }
    sel.value = val;
  }
  function showModule(button, machine="") {
    if ($('system-menu').hidden && button.dataset.publicModule !== '1') return;
    const host = $('module-host');
    if (host.dataset.current === button.dataset.module) return;
    const frame = document.createElement('iframe');
    frame.title = button.childNodes?.[1]?.textContent?.trim() || button.textContent?.trim() || button.dataset.module;
    if (button.dataset.module === 'command-screen') {
      frame.allowFullscreen = true;
      frame.setAttribute('allow', 'fullscreen');
    }
    if (button.dataset.hubSection) {
      frame.src = './hub-maintenance.html?section=' + encodeURIComponent(button.dataset.hubSection);
    } else {
      frame.src = button.dataset.kind ? './config-maintenance.html?kind='+encodeURIComponent(button.dataset.kind) : './' + button.dataset.module + '.html';
    }
    if (machine) frame.src += '&machine=' + encodeURIComponent(machine);
    frame.addEventListener('load', () => {
      frame.contentDocument?.documentElement.classList.add('embedded-module');
    });
    host.replaceChildren(frame);
    host.dataset.current = button.dataset.module;
    host.classList.toggle('dark-module', button.dataset.module === 'command-screen');
    host.hidden = false;
    $('report-workspace').hidden = true;
    if (typeof Overview3D !== 'undefined') Overview3D.setVisible(false);
    document.querySelector('.top-meta .pill').hidden = true;
    const group = button.closest?.('details')?.querySelector('summary');
    const groupLabel = group?.childNodes?.[1]?.textContent?.trim();
    $('breadcrumb').textContent = groupLabel ? (groupLabel + ' / ' + frame.title) : frame.title;
    document.querySelectorAll('.sidebar .active').forEach(item => item.classList.remove('active'));
    button.classList.add('active');
  }
  function closeModule() {
    const host = $('module-host');
    if (host.dataset.current) {
      statsKey = null;
      statsPromise = null;
    }
    host.replaceChildren();
    delete host.dataset.current;
    host.classList.toggle('dark-module', false);
    host.hidden = true;
    $('report-workspace').hidden = false;
    document.querySelector('.top-meta .pill').hidden = false;
    document.querySelectorAll('[data-module].active').forEach(item => item.classList.remove('active'));
  }
  async function navigateFromCommandScreen({ plot = '', status = '', cameraId = '' } = {}) {
    closeModule();
    $('project').value = '';
    $('sub-plot').value = '';
    $('brand').value = '';
    $('scene').value = '';
    setSelectValue('plot', plot);
    $('search').value = cameraId || '';
    view = 'cameras';
    page = 1;
    $('status-filter').value = cameraId ? '' : (status || '');
    $('page-title').textContent = titles[view];
    $('breadcrumb').textContent = titles[view];
    document.querySelectorAll('[data-view]').forEach(b => b.classList.toggle('active', b.dataset.view === view));
    $('misjudge-panel').hidden = true;
    $('inventory-panel').hidden = false;
    $('overview-panels').hidden = true;
    $('overview-3d-panel').hidden = true;
    $('sites-panel').hidden = true;
    placeFilters();
    $('report-workspace').classList.toggle('overview-mode', false);
    if (typeof Overview3D !== 'undefined') Overview3D.setVisible(false);
    $('page-subtitle').textContent = '集中查询飞书同步的设备资料与客户端上报状态。';
    await load();
    if (cameraId && data?.rows?.some(r => r.id === cameraId)) showDetail(cameraId);
  }
  function switchView(next, runtimeStatus='') {
    if (overviewOnly && !['overview','cameras','sites','quality'].includes(next)) return;
    closeModule();
    view=next; page=1; $('status-filter').value=runtimeStatus; $('page-title').textContent=titles[view]; $('breadcrumb').textContent=titles[view];
    document.querySelectorAll('[data-view]').forEach(b=>b.classList.toggle('active',b.dataset.view===view));
    $('misjudge-panel').hidden=view!=='misjudge'; $('inventory-panel').hidden=view==='misjudge' || view==='overview'; $('overview-panels').hidden=view!=='overview'; $('overview-3d-panel').hidden=view!=='overview'; $('sites-panel').hidden=view!=='sites';
    placeFilters();
    $('report-workspace').classList.toggle('overview-mode', view==='overview');
    if (typeof Overview3D !== 'undefined') Overview3D.setVisible(view==='overview');
    $('page-subtitle').textContent=view==='misjudge'?'按标准地块和子地块查看高发点位、误判率及天问反馈。':view==='quality'?'标准地块、子地块、品牌、IP、账号、密码及摄像头链接均需齐全；请在「基础数据 → 摄像头点位维护」补全。':'集中查询飞书同步的设备资料与客户端上报状态。';
    load();
  }
  function clearSecret() { ++secretEpoch; clearTimeout(secretTimer); const n=$('secret-values'); if(n) n.textContent='凭据已隐藏'; }
  const previewPoints = new Set(['202609212817','202609212815','202611275631']);
  let stopPreview = () => {};

  function setupPreview(row) {
    const a15Pilot = row.plot === '伊顿庄园A15' && row.sub_plot === '伊顿庄园A15' && previewPoints.has(String(row.code));
    if (!row.has_stream || !row.id) return;
    const pointKey = a15Pilot ? row.code : row.id;

    const section = document.createElement('section');
    section.className = 'detail-section';
    section.innerHTML = '<button class="secondary" type="button">实时预览</button><p aria-live="polite"></p><video controls muted playsinline hidden style="width:100%"></video>';
    $('detail-body').prepend(section);
    const [button, status, video] = section.children;
    let controller;
    stopPreview = () => controller?.abort();
    const endpoint = '/api/manage/preview/' + encodeURIComponent(pointKey);
    button.onclick = async () => {
      if (controller) { controller.abort(); return; }
      if (!window.MediaSource) { status.textContent = '此浏览器不支持实时预览'; return; }
      controller = new AbortController();
      const {signal} = controller;
      const source = new MediaSource();
      const objectUrl = URL.createObjectURL(source);
      const opened = new Promise(resolve => source.addEventListener('sourceopen', resolve, {once:true}));
      const pause = () => new Promise(resolve => setTimeout(resolve, 1000));
      const append = async (buffer, bytes) => {
        signal.throwIfAborted();
        await new Promise((resolve, reject) => {
          function cleanup() {
            buffer.removeEventListener('updateend', done);
            buffer.removeEventListener('error', fail);
            signal.removeEventListener('abort', fail);
          }
          function done() { cleanup(); resolve(); }
          function fail() { cleanup(); reject(new Error('视频分片无法播放')); }
          buffer.addEventListener('updateend', done);
          buffer.addEventListener('error', fail);
          signal.addEventListener('abort', fail);
          try { buffer.appendBuffer(bytes); } catch (_) { fail(); }
        });
      };
      const read = async (id, part) => {
        const response = await fetch(endpoint + '/' + id + '/' + part, {signal, cache:'no-store'});
        if (!response.ok) throw new Error('媒体分片未就绪，请重新打开预览');
        return response.arrayBuffer();
      };
      let buffer, sessionId, lastPart = -1, stalledSince = Date.now();
      button.textContent = '停止预览';
      status.textContent = '正在等待现场取流…';
      video.src = objectUrl;
      try {
        while (!signal.aborted) {
          const session = await api(endpoint, {method:'POST', headers:{'X-Admin-Intent':'preview'}, signal});
          if (session.error) throw new Error(session.error);
          if (sessionId && sessionId !== session.id) throw new Error('预览会话已结束，请重新打开');
          sessionId = session.id;
          if (session.ready && session.parts.length && !buffer) {
            const init = await read(sessionId, 'init');
            const bytes = new Uint8Array(init);
            const offset = bytes.findIndex((v,i) => v===97 && bytes[i+1]===118 && bytes[i+2]===99 && bytes[i+3]===67);
            if (offset < 0 || offset + 7 >= bytes.length) throw new Error('此点位预览需要 H.264 视频');
            const codec = Array.from(bytes.slice(offset+5,offset+8), v=>v.toString(16).padStart(2,'0')).join('');
            await opened;
            signal.throwIfAborted();
            buffer = source.addSourceBuffer('video/mp4; codecs="avc1.' + codec + '"');
            if (session.transcoded) buffer.mode = "sequence";
            await append(buffer, init);
          }
          for (const part of session.parts.filter(n => Number(n) > lastPart)) {
            await append(buffer, await read(sessionId, part));
            lastPart = Number(part);
            stalledSince = Date.now();
          }
          if (buffer?.buffered.length) {
            video.hidden = false;
            const end = buffer.buffered.end(buffer.buffered.length-1);
            const start = buffer.buffered.start(buffer.buffered.length-1);
            if (video.currentTime < start || end - video.currentTime > 8)
              video.currentTime = Math.max(start, end - 2);
            if (video.currentTime > 15) {
              buffer.remove(0, video.currentTime - 12);
              await new Promise(resolve => buffer.addEventListener('updateend', resolve, {once:true}));
            }
            if (status.textContent) video.play().catch(()=>{});
            status.textContent = '';
          }
          if (Date.now() - stalledSince > 20000) throw new Error('等待现场视频超时');
          await pause();
        }
      } catch (error) {
        if (!signal.aborted) status.textContent = error.message;
      } finally {
        if (signal.aborted) status.textContent = '';
        controller = null;
        video.removeAttribute('src');
        video.load();
        video.hidden = true;
        URL.revokeObjectURL(objectUrl);
        button.textContent = '实时预览';
      }
    };
  }

  function closeDetail() { stopPreview(); detailId=null; clearSecret(); $('detail').close(); $('detail-body').replaceChildren(); }
  function renderInspectionProfile(row) {
    const section = document.createElement('section');
    section.className = 'inspection-profile';
    const metric=(name,value,sub)=>`<div><span>${name}</span><b>${e(value)}</b><small>${e(sub)}</small></div>`;
    section.innerHTML = `<div class="profile-title"><strong>${e(row.scene || '场景待配置')} · 巡检画像</strong>${badge(row)}</div>
      <p>${e(row.plot)} · ${e(row.sub_plot)}　/　${e(row.brand)}　${e(row.ip)}　/　规则 ${e(row.tags?.join('、') || (row.rule_codes?'未绑定':row.rule_code || '待配置'))}</p>
      <div class="profile-steps">
      ${metric("最近巡检",runtimeErrors[row.runtime_error] || row.analysis_status || row.status_label,time(row.runtime_at))}
      ${metric("最近分析成功",row.last_ai_at?time(row.last_ai_at):"暂无记录",row.has_stream?"已登记取流地址":"未登记取流地址")}
      ${metric("累计派单",row.sent_count??'—',`处理中 ${row.pending_count??'—'} · 已完成 ${row.done_count??'—'}`)}
      ${metric("累计 AI 误判",row.ai_misjudged??'—',row.sent_count?`占派单 ${(100*row.ai_misjudged/row.sent_count).toFixed(1)}%`:'暂无派单记录')}
      </div><div class="profile-rounds"></div>`;
    $('detail-body').prepend(section);
    if (overviewOnly) return;
    const rounds = section.querySelector('.profile-rounds');
    api('/api/manage/cameras/'+encodeURIComponent(row.id)+'/rounds').then(({rows}) => {
      if (!rows.length) { rounds.textContent='暂无中台巡检记录'; return; }
      const count = (...types) => rows.filter(r=>types.includes(r.outcome)).length;
      const completed = rows.filter(r=>['正常','违规','无法判断','无相关图像'].includes(r.outcome));
      const mean = completed.length ? (completed.reduce((s,r)=>s+r.capture_ms+r.analysis_ms,0)/completed.length/1000).toFixed(1)+' 秒' : '—';
      const samples=rows.slice().reverse();
      const peak=Math.max(1,...rows.map(x=>x.capture_ms+x.analysis_ms));
      const tint=x=>({'画面未变':'#52cfff','正常':'#61dfbd','违规':'#ff8576','截图失败':'#f5b554','分析失败':'#f5b554'}[x]||'#9cb4d4');
      rounds.innerHTML=`<div class="lens-head"><h3>最近 ${rows.length} 轮 · 取图与分析</h3><span>模型返回 ${completed.length}/${rows.length}　返回轮次平均 ${mean}</span></div>
        <div class="lens-key">正常 ${count('正常')}　未变跳过 ${count('画面未变')}　违规 ${count('违规')}　未判定 ${count('无法判断','无相关图像')}　离线 ${count('离线')}　连接待确认 ${count('连接待确认')}　路径错误 ${count('取流路径不存在')}　在线截图失败 ${count('截图失败')}　分析失败 ${count('分析失败')}</div>
        <div class="lens-bars">${samples.map(r=>{
          const ms=r.capture_ms+r.analysis_ms;
          return `<button type="button" aria-label="${e(time(r.at)+' '+r.outcome)}" title="${e(time(r.at)+' '+r.outcome)}" style="--tone:${tint(r.outcome)};--rise:${Math.max(4,ms*82/peak)}px">
            <b>${(ms/1000).toFixed(1)}s</b><i></i><small>${e(time(r.at).slice(-8,-3))}</small></button>`;
        }).join('')}</div><small>柱高为本轮取图与分析耗时 · 从左到右按时间排列 · 点击查看日志</small>
        <div class="lens-log" aria-live="polite"></div>
        <details><summary>全部 ${rows.length} 轮日志</summary></details>`;
      const log=r=>`<article><b>${e(r.outcome)}</b><time>${e(time(r.at))}</time><p>${e(runtimeErrors[r.reason] || r.reason || '无补充说明')}</p>
        ${r.cause?`<p><b>${e(r.cause)}</b> · ${e(r.suggestion)}</p>`:''}
        <small>取图 ${e(r.capture_ms)} ms　·　${r.outcome==='画面未变'?'跳过 AI 分析':['截图失败','离线','连接待确认','取流路径不存在'].includes(r.outcome)?'未进入分析':'分析 '+e(r.analysis_ms)+' ms'}</small>
        ${r.has_image?`<button class="round-open" data-round="${rows.indexOf(r)}">${r.baseline?'查看对比截图':'查看本轮图片'}${r.marked?' · 含标注':''}</button>`:'<small> · 本轮无留图</small>'}</article>`;
      rounds.addEventListener('click',ev=>{
        const trigger=ev.target.closest('[data-round]');
        if(!trigger)return;
        const dialog=document.createElement('dialog');
        dialog.className='round-view';
        dialog.innerHTML='<header><strong></strong><button data-close>关闭</button></header><div class="round-frames"></div><p></p><footer><button data-prev>上一轮</button><button data-mark></button><button data-next>下一轮</button></footer>';
        section.append(dialog);
        const find=s=>dialog.querySelector(s);
        let index=Number(trigger.dataset.round);
        const show=(i,mark=true)=>{
          const r=rows[i];index=i;
          find('strong').textContent=time(r.at)+' · '+r.outcome+' · '+(rows.length-i)+' / '+rows.length;
          find('p').textContent=(r.has_image?'':'本轮无留图 · ')+(runtimeErrors[r.reason]||r.reason||'无补充说明');
          find('[data-prev]').disabled=i===rows.length-1;
          find('[data-next]').disabled=i===0;
          find('[data-mark]').hidden=!r.marked;
          find('[data-mark]').textContent=mark?'隐藏标注':'显示标注';
          find('[data-mark]').onclick=()=>show(i,!mark);
          const frames=find('.round-frames'), base=r.baseline;
          frames.replaceChildren();
          dialog.classList.toggle('compare',!!base);
          const frame=(item,label,marked)=>{
            const fig=document.createElement('figure'),cap=document.createElement('figcaption');
            const img=new Image();
            cap.textContent=label+' · '+time(item.at);
            img.alt=label;
            img.onerror=()=>{img.alt='图片已轮转或读取失败，请刷新画像';};
            fig.append(cap,img);frames.append(fig);
            img.src='/api/manage/cameras/'+encodeURIComponent(row.id)+'/rounds/'+item.seq+'/image?at='+item.at+'&marked='+Number(marked);
          };
          if(base)frame(base,base.exact?'上一轮 · 比对基准':'上一轮正常截图 · 仅供参考',false);
          if(r.has_image)frame(r,r.outcome==='画面未变'?'本轮截图 · 已跳过':'本轮截图',mark);
          if(r.outcome==='画面未变'){
            find('p').textContent+=base?(base.exact?' · 两图为实际比对轮次的预览图':' · 缺少基准编号，无法确认实际比对图'):' · 仅保留最新一组跳过对比图';
          }
        };
        find('[data-prev]').onclick=()=>show(index+1);
        find('[data-next]').onclick=()=>show(index-1);
        find('[data-close]').onclick=()=>dialog.close();
        dialog.onclose=()=>dialog.remove();
        show(index);dialog.showModal();
      });
      const buttons=rounds.querySelectorAll("button");
      buttons.forEach((button,i)=>button.onclick=()=>{
        buttons.forEach(b=>b.setAttribute("aria-pressed",String(button===b)));
        rounds.querySelector(".lens-log").innerHTML=log(samples[i]);
      });
      buttons[buttons.length-1].click();
      rounds.querySelector("details").insertAdjacentHTML("beforeend",rows.map(log).join(""));
    }).catch(()=>{ rounds.textContent='中台巡检记录暂时无法读取'; });
  }

  function showDetail(id, r=data.rows.find(r=>r.id===id)) {
    if(!r) return;
    stopPreview(); clearSecret(); detailId=id; $('detail-title').textContent=r.name || '未命名摄像头';
    const fields=[['所属地块',(r.plot || '未登记标准地块')+(r.sub_plot?' / '+r.sub_plot:'')],['编号',r.code || r.id],['品牌',r.brand],['IP 地址',r.ip],['端口',r.port],['通道',r.channel],['场景',r.scene],['巡检标签',r.tags?.join('、')||'未绑定'],['飞书配置状态',r.configured_status],['最近摄像头心跳时间',r.heartbeat_at?time(r.heartbeat_at):'无'],['最近正常心跳时间',r.last_ok?time(r.last_ok):'无'],['最近报错心跳时间',r.last_fail?time(r.last_fail):'无'],['最近巡检上报',r.runtime_at?time(r.runtime_at):'无'],['最近 AI 分析成功',r.last_ai_at?time(r.last_ai_at):'无'],['最近一次派单时间',r.last_dispatch_at?time(r.last_dispatch_at):'无'],['AI 误判工单数',String(r.ai_misjudged ?? 0)],['最近巡检结果',latestInspection(r)],['运行错误类别',runtimeErrors[r.runtime_error] || (r.runtime_at?'无':'待上报')],['点位配置状态',r.validity],['资料同步',time(r.synced_at)],['缺失字段',r.missing.map(k=>missingLabels[k]).join('、') || '无']];
    $('detail-body').innerHTML=`<div class="detail-body"><div class="detail-notice">${badge(r)}<p>已上线地块优先展示最近巡检结果。客户端心跳超时单独标记，模型分析结果与取流状态分别展示。派单时间取该摄像头已确认建单成功的工单发送时间；未成功或结果未确认的推送不计入。无记录显示无。最近巡检结果取客户端上报时间和结果。</p></div><section class="detail-section"><h3>连接与资产信息</h3><dl class="detail-grid">${fields.map(([k,v])=>`<div><dt>${e(k)}</dt><dd>${e(v || '未登记')}</dd></div>`).join('')}</dl></section><section class="detail-section"><h3>登录凭据</h3><p>仅管理员按需查看，30 秒后自动隐藏；不写入浏览器存储或导出文件。</p><button id="reveal" class="secondary">查看账号与密码</button><button id="hide-secret" class="text-button">隐藏</button><div id="secret-values" aria-live="polite"></div></section><section class="detail-section"><h3>所在客户端</h3>${r.machines.map(m=>`<p>${e(m.id)} · ${m.online?'心跳在线':m.heartbeat?'心跳离线':'尚未上报心跳'} · ${e(m.version || '版本未知')}<br><small>最近心跳 ${e(time(m.heartbeat))}</small></p>`).join('') || '<p>尚无已启用的关联客户端</p>'}</section><p class="muted">点位配置可在「基础数据 → 摄像头点位维护」查看和维护。</p></div>`;
    $('reveal').closest('section').hidden=overviewOnly;
    $('detail-body').querySelector('.detail-notice').remove();
    renderInspectionProfile(r);
    if (!overviewOnly) setupPreview(r);
    $('detail').showModal();
    $('hide-secret').onclick=clearSecret;
    $('reveal').onclick=async()=>{
      clearSecret(); const target=id, epoch=secretEpoch; $('reveal').disabled=true;
      try {
        const c=await api('/api/manage/cameras/'+encodeURIComponent(id)+'/credentials',{method:'POST',headers:{'X-Admin-Intent':'reveal'}});
        if(detailId!==target || epoch!==secretEpoch || document.hidden) return;
        $('secret-values').textContent=`账号：${c.username || '未登记'}　密码：${c.password || '未登记'}`;
        secretTimer=setTimeout(clearSecret,30000);
      } catch(err) { if(detailId===target) $('secret-values').textContent=err.message; }
      finally { if(detailId===target) $('reveal').disabled=false; }
    };
  }
  function reset() { for(const id of ['search','project','plot','sub-plot','brand','scene','status-filter']) $(id).value=''; page=1; load(); }
  function selectAdminLogin(isAdmin) {
    $('admin-sign-in').hidden=!isAdmin;
    $('point-sign-in').hidden=isAdmin;
    $('auth-switch').textContent=isAdmin?'返回飞书登录':'管理端登录';
    $('login-error').textContent='';
  }
  $('auth-switch').onclick=()=>selectAdminLogin($('admin-sign-in').hidden);
  if(new URLSearchParams(location.search).get('login')==='admin') selectAdminLogin(true);
  function showAuth(error='') { statsRequest?.abort();detailRequest?.abort();$('loading').hidden=true;statsKey=null; statsPromise=null; closeModule(); if (typeof Overview3D !== 'undefined') Overview3D.setVisible(false); view='overview'; ++sequence; closeDetail(); $('terminal-dialog').close(); $('plot-status-dialog').close(); $('unlaunched-dialog').close(); data=null; $('shell').hidden=true; $('startup').hidden=true; $('auth').hidden=false; $('login-error').textContent=error; }
  function showWorkspace(user) {
    if(!user.can_manage && !user.can_overview) return showAuth();
    overviewOnly=!!user.can_overview;
    const execution = $('execution-open');
    if (execution) {
      execution.hidden = overviewOnly;
      execution.onclick = async () => {
        try {
          const monitor = await import('./execution.mjs');
          monitor.openMonitor(api, e);
        } catch { toast('执行监控加载失败，请刷新页面'); }
      };
    }
    $('system-menu').hidden=!user.can_manage;
    $('maintenance-menu').hidden=!user.can_manage;
    $('hub-menu').hidden=!user.can_manage;
    $('shell').classList.toggle('overview-only',overviewOnly);
    $('change-password').hidden=!user.can_change_password;
    $('username').textContent=user.display_name || user.username;
    $('auth').hidden=true;
    $('startup').hidden=true;
    $('shell').hidden=false;
    const initParams = new URLSearchParams(location.search);
    const initView = initParams.get('view');
    if (initView === 'cameras' && (initParams.get('plot') || initParams.get('status') || initParams.get('camera'))) {
      navigateFromCommandScreen({
        plot: initParams.get('plot') || '',
        status: initParams.get('status') || '',
        cameraId: initParams.get('camera') || '',
      });
    } else if (initView === 'command-screen') {
      const btn = document.querySelector('[data-module="command-screen"]');
      if (btn && btn.dataset?.module) showModule(btn);
      else switchView('overview');
    } else {
      switchView('overview');
    }
  }
  async function start() {
    $('startup-status').textContent='正在验证登录状态…';
    $('startup-retry').hidden=true;
    $('startup').hidden=false;
    $('auth').hidden=true;
    try {
      showWorkspace(await sessionApi('/api/manage/me'));
    } catch(err) {
      if(err.status===401 || err.status===403) return showAuth(err.status===403?err.message:'');
      $('startup-status').textContent=err.message;
      $('startup-retry').hidden=false;
    }
  }
  $('startup-retry').onclick=start;
  document.addEventListener('click',ev=>{
    const b=ev.target.closest('button'); if(!b) return;
    if(b.dataset.module) showModule(b);
    if(b.dataset.view) switchView(b.dataset.view);
    if(b.dataset.status) {
      if (view === 'overview') navigateFromCommandScreen({ plot: $('plot').value, status: b.dataset.status });
      else { $('status-filter').value=b.dataset.status; page=1; load(); }
    }
    if(b.dataset.brand) {
      $('brand').value=b.dataset.brand;
      if (view === 'overview') {
        const brandVal = b.dataset.brand;
        switchView('cameras');
        $('brand').value = brandVal;
        page = 1;
        load();
      } else { page=1; load(); }
    }
    if(b.dataset.quality) switchView('quality');
    if(b.dataset.site!==undefined) { const s=data.sites[Number(b.dataset.site)]; $('plot').value=s.plot; $('sub-plot').value=''; switchView('cameras'); }
    if(b.dataset.detail) showDetail(b.dataset.detail);
  });
  if (typeof window !== 'undefined' && window.addEventListener) {
    window.addEventListener('message', event => {
      if (location.origin && event.origin !== location.origin) return;
      const msg = event.data;
      if (msg?.type === 'terminal:locate' && event.source === $('module-host').querySelector('iframe')?.contentWindow &&
          ['hub-machines','config-releases'].includes(msg.module) && typeof msg.machine === 'string') {
        const target = document.querySelector('button[data-module="'+msg.module+'"]');
        if (target) showModule(target, msg.machine);
        return;
      }
      if (msg && msg.type === 'command-screen:navigate' && msg.view === 'cameras') {
        navigateFromCommandScreen({
          plot: typeof msg.plot === 'string' ? msg.plot : '',
          status: typeof msg.status === 'string' ? msg.status : '',
          cameraId: typeof msg.cameraId === 'string' ? msg.cameraId : '',
        });
      }
    });
  }
  for(const id of ['project','plot','sub-plot','brand','scene','status-filter']) $(id).onchange=()=>{ if(id==='project') $('plot').value=''; if(id==='plot' || id==='project') $('sub-plot').value=''; page=1; load(); };
  $('search').maxLength=200; $('search').oninput=()=>{clearTimeout(searchTimer);searchTimer=setTimeout(()=>{page=1;load();},300);};
  $('misjudge-panel').addEventListener('click', event => {
    const plot = event.target.closest('[data-analysis-plot]')?.dataset.analysisPlot;
    const point = event.target.closest('[data-analysis-point]')?.dataset.analysisPoint;
    if(plot && Array.from($('plot').options).some(option => option.value===plot)) {
      if ($('plot').value !== plot) $('sub-plot').value='';
      $('plot').value=plot;
      load();
    }
    if(point) {
      $('search').value=point;
      $('brand').value='';
      $('scene').value='';
      switchView('cameras');
    }
  });
  const plotStatusDialog = $('plot-status-dialog');
  $('close-plot-status').onclick = () => plotStatusDialog.close();
  plotStatusDialog.addEventListener('close', () => $('plot-status-rows').replaceChildren());
  function showPlotStatus(source, status, label, item, unit) {
    const sites = (source || []).filter(site=>site[status]>0)
      .sort((a,b)=>b[status]-a[status] || (a.plot || '').localeCompare(b.plot || '', 'zh-CN'));
    $('plot-status-title').textContent = `${label}${item} · ${formatCount.format(data.summary[status] ?? 0)} ${unit}`;
    $('plot-status-scope').textContent = $('analysis-scope').textContent.replace(' · 累计统计', '');
    $('plot-status-count').textContent = `${item}数量（${unit}）`;
    $('plot-status-rows').innerHTML = sites.map(site =>
      `<tr><td>${e(site.plot || '未登记标准地块')}</td><td>${formatCount.format(site[status])}</td></tr>`
    ).join('') || `<tr><td colspan="2">当前范围内暂无该状态的${item}</td></tr>`;
    plotStatusDialog.showModal();
  }
  $('status-legend').addEventListener('click', event => {
    const status = event.target.closest('[data-camera-status]')?.dataset.cameraStatus;
    if (status && data) showPlotStatus(data.sites, status, labels[status], '摄像头', '台');
  });
  $('metrics').addEventListener('click', event => {
    const status = event.target.closest('[data-order-status]')?.dataset.orderStatus;
    if (status && data) showPlotStatus(data.order_sites, status, orderLabels[status], '工单', '条');
  });

  const terminalDialog = $('terminal-dialog');
  $('close-terminals').onclick = () => terminalDialog.close();
  terminalDialog.addEventListener('close', () => $('terminal-rows').replaceChildren());
  $('close-unlaunched').onclick = () => $('unlaunched-dialog').close();
  $('unlaunched-link').onclick = () => {
    $('unlaunched-scope').textContent = $('analysis-scope').textContent.replace(' · 累计统计', '');
    $('unlaunched-rows').innerHTML = data.unlaunched_plots.map(plot=>'<li>'+e(plot)+'</li>').join('');
    $('unlaunched-dialog').showModal();
  };
  $('terminal-legend').addEventListener('click', event => {
    const button = event.target.closest('[data-terminal-status]');
    if (!button) return;
    const kind = button.dataset.terminalStatus;
    const terminals = (data.terminals || []).filter(t => (t.online?'online':t.heartbeat?'offline':'unlaunched')===kind);
    $('terminal-title').textContent = `${({online:'在线',offline:'掉线',unlaunched:'未上线'})[kind]}终端 · ${formatCount.format(terminals.length)} 台`;
    $('terminal-scope').textContent = $('analysis-scope').textContent.replace(' · 累计统计', '');
    $('terminal-rows').innerHTML = terminals.map(terminal =>
      `<tr><td>${e(terminal.id)}</td><td>${e(terminal.plot || '未登记')}</td><td>${e(terminal.sub_plot || '未登记')}</td><td>${e(terminal.version || '未知')}</td><td>${terminal.heartbeat?e(time(terminal.heartbeat)):'从未上报'}</td></tr>`
    ).join('') || '<tr><td colspan="5">当前地块范围内没有符合条件的终端</td></tr>';
    terminalDialog.showModal();
  });
  $('reset').onclick=reset; $('empty-reset').onclick=reset; $('refresh').onclick=()=>{statsPromise=null;load();};
  $('prev').onclick=()=>{page--;load();}; $('next').onclick=()=>{page++;load();};
  $('close-detail').onclick=closeDetail; $('detail').addEventListener('cancel',ev=>{ev.preventDefault();closeDetail();});
  document.addEventListener('visibilitychange',()=>{if(document.hidden) clearSecret();});
  const passwordDialog = $('password-dialog');
  const passwordForm = $('password-form');
  $('change-password').onclick = () => passwordDialog.showModal();
  $('password-cancel').onclick = () => passwordDialog.close();
  passwordDialog.addEventListener('close', () => {
    passwordForm.reset();
    $('password-error').textContent = '';
  });
  passwordForm.onsubmit = async event => {
    event.preventDefault();
    const {current_password, new_password, confirm_password} = Object.fromEntries(new FormData(passwordForm));
    const error = $('password-error');
    error.textContent = '';
    if (new_password !== confirm_password) {
      error.textContent = '两次输入的新密码不一致';
      return;
    }
    const submit = passwordForm.querySelector('[type="submit"]');
    submit.disabled = true;
    try {
      await api('/api/manage/password', {method:'POST', headers:{'Content-Type':'application/json','X-Admin-Intent':'change-password'}, body:JSON.stringify({current_password,new_password})});
      passwordDialog.close();
      showAuth('密码已更新，请使用新密码登录');
    } catch (err) {
      error.textContent = err.message;
    } finally {
      submit.disabled = false;
    }
  };
  $('logout').onclick=async()=>{try {await api('/api/manage/logout',{method:'POST'});showAuth();}catch(err){toast(err.message);}};
  $('login-form').onsubmit=async ev=>{
    ev.preventDefault();
    const form=ev.currentTarget;
    const button=form.querySelector('button');
    button.disabled=true;
    $('login-label').textContent='正在登录…';
    $('login-error').textContent='';
    try {
      const user=await sessionApi('/api/manage/login',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify(Object.fromEntries(new FormData(form)))});
      form.reset();
      if(user.can_manage) showWorkspace(user);
      else await start();
    } catch(err) {
      $('login-error').textContent=err.message;
    } finally {
      button.disabled=false;
      $('login-label').textContent='登录';
    }
  };
  $('export').onclick=async()=>{
    const query=params(100,1), current=sequence; $('export').disabled=true;
    try {
      let rows=[], result;
      do { result=await api('/api/manage/cameras?'+query); if(sequence!==current) throw new Error('筛选已变化，请重新导出'); if(result.total>10000) throw new Error('单次最多导出 10000 台，请按地块缩小范围'); rows.push(...result.rows); query.set('page',Number(query.get('page'))+1); } while(rows.length<result.total && result.rows.length);
      const keys=['name','code','plot','sub_plot','brand','ip','port','channel','connection_label','scene','heartbeat_at','last_dispatch_at','ai_misjudged'];
      const csv='\ufeff'+[['名称','编号','标准地块','子地块','品牌','IP','端口','通道','状态','场景','最近摄像头心跳时间','最近一次派单时间','AI 误判工单数','最近巡检结果','巡检标签','规则编码'],...rows.map(r=>[...keys.map(k=>r[k]),latestInspection(r),r.tags?.join('、')||'',r.rule_codes?.join('、')||''])].map(row=>row.map(csvCell).join(',')).join('\r\n');
      const url=URL.createObjectURL(new Blob([csv],{type:'text/csv;charset=utf-8'})); const a=document.createElement('a'); a.href=url;a.download='摄像头台账.csv';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);toast(`已导出 ${rows.length} 台设备，不含账号密码`);
    } catch(err) {toast(err.message);} finally {$('export').disabled=false;}
  };
  $('today').textContent=new Date().toLocaleDateString('zh-CN',{timeZone:'Asia/Shanghai'});
  $('feishu-login').onclick=event=>{if($('feishu-login').getAttribute('aria-disabled')==='true') event.preventDefault();};
  api('/api/auth/options').then(o=>{
    $('feishu-login').setAttribute('aria-disabled', String(!o.point_feishu));
    $('feishu-unavailable').hidden=!!o.point_feishu;
  }).catch(()=>$('feishu-unavailable').hidden=false);
  if (typeof Overview3D !== 'undefined') {
    Overview3D.init({ onProject: name=>{
      const project=$('project');
      project.value=name;
      if(project.value===name) project.dispatchEvent(new Event('change',{bubbles:true}));
    }, onScope: name=>{
      const plot=$('plot');
      if(plot.value===name || (name && !Array.from(plot.options).some(o=>o.value===name))) return false;
      plot.value=name;
      plot.dispatchEvent(new Event('change',{bubbles:true}));
      return true;
    }, onMetric: key=>{
      if(key.startsWith('tag:')){
        $('brand').value='';$('search').value='';
        $('scene').value=key;
        if($('scene').value===key)switchView('cameras');
      }else if(key==='terminals'){
        const link=$('terminal-legend').querySelector('[data-terminal-status="online"]');
        if(link)link.click();else $('terminal-legend').scrollIntoView({block:'center'});
      }else if(key==='total'){
        $('brand').value='';$('scene').value='';$('search').value='';switchView('cameras');
      }else $('status-legend').querySelector('[data-camera-status="'+key+'"]')?.click();
    }, onInspect: row=>showDetail(row.id,row), onNavigateToCameras: navigateFromCommandScreen });
  }
  start();
})();
