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
  function savings(stats){
    if(!stats) return [null,null,null,null];
    const skipped=stats.unchanged||0, attempts=stats.total+(stats.no_image||0), rounds=attempts+skipped;
    return [rounds,attempts,skipped,rounds?100*skipped/rounds:null];
  }
  const skipPercent=v=>v>0&&v<.01?'<0.01':v.toFixed(2);
  async function showSkips(panel,trigger,plot,sub){
    const page=document.createElement('section');
    page.className='skip-detail';
    panel.hidden=true;
    panel.after(page);
    page.innerHTML='<button type="button" class="skip-back">‹ 返回地块列表</button><b></b><div role="status">正在读取今日跳过记录…</div><div class="skip-selector"></div><div class="skip-pair"></div>';
    page.querySelector('b').textContent=plot||'未填写标准地块';
    const back=page.querySelector('button'), status=page.querySelector('[role=status]');
    back.onclick=()=>{page.remove();panel.hidden=false;trigger.focus()};
    back.focus();
    const params=new URLSearchParams({plot});
    if(sub)params.set('sub_plot',sub==='__none__'?'':sub);
    try{
      const response=await fetch('/api/manage/camera-skips?'+params,{cache:'no-store'});
      if(!response.ok){
        status.textContent=response.status===403?'当前账号没有点位截图查看权限。':'读取失败，请返回重试。';
        return;
      }
      const {rows}=await response.json();
      if(!page.isConnected)return;
      if(!rows.length){status.textContent='当前范围今日暂无跳过记录，请刷新看板。';return}
      const stamp=t=>new Date(t).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false});
      status.textContent=rows.length+' 个点位 · 今日累计跳过 '+number(rows.reduce((n,r)=>n+r.count,0))+' 轮 · 每个点位只显示最新一组';
      const picker=page.querySelector('.skip-selector'), pair=page.querySelector('.skip-pair');
      picker.innerHTML='<button type="button">上一点位</button><select aria-label="选择跳过的点位"></select><button type="button">下一点位</button>';
      const [prev,select,next]=picker.children;
      rows.forEach((r,i)=>select.add(new Option([r.sub,r.name,r.code||r.id,'跳过 '+r.count+' 次',stamp(r.at)].filter(Boolean).join(' · '),i)));
      function draw(i){
        const r=rows[i];
        select.selectedIndex=i;prev.disabled=i===0;next.disabled=i===rows.length-1;
        pair.replaceChildren();
        if(!r.baseline){pair.textContent='本轮缺少完整的对比截图，可能已轮转或未留图。';return}
        for(const [frame,label] of [[r.baseline,'上一轮 · 比对基准'],[r,'本轮 · 未变跳过']]){
          const fig=document.createElement('figure'),cap=document.createElement('figcaption'),img=new Image();
          cap.textContent=label+'　'+stamp(frame.at);
          img.alt=label;
          img.onerror=()=>{img.alt='图片已更新或暂不可用，请返回重试'};
          img.src='/api/manage/cameras/'+encodeURIComponent(r.id)+'/rounds/'+frame.seq+'/image?at='+frame.at+'&marked=0';
          fig.append(cap,img);pair.append(fig);
        }
      }
      prev.onclick=()=>draw(select.selectedIndex-1);
      next.onclick=()=>draw(select.selectedIndex+1);
      select.onchange=()=>draw(select.selectedIndex);
      draw(0);
    }catch{status.textContent='读取失败，请返回重试。'}
  }
  function onlineRate(row) {
    const count = row.healthy + row.offline_total;
    return count ? 100 * row.healthy / count : null;
  }

  function plotDetail(data,kind,display) {
    const saving=kind==='skip'||kind==='saved';
    const online=kind==='online';
    const s=data.summary, analysis=kind==='analysis', cameras=online||kind==='cameras', closure=kind==='closure';
    const title={skip:'今日画面跳过率',saved:'今日节省 AI 调用',online:'设备在线率',analysis:'今日分析成功率',cameras:'接入摄像头',events:'今日识别事件',closure:'事件闭环率'}[kind];
    const columns=saving?['可分析轮次','进入分析','节省调用（次）','跳过率']:analysis?['分析轮次','明确结论','未获明确结论','成功率']:
      online?['接入总数','在线','掉线','未上线','在线率']:cameras?['在线','掉线','未上线','接入总数']:
      closure?['今日识别','待确认','处理中','已闭环','闭环率']:['待确认','处理中','已闭环','今日识别'];
    const note=saving?'画面未变每跳过一轮，按节省一次 AI 初检估算。跳过率 = 跳过轮次 ÷（进入分析轮次 + 跳过轮次），不含截图失败。':analysis?'今日明确结论 ÷ 已结束分析轮次，含无法判断和分析失败，不含截图失败和画面未变。':
      cameras?'在线率 = 在线 ÷（在线 + 掉线），未上线不计入分母。曾上线但当前未确认在线计为掉线，无上线记录计为未上线。':'按今日首次报警统计，排除误判。闭环率为已闭环数 ÷ 今日识别数。';
    const values=r=>{
      if(saving) return savings(r.daily_analysis);
      if(online) return [r.total,r.healthy,r.offline_total,r.never_online,onlineRate(r)];
      if(cameras) return [r.healthy,r.offline_total,r.never_online,r.total];
      const stats=analysis?r.daily_analysis:r.inspection_day;
      if(!stats) return columns.map(()=>null);
      if(analysis) return [stats.total,stats.success,stats.total-stats.success,stats.total?100*stats.success/stats.total:null];
      const {detected,awaiting,processing,closed}=stats;
      return closure?[detected,awaiting,processing,closed,detected?100*closed/detected:null]:
        [awaiting,processing,closed,detected];
    };
    const cells=(items,row)=>items.map((v,i)=>{
      const rate=(saving||analysis||online||closure)&&i===items.length-1;
      const value=rate&&v!=null?(saving?e(skipPercent(v)):v.toFixed(closure?1:2))+'%':number(v);
      if(saving&&row&&row.items[2]>0&&i===2)
        return '<td><button type="button" class="skip-link" data-skip-index="'+row.index+'">'+value+' · 查看对比 ›</button></td>';
      return '<td>'+value+'</td>';
    }).join('');
    const rows=data.sites.map((r,index)=>({index,name:r.plot||'未填写标准地块',items:values(r)}));
    let sort=kind==='saved'?2:columns.length-1, asc=analysis||online||closure;
    const rowHtml=list=>list.map(r=>'<tr><th scope="row">'+e(r.name)+'</th>'+cells(r.items,r)+'</tr>').join('');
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
    if(saving){
      const sub=document.getElementById('sub-plot')?.value;
      panel.onclick=ev=>{
        const button=ev.target.closest('[data-skip-index]');
        if(button)showSkips(panel,button,data.sites[Number(button.dataset.skipIndex)].plot||'',sub);
      };
    }
    search.oninput=draw;
    draw();
  }
  function update(data,coords,open,metric){
    const sites=data.sites.filter(s=>s.plot),s=data.summary,info={n:s.total,values:[s.healthy,s.offline_total,s.never_online],events:sites.reduce((n,p)=>n+(p.pending_events||0),0)};
    const day=s.inspection_day||{}, alerts=day.alerts||[];
    const count=new Set(sites.map(p=>coords[p.plot]?.district).filter(Boolean)).size;
    const health=[0,1,2].map(i=>sites.filter(p=>(p.peak_alarms>=5||onlineRate(p)!=null&&onlineRate(p)<60?2:p.pending_events||(onlineRate(p)??0)<90?1:0)===i).length);
    const score=onlineRate(s);
    const closed=day.detected?(100*day.closed/day.detected).toFixed(1):null;
    const a=s.daily_analysis;
    const [eligible,,saved,skipRate]=savings(a);
    const panels=[['在管小区',number(sites.length),'个','覆盖 '+count+' 个行政区'],
      ['接入摄像头',number(info.n),'路','在线 '+number(s.healthy)+' 路'],
      ['设备在线率',score?.toFixed(2)??'—',score==null?'':'%','掉线 '+number(s.offline_total)+' · 未上线 '+number(s.never_online)],
      ['今日分析成功率',a?.total?(100*a.success/a.total).toFixed(2):'—',a?.total?'%':'',a?'明确 '+number(a.success)+' / '+number(a.total)+' 轮':'分析记录暂不可用'],
      ['今日画面跳过率',skipRate==null?'—':e(skipPercent(skipRate)),skipRate==null?'':'%',a?'可分析 '+number(eligible)+' 轮':'分析记录暂不可用'],
      ['今日节省 AI 调用',number(saved),a?'次':'','按未变跳过轮次估算'],
      ['今日识别事件',number(day.detected),'件','首次报警 · 已排除误判'],
      ['事件闭环率',closed??'—',closed?'%':'','按今日识别事件统计']];
    $('kpi').innerHTML=panels.map(([title,value,unit,note],i)=>'<button class="twin-panel" style="--accent:'+['#4ca9ff','#22d1d1','#43d4aa','#b79aff','#41d7f1','#57dbac','#ffbe45','#43d4aa'][i]+'"><span>'+title+'</span><div><b>'+value+'</b> '+unit+(note?'<small>'+note+'</small>':'')+'</div></button>').join('');
    $('health').hidden=hideHealthMetrics;
    $('health').innerHTML='<h3>项目群运行健康度</h3><div class="twin-score"><div title="在线 ÷（在线 + 掉线） × 100" style="--score:'+(score||0)+'%"><b>'+(score?.toFixed(1)??'—')+'</b><small>设备健康分</small></div><section><small>共 '+sites.length+' 个小区</small>'+
      health.map((v,i)=>'<p style="--accent:'+['#20d2ab','#ffbc42','#fe627a'][i]+'">'+['健康','关注','异常'][i]+'小区<b>'+v+'</b></p>').join('')+'</section></div>';
    $('health').title='在线率低于60%或同一事件报警至少5次为异常；低于90%或有待处置事件为关注。';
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
    const chosen=document.getElementById('scene')?.value || '';
    const tagNames=data.options?.tags||{};
    const focus=chosen.startsWith('tag:')?tagNames[chosen.slice(4)]:null;
    let frequency='<h3>今日场景命中<button type="button" id="twin-tag-detail">场景分析 ›</button></h3>';
    if(focus){
      const stats=day.analysis?.[focus];
      frequency+='<button class="tf-bar" data-tag="'+e(chosen)+'"><b>'+number(day.coverage?.[focus]||0)+' 台 ›</b>'+e(focus)+'</button>'+
        '<div class="tf-bar"><b>'+number(day.types?.[focus]||0)+'</b>命中事件</div>'+
        (stats?'<div class="tf-bar"><b>'+number(stats.normal)+' / '+number(stats.violation)+'</b>正常 / 违规</div>'+
        '<div class="tf-bar"><b>'+number(stats.uncertain)+' / '+number(stats.failed)+'</b>未判定 / 失败</div>':'<small>今日暂无分项轮次</small>');
    }else{
      frequency+=types.slice(0,4).map(([k,v])=>
        '<div class="tf-bar" style="--share:'+100*v/types[0][1]+'%"><b>'+number(v)+'</b>'+e(k)+'</div>').join('')||'<small>今日暂无异常</small>';
    }
    $('frequency').innerHTML=frequency;
    const low=sites.filter(p=>p.daily_analysis?.total).sort((a,b)=>a.daily_analysis.success/a.daily_analysis.total-b.daily_analysis.success/b.daily_analysis.total);
    $('low').innerHTML='<h3>地块分析排行<small>今日 · 低到高</small></h3>'+ (low.slice(0,5).map(p=>{
      const {success,total}=p.daily_analysis;
      return '<button data-site-name="'+e(p.plot)+'" title="'+e(p.plot)+' · 明确结论 '+number(success)+' / '+number(total)+' 轮"><span>'+e(p.plot)+'</span><small>'+number(total)+' 轮</small><b>'+(100*success/total).toFixed(2)+'%</b></button>';
    }).join('')||'<small>暂无分析轮次</small>');
    const time=new Date().toLocaleTimeString('zh-CN',{hour12:false});
    $('stamp').innerHTML='<div><b>'+s.machines_online+' / '+s.machines+' 终端在线地块</b><small>最近读取 '+time+'</small></div><button>巡检报告</button>';
    $('refresh').textContent=(data.demo?'本地演示 · ':'')+'刷新数据';
    const modal=$('modal');
    const display=(name,body)=>{
      $('body').innerHTML='<h3>'+name+'</h3>'+body;
      modal.showModal();
    };
    $('tag-detail').onclick=()=>{
      const coverage=day.coverage||{};
      const analysis=day.analysis||{};
      const names=Array.from(new Set([...Object.keys(coverage),...Object.keys(day.types||{}),...Object.keys(analysis)]));
      const hits=k=>Object.hasOwn(day.types||{},k)?day.types[k]:0;
      const count=k=>Object.hasOwn(coverage,k)?coverage[k]:0;
      names.sort((a,b)=>hits(b)-hits(a)||count(b)-count(a)||a.localeCompare(b,'zh'));
      const codes=new Map(Object.entries(tagNames).map(([code,tag])=>[tag,code]));
      const rows=names.map(k=>{
        const a=Object.hasOwn(analysis,k)?analysis[k]:null;
        const stats=a?[a.normal+a.violation+a.uncertain+a.failed,a.normal,a.violation,a.uncertain,a.failed]:Array(5).fill(null);
        const label=codes.has(k)&&count(k)?'<button data-tag="tag:'+e(codes.get(k))+'">'+e(k)+' ›</button>':e(k);
        return '<tr><th>'+label+'</th>'+[count(k),...stats,hits(k)].map(n=>'<td>'+(n==null?'—':number(n))+'</td>').join('')+'</tr>';
      });
      display('今日场景分析 · '+number(day.detected)+' 条事件',`<section class="plot-breakdown">
        <p>点击标签查看当前绑定的摄像头。分项轮次从升级后开始记录，不含截图失败。可同时命中多个标签，事件总数只计一次。</p>
        <div><table><thead><tr><th>巡检标签 / 历史规则</th><th>覆盖点位</th><th>分析轮次</th><th>正常</th><th>违规</th><th>未判定</th><th>分析失败</th><th>命中事件</th></tr></thead>
        <tbody>${rows.join('')||'<tr><td colspan="8">当前范围暂无标签数据</td></tr>'}</tbody></table></div>
        <p>命中事件按今日首次报警统计，排除误判。持续违规可能有多轮分析，只产生一条事件。历史未分项的事件保留原名称。</p></section>`);
    };
    $('more').onclick=$('events').onclick=()=>display('待处置事件 · 最近 50 条',alerts.map(incident).join('')||empty);
    const reportBody=hideHealthMetrics
      ?'<p>接入摄像头 '+info.n+' 台 · 在管小区 '+sites.length+' 个</p><p>今日识别 '+number(day.detected)+' 件 · 待确认 '+number(day.awaiting)+' · 处理中 '+number(day.processing)+' · 已闭环 '+number(day.closed)+'</p><small>今日按首次报警时间统计，排除误判。未关闭事件按是否已派单划分为处理中与待确认。</small>'
      :'<p>摄像头 '+info.n+' 台，在线率 '+(score==null?'—':score.toFixed(2)+'%')+'</p><p>在线 '+info.values[0]+' · 掉线 '+info.values[1]+' · 未上线 '+info.values[2]+'</p><p>今日识别 '+number(day.detected)+' 件 · 待确认 '+number(day.awaiting)+' · 处理中 '+number(day.processing)+' · 已闭环 '+number(day.closed)+'</p><small>今日按首次报警时间统计，排除误判。未关闭事件按是否已派单划分为处理中与待确认。无上线记录的设备单列为未上线。在线率按全部接入设备计算。'+e($('health').title)+' '+'</small>';
    $('report').onclick=$('stamp').querySelector('button').onclick=()=>display('今日巡检报告 · '+time,reportBody);
    $('dismiss').onclick=()=>modal.close();
    for(const area of ['ranking','live','body','low','frequency'])$(area).onclick=async ev=>{
      const tag=ev.target.closest('[data-tag]')?.dataset.tag;
      if(tag){
        if(modal.open)modal.close();
        if(document.fullscreenElement)await document.exitFullscreen();
        metric(tag);
        return;
      }
      const b=ev.target.closest('[data-site-name]');if(!b)return;
      const p=sites.find(s=>s.plot===b.dataset.siteName);
      if(p){modal.close();open(p)}
    };
    $('refresh').onclick=()=>document.getElementById('refresh').click();
    const actions=[()=>{
      const rail=document.getElementById('ov3d-rail');
      if(rail.classList.contains('collapsed'))document.getElementById('ov3d-rail-toggle').click();
      document.getElementById('ov3d-search').focus();
    },...['cameras','online','analysis','skip','saved','events','closure'].map(kind=>()=>plotDetail(data,kind,display))];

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
