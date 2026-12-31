const {test}=require('node:test');
const assert=require('node:assert/strict');
const {readFileSync}=require('node:fs');
const {runInNewContext}=require('node:vm');
const {escapeHTML,csvCell}=require('../management_web/admin.js');
test('escape remote table values',()=>assert.equal(escapeHTML('<img src="x">'), '&lt;img src=&quot;x&quot;&gt;'));
test('CSV stops spreadsheet formulas and preserves quoted cells',()=>{
  assert.equal(csvCell(' =HYPERLINK("x")'), '"\' =HYPERLINK(""x"")"');
  assert.equal(csvCell('a,b'), '"a,b"');
  assert.equal(csvCell(null), '""');
});

function openManagementPage(fetch, { search = '', sessionStorage, replace } = {}) {
  const elements = new Map();
  const docListeners = new Map();
  const winListeners = new Map();
  const createdElements = [];
  function element(id) {
    if (!elements.has(id)) {
      const classes = new Set();
      elements.set(id, {
        hidden: ['auth', 'shell', 'startup-retry'].includes(id), dataset:{}, value:'',
        classList:{
          toggle(cls, force){ const next = force === undefined ? !classes.has(cls) : !!force; if (next) classes.add(cls); else classes.delete(cls); return next; },
          add(cls){ classes.add(cls); },
          remove(cls){ classes.delete(cls); },
          contains(cls){ return classes.has(cls); },
        },
        addEventListener(){}, replaceChildren(...kids){ this.children = kids; }, close(){}, setAttribute(){},
      });
    }
    return elements.get(id);
  }
  const timers = new Map();
  runInNewContext(readFileSync(require.resolve('../management_web/admin.js'),'utf8'), {
    window:{
      addEventListener(type, fn){ winListeners.set(type, fn); },
    },
    document:{
      getElementById:element,
      createElement(tag){
        const el = { tag, attrs:{}, addEventListener(){}, setAttribute(k,v){ this.attrs[k]=v; } };
        createdElements.push(el);
        return el;
      },
      addEventListener(type, fn){ docListeners.set(type, fn); },
      querySelector:element,
      querySelectorAll:()=>[],
    },
    sessionStorage, location:{search, replace, origin:'http://localhost:8000'}, fetch, AbortController, URLSearchParams,
    setTimeout(fn){const key=Symbol();timers.set(key,fn);return key;},
    clearTimeout(key){timers.delete(key);},
  });
  return {element, timers, docListeners, winListeners, createdElements};
}

const ajax = (status, data) => ({ok:status===200, status, json:async()=>data});
const turn = () => new Promise(resolve=>setImmediate(resolve));

test('refresh displays session progress and opens workspace before data returns',async()=>{
  let finishSession;
  const requests = [];
  const page=openManagementPage(url=>{
    requests.push(url);
    if(url==='/api/auth/options') return Promise.resolve(ajax(200,{}));
    if(url==='/api/manage/me') return new Promise(resolve=>{finishSession=resolve;});
    return new Promise(()=>{});
  });
  assert.equal(page.element('startup').hidden,false);
  assert.equal(page.element('auth').hidden,true);
  assert.equal(page.element('shell').hidden,true);
  finishSession(ajax(200,{can_manage:true,username:'admin'}));
  await turn();
  assert.equal(page.element('startup').hidden,true);
  assert.equal(page.element('shell').hidden,false);
  assert.equal(page.element('loading').hidden,false);
  assert.equal(page.element('inventory-panel').hidden,true);
  assert.equal(page.element('overview-3d-panel').hidden,false);
  assert.equal(requests.filter(url=>url.startsWith('/api/manage/cameras')).length,1);
});

test('session timeout shows retry and unauthorized retry opens login',async()=>{
  let attempts=0;
  const page=openManagementPage((url,options)=>{
    if(url==='/api/auth/options') return Promise.resolve(ajax(200,{}));
    if(++attempts===2) return Promise.resolve(ajax(401,{}));
    return new Promise((resolve,reject)=> {
      options.signal.addEventListener('abort',()=>reject(new Error('aborted')));
    });
  });
  for(const timeout of page.timers.values()) timeout();
  await turn();
  assert.equal(page.element('startup-retry').hidden,false);
  assert.match(page.element('startup-status').textContent,/超时/);
  await page.element('startup-retry').onclick();
  assert.equal(page.element('startup').hidden,true);
  assert.equal(page.element('auth').hidden,false);
});

test('overview role can open 3D command-screen module and postMessage navigates to cameras view',async()=>{
  const requests = [];
  const page = openManagementPage(url => {
    requests.push(url);
    if (url === '/api/auth/options') return Promise.resolve(ajax(200, {}));
    if (url === '/api/manage/me') return Promise.resolve(ajax(200, {can_manage:false, can_overview:true, username:'ops'}));
    return Promise.resolve(ajax(200, {
      rows:[], total:0, summary:{total:0, sites:0, healthy:0, offline:0, incomplete:0, unlaunched:0, machines:0, machines_online:0},
      brands:[], sites:[], order_sites:[], terminals:[], unlaunched_plots:[],
      options:{projects:[], plots:[], sub_plots:[], brands:[], scenes:[]},
    }));
  });
  await turn();
  await turn();
  assert.equal(page.element('system-menu').hidden, true);

  // Admin-only module stays blocked for overview role
  const adminBtn = {
    dataset: { module: 'department-plots' },
    textContent: '地块与飞书部门',
    classList: { add(){}, remove(){} },
    closest: () => null,
  };
  page.docListeners.get('click')({ target: { closest: () => adminBtn } });
  assert.equal(page.element('module-host').dataset.current, undefined);

  // Public 3D command screen module opens with fullscreen & dark-module styling
  const cmdBtn = {
    dataset: { module: 'command-screen', publicModule: '1' },
    textContent: '3D 态势大屏',
    childNodes: [{}, { textContent: '3D 态势大屏' }],
    classList: { add(){}, remove(){} },
    closest: () => null,
  };
  page.docListeners.get('click')({ target: { closest: () => cmdBtn } });
  assert.equal(page.element('module-host').dataset.current, 'command-screen');
  assert.equal(page.element('module-host').hidden, false);
  assert.equal(page.element('module-host').classList.contains('dark-module'), true);
  assert.equal(page.element('breadcrumb').textContent, '3D 态势大屏');
  const iframe = page.createdElements.find(el => el.tag === 'iframe');
  assert.equal(iframe.src, './command-screen.html');
  assert.equal(iframe.allowFullscreen, true);
  assert.equal(iframe.attrs.allow, 'fullscreen');

  // Same-origin postMessage drills down to cameras ledger with plot & status filters
  page.winListeners.get('message')({
    origin: 'http://localhost:8000',
    data: { type: 'command-screen:navigate', view: 'cameras', plot: '俊发城', status: 'offline' },
  });
  await turn();
  assert.equal(page.element('module-host').hidden, true);
  assert.equal(page.element('module-host').classList.contains('dark-module'), false);
  assert.equal(page.element('plot').value, '俊发城');
  assert.equal(page.element('status-filter').value, 'offline');
  const lastCamReq = requests.filter(u => u.startsWith('/api/manage/cameras')).pop();
  assert.match(lastCamReq, /plot=%E4%BF%8A%E5%8F%91%E5%9F%8E/);
  assert.match(lastCamReq, /status=offline/);
});

function openTwinDisplay(search = '') {
  const elements = new Map();
  function element(id) {
    if (!elements.has(id)) {
      const classes = new Set();
      elements.set(id, {
        id,
        hidden: false,
        innerHTML: '',
        textContent: '',
        title: '',
        value: '',
        dataset: {},
        children: [],
        style: {},
        classList: {
          toggle(cls, force) { const next = force === undefined ? !classes.has(cls) : !!force; if (next) classes.add(cls); else classes.delete(cls); return next; },
          add(cls) { classes.add(cls); },
          remove(cls) { classes.delete(cls); },
          contains(cls) { return classes.has(cls); },
        },
        addEventListener() {},
        querySelector() { return { onclick: null }; },
        querySelectorAll() { return []; },
        setAttribute() {},
        showModal() {},
        close() {},
      });
    }
    return elements.get(id);
  }
  const win = {};
  const ctx = {
    window: win,
    globalThis: win,
    location: { search },
    URLSearchParams,
    Intl,
    Date,
    setInterval() { return 1; },
    setTimeout() { return 1; },
    document: {
      getElementById: element,
      querySelectorAll: () => [],
      addEventListener() {},
      fullscreenElement: null,
    },
  };
  runInNewContext(readFileSync(require.resolve('../management_web/twin-display.js'), 'utf8'), ctx);
  runInNewContext(readFileSync(require.resolve('../management_web/overview-3d.js'), 'utf8'), ctx);
  return { element, win, ctx };
}

test('twin display hides online rate and health metrics by default and restores them with ?show_health=1', () => {
  const snapshot = {
    summary: {
      total: 100, healthy: 47, offline: 40, offline_total: 40, incomplete: 10, unknown: 3,
      machines: 10, machines_online: 9,
      inspection_day: {
        detected: 20, awaiting: 1, processing: 10, closed: 9,
        types: { '公区环境卫生': 18 },
        alerts: Array.from({ length: 6 }, (_, i) => ({
          plot: `小区${i + 1}`, point: `点位${i + 1}`, name: '公区环境卫生', at: '2026-12-21 16:00:00', alarms: 3,
        })),
      },
    },
    sites: Array.from({ length: 6 }, (_, i) => ({
      plot: `小区${i + 1}`, total: (i + 1) * 50, healthy: i * 10, offline: 40, offline_total: 40,
      incomplete: 0, unknown: 0, unlaunched: 0, pending_events: 10 - i, peak_alarms: 3,
      sub_plots: ['A区'], machines: [{ id: `m${i}`, online: true }],
    })),
  };

  const hiddenMode = openTwinDisplay('');
  hiddenMode.win.Overview3D.init({});
  hiddenMode.win.Overview3D.update(snapshot, {});
  assert.equal(hiddenMode.win.TwinDisplay.hideHealthMetrics, true);
  assert.equal(hiddenMode.element('overview-3d-panel').classList.contains('twin-hide-health'), true);
  assert.equal(hiddenMode.element('twin-health').hidden, true);
  assert.match(hiddenMode.element('twin-kpi').innerHTML, /设备在线率.*今日分析成功率/);
  assert.doesNotMatch(hiddenMode.element('ov3d-kpis').innerHTML, /在线率|掉线告警/);
  assert.doesNotMatch(hiddenMode.element('ov3d-plot-list').innerHTML, /\(\d+\.\d+%\)|掉线/);
  assert.match(hiddenMode.element('ov3d-plot-list').innerHTML, /300.*路/);
  assert.equal((hiddenMode.element('twin-live').innerHTML.match(/class="twin-incident"/g) || []).length, 3);
  assert.equal((hiddenMode.element('twin-ranking').innerHTML.match(/data-site-name=/g) || []).length, 5);

  const visibleMode = openTwinDisplay('?show_health=1');
  visibleMode.win.Overview3D.init({});
  visibleMode.win.Overview3D.update(snapshot, {});
  assert.equal(visibleMode.win.TwinDisplay.hideHealthMetrics, false);
  assert.equal(visibleMode.element('overview-3d-panel').classList.contains('twin-hide-health'), false);
  assert.equal(visibleMode.element('twin-health').hidden, false);
  assert.match(visibleMode.element('twin-kpi').innerHTML, /在线率.*54\.02/);
  assert.match(visibleMode.element('ov3d-kpis').innerHTML, /在线率/);
  assert.match(visibleMode.element('ov3d-kpis').innerHTML, /掉线告警/);
  assert.equal((visibleMode.element('twin-live').innerHTML.match(/class="twin-incident"/g) || []).length, 3);
  assert.equal((visibleMode.element('twin-ranking').innerHTML.match(/data-site-name=/g) || []).length, 5);
});

test('project layer sums counts, retains unmapped sites and deduplicates terminals', () => {
  const {projectLayer}=require('../management_web/overview-3d.js');
  const sites=['甲','乙','丙'].map((plot,i)=>({plot,project:'项目一',total:i+1,
    machines:[{id:1}],daily_analysis:{success:1,total:i+1},pending_events:i}));
  const result=projectLayer([...sites,{plot:'丁',project:'项目二',total:4},{plot:'戊',total:1}],
    {甲:{lng:102,lat:24},乙:{lng:104,lat:26}});
  assert.equal(result.sites.length,3);
  const first=result.sites[0];
  assert.deepEqual([first.total,first.machines.length,first.rounds,first.success,first.pending_events],[6,1,6,3,3]);
  assert.equal(result.coords['项目一'].lng,103);
  assert.equal(result.coords['项目一'].lat,25);
  assert.equal(result.coords['项目二'].lng,undefined);
  assert.deepEqual(result.sites[2].members,['戊']);
  assert.equal(sites[0].plot,'甲');
});

test('scene analysis uses per-tag counts and links the exact rule code to the camera list',async()=>{
  const {win,element}=openTwinDisplay('');
  let clicked;
  element('scene').value='tag:R1';
  win.Overview3D.init({onMetric:key=>{clicked=key}});
  win.Overview3D.update({sites:[],options:{tags:{R1:"火灾",R2:"淹水"}},summary:{
    total:0,healthy:0,offline:0,offline_total:0,unknown:0,incomplete:0,machines_online:0,machines:0,
    inspection_day:{detected:1,closed:0,processing:1,awaiting:0,types:{火灾:1,淹水:1},
      analysis:{火灾:{normal:5,violation:2,uncertain:3,failed:4}},coverage:{火灾:7,淹水:1}}
  }},{});
  assert.match(element('twin-frequency').innerHTML,/7 台/);
  assert.match(element('twin-frequency').innerHTML,/5 \/ 2/);
  element('twin-tag-detail').onclick();
  const html=element('twin-body').innerHTML;
  assert.match(html,/今日场景分析 · 1 条事件/);
  assert.match(html,/火灾.*<td>7<\/td><td>14<\/td>/);
  assert.match(html,/淹水.*<td>1<\/td><td>—<\/td>/);
  await element('twin-body').onclick({target:{closest:()=>({dataset:{tag:"tag:R1"}})}});
  assert.equal(clicked,'tag:R1');
});

test('frame savings show weighted totals and sort plot details by the selected KPI', () => {
  const {element,win}=openTwinDisplay();
  const kpi=element('twin-kpi');
  kpi.children=Array.from({length:8},()=>({}));
  const body=element('twin-body'), table={}, search={value:''};
  body.querySelector=()=>({querySelector:key=>key==='input'?search:table,querySelectorAll:()=>[]});
  const snapshot={summary:{total:2,healthy:2,daily_analysis:{total:90,success:85,unchanged:10}},
    sites:[{plot:'甲',total:1,healthy:1,daily_analysis:{total:89,success:84,unchanged:6}},
           {plot:'乙',total:1,healthy:1,daily_analysis:{total:1,success:1,unchanged:4}}]};
  win.TwinDisplay.update(snapshot,{},()=>{},()=>{});
  assert.match(kpi.innerHTML,/今日画面跳过率.*10.00.*今日节省 AI 调用.*>10</);
  kpi.children[4].onclick();
  assert.match(table.innerHTML,/乙.*80.00%.*甲.*6.32%/);
  assert.match(table.innerHTML,/data-skip-index="1">4 · 查看对比/);
  kpi.children[5].onclick();
  assert.match(table.innerHTML,/甲.*乙/);
  search.value='乙';search.oninput();
  assert.doesNotMatch(table.innerHTML,/甲/);
});

test('clicking the saved count opens only the selected plot and renders both shots', async () => {
  const {element,win,ctx}=openTwinDisplay();
  const kpi=element('twin-kpi');
  kpi.children=Array.from({length:8},()=>({}));
  const node=()=>({children:[],append(...els){this.children.push(...els)},focus(){},replaceChildren(){this.children=[]}});
  const pair=node(), picker=node(), back=node(), status=node(), search={value:''};
  picker.children=[node(),{add(){}},node()];
  const page={querySelector:key=>({'button':back,'b':node(),'[role=status]':status,'.skip-pair':pair,'.skip-selector':picker})[key],
              remove(){this.isConnected=false}};
  const panel={querySelector:key=>key==='input'?search:node(),querySelectorAll:()=>[],after(el){el.isConnected=true}};
  element('twin-body').querySelector=()=>panel;
  ctx.document.createElement=tag=>tag==='section'?page:node();
  ctx.Option=class {};ctx.Image=class {};
  let request;
  ctx.fetch=async url=>{
    request=url;
    return {ok:true,json:async()=>({rows:[{id:'cam1',seq:13,at:300,count:1,baseline:{seq:12,at:200}}]})};
  };
  const daily_analysis={total:75047,success:70000,unchanged:1};
  win.TwinDisplay.update({summary:{total:1,healthy:1,daily_analysis},
    sites:[{plot:'甲',total:1,healthy:1,daily_analysis}]},{},()=>{},()=>{});
  assert.match(kpi.innerHTML,/&#60;0.01/);
  kpi.children[5].onclick();
  const trigger={dataset:{skipIndex:'0'},focus(){}};
  panel.onclick({target:{closest:()=>trigger}});
  await turn();
  assert.equal(request,'/api/manage/camera-skips?plot='+encodeURIComponent('甲'));
  assert.equal(pair.children.length,2);
  assert.match(pair.children[0].children[1].src,/cam1\/rounds\/12\/image\?at=200/);
  assert.match(pair.children[1].children[1].src,/cam1\/rounds\/13\/image\?at=300/);
  back.onclick();
  assert.equal(panel.hidden,false);
});

test('only start Feishu once for an expired session, never on denied access', async()=>{
  const redirects=[], memory=new Map();
  const opts={replace:url=>redirects.push(url), sessionStorage:{
    getItem:k=>memory.get(k)??null,setItem:(k,v)=>memory.set(k,v)
  }};
  function visit(status) {
    const page=openManagementPage(async url=>url==='/api/auth/options'
      ?ajax(200,{point_feishu:true}):ajax(status,{}), opts);
    page.element('feishu-login').href='/api/auth/feishu/login';
    return page;
  }
  visit(403); await turn();
  assert.equal(redirects.length,0);
  visit(401); await turn();
  assert.deepEqual(redirects,['/api/auth/feishu/login']);
  const page=visit(401); await turn();
  assert.equal(redirects.length,1);
  assert.equal(page.element('auth').hidden,false);
});
