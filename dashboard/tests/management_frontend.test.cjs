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

function openManagementPage(fetch) {
  const elements = new Map();
  function element(id) {
    if (!elements.has(id)) elements.set(id, {
      hidden: ['auth', 'shell', 'startup-retry'].includes(id), dataset:{}, value:'',
      classList:{toggle(){}}, addEventListener(){}, replaceChildren(){}, close(){}, setAttribute(){}
    });
    return elements.get(id);
  }
  const timers = new Map();
  runInNewContext(readFileSync(require.resolve('../management_web/admin.js'),'utf8'), {
    document:{getElementById:element, addEventListener(){}, querySelector:element, querySelectorAll:()=>[]},
    location:{search:''}, fetch, AbortController, URLSearchParams,
    setTimeout(fn){const key=Symbol();timers.set(key,fn);return key;},
    clearTimeout(key){timers.delete(key);},
  });
  return {element, timers};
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
