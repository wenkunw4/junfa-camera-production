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

function openManagementPage(fetch, { search = '' } = {}) {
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
    location:{search, origin:'http://localhost:8000'}, fetch, AbortController, URLSearchParams,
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
