'use strict';
window.TwinDisplay=(()=>{
  const HIDE_ONLINE_HEALTH=true;
  const hideHealthMetrics=HIDE_ONLINE_HEALTH&&!(typeof location!=='undefined'&&new URLSearchParams(location.search).get('show_health')==='1');
  const $=id=>document.getElementById('twin-'+id);
  const e=v=>String(v??'').replace(/[&<>"']/g,c=>'&#'+c.charCodeAt(0)+';');
  const number=v=>v==null?'—':Number(v).toLocaleString('zh-CN');
  const colors=['#4ca9ff','#22d1d1','#ffbe45','#43d4aa'];
  const ranks=['#ff6078','#ffba43','#ffba43','#4eacff'];
  const panelEl=document.getElementById('overview-3d-panel');
  if(panelEl)panelEl.classList.toggle('twin-hide-health',hideHealthMetrics);
  const theme=$('theme');
  function setTheme(light){
    panelEl.classList.toggle('twin-light',light);
    theme.textContent=light?'深色':'浅色';
    theme.title='切换为'+theme.textContent+'主题';
  }
  if(theme && panelEl){
    try { setTheme(localStorage.getItem('inspection.board.theme')==='light'); } catch { setTheme(false); }
    theme.onclick=()=>{
      const light=!panelEl.classList.contains('twin-light');
      setTheme(light);
      window.Overview3D?.syncTheme?.();
      try { localStorage.setItem('inspection.board.theme',light?'light':'dark'); } catch {}
    };
  }
  function plotDetail(data,kind,display) {
    const online=kind==='online';
    const s=data.summary, analysis=kind==='analysis', cameras=online||kind==='cameras', closure=kind==='closure';
    const title={online:'设备在线率',analysis:'今日分析成功率',cameras:'接入摄像头',events:'今日识别事件',closure:'事件闭环率'}[kind];
    const columns=analysis?['分析轮次','明确结论','未获明确结论','成功率']:
      online?['接入总数','在线','离线','待确认','在线率']:cameras?['在线','离线','待确认','接入总数']:
      closure?['今日识别','待确认','处理中','已闭环','闭环率']:['待确认','处理中','已闭环','今日识别'];
    const note=analysis?'今日明确结论 ÷ 已结束分析轮次，含无法判断和分析失败，不含截图失败。':
      cameras?'离线包含资料不全及客户端未上线。':'按今日首次报警统计，排除误判。闭环率为已闭环数 ÷ 今日识别数。';
    const values=r=>{
      if(online) return [r.total,r.healthy,r.offline_total,r.unknown,r.total?100*r.healthy/r.total:null];
      if(cameras) return [r.healthy,r.offline_total,r.unknown,r.total];
      const stats=analysis?r.daily_analysis:r.inspection_day;
      if(!stats) return columns.map(()=>null);
      if(analysis) return [stats.total,stats.success,stats.total-stats.success,stats.total?100*stats.success/stats.total:null];
      const {detected,awaiting,processing,closed}=stats;
      return closure?[detected,awaiting,processing,closed,detected?100*closed/detected:null]:
        [awaiting,processing,closed,detected];
    };
    const cells=items=>items.map((v,i)=>{
      const rate=(analysis||online||closure)&&i===items.length-1;
      return '<td>'+(rate&&v!=null?v.toFixed(closure?1:2)+'%':number(v))+'</td>';
    }).join('');
    const rows=data.sites.map(r=>({name:r.plot||'未填写标准地块',items:values(r)}));
    let sort=columns.length-1, asc=analysis||online||closure;
    const rowHtml=list=>list.map(r=>'<tr><th scope="row">'+e(r.name)+'</th>'+cells(r.items)+'</tr>').join('');
    const scope=['project','plot','sub-plot'].map(id=>document.getElementById(id)?.value)
      .filter(Boolean).map(v=>v==='__none__'?'空子地块':v).join(' / ')||'全部标准地块';
    display(title+' · 地块明细',`<section class="plot-breakdown">
      <p>${e(scope)} · ${rows.length} 个地块　${note}</p>
      <input type="search" placeholder="搜索标准地块" aria-label="搜索标准地块">
      <div><table><thead><tr><th>标准地块</th>${columns.map(c=>'<th><button type="button">'+c+'</button></th>').join('')}</tr></thead>
      <tbody></tbody><tfoot><tr><th>看板合计</th>${cells(values(s))}</tr></tfoot></table></div></section>`);
    const panel=$('body').querySelector('.plot-breakdown');
    const search=panel.querySelector('input'), buttons=panel.querySelectorAll('thead button');
    function draw(){
      rows.sort((a,b)=>{
        const x=a.items[sort],y=b.items[sort];
        if(x==null||y==null)return Number(x==null)-Number(y==null);
        return (asc?x-y:y-x)||a.name.localeCompare(b.name,'zh');
      });
      buttons.forEach((btn,i)=>{
        btn.textContent=columns[i]+(sort===i?(asc?' ↑':' ↓'):' ↕');
        btn.parentElement.setAttribute('aria-sort',sort===i?(asc?'ascending':'descending'):'none');
      });
      const q=search.value.trim().toLowerCase();
      const visible=rows.filter(r=>r.name.toLowerCase().includes(q));
      panel.querySelector('tbody').innerHTML=rowHtml(visible)||'<tr><td colspan="'+(columns.length+1)+'">没有匹配的地块</td></tr>';
    }
    buttons.forEach((btn,i)=>btn.onclick=()=>{asc=sort===i?!asc:false;sort=i;draw()});
    search.oninput=draw;
    draw();
  }
  function update(data,coords,open,metric){
    const sites=data.sites.filter(s=>s.plot),s=data.summary,info={n:s.total,values:[s.healthy,s.offline,s.incomplete,s.unknown],events:sites.reduce((n,p)=>n+(p.pending_events||0),0)};
    const day=s.inspection_day||{}, alerts=day.alerts||[];
    const count=new Set(sites.map(p=>coords[p.plot]?.district).filter(Boolean)).size;
    const health=[0,1,2].map(i=>sites.filter(p=>(p.peak_alarms>=5||p.healthy<p.total*.6?2:p.pending_events||p.healthy<p.total*.9?1:0)===i).length);
    const score=info.n?100*info.values[0]/info.n:null;
    const closed=day.detected?(100*day.closed/day.detected).toFixed(1):null;
    const a=s.daily_analysis;
    const panels=[['在管小区',number(sites.length),'个','覆盖 '+count+' 个行政区'],
      ['接入摄像头',number(info.n),'路','在线 '+number(s.healthy)+' 路'],
      ['设备在线率',score?.toFixed(2)??'—',score==null?'':'%','离线 '+number(s.offline_total)+' · 待确认 '+number(s.unknown)],
      ['今日分析成功率',a?.total?(100*a.success/a.total).toFixed(2):'—',a?.total?'%':'',a?'明确 '+number(a.success)+' / '+number(a.total)+' 轮':'分析记录暂不可用'],
      ['今日识别事件',number(day.detected),'件','首次报警 · 已排除误判'],
      ['事件闭环率',closed??'—',closed?'%':'','按今日识别事件统计']];
    $('kpi').innerHTML=panels.map(([title,value,unit,note],i)=>'<button class="twin-panel" style="--accent:'+['#4ca9ff','#22d1d1','#43d4aa','#b79aff','#ffbe45','#43d4aa'][i]+'"><span>'+title+'</span><div><b>'+value+'</b> '+unit+(note?'<small>'+note+'</small>':'')+'</div></button>').join('');
    $('health').hidden=hideHealthMetrics;
    $('health').innerHTML='<h3>项目群运行健康度</h3><div class="twin-score"><div title="在线设备数 ÷ 全部设备数 × 100" style="--score:'+(score||0)+'%"><b>'+(score?.toFixed(1)??'—')+'</b><small>设备健康分</small></div><section><small>共 '+sites.length+' 个小区</small>'+
      health.map((v,i)=>'<p style="--accent:'+['#20d2ab','#ffbc42','#fe627a'][i]+'">'+['健康','关注','异常'][i]+'小区<b>'+v+'</b></p>').join('')+'</section></div>';
    $('health').title='在线占全部设备低于60%或同一事件报警至少5次为异常；低于90%或有待处置事件为关注。';
    const incident=r=>'<button class="twin-incident" data-site-name="'+e(r.plot)+'" style="--accent:'+ranks[r.alarms>=5?0:r.alarms>=2?1:3]+'"><time>'+e(String(r.at||'').slice(11,16))+'</time><b>'+e(r.name||'巡检异常')+'</b><small><em>待处置</em>'+e(r.plot)+' · '+e(r.point)+'</small></button>';
    const empty='<small>暂无待处置事件</small>';
    const liveLimit=3;
    $('live').innerHTML='<h3>实时异常<span>'+number(info.events)+'</span></h3><div>'+ (alerts.slice(0,liveLimit).map(incident).join('')||empty)+'</div><button id="twin-more">查看近期事件　→</button>';
    const sorted=sites.filter(p=>p.pending_events).sort((a,b)=>b.pending_events-a.pending_events||b.peak_alarms-a.peak_alarms);
    const rankLimit=5;
    $('ranking').innerHTML='<h3>小区风险排行<small>按待处置事件</small></h3>'+(sorted.slice(0,rankLimit).map((p,i)=>
      '<button data-site-name="'+e(p.plot)+'" style="--accent:'+ranks[Math.min(i,ranks.length-1)]+'"><strong>'+String(i+1).padStart(2,'0')+'</strong><b>'+p.pending_events+' 件</b>'+e(p.plot)+'<div><i style="width:'+100*p.pending_events/sorted[0].pending_events+'%"></i></div></button>').join('')||empty);
    const types=Object.entries(day.types||{}).sort((a,b)=>b[1]-a[1]);
    $('bottom').innerHTML='<div><h3>今日事件处置</h3><small>按当前状态统计</small></div><div class="twin-flow">'+['awaiting','processing','closed'].map((k,i)=>'<div><b style="color:'+colors[[2,1,3][i]]+'">'+number(day[k])+'</b><small>'+['待确认','处理中','已闭环'][i]+'</small></div>').join('')+'</div>';
    $('frequency').innerHTML='<h3>高频异常类型<small>今日</small></h3>'+ (types.slice(0,4).map(([k,v])=>
      '<div class="tf-bar" style="--share:'+100*v/types[0][1]+'%"><b>'+number(v)+'</b>'+e(k)+'</div>').join('')||'<small>今日暂无异常</small>');
    const low=sites.filter(p=>p.daily_analysis?.total).sort((a,b)=>a.daily_analysis.success/a.daily_analysis.total-b.daily_analysis.success/b.daily_analysis.total);
    $('low').innerHTML='<h3>地块分析排行<small>今日 · 低到高</small></h3>'+ (low.slice(0,5).map(p=>{
      const {success,total}=p.daily_analysis;
      return '<button data-site-name="'+e(p.plot)+'" title="'+e(p.plot)+' · 明确结论 '+number(success)+' / '+number(total)+' 轮"><span>'+e(p.plot)+'</span><small>'+number(total)+' 轮</small><b>'+(100*success/total).toFixed(2)+'%</b></button>';
    }).join('')||'<small>暂无分析轮次</small>');
    const time=new Date().toLocaleTimeString('zh-CN',{hour12:false});
    $('stamp').innerHTML='<div><b>'+s.machines_online+' / '+s.machines+' 终端在线</b><small>最近读取 '+time+'</small></div><button>巡检报告</button>';
    $('refresh').textContent=(data.demo?'本地演示 · ':'')+'刷新数据';
    const modal=$('modal');
    const display=(name,body)=>{
      $('body').innerHTML='<h3>'+name+'</h3>'+body;
      modal.showModal();
    };
    $('more').onclick=$('events').onclick=()=>display('待处置事件 · 最近 50 条',alerts.map(incident).join('')||empty);
    const reportBody=hideHealthMetrics
      ?'<p>接入摄像头 '+info.n+' 台 · 在管小区 '+sites.length+' 个</p><p>今日识别 '+number(day.detected)+' 件 · 待确认 '+number(day.awaiting)+' · 处理中 '+number(day.processing)+' · 已闭环 '+number(day.closed)+'</p><small>今日按首次报警时间统计，排除误判。未关闭事件按是否已派单划分为处理中与待确认。</small>'
      :'<p>摄像头 '+info.n+' 台，在线率 '+(score==null?'—':score.toFixed(2)+'%')+'</p><p>在线 '+info.values[0]+' · 离线 '+info.values[1]+' · 缺失 '+info.values[2]+' · 待确认 '+info.values[3]+'</p><p>今日识别 '+number(day.detected)+' 件 · 待确认 '+number(day.awaiting)+' · 处理中 '+number(day.processing)+' · 已闭环 '+number(day.closed)+'</p><small>今日按首次报警时间统计，排除误判。未关闭事件按是否已派单划分为处理中与待确认。离线含客户端未上线。设备健康分为在线设备占全部设备的百分比。'+e($('health').title)+' '+'</small>';
    $('report').onclick=$('stamp').querySelector('button').onclick=()=>display('今日巡检报告 · '+time,reportBody);
    $('dismiss').onclick=()=>modal.close();
    for(const area of ['ranking','live','body','low'])$(area).onclick=ev=>{
      const b=ev.target.closest('[data-site-name]');if(!b)return;
      const p=sites.find(s=>s.plot===b.dataset.siteName);
      if(p){modal.close();open(p)}
    };
    $('refresh').onclick=()=>document.getElementById('refresh').click();
    const actions=[()=>{
      const rail=document.getElementById('ov3d-rail');
      if(rail.classList.contains('collapsed'))document.getElementById('ov3d-rail-toggle').click();
      document.getElementById('ov3d-search').focus();
    },...['cameras','online','analysis','events','closure'].map(kind=>()=>plotDetail(data,kind,display))];

    Array.from($('kpi').children).forEach((b,i)=>b.onclick=actions[i]);
    for(const id of ['bottom','health']){
      const el=$(id);el.tabIndex=0;el.setAttribute('role','button');
      el.onclick=id==='bottom'?$('report').onclick:()=>metric('healthy');
      el.onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();el.click()}};
    }
    for(const side of ['left','right']) $(side).onclick=()=>{
      const off=panelEl.classList.toggle('fold-'+side);
      $(side).setAttribute('aria-pressed',String(!off));
    };
    $('filter-toggle').onclick=()=>panelEl.classList.toggle('filters-open');
    $('home').onclick=()=>document.getElementById('ov3d-reset').click();
  }
  function clock(){
    const now=new Date();
    $('clock').innerHTML=now.toLocaleTimeString('zh-CN',{hour12:false})+'<small>'+now.toLocaleDateString('sv-SE')+'　'+now.toLocaleDateString('zh-CN',{weekday:'long'})+'</small>';
  }
  clock();setInterval(clock,1000);
  return {update,hideHealthMetrics};
})();
