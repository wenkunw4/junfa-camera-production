const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

function setup() {
  const elements = new Map();
  function el(selector) {
    if (!elements.has(selector)) elements.set(selector, {
      innerHTML: '', textContent: '', value: '', hidden: true, dataset: {}, listeners: {},
      classList: { toggle() {}, add() {}, remove() {}, contains() { return false; } },
      addEventListener(type, handler) { this.listeners[type] = handler; },
      querySelectorAll() { return []; }, querySelector() { return null; },
    });
    return elements.get(selector);
  }
  const requests = [];
  const context = vm.createContext({
    document: { querySelector: el, querySelectorAll: () => [], addEventListener() {}, body: el('body'), documentElement: el('html') },
    fetch(url) { return new Promise((resolve,reject) => requests.push({url, resolve, reject})); },
    URLSearchParams, AbortController, FormData, setTimeout, clearTimeout,
    setInterval() { return 1; }, clearInterval() {}, addEventListener() {},
    requestAnimationFrame() {}, cancelAnimationFrame() {}, console,
  });
  for (const name of ['map.js', 'charts.js']) {
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../web', name), 'utf8'), context);
  }
  const source = fs.readFileSync(path.join(__dirname, '../web/app.js'), 'utf8');
  vm.runInContext(source.slice(0, source.lastIndexOf('boot().catch')), context);
  vm.runInContext('state.geo = {}; renderPanels = () => {}; drawMap = () => {}; loadFreshness = async () => {};', context);
  return { context, el, requests, run: js => vm.runInContext(js, context) };
}
function respond(request, data) { request.resolve({status:200,ok:true,json:async () => data}); }
function rows(id) { return {rows:[{record_id:id,location:id,source_id:1}],total:1,page:1,size:40}; }

test('late dashboard response cannot replace newest filter result even if abort is ignored', async () => {
  const h=setup();
  const old=h.run('state.filters.std_site="A"; load()');
  const fresh=h.run('state.filters.std_site="B"; load()');
  respond(h.requests[1], {tag:'B'}); await fresh;
  respond(h.requests[0], {tag:'A'}); await old;
  assert.equal(h.run('state.data.tag'),'B');
  assert.equal(h.el('#apply').textContent,'查询');
});

test('late drawer response cannot replace the selected site', async () => {
  const h=setup();
  const first=h.run('openDrawer({site_id:1,sub_site:"A"})');
  const second=h.run('openDrawer({site_id:2,sub_site:"B"})');
  assert.match(h.requests[0].url,/site_id=1/);
  assert.match(h.requests[1].url,/site_id=2/);
  respond(h.requests[1], rows('B-result')); await second;
  respond(h.requests[0], rows('A-result')); await first;
  assert.match(h.el('#drawer-body').innerHTML,/B-result/);
  assert.doesNotMatch(h.el('#drawer-body').innerHTML,/A-result/);
});

test('tab switching invalidates older drawer responses', async () => {
  const h=setup();
  const first=h.run('openDrawer({site_id:1,sub_site:"A"})');
  const second=h.run('state.dtab="orders"; renderDrawer()');
  respond(h.requests[1],{rows:[{order_no:'ORDER-B'}],total:1,page:1,size:40}); await second;
  respond(h.requests[0], rows('RECORD-A')); await first;
  assert.match(h.el('#drawer-body').innerHTML,/ORDER-B/);
  assert.doesNotMatch(h.el('#drawer-body').innerHTML,/RECORD-A/);
});

test('closing drawer prevents late response from rendering', async () => {
  const h=setup();
  const pending=h.run('openDrawer({site_id:1,sub_site:"A"})');
  h.run('closeDrawer()');
  respond(h.requests[0],rows('late-result')); await pending;
  assert.equal(h.el('#drawer').hidden,true);
  assert.doesNotMatch(h.el('#drawer-body').innerHTML,/late-result/);
});

test('changing draft standard site does not silently change applied filters', () => {
  const h=setup();
  h.run('state.options={sites:[]}; state.filters.std_site="A";');
  h.el('#f-standard').value='B';
  h.el('#f-standard').listeners.change();
  assert.equal(h.run('state.filters.std_site'),'A');
});

test('scene draft limits site choices without changing the applied query', () => {
  const h=setup();
  h.run(`state.options={sites:[
    {id:1,project:'same-project',std_site:'A',sub_site:'地块甲',scenes:['环境类']},
    {id:2,project:'same-project',std_site:'A',sub_site:'地块乙',scenes:['秩序类']},
    {id:3,project:'same-project',std_site:'B',sub_site:'地块丙',scenes:['秩序类']}]};
    state.filters={scene:'环境类',site_id:1};`);
  h.el('#f-standard').value='A';h.el('#f-scene').value='秩序类';h.el('#f-sub').value='1';
  h.el('#f-scene').listeners.change();
  assert.match(h.el('#f-sub').innerHTML,/地块乙/);
  assert.doesNotMatch(h.el('#f-sub').innerHTML,/地块甲|地块丙| selected/);
  assert.equal(h.run('state.filters.scene'),'环境类');
  assert.equal(h.run('state.filters.site_id'),1);
});

test('point table never falls back to another site', () => {
  const h=setup();
  const html=h.run('tablePoints({sites:[{site_id:2,points:[{code:"SECRET"}]}],days:7},{site_id:1})');
  assert.doesNotMatch(html,/SECRET/);
  assert.match(html,/没有点位/);
});

test('photo URL includes source identity and filters are carried into exports', () => {
  const h=setup();
  assert.match(h.run('thumbs({record_id:"R",source_id:7,photo_tokens:"[1]"})'),/source_id=7/);
  h.run('state.filters.site_id="4"; state.detail={min_level:"4", keyword:"门口"};');
  const html=h.run('detailTools("records",{site_id:4,...state.detail})');
  assert.match(html,/export\/records\?/);
  assert.match(html,/min_level=4/);
  assert.match(html,/site_id=4/);
});

test('failed query keeps last snapshot and blocks misleading drilldown', async () => {
  const h=setup(); h.run('state.data={tag:"previous"};');
  const pending=h.run('load()'); h.requests[0].reject(new Error('offline')); await pending;
  assert.equal(h.run('state.data.tag'),'previous');
  assert.equal(h.run('state.dataError'),true);
  await h.run('openDrawer({site_id:2,sub_site:"B"})');
  assert.equal(h.requests.length,1);
  h.run('clearTimeout(toast._t)');
});


test('site list search and exception sort preserve source data', () => {
  const h=setup();
  h.run('state.siteSearch="A"; state.siteSort="p_fault";');
  const result=h.run('visibleSites([{site_id:1,project:"A",p_fault:1},{site_id:2,project:"B",p_fault:9},{site_id:3,project:"A",p_fault:3}])');
  assert.deepEqual(Array.from(result, r => r.site_id),[3,1]);
});

test('single-day trend has visible markers', () => {
  const h=setup();
  assert.match(h.run('lineChart([{d:"2026-09-21",n:3}],[{key:"n",label:"巡检",color:"red"}])'),/<circle/);
});

test('map progressively reveals crowded sites when zooming and hides them again when zooming out', () => {
  const h=setup();
  h.run(`testSites=Array.from({length:5},(_,i)=>({site_id:i+1,sub_site:'地块'+i,p_total:16,records:10-i}));
    testPositions=new Map(testSites.map((s,i)=>[s.site_id,[300+i*35,300]]));
    testBounds={left:0,top:0,right:4000,bottom:900};`);
  const visibleAt = k => Array.from(h.run(`layoutSites(testSites,testPositions,{k:${k},x:0,y:${300-300*k}},testBounds)`),r=>r.site.site_id);
  const small=visibleAt(.5), medium=visibleAt(2), large=visibleAt(6);
  assert.ok(small.length<medium.length);
  assert.ok(medium.length<large.length);
  assert.equal(large.length,5);
  assert.deepEqual(visibleAt(.5),small);
});

test('map omits offscreen sites and re-evaluates collisions after panning', () => {
  const h=setup();
  h.run(`testSites=[{site_id:1,sub_site:'A',records:20},{site_id:2,sub_site:'B',records:10}];
    testPositions=new Map([[1,[100,150]],[2,[180,150]]]);
    testBounds={left:0,top:0,right:400,bottom:300};`);
  assert.deepEqual(Array.from(h.run('layoutSites(testSites,testPositions,{k:1,x:0,y:0},testBounds)'),r=>r.site.site_id),[1]);
  assert.deepEqual(Array.from(h.run('layoutSites(testSites,testPositions,{k:1,x:-100,y:0},testBounds)'),r=>r.site.site_id),[2]);
});

test('locating a crowded low-volume site gives it priority without mutating data', () => {
  const h=setup();
  h.run(`testSites=[{site_id:1,sub_site:'A',records:100},{site_id:2,sub_site:'B',records:1}];
    testPositions=new Map([[1,[200,150]],[2,[220,150]]]);
    testBounds={left:0,top:0,right:500,bottom:400};`);
  assert.deepEqual(Array.from(h.run('layoutSites(testSites,testPositions,{k:1,x:0,y:0},testBounds,2)'),r=>r.site.site_id),[2]);
  assert.deepEqual(Array.from(h.run('testSites'),r=>r.site_id),[1,2]);
});

test('pinch zoom anchors the midpoint, continues as one-finger pan and suppresses accidental clicks', () => {
  const h=setup();
  h.run('mapPoint=(x,y)=>[x,y]; applyView=()=>{};');
  const svg=h.el('#map');
  const pointer=(type,id,x,y)=>svg.listeners[type]({type,pointerId:id,pointerType:'touch',clientX:x,clientY:y,target:{setPointerCapture(){}}});
  pointer('pointerdown',1,100,100);pointer('pointerdown',2,200,100);
  pointer('pointermove',1,50,100);pointer('pointermove',2,250,100);
  assert.equal(h.run('state.view.k'),2);
  assert.equal(h.run('state.view.x'),-150);
  assert.equal(h.run('state.view.y'),-100);
  pointer('pointerup',2,250,100);
  pointer('pointermove',1,70,130);
  assert.equal(h.run('state.view.x'),-130);
  assert.equal(h.run('state.view.y'),-70);
  pointer('pointerup',1,70,130);
  let blocked=false;
  svg.listeners.click({preventDefault(){blocked=true},stopPropagation(){}});
  assert.equal(blocked,true);
  pointer('pointerdown',3,100,100);pointer('pointerup',3,100,100);
  blocked=false;svg.listeners.click({preventDefault(){blocked=true},stopPropagation(){}});
  assert.equal(blocked,false);
});

test('pinch limits and cancellation keep the next gesture usable', () => {
  const h=setup();h.run('mapPoint=(x,y)=>[x,y]; applyView=()=>{};');
  const svg=h.el('#map');
  const pointer=(type,id,x,y)=>svg.listeners[type]({type,pointerId:id,pointerType:'touch',clientX:x,clientY:y,target:{setPointerCapture(){}}});
  pointer('pointerdown',1,0,0);pointer('pointerdown',2,100,0);
  pointer('pointermove',2,10000,0);assert.equal(h.run('state.view.k'),16);
  pointer('pointermove',2,1,0);assert.equal(h.run('state.view.k'),.5);
  pointer('pointercancel',1,0,0);pointer('pointercancel',2,1,0);
  const x=h.run('state.view.x');
  pointer('pointerdown',3,30,30);pointer('pointermove',3,60,30);
  assert.equal(h.run('state.view.x'),x+30);
});

test('site list and map both prioritize alarm records instead of total records or streak sum', () => {
  const h=setup();
  h.run(`testSites=[{site_id:1,sub_site:'A',records:100,alarm_records:1},{site_id:2,sub_site:'B',records:5,alarm_records:5}];
    testPositions=new Map([[1,[200,150]],[2,[210,150]]]);
    testBounds={left:0,top:0,right:500,bottom:400};`);
  assert.deepEqual(Array.from(h.run('visibleSites(testSites)'),r=>r.site_id),[2,1]);
  assert.deepEqual(Array.from(h.run('layoutSites(testSites,testPositions,{k:1,x:0,y:0},testBounds)'),r=>r.site.site_id),[2]);
});

test('handled timestamp, missing values and metric detail filters are consistent', () => {
  const h=setup();
  const html=h.run(`tableRecords({rows:[{handled_at:'2026-09-22T12:45:00',handling_minutes:30}]})`);
  assert.match(html,/2026-09-22 12:45/);assert.match(html,/30 分钟/);
  assert.equal(h.run('rate(null)'),'—');assert.equal(h.run('duration(null)'),'—');
  h.run('state.detail={alarm_only:true,std_review:"resolved"}');
  assert.match(h.run('detailTools("records",state.detail)'),/alarm_only=true/);
  assert.match(h.run('detailTools("records",state.detail)'),/std_review=resolved/);
});

test('chart hover targets contain exact dates and every series including zeros',()=>{
  const h=setup();
  const html=h.run(`lineChart([{d:'2026-09-20',n:3,closed:0},{d:'2026-09-21',n:0,closed:0}],[{key:'n',label:'巡检',color:'red'},{key:'closed',label:'当前AI正常',color:'green'}],132,500)`);
  assert.match(html,/viewBox="0 0 500 132"/);
  assert.equal((html.match(/data-chart-day=/g)||[]).length,2);
  assert.match(html,/2026-09-21 巡检 0，当前AI正常 0/);
});

test('panel resizing retains a useful map area and enforces minimum and maximum widths',()=>{
  const h=setup();
  assert.equal(h.run('panelWidthLimit(100,308,1440)'),240);
  assert.equal(h.run('panelWidthLimit(900,308,1440)'),600);
  assert.equal(h.run('panelWidthLimit(600,300,900)'),328);
});

test('all-site points are globally sorted by point alarm count without mutating source data', () => {
  const h=setup();
  const html=h.run(`tablePoints({days:7,sites:[
    {site_id:1,sub_site:'A',points:[{code:'low',name:'low-point',state:'idle',point_alarm_records:1}]},
    {site_id:2,sub_site:'B',points:[{code:'high',name:'high-point',state:'live',point_alarm_records:8}]}
  ]},{site_id:null})`);
  assert.ok(html.indexOf('high-point')<html.indexOf('low-point'));
  assert.match(html,/点位报警量/);
  h.run(`globalThis.source={days:7,sites:[{site_id:1,points:[{code:'low',point_alarm_records:1},{code:'high',point_alarm_records:8}]}]};tablePoints(source,{site_id:1})`);
  assert.equal(h.run('source.sites[0].points[0].code'),'low');
});

test('district hit testing uses a native SVGPoint in legacy WebViews', () => {
  const h=setup();
  h.run(`globalThis.created=0;globalThis.checked=0;globalThis.district={polygons:[],path:{
    ownerSVGElement:{createSVGPoint(){created++;return {nativeSVGPoint:true,x:0,y:0}}},
    isPointInFill(p){if(!p.nativeSVGPoint)throw new TypeError('not SVGPoint');checked++;return p.x===25&&p.y===30}
  }};`);
  assert.equal(h.run('districtContains(district,25,30)'),true);
  assert.equal(h.run('districtContains(district,26,30)'),false);
  assert.equal(h.run('created'),1);
  assert.equal(h.run('checked'),2);
});

test('district fallback handles holes, concave boundaries and detached polygons without SVG APIs', () => {
  const h=setup();
  h.run(`globalThis.attempts=0;globalThis.district={path:{ownerSVGElement:{createSVGPoint(){return {}}},
    isPointInFill(){attempts++;throw new TypeError('unsupported')}},polygons:[
    [[[0,0],[100,0],[100,40],[40,40],[40,100],[0,100],[0,0]],[[10,10],[20,10],[20,20],[10,20],[10,10]]],
    [[[200,200],[220,200],[220,220],[200,220],[200,200]]]
  ]};`);
  assert.equal(h.run('districtContains(district,30,30)'),true);
  assert.equal(h.run('districtContains(district,15,15)'),false);
  assert.equal(h.run('districtContains(district,80,80)'),false);
  assert.equal(h.run('districtContains(district,210,210)'),true);
  assert.equal(h.run('attempts'),1);
  h.run('district.path={};district.nativeHitTestFailed=false');
  assert.equal(h.run('districtContains(district,30,30)'),true);
});

test('render failure after a successful query is not reported as stale data', async () => {
  const h=setup();h.run('drawMap=()=>{throw new TypeError("not SVGPoint")};');
  const pending=h.run('load()');respond(h.requests[0],{tag:'current'});await pending;
  assert.equal(h.run('state.data.tag'),'current');assert.equal(h.run('state.dataError'),false);
  assert.equal(h.el('#fresh').textContent,'数据已更新，页面显示异常');
  assert.equal(h.el('#toast').textContent,'页面显示异常，请刷新后重试');
  h.run('clearTimeout(toast._t)');
});

test('standard site dropdown uses original names and submits the selected parent and unique child', async () => {
  const h=setup();
  h.run(`state.options={std_sites:['标准A','标准B'],scenes:[],sites:[
    {id:1,project:'合并项目',std_site:'标准A',sub_site:'同名子地块'},
    {id:2,project:'合并项目',std_site:'标准B',sub_site:'同名子地块'}]};fillOptions();`);
  assert.match(h.el('#f-standard').innerHTML,/标准A/);assert.match(h.el('#f-standard').innerHTML,/标准B/);
  assert.doesNotMatch(h.el('#f-standard').innerHTML,/合并项目/);
  assert.match(h.el('#f-sub').innerHTML,/同名子地块（标准A）/);
  h.el('#f-standard').value='标准A';h.el('#f-standard').listeners.change();
  assert.match(h.el('#f-sub').innerHTML,/value="1"/);assert.doesNotMatch(h.el('#f-sub').innerHTML,/value="2"/);
  h.el('#f-sub').value='1';h.el('#apply').listeners.click();
  const url=new URL(h.requests[0].url,'http://test');
  assert.equal(url.searchParams.get('std_site'),'标准A');assert.equal(url.searchParams.get('site_id'),'1');
  assert.equal(url.searchParams.has('project'),false);
  const exported=h.run('detailTools("records",{})');
  assert.match(exported,/std_site=/);assert.match(exported,/site_id=1/);
  respond(h.requests[0],{});await new Promise(resolve=>setImmediate(resolve));
});

test('date inputs enforce the latest synced day and refresh when new dates become available', () => {
  const h=setup();h.run('applyDateLimit("2026-09-22")');
  assert.equal(h.el('#f-from').max,'2026-09-22');assert.equal(h.el('#f-to').max,'2026-09-22');
  assert.equal(h.el('#f-from').disabled,false);
  h.el('#f-to').value='2026-09-23';h.el('#apply').listeners.click();
  assert.equal(h.requests.length,0);assert.match(h.el('#toast').textContent,/2026-09-22/);
  h.el('#f-to').listeners.change();assert.equal(h.el('#f-to').value,'');
  h.run('applyDateLimit("2026-09-23")');h.el('#f-to').value='2026-09-23';assert.equal(h.run('datesWithinLimit()'),true);
  h.run('applyDateLimit(null)');assert.equal(h.el('#f-from').disabled,true);assert.equal(h.el('#f-to').value,'');
  assert.equal(h.run('datesWithinLimit()'),true);
  h.run('clearTimeout(toast._t)');
});

test('date scene options ignore late responses and keep applied filters until query', async () => {
  const h=setup();
  h.run(`state.options={scenes:['环境类','秩序类'],sites:[],std_sites:[],max_date:'2026-09-27'};
    state.baseOptions=state.options;applyDateLimit('2026-09-27');state.filters.scene='环境类';`);
  h.el('#f-scene').value='环境类';h.el('#f-from').value='2026-09-16';
  const old=h.run('refreshDateScenes()');
  h.el('#f-from').value='2026-09-17';const latest=h.run('refreshDateScenes()');
  assert.match(h.requests[1].url,/from=2026-09-17/);
  assert.equal(h.el('#apply').disabled,true);
  respond(h.requests[1],{scenes:['秩序类'],sites:[],std_sites:[]});await latest;
  respond(h.requests[0],{scenes:['环境类'],sites:[],std_sites:[]});await old;
  assert.equal(h.el('#f-scene').value,'');
  assert.equal(h.run('state.filters.scene'),'环境类');
  assert.equal(h.el('#apply').disabled,false);
  assert.equal(h.run('state.sceneOptionsKey'),'from=2026-09-17');
  assert.deepEqual(Array.from(h.run('state.options.scenes')),['秩序类']);
});

test('reset restores configured scenes and invalidates a pending date lookup', async () => {
  const h=setup();
  h.run(`state.options={scenes:['环境类','秩序类'],sites:[],std_sites:[],max_date:'2026-09-27'};
    state.baseOptions=state.options;applyDateLimit('2026-09-27');`);
  h.el('#f-from').value='2026-09-16';const pending=h.run('refreshDateScenes()');
  h.el('#reset').listeners.click();
  respond(h.requests[0],{scenes:[],sites:[],std_sites:[]});await pending;
  assert.deepEqual(Array.from(h.run('state.options.scenes')),['环境类','秩序类']);
  assert.equal(h.run('state.sceneOptionsKey'),'');
  assert.equal(h.el('#apply').disabled,false);
  respond(h.requests[1],{sites:[],by_scene:[],kpi:{}});
});
