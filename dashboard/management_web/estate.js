'use strict';
window.EstateView = (() => {
  const colors={all:'#e8fffa',healthy:'#44e1b5',offline:'#ff8876',unlaunched:'#c4a5ff'};
  const lightColors={all:'#103a47',healthy:'#05715d',offline:'#b1372c',unlaunched:'#694ab3'};
  const label={all:'全部',healthy:'在线',offline:'掉线',unlaunched:'未上线'};
  const bucket=r=>r.connection_status||(['healthy','offline'].includes(r.status)?r.status:'unlaunched');
  function zone(name){
    const s=String(name||'').normalize('NFKC').replace(/\s/g,'');
    const m=s.match(/([A-Za-z]?\d{1,3}[A-Za-z]?|[一二三四五六七八九十百]+)(?:号楼|号?栋|幢|座|#楼?)/);
    if(m) return m[1].toUpperCase().replace(/^0+(?=\d)/,'')+'栋';
    for(const [re,key] of [[/车库|停车|地库|地下|负[一二三1-3]/,'地下车库'],[/门岗|大门|入口|出口|[东西南北]门|出入/,'出入口'],[/游乐|儿童|球场|健身/,'活动区'],[/花园|景观|广场|水景|园林/,'花园'],[/通道|外围|围墙|道路|主干道/,'道路周界']]) if(re.test(s)) return key;
    return '待定位';
  }
  let custom=false, lot=0, siteRows=[];
  let panel, canvas, ctx, observer, exit, inspect, ledger, plot, rows=[], groups=[], hits=[], active='', filter='all', search='', generation=0;
  let pinPage=0, request, scopeKey='';
  const names=new Intl.Collator('zh-CN',{numeric:true});
  const order={offline:0,unlaunched:1,healthy:2};
  let yaw=-.55, tilt=.53, zoom=1, dx=0, dy=0, drag, frame;
  const el=id=>panel.querySelector('#ev-'+id);
  const text=(tag,s)=>{const n=document.createElement(tag);n.textContent=s;return n};
  let cruising=false,lastTick=0,tourFrame,elapsed=0;
  function cruise(on){
    cruising=on;
    cancelAnimationFrame(tourFrame);
    el('orbit').textContent=on?'Ⅱ　暂停':'▷　巡航';
    el('orbit').setAttribute('aria-pressed',String(on));
    if(!on)return;
    if(tilt>1.3)tilt=.56;
    lastTick=performance.now();
    const step=t=>{
      if(!cruising||panel.hidden)return;
      if(t-lastTick>=33&&!document.hidden){
        elapsed+=Math.min(100,t-lastTick)/1000;
        yaw+=Math.min(100,t-lastTick)*.000105;
        lastTick=t;
        draw();
      }
      tourFrame=requestAnimationFrame(step);
    };
    tourFrame=requestAnimationFrame(step);
  }
  function init(){
    panel=document.createElement('section');
    panel.id='estate';
    panel.innerHTML='<header><button id="ev-back">‹　昆明全景</button><h2 id="ev-title"></h2><small>示意模型 · 按名称归区，非实际坐标</small><button id="ev-orbit" aria-pressed="false">▷　巡航</button><button id="ev-full">全屏</button></header>'+
      '<main><section id="ev-scene"><canvas aria-label="楼栋及区域分布，拖动旋转，滚轮缩放"></canvas><div id="ev-loading" hidden role="status">正在加载点位…</div><div id="ev-stats"></div><div id="ev-tools"><button id="ev-top">俯视</button><button id="ev-in">＋</button><button id="ev-out">−</button><button id="ev-reset">复位</button></div><span id="ev-note">拖动旋转 · 右键平移 · 滚轮缩放 · 数字为点位数</span></section>'+
      '<aside><div id="ev-head"><b id="ev-area"></b><button id="ev-clear">全部区域</button></div><input id="ev-search" type="search" placeholder="搜索楼栋、点位、编号或巡检标签" aria-label="搜索点位"><div id="ev-zones"></div><div id="ev-count"></div><div id="ev-list"></div><button id="ev-ledger">打开地块台账　↗</button></aside></main>';
    document.getElementById('ov3d-stage-wrap').append(panel);
    canvas=panel.querySelector('canvas');ctx=canvas.getContext('2d');
    observer=new ResizeObserver(schedule);observer.observe(canvas);
    el('orbit').onclick=()=>cruise(!cruising);
    for(const id of ['project','plot','sub-plot','brand','scene']){
      document.getElementById(id)?.addEventListener('change',()=>{if(request)cancel()});
    }
    panel.addEventListener('pointerdown',e=>{if(cruising&&e.target!==el('orbit')&&e.target!==el('full'))cruise(false)});
    el('back').onclick=()=>exit();
    el('full').onclick=()=>document.fullscreenElement?document.exitFullscreen():panel.requestFullscreen();
    document.addEventListener('fullscreenchange',()=>el('full').textContent=document.fullscreenElement?'退出全屏':'全屏');
    el('search').oninput=e=>{search=e.target.value.trim().toLowerCase();active='';render()};
    el('clear').onclick=()=>{active='';search='';el('search').value='';render()};
    el('ledger').onclick=async()=>{if(document.fullscreenElement)await document.exitFullscreen();ledger({plot,status:filter==='all'?'':filter==='offline'?'offline_total':filter==='unlaunched'?'never_online':filter})};
    el('reset').onclick=reset;
    el('top').onclick=()=>{tilt=tilt>1.4?.53:1.55;dx=dy=0;schedule()};
    function scale(f){zoom=Math.min(4,Math.max(.55,zoom*f));schedule()}
    el('in').onclick=()=>scale(1.2);el('out').onclick=()=>scale(1/1.2);
    canvas.onwheel=e=>{e.preventDefault();scale(Math.exp(-e.deltaY*.001))};
    canvas.oncontextmenu=e=>e.preventDefault();
    canvas.onpointerdown=e=>{canvas.setPointerCapture(e.pointerId);drag={x:e.clientX,y:e.clientY,yaw,tilt,dx,dy,pan:e.button===2||e.shiftKey}};
    const hit=e=>hits.find(h=>h.contains?h.contains(e.offsetX,e.offsetY):Math.abs(e.offsetX-h.x)<h.w/2+3&&Math.abs(e.offsetY-h.y)<17);
    canvas.onpointermove=e=>{
      if(!drag){canvas.style.cursor=hit(e)?'pointer':'grab';return}
      const x=e.clientX-drag.x,y=e.clientY-drag.y;
      if(drag.pan){dx=drag.dx+x;dy=drag.dy+y}
      else{yaw=drag.yaw+x*.007;tilt=Math.max(.27,Math.min(1.55,drag.tilt+y*.005))}
      schedule();
    };
    canvas.onpointercancel=()=>drag=null;
    canvas.onpointerup=e=>{
      if(drag&&Math.hypot(e.clientX-drag.x,e.clientY-drag.y)<5){const h=hit(e);if(h?.action)h.action();else if(h)choose(h.key)}
      drag=null;
    };
  }
  function reset(){yaw=custom?(lot===3?-1.14:lot===2?.65:-.65):-.55;tilt=custom ? (lot===2 ? .43 : .72) : .53;zoom=1;dx=dy=0;schedule()}
  async function showCamera(row){
    if(document.fullscreenElement)await document.exitFullscreen();
    inspect(row);
  }
  function choose(key){active=active===key?'':key;pinPage=0;reset();render()}
  function cancel(){
    generation++;
    request?.abort();request=null;
    if(panel)el('loading').hidden=true;
  }
  function close(){
    cancel();
    if(!panel)return;
    cruise(false);cancelAnimationFrame(frame);panel.hidden=true;
    siteRows=[];rows=[];groups=[];hits=[];drag=null;
    for(const key of ['list','stats','zones'])el(key).replaceChildren();
  }
  async function open(site,fetchJson,back,callbacks,refresh){
    if(!panel)init();
    cancel();
    const q=new URLSearchParams({plot:site.plot,estate:'true',size:'500',include_stats:'false'});
    for(const id of ['project','sub-plot','brand','scene']){
      const value=document.getElementById(id)?.value;
      if(value)q.set(id==='sub-plot'?'sub_plot':id,id==='sub-plot'&&value==='__none__'?'':value);
    }
    const nextScope=q.toString();
    const changed=!refresh||scopeKey!==nextScope||panel.hidden;
    if(changed){
      scopeKey=nextScope;cruise(false);hits=[];pinPage=0;
      ctx.clearRect(0,0,canvas.width,canvas.height);
      // Share the map's exact parcel allowlist. 23 denotes the combined view.
      const estateLot=window.Yitianfeng && window.CommandScreen3D?.ytfLot(site.plot);
      custom=!!estateLot;
      const fixed=estateLot===2||estateLot===3 ? estateLot : 0;
      lot=fixed||(custom?window.Yitianfeng.parcel(document.getElementById('sub-plot')?.value):0);
      siteRows=[];
      panel.querySelector('header small').textContent=custom?'参考图复原 · 楼高及景观为估算':'示意模型 · 按名称归区，非实际坐标';
      el('tools').querySelectorAll('[data-lot]').forEach(b=>b.remove());
      if(custom&&!fixed&&!q.has('sub_plot')){
        for(const n of [0,3,2]){
          const btn=text('button',n?n+'地块':'总览');
          btn.dataset.lot=n;
          btn.onclick=()=>{lot=n;active='';pinPage=0;reset();regroup()};
          el('tools').insertBefore(btn,el('top'));
        }
      }
      active=search=el('search').value='';filter='all';rows=[];groups=[];reset();
      for(const key of ['list','stats','zones','area'])el(key).replaceChildren();
      el('loading').hidden=false;el('count').textContent='';
    }
    panel.hidden=false;plot=site.plot;exit=back;inspect=callbacks.onInspect;ledger=callbacks.onNavigateToCameras;
    el('title').textContent=plot;
    el('back').textContent=site.project && document.getElementById('project')?.value ? '‹ '+site.project : '‹ 全部项目';
    const seq=generation, data=[];
    request=new AbortController();
    try{
      for(let page=1;;page++){
        q.set('page',page);
        const result=await fetchJson('/api/manage/cameras?'+q,request.signal);
        if(seq!==generation)return;
        data.push(...result.rows);
        if(data.length>=result.total)break;
        if(!result.rows.length)throw Error('点位清单已变化，请刷新');
      }
      siteRows=Array.from(new Map(data.map(r=>[r.id,r])).values());
      const scroll=changed?0:el('list').scrollTop;
      regroup();
      if(scroll)el('list').scrollTop=scroll;
    }catch(err){
      if(seq===generation)el('count').textContent='点位读取失败，请刷新 · '+err.message;
    }finally{
      if(seq===generation){request=null;el('loading').hidden=true;}
    }
  }
  function regroup(){
    if(custom){
      el('tools').querySelectorAll('[data-lot]').forEach(b=>{
        b.classList.toggle('chosen',Number(b.dataset.lot)===lot);
        b.setAttribute('aria-pressed',String(Number(b.dataset.lot)===lot));
      });
    }
    rows=lot?siteRows.filter(r=>{
      const {parcel,plan}=window.Yitianfeng;
      return (parcel(r.sub_plot)||plan.find(b=>zone(r.name)===b.id+'栋')?.lot)===lot;
    }):siteRows;
    const multi=!custom&&new Set(rows.map(r=>r.sub_plot)).size>1;
    const map=new Map();
    for(const r of rows){
      const area=zone(r.name);
      r.area=(multi?(r.sub_plot||'未分区')+' / ':'')+area;
      if(!map.has(r.area))map.set(r.area,{key:r.area,area,rows:[]});
      map.get(r.area).rows.push(r);
    }
    groups=[...map.values()].sort((a,b)=>names.compare(a.key,b.key));
    if(!map.has(active))active='';
    render();
  }
  function match(r){return (filter==='all'||bucket(r)===filter)&&(!search||[r.name,r.code,r.area,...(r.tags||[])].join(' ').toLowerCase().includes(search))}
  function render(){
    const stats=el('stats'),zones=el('zones'),list=el('list');
    for(const n of [stats,zones,list])n.replaceChildren();
    for(const [key,t] of Object.entries(label)){
      const b=text('button',t+'  ');b.append(text('strong',key==='all'?rows.length:rows.filter(r=>bucket(r)===key).length));
      b.style.color=colors[key];b.style.setProperty('--light-color',lightColors[key]);b.classList.toggle('chosen',filter===key);
      b.onclick=()=>{filter=key;active='';render()};stats.append(b);
    }
    const visible=[];
    for(const g of groups){
      g.visible=g.rows.filter(match);
      g.alert=g.visible.some(r=>bucket(r)==='offline')?'offline':g.visible.some(r=>bucket(r)==='unlaunched')?'unlaunched':'healthy';
      if(!active||active===g.key)visible.push(...g.visible);
      if(!g.visible.length)continue;
      const b=text('button',g.key+' · '+g.visible.length);b.classList.toggle('chosen',active===g.key);
      b.onclick=()=>choose(g.key);zones.append(b);
    }
    el('area').textContent=active||'点位目录';
    el('count').textContent=label[filter]+' · '+visible.length+' 个点位'+(active?'':'　/　'+groups.length+' 个分区');
    visible.sort((a,b)=>order[bucket(a)]-order[bucket(b)]||names.compare(a.name,b.name));
    const items=document.createDocumentFragment();
    for(const r of visible){
      const b=document.createElement('button');b.className='ev-row';
      const status=text('span',r.connection_label||r.status_label);status.style.color=colors[bucket(r)];status.style.setProperty('--light-color',lightColors[bucket(r)]);
      b.append(status,text('b',r.name||r.code||'未命名'),text('small',(r.code||r.id)+' · '+(r.runtime_detail||r.analysis_status||'待上报')));
      b.onclick=()=>showCamera(r);
      if(r.tags?.length) b.append(text('small',r.tags.join(' · ')));
      items.append(b);
    }
    list.append(items);
    if(!visible.length)list.append(text('p','当前条件下没有点位'));
    list.scrollTop=0;schedule();
  }
  function schedule(){cancelAnimationFrame(frame);frame=requestAnimationFrame(draw)}

  const isLight=()=>panel.closest('.twin-light')!==null;
  function drawPins(c,W,H,focus,anchor){
    const light=isLight();
    c.save();
    c.textAlign='left';c.textBaseline='middle';c.font='600 12px "Microsoft YaHei"';
    const limit=Math.max(2,Math.floor((H-195)/54)),pages=Math.ceil(focus.visible.length/limit);
    pinPage=Math.min(pinPage,pages-1);
    const pins=focus.visible.slice(pinPage*limit,(pinPage+1)*limit);
    pins.sort((a,b)=>Number(/地下|地库/.test(a.name))-Number(/地下|地库/.test(b.name))||Number(/大堂/.test(a.name))-Number(/大堂/.test(b.name)));
    const width=Math.min(225,W*.45),left=W-width-14;
    const start=H*.51-pins.length*27;
    const markers=pins.map((r,i)=>{
      const floor=Number(r.name?.match(/(\d+)(?:楼|层)/)?.[1]);
      const ground=/地下|地库|大堂|入口|一楼/.test(r.name);
      const [a,b]=anchor(i,pins.length,floor,ground);
      return {r,a,b};
    });
    if(custom)markers.sort((m,n)=>m.b-n.b);
    markers.forEach(({r,a,b},i)=>{
      const y=start+i*54,col=(light?lightColors:colors)[bucket(r)];
      c.lineWidth=1.35;c.strokeStyle=col;c.beginPath();c.moveTo(a,b);c.lineTo(left-15,y+21);c.lineTo(left,y+21);c.stroke();
      c.fillStyle=col;c.beginPath();c.arc(a,b,4,0,7);c.fill();
      c.fillStyle=light?'#fffffffa':'#081e2ef5';c.beginPath();c.roundRect(left,y,width,44,8);c.fill();c.stroke();
      c.fillStyle=light?'#0e3747':'#fff';c.fillText(r.name||r.id,left+10,y+13,width-20);
      c.fillStyle=col;c.font='11px "Microsoft YaHei"';c.fillText(r.runtime_detail||r.status_label,left+10,y+30,width-20);
      c.font='600 12px "Microsoft YaHei"';
      hits.unshift({x:left+width/2,y:y+22,w:width,action:()=>showCamera(r)});
    });
    if(pages>1){
      const y=start+pins.length*54+10;
      c.fillStyle=light?'#0e3747':'#fff';c.fillText('下一组  '+(pinPage+1)+' / '+pages+'  →',left+8,y);
      hits.unshift({x:left+width/2,y,w:width,action:()=>{pinPage=(pinPage+1)%pages;schedule()}});
    }
    c.restore();
  }
  function draw(){
    if(panel.hidden||!canvas.clientWidth)return;
    const W=canvas.clientWidth,H=canvas.clientHeight,dpr=Math.min(devicePixelRatio,1.5);
    if(canvas.width!==Math.round(W*dpr)||canvas.height!==Math.round(H*dpr)){
      canvas.width=Math.round(W*dpr);canvas.height=Math.round(H*dpr);
    }
    ctx.setTransform(dpr,0,0,dpr,0,0);ctx.clearRect(0,0,W,H);
    if(!el('loading').hidden)return;
    if(custom){
      const scene=window.Yitianfeng.draw(ctx,{W,H,yaw,tilt,zoom,dx,dy,lot,groups,active,light:isLight()});
      hits=scene.hits;
      if(scene.focus)drawPins(ctx,W,H,scene.focus,scene.anchor);
      return;
    }
    const c=ctx,C=Math.cos(yaw),S=Math.sin(yaw),T=Math.sin(tilt),U=Math.cos(tilt);
    const blocks=groups.filter(g=>g.area.endsWith('栋'));
    const outside=groups.filter(g=>!blocks.includes(g)&&g.area!=='待定位');
    const cols=Math.max(2,Math.ceil(Math.sqrt(Math.max(blocks.length,Math.ceil(outside.length/2))*1.5)));
    const lines=Math.max(1,Math.ceil(blocks.length/cols));
    const A=cols*130+55,B=lines*116+176;
    let scale=zoom*Math.min((W-76)/(Math.abs(A*C)+Math.abs(B*S)),(H-145)/((Math.abs(B*C)+Math.abs(A*S))*T+108*U));
    const depth=(x,y)=>x*S+y*C;
    let originX=W*.5,originY=H*.52;
    const P=(x,y,z=0)=>[originX+dx+(x*C-y*S)*scale,originY+dy+(depth(x,y)*T+(41-z)*U)*scale];
    function poly(points,fill,stroke,width=1){
      c.beginPath();for(const pt of points)c.lineTo(...P(...pt));c.closePath();
      if(fill){c.fillStyle=fill;c.fill()}
      if(stroke){c.lineWidth=width;c.strokeStyle=stroke;c.stroke()}
    }
    function rect(x,y,w,h,z,color,stroke){
      poly([[x-w/2,y-h/2,z],[x+w/2,y-h/2,z],[x+w/2,y+h/2,z],[x-w/2,y+h/2,z]],color,stroke)
    }
    function box(x,y,w,h,z,t,top,side,end){
      const a=x-w/2,b=x+w/2,d=y-h/2,e=y+h/2,i=S>0?b:a,j=C>0?e:d;
      poly([[i,d,z],[i,e,z],[i,e,z+t],[i,d,z+t]],end);
      poly([[a,j,z],[b,j,z],[b,j,z+t],[a,j,z+t]],side);
      rect(x,y,w,h,z+t,top,'#b4ffef55');
    }
    const focus=groups.find(g=>g.key===active&&g.visible.length&&g.area!=='待定位');
    const half=Math.ceil(lines/2),park=(half-lines/2)*116;
    const location=i=>{
      const row=Math.floor(i/cols);
      return [(i%cols-(cols-1)/2)*130+Math.sin(i*2)*7,(row-(lines-1)/2)*116+(row<half?-38:38)+Math.cos(i*7)*7];
    };
    const amenity=i=>[((Math.floor(i/2)+.5)/Math.ceil(outside.length/2)-.5)*(A-38),(i%2?1:-1)*(B/2-34)];
    if(focus){
      const [x,y]=blocks.includes(focus)?location(blocks.indexOf(focus)):amenity(outside.indexOf(focus));
      scale=zoom*Math.min(W/265,H/195);
      originX=W*.34-(x*C-y*S)*scale;
      originY=H*.52-(depth(x,y)*T+(blocks.includes(focus)?0:34)*U)*scale;
    }
    for(let i=-1100;i<=1100;i+=32){
      for(const a of [[[i,-1100],[i,1100]],[[-1100,i],[1100,i]]])poly(a,null,'#4b9d9b14',.6);
    }
    hits=[];
    if(!groups.length)return;
    const marks=[],objects=[];
    box(0,0,A,B,-13,11,'#18514f','#133e42','#102f36');
    box(0,0,A,B,-2,2,'#204448','#57dfca','#2ba6a0');
    rect(0,0,A-10,B-10,0,null,'#82aea666');
    function oval(x,y,w,h,fill,stroke){
      poly(Array.from({length:40},(_,i)=>[x+w*Math.cos(i*Math.PI/20),y+h*Math.sin(i*Math.PI/20)]),fill,stroke);
    }
    function path(points,color,width){
      c.beginPath();for(const v of points)c.lineTo(...P(...v));
      c.strokeStyle=color;c.lineWidth=width*scale;c.lineJoin='round';c.stroke();
    }
    const tree=(x,y,n)=>objects.push({x,y,paint(){
      const seed=Math.abs(Math.sin(x*17+y*6)),size=2.1+seed*4;
      const [px,py]=P(x,y,size*1.45),r=size*scale;
      c.fillStyle='#00181870';c.beginPath();c.ellipse(px+r*.54,py+r*.95,r*1.35,r*.57,0,0,7);c.fill();
      path([[x,y],[x,y,size]],'#4a4034',1.4);
      const grad=c.createRadialGradient(px-r*.35,py-r*.55,0,px,py,r*1.25);
      grad.addColorStop(0,['#aed488','#7fc596','#64bb88','#ffd585','#9dce69','#58c4a4'][n%6]);
      grad.addColorStop(1,'#0a514b');c.fillStyle=grad;
      for(let l=0;l<3;l++){
        c.beginPath();c.ellipse(px+(l-1)*r*.42,py-(l===1?.32:0)*r,r*.65,r*(seed+.55),0,0,7);c.fill();
      }
    }});
    const garden=A/2-26;
    rect(0,park,A-48,70,0,'#327964','#9cc9af');
    const curve=Array.from({length:80},(_,k)=>[(k/79*2-1)*garden,park+Math.sin(k/9)*14]);
    path(curve,'#a8b99a',6);
    for(const d of [-1,1]){
      path(curve.map(([x,y])=>[x,y+d*9]),'#77a983',2);
      for(let i=0;i<garden/7;i++)tree(-garden+7+i*14,park+d*(24+Math.cos(i*7)*5),i%4);
    }
    oval(0,park,69,32,'#d5c7a4');
    oval(0,park,62,28,'#15798a','#c0fff2');
    oval(0,park,54,24,'#21a8af','#56d2c8');
    for(let k=0;k<17;k++)rect(Math.sin(k*44)*38,park+Math.sin(k*73)*16,5+k%6,1,0,'#ace6df91');
    oval(0,park,12,12,'#9ee7d2');
    for(let k=0;k<9;k++){
      const a=k*Math.PI*2/9;
      path(Array.from({length:10},(_,j)=>[j*Math.cos(a),park+j*Math.sin(a),j*(9-j)*(.61+Math.sin(elapsed*3)*.16)]),'#cafff1',.85);
    }
    for(let k=0;k<4;k++){
      const x=(k%2?1:-1)*(garden-52),y=park+(k<2?14:-14);
      rect(x,y,32,17,0,'#37928c','#bbded5');rect(x,y,1,17,0,'#b4ede2');
      oval(x,y,4,4,null,'#b4ede2');
    }
    for(let k=0;k<cols+1;k++){
      const x=(k-cols/2)*130;
      for(let y=-B/2+24;y<B/2-20;y+=13){
        if(Math.abs(y-park)>40)rect(x,y,1,6,0,'#e2e5d384');
      }
    }
    for(const d of [-1,1]){
      for(let k=0;k<A/18;k++)rect(-A/2+k*18+9,d*(B/2-23),9,1,0,'#ece7bd91');
      for(let k=0;k<cols;k++){
        const x=d*((k*130+elapsed*19+65)%(A-32)-(A-32)/2),y=d*(B/2-26);
        objects.push({x,y,paint(){
          box(x,y,12,6,0,2.5,k%2?'#dab576':'#ccedef','#617e86','#344754');
          box(x,y,7,5,2.5,1.8,'#a1c3c2','#204354','#204354');
        }});
      }
    }
    for(let i=0;i<cols*lines;i++){
      const [x,y]=location(i),g=blocks[i];
      rect(x,y,115,100,0,'#9daea3');
      rect(x,y,111,96,0,i%2?'#307461':'#398068');
      rect(x,y+25,108,6,0,'#719c90');rect(x,y,5,96,0,'#719c90');
      for(let k=0;k<9;k++)tree(x-48+k*12,y+38+Math.sin(k*4)*5,(k+i)%5);
      for(let k=0;k<6;k++)tree(x+(k%2?48:-48),y-37+Math.floor(k/2)*21,k);
      if(focus&&focus!==g)continue;
      if(!g){rect(x,y,58,35,0,'#268c97','#91dcc9');rect(x,y,52,29,0,null,'#96e9da');continue}
      const h=[48,100,78,48,78,48,92,66][i%8],selected=active===g.key;
      const warm=i%3===0,stone=warm?'#f0dcb4':'#d0eae7',shadow=warm?'#946f59':'#558094';
      const glass=warm?'#485e66':'#204d62';
      poly([[x-34,y-19],[x+34,y-19],[x+51,y+15],[x-17,y+15]],'#062c30aa');
      objects.push({x,y,paint(){
        box(x,y,78,43,0,5,'#92b6b3','#487b7f','#355f6d');
        box(x,y,68,31,5,h,selected?'#71fbd1':stone,warm?'#ba977d':'#719aab',shadow);
        for(let z=9;z<h+1;z+=9){
          box(x,y,69,32,z,1.1,stone,warm?'#dac39c':'#a8cbd2',shadow);
          for(let k=-28;k<=28;k+=8){
            const a=y+(C>0?15.6:-15.6);
            poly([[x+k-2.5,a,z+2],[x+k+2.5,a,z+2],[x+k+2.5,a,z+7],[x+k-2.5,a,z+7]],Math.abs(k*3+z+i)%9<2?'#ffd992':glass);
          }
          for(let k=-10;k<=10;k+=10){
            const a=x+(S>0?34.1:-34.1);
            poly([[a,y+k-2,z+2],[a,y+k+2,z+2],[a,y+k+2,z+7],[a,y+k-2,z+7]],'#153a50');
          }
        }
        const sign=C>0?1:-1;
        const front=y+sign*17;
        for(const offset of (i%2?[-24,24]:[-21,21])){
          box(x+offset,front,15,5,5,h-1,stone,glass,shadow);
          for(let z=9;z<h;z+=9){
            if(i%2===0)box(x+offset,front+sign*2,17,6,z,1.35,stone,stone,shadow);
            else box(x+offset,front+sign*2,14,2,z,.75,stone,stone,shadow);
          }
        }
        for(const offset of [-14,14])box(x+offset,front,2,4,4,h+4,stone,stone,shadow);
        box(x,front,12,4,5,h-1,stone,glass,shadow);
        box(x,front+sign*4,20,12,11,2,stone,'#dfbe7c',shadow);
        box(x,y,71,34,h+4,2,selected?'#5df8bf':stone,'#94bcb7','#679694');
        rect(x,y,65,28,h+6,'#658581');
        box(x,y,24,19,h+6,7,stone,'#88aaa7','#466d73');
        if(warm){
          const a=y+sign*17;
          poly([[x-35,a,h+6],[x+35,a,h+6],[x+25,y,h+18],[x-25,y,h+18]],'#926450','#edc392');
          const end=x+(S>0?35:-35);
          poly([[end,y-17,h+6],[end,y+17,h+6],[x+(S>0?25:-25),y,h+18]],'#633f39');
          path([[x-25,y,h+18],[x+25,y,h+18]],'#f1bd84',1.7);
        }else{
          for(const a of [-23,23]){
            rect(x+a,y,16,21,h+6,'#295771','#9bbdc6');
            for(let j=-8;j<=8;j+=4)rect(x+a,y+j,16,.45,h+6,'#9acdd1');
          }
        }
      }});
      marks.push({g,x,y,z:h+15});
    }
    for(let k=0;k<A/12-3;k++){
      const x=-A/2+18+k*12;
      for(const dir of [-1,1])tree(x,dir*(B/2-11+Math.sin(k*8)*2),k%3)
    }
    outside.forEach((g,i)=>{
      const n=Math.ceil(outside.length/2),x=((Math.floor(i/2)+.5)/n-.5)*(A-38),y=(i%2?1:-1)*(B/2-34);
      rect(x,y,44,16,0,'#619792','#ccf6db');
      if(g.area==='出入口'||g.area==='地下车库')objects.push({x,y,paint(){
        for(const a of [-16,16])box(x+a,y,4,9,0,13,'#f3ffff','#8eacab','#56948f');
        box(x,y,42,13,13,3,'#deeeec','#70aaa4','#459595')
      }});
      marks.push({g,x,y,z:12});
    });
    objects.sort((a,b)=>depth(a.x,a.y)-depth(b.x,b.y)).forEach(obj=>{
      if(focus){
        const mark=marks.find(m=>m.g===focus);
        if(mark.x!==obj.x||mark.y!==obj.y)c.globalAlpha=.45;
      }
      obj.paint();c.globalAlpha=1;
    });
    c.font='600 12px "Microsoft YaHei",sans-serif';c.textBaseline='middle';
    marks.sort((a,b)=>Number(b.g.key===active)-Number(a.g.key===active)||b.g.visible.length-a.g.visible.length);
    for(const {g,x,y,z} of marks){
      if(!g.visible.length||focus&&focus!==g)continue;
      const selected=g.key===active;
      const [a,b]=P(x,y,z);
      const col=colors[g.alert];
      const title=(g.key===g.area?g.area:g.key)+'  '+g.visible.length,w=c.measureText(title).width+30;
      const px=Math.max(w/2+4,Math.min(W-w/2-4,a));
      let py;
      for(const delta of [-21,13,-54,47,-88,80]){
        const v=Math.max(75,Math.min(H-66,b+delta));
        if(!hits.some(h=>Math.abs(px-h.x)<(w+h.w)/2+4&&Math.abs(v-h.y)<30)){py=v;break}
      }
      c.beginPath();c.arc(a,b,3.5,0,7);c.fillStyle=col;c.fill();
      if(py===undefined)continue;
      hits.push({x:px,y:py,w,key:g.key});
      c.lineWidth=1.35;c.strokeStyle=col;c.beginPath();c.moveTo(a,b);c.lineTo(px,py);c.stroke();
      c.beginPath();c.roundRect(px-w/2,py-13,w,26,7);c.fillStyle=selected?'#effffb':'#062428ee';c.fill();c.strokeStyle=selected?'#fff':col+'ad';c.stroke();
      c.beginPath();c.arc(px-w/2+11,py,3.4,0,7);c.fillStyle=col;c.fill();
      c.fillStyle=selected?'#0b3433':'#effffc';c.fillText(title,px-w/2+20,py);
    }
    if(focus){
      const m=marks.find(k=>k.g===focus);
      drawPins(c,W,H,focus,(i,count,floor,ground)=>{
        const z=ground?4:floor?Math.min(m.z-17,5+9*(floor-1)):m.z*.48;
        return P(m.x+(i-(count-1)/2)*Math.min(13,46/count),m.y+(m.z>20?(C>0?16:-16):0),m.z>20?z:6);
      });
    }
    if(!marks.length){c.fillStyle='#e4fffa';c.fillText('名称中没有可识别区域，请在目录中核对点位',18,96)}
  }
  return {open,close,cancel,zone,syncTheme(){if(panel&&!panel.hidden)schedule();}};
})();
