const keys = ['total','attempted','covered','ok','capture','analysis','error','skipped','missed','late','busy','limits','expected','actual','punctual','below'];
const rate = (n,d) => d ? (100*n/d).toFixed(1)+'%' : '—';
const count = n => Number(n||0).toLocaleString('zh-CN');
const clock = t => new Date(t*1000).toLocaleTimeString('zh-CN',{hour12:false,timeZone:'Asia/Shanghai'});
export function totals(rows) {
  const s = Object.fromEntries(keys.map(k=>[k,rows.reduce((n,r)=>n+(r[k]||0),0)]));
  s.finished = s.ok+s.capture+s.analysis+s.error;
  s.compliance = rate(s.punctual,s.expected);
  s.ai = rate(s.ok,s.ok+s.analysis);
  s.coverage = rate(s.covered,s.total);
  return s;
}

export function failureCounts(rows) {
  const counts=new Map();
  for(const row of rows) {
    for(const [name,n] of Object.entries(row.causes||{})) counts.set(name,(counts.get(name)||0)+n);
  }
  return [...counts].sort((a,b)=>b[1]-a[1]);
}

export function openMonitor(api, escape) {
  if (document.getElementById('execution-dialog')) return;
  const dlg=document.createElement('dialog');
  dlg.id='execution-dialog';
  dlg.setAttribute('aria-label','巡检执行监控');
  dlg.innerHTML=`<header><strong>巡检执行监控</strong><button id="ex-back" hidden>返回地块</button>
    <button id="ex-refresh">刷新</button><button id="ex-close">关闭</button></header>
    <div id="ex-body" aria-live="polite"></div>`;
  document.body.append(dlg);
  const el=id=>dlg.querySelector('#ex-'+id);
  const body=el('body');
  let controller, owner=null, overview, cause="", selectedPlot="";
  dlg.onclose=()=>{controller?.abort(); dlg.remove()};
  el('close').onclick=()=>dlg.close();
  el('refresh').onclick=()=>load(owner);
  el('back').onclick=()=>{controller?.abort();owner=null;render(overview)};
  dlg.showModal();
  async function load(id) {
    controller?.abort();
    controller=new AbortController();
    const {signal}=controller;
    owner=id;
    el('back').hidden=id===null;
    body.textContent='正在读取中台调度快照…';
    try {
      const data=await api('/api/manage/inspection-execution'+(id===null?'':'?owner='+encodeURIComponent(id)),{signal});
      if(signal.aborted)return;
      if(id===null)overview=data;
      render(data);
    } catch(err) {
      if(!signal.aborted)body.textContent=err.message;
    }
  }
  function render(data) {
    const detail=owner!==null, site=data.sites[0];
    if(!detail && !data.sites.some(r=>r.plot===selectedPlot)) selectedPlot="";
    const scope=detail||!selectedPlot?data.sites:data.sites.filter(r=>r.plot===selectedPlot);
    const s=totals(scope);
    el('back').hidden=!detail;
    if(detail&&!site){body.textContent="该地块已退出调度或不在可见范围";return}
    const throttle=r=>r.maximum ?
      `<small>并发上限 ${count(r.maximum)} · 限流 ${count(r.limits)} 次 · 过期 ${count(r.expired)}</small>` : '';
    const duration=ms=>Number.isFinite(ms)?(ms/1000).toFixed(2)+' 秒':'—';
    const delays=detail&&site.timing?Object.entries({dispatch:'调度等待',capture:'取图排队',frame:'取图全程',model:'送模等待',response:'模型请求',write:'结果排队',total:'计划至结束'})
      .map(([key,name])=>`<div>${name}<b>${duration(site.timing[key])}</b></div>`).join(''):'';
    const label=r=>[r.plot,r.sub!==r.plot?r.sub:''].filter(Boolean).join(' / ');
    const rows=detail?(site?.points||[]):scope;
    const causes=failureCounts(rows);
    if(!causes.some(([key])=>key===cause))cause="";
    const failureLabel=r=>{
      if(!r.capture)return "—";
      if(detail && r.cause)return escape(r.cause)+' · '+clock(r.last_failure);
      if(detail && r.capture && r.causes && (r.ok||r.analysis))return '后续取图成功';
      const top=failureCounts([r])[0];
      return top?escape(top[0])+' · '+count(top[1])+' 次':'—';
    };
    const items=rows.map(r=>({...r,title:detail?[r.name,r.code||r.id].filter(Boolean).join(' · '):label(r),
      below:detail?Number(r.expected>r.punctual):r.below,
      gap:detail?Number(!r.ok && !!(r.capture||r.analysis||r.error)):r.attempted-r.covered,
      lag:detail?Number(r.delay>30):r.late}));
    items.sort((a,b)=>Number(a.valid!==false)-Number(b.valid!==false)||b.below-a.below||b.gap-a.gap||b.lag-a.lag);
    const cards=[['按期达标率',s.compliance],['已截止应巡',s.expected],['实际执行',s.actual],['按期明确判断',s.punctual],['未达标点位',s.below],['调度点位',s.total],['已尝试点位',s.attempted],['有模型返回的点位',s.covered],
      ['调度点位覆盖率',s.coverage],['结束轮次',s.finished],['模型返回率',s.ai],['在途',s.busy],['服务商限流',s.limits]];
    body.innerHTML=`<p>${escape(detail&&site?label(site):'当前调度范围')}　${new Date(data.since*1000).toLocaleDateString("zh-CN",{timeZone:"Asia/Shanghai"})} ${clock(data.since)} – ${clock(data.stamp)} 北京时间 · 最长 60 分钟 · 每分钟生成快照 ${detail?throttle(site):''}</p>
      ${data.stale?'<p class="ex-warn">快照已过期，仅供回看，请检查中台调度服务。</p>':''}
      <div class="ex-cards">${cards.map(([k,v])=>`<div>${k}<b>${typeof v==='number'?count(v):v}</b></div>`).join('')}</div>
      ${delays?`<p>本地块耗时 P95 · 送模等待含排队和配额等待，模型请求含复核，未进入对应阶段显示 —</p><div class="ex-cards">${delays}</div>`:''}
      <p>按期达标率 = 下次到期前取得正常或违规结论的轮次 ÷ 工作时段内已截止应巡轮次。未下发和跳轮也计入应巡。周期或工作时段改变后重新累计。实际执行按已结束且未被预过滤的任务计。</p>
      <p>覆盖率 = 有模型返回的点位 ÷ 调度点位，含未到期点位。按任务结束时间统计。模型返回率 = 返回轮次 ÷ 模型调用轮次，含无法判断。取图失败含离线故障，不代表在线设备截图失败数。</p>
      ${causes.length?`<div class="ex-tools ex-causes"><strong>取图失败归因</strong>
        <button data-cause="">全部轮次</button>${causes.map(([key,n])=>`<button data-cause="${escape(key)}">${escape(key)} · ${count(n)}</button>`).join('')}</div>
        <p id="ex-guide" role="status"></p>`:''}
      <div class="ex-tools"><input aria-label="搜索" placeholder="${detail?'点位名称或编号':'地块名称'}"><select aria-label="筛选">
      <option value="">全部</option><option value="below">有未达标周期</option>${detail?'':'<option value="limits">发生过模型限流</option>'}<option value="gap">已尝试但无模型返回</option><option value="capture">取图失败</option>
      <option value="analysis">分析失败</option><option value="lag">延迟超 30 秒</option><option value="missed">调度跳轮</option>
      <option value="error">任务异常</option><option value="skipped">预过滤</option></select><span></span></div>
      <div class="ex-scroll"><table><thead><tr><th>${detail?'点位 / 编号':'地块 · 点击查看点位'}</th><th>${detail?'周期 / 秒':'调度点位'}</th>
      <th>${detail?'近期取图状态':'主要取图故障'}</th><th>按期达标率</th><th>应巡 / 执行 / 达标</th><th>无返回点位</th><th>返回轮次</th><th>取图失败</th><th>分析失败</th><th>任务异常</th><th>预过滤</th><th>跳轮</th><th>${detail?'延迟 / 秒':'延迟点位'}</th><th>在途</th></tr></thead><tbody></tbody></table></div>
      <footer>无返回仅统计已尝试但没有模型返回的点位。预过滤含非工作时段、规则缺失。跳轮为调度追赶时略过的周期。延迟点位按超过 30 秒统计。未接入调度的终端不计入。限流按当前模型配置收到的服务商限流响应计数，含复核请求。点击地块查看各环节耗时。过期指送模前已到下一巡检周期。</footer>`;
    const input=body.querySelector('input'), filter=body.querySelector('select');
    const plotSelect=document.createElement("select");
    if(!detail){
      plotSelect.setAttribute("aria-label","标准地块");
      plotSelect.add(new Option("全部标准地块",""));
      for(const name of [...new Set(data.sites.map(r=>r.plot).filter(Boolean))].sort((a,b)=>a.localeCompare(b,"zh")))
        plotSelect.add(new Option(name,name));
      input.before(plotSelect);
      plotSelect.value=selectedPlot;
      plotSelect.onchange=()=>{selectedPlot=plotSelect.value;render(data);};
    }
    function draw(){
      const guide=el('guide');
      if(guide){
        guide.textContent=cause?(data.guide?.[cause]||cause)+' 筛选包含该原因的历史轮次，恢复后仍保留统计。':'按观察窗口内的失败轮次统计，点击原因查看排查建议及相关地块或点位。';
        body.querySelectorAll('[data-cause]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.cause===cause)));
      }
      const list=items.filter(r=>(!cause||r.causes?.[cause])&&r.title.includes(input.value.trim())&&(!filter.value||r[filter.value]>0));
      body.querySelector('.ex-tools span').textContent=list.length+' 条';
      body.querySelector('tbody').innerHTML=list.map(r=>`<tr><td>${detail?escape(r.title):
        `<button data-owner="${escape(r.owner)}">${escape(r.title)}</button><br>${throttle(r)}`}${r.valid===false?' <b class="ex-warn">配置未就绪</b>':''}</td>
        <td>${count(detail?r.interval:r.total)}</td><td>${failureLabel(r)}</td><td>${r.invalid_hours?'时段异常':rate(r.punctual,r.expected)}</td><td>${count(r.expected)} / ${count(r.actual)} / ${count(r.punctual)}</td>${['gap','ok','capture','analysis','error','skipped','missed',detail?'delay':'late','busy'].map(k=>
          `<td class="${r[k]&&['gap','capture','analysis','error','missed','late'].includes(k)?'ex-warn':''}">${count(r[k])}</td>`).join('')}</tr>`).join('')||
        '<tr><td colspan="14">暂无匹配记录</td></tr>';
    }
    body.querySelectorAll('[data-cause]').forEach(b=>b.onclick=()=>{
      cause=b.dataset.cause;
      filter.value='';
      draw();
    });
    input.oninput=filter.onchange=draw;
    body.querySelector('tbody').onclick=event=>{
      const b=event.target.closest('[data-owner]');
      if(b)load(b.dataset.owner);
    };
    draw();
  }
  load(null);
}
