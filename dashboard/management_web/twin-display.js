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
  function update(data,coords,open,metric){
    const sites=data.sites.filter(s=>s.plot),s=data.summary,info={n:s.total,values:[s.healthy,s.offline,s.incomplete,s.unknown],events:sites.reduce((n,p)=>n+(p.pending_events||0),0)};
    const day=s.inspection_day||{}, alerts=day.alerts||[];
    const count=new Set(sites.map(p=>coords[p.plot]?.district).filter(Boolean)).size;
    const health=[0,1,2].map(i=>sites.filter(p=>(p.peak_alarms>=5||p.healthy<p.total*.6?2:p.pending_events||p.healthy<p.total*.9?1:0)===i).length);
    const score=info.n?100*info.values[0]/info.n:null;
    const closed=day.detected?(100*day.closed/day.detected).toFixed(1):null;
    const panels=[['在管小区',number(sites.length),'个','覆盖 '+count+' 个行政区'],
      ['接入摄像头',number(info.n),'路',hideHealthMetrics?'':'在线率 '+(score==null?'—':score.toFixed(2)+'%')],
      ['今日识别事件',number(day.detected),'件','待确认 '+number(day.awaiting)+' 件'],
      ['事件闭环率',closed??'—',closed?'%':'','今日闭环 '+number(day.closed)+' 件']];
    $('kpi').innerHTML=panels.map(([title,value,unit,note],i)=>'<button class="twin-panel" style="--accent:'+colors[i]+'"><span>'+title+'</span><div><b>'+value+'</b> '+unit+(note?'<small>'+note+'</small>':'')+'</div></button>').join('');
    $('health').hidden=hideHealthMetrics;
    $('health').innerHTML='<h3>项目群运行健康度</h3><div class="twin-score"><div title="在线设备数 ÷ 全部设备数 × 100" style="--score:'+(score||0)+'%"><b>'+(score?.toFixed(1)??'—')+'</b><small>设备健康分</small></div><section><small>共 '+sites.length+' 个小区</small>'+
      health.map((v,i)=>'<p style="--accent:'+['#20d2ab','#ffbc42','#fe627a'][i]+'">'+['健康','关注','异常'][i]+'小区<b>'+v+'</b></p>').join('')+'</section></div>';
    $('health').title='在线占全部设备低于60%或同一事件报警至少5次为异常；低于90%或有待处置事件为关注。';
    const incident=r=>'<button class="twin-incident" data-site-name="'+e(r.plot)+'" style="--accent:'+ranks[r.alarms>=5?0:r.alarms>=2?1:3]+'"><time>'+e(String(r.at||'').slice(11,16))+'</time><b>'+e(r.name||'巡检异常')+'</b><small><em>待处置</em>'+e(r.plot)+' · '+e(r.point)+'</small></button>';
    const empty='<small>暂无待处置事件</small>';
    const liveLimit=hideHealthMetrics?5:3;
    $('live').innerHTML='<h3>实时异常<span>'+number(info.events)+'</span></h3><div>'+ (alerts.slice(0,liveLimit).map(incident).join('')||empty)+'</div><button id="twin-more">查看近期事件　→</button>';
    const sorted=sites.filter(p=>p.pending_events).sort((a,b)=>b.pending_events-a.pending_events||b.peak_alarms-a.peak_alarms);
    const rankLimit=hideHealthMetrics?6:4;
    $('ranking').innerHTML='<h3>小区风险排行<small>按待处置事件</small></h3>'+(sorted.slice(0,rankLimit).map((p,i)=>
      '<button data-site-name="'+e(p.plot)+'" style="--accent:'+ranks[Math.min(i,ranks.length-1)]+'"><strong>'+String(i+1).padStart(2,'0')+'</strong><b>'+p.pending_events+' 件</b>'+e(p.plot)+'<div><i style="width:'+100*p.pending_events/sorted[0].pending_events+'%"></i></div></button>').join('')||empty);
    const types=Object.entries(day.types||{}).sort((a,b)=>b[1]-a[1]);
    $('bottom').innerHTML='<div><h3>今日事件处置</h3><small>AI 识别到处置闭环全流程</small></div><div class="twin-flow">'+['detected','awaiting','processing','closed'].map((k,i)=>'<div><b style="color:'+colors[i===1?2:i===2?1:i]+'">'+number(day[k])+'</b><small>'+['识别事件','待确认','处理中','已闭环'][i]+'</small></div>').join('')+'</div><div class="twin-types"><b>高频事件类型</b><div>'+ (types.slice(0,4).map(([k,v],i)=>'<span style="--accent:'+ranks[i]+'"><strong>'+v+'</strong>'+e(k)+'</span>').join('')||'<small>暂无事件</small>')+'</div></div>';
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
    for(const area of ['ranking','live','body'])$(area).onclick=ev=>{
      const b=ev.target.closest('[data-site-name]');if(!b)return;
      const p=sites.find(s=>s.plot===b.dataset.siteName);
      if(p){modal.close();open(p)}
    };
    $('refresh').onclick=()=>document.getElementById('refresh').click();
    const actions=[()=>{
      const rail=document.getElementById('ov3d-rail');
      if(rail.classList.contains('collapsed'))document.getElementById('ov3d-rail-toggle').click();
      document.getElementById('ov3d-search').focus();
    },()=>metric('total'),$('report').onclick,$('report').onclick];
    Array.from($('kpi').children).forEach((b,i)=>b.onclick=actions[i]);
    for(const id of ['bottom','health']){
      const el=$(id);el.tabIndex=0;el.setAttribute('role','button');
      el.onclick=id==='bottom'?$('report').onclick:()=>metric('healthy');
      el.onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();el.click()}};
    }
    $('home').onclick=()=>document.getElementById('ov3d-reset').click();
  }
  function clock(){
    const now=new Date();
    $('clock').innerHTML=now.toLocaleTimeString('zh-CN',{hour12:false})+'<small>'+now.toLocaleDateString('sv-SE')+'　'+now.toLocaleDateString('zh-CN',{weekday:'long'})+'</small>';
  }
  clock();setInterval(clock,1000);
  return {update,hideHealthMetrics};
})();
