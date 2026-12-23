const { test } = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');

const Engine = require('../management_web/command-screen-3d.js');
const kunmingGeo = JSON.parse(
  readFileSync(path.join(__dirname, '..', 'web', 'data', 'kunming.geojson'), 'utf8')
);

test('filterGeography excludes 6 rural districts and retains 8 core Kunming districts', () => {
  const filtered = Engine.filterGeography(kunmingGeo);
  assert.equal(filtered.features.length, 8);
  const names = new Set(filtered.features.map(f => f.properties.name));
  for (const expected of ['五华区', '盘龙区', '官渡区', '西山区', '呈贡区', '富民县', '嵩明县', '安宁市']) {
    assert.ok(names.has(expected), `missing district ${expected}`);
  }
  assert.ok(!names.has('东川区'));
  assert.ok(!names.has('石林彝族自治县'));
});

test('buildWorldGeo produces normalized world geometry with valid unit outward wall normals', () => {
  const world = Engine.buildWorldGeo(kunmingGeo);
  assert.equal(world.districts.length, 8);
  for (const dist of world.districts) {
    assert.ok(dist.polygons.length > 0, `${dist.name} has polygons`);
    assert.ok(dist.walls.length > 0, `${dist.name} has extruded walls`);
    assert.equal(dist.centroid.length, 2);
    assert.ok(Number.isFinite(dist.centroid[0]) && Number.isFinite(dist.centroid[1]));
    for (const w of dist.walls) {
      const len = Math.hypot(w.nx, w.ny);
      assert.ok(Math.abs(len - 1) < 1e-6, `unit normal expected, got ${len}`);
    }
  }
  // North should have larger +Y than South, East larger +X than West
  const [xW, yS] = world.toWorld(102.5, 24.8);
  const [xE, yN] = world.toWorld(103.0, 25.3);
  assert.ok(xE > xW, '+X points East');
  assert.ok(yN > yS, '+Y points North');
});

test('makeProjector and unprojectGround round-trip accurately across camera angles', () => {
  const configs = [
    { yaw: 0, pitch: 0.72, zoom: 1.4, targetX: 0, targetY: 0 },
    { yaw: -0.42, pitch: 0.58, zoom: 2.1, targetX: 25, targetY: -18 },
    { yaw: 1.15, pitch: 1.25, zoom: 0.9, targetX: -30, targetY: 40 },
  ];
  const samples = [
    [0, 0],
    [40, -25],
    [-65, 52],
    [15, 70],
  ];
  for (const cfg of configs) {
    const cam = Engine.createCamera(cfg);
    const proj = Engine.makeProjector(cam, 1440, 860);
    for (const [wx, wy] of samples) {
      const sp = proj.project(wx, wy, 0);
      const back = proj.unprojectGround(sp.x, sp.y);
      assert.ok(back, 'unprojectGround returned coordinates');
      assert.ok(Math.abs(back[0] - wx) < 1e-4, `X round-trip mismatch: ${back[0]} vs ${wx}`);
      assert.ok(Math.abs(back[1] - wy) < 1e-4, `Y round-trip mismatch: ${back[1]} vs ${wy}`);
    }
    // Positive Z must project visually higher (smaller screen Y) than Z=0
    const ground = proj.project(cfg.targetX, cfg.targetY, 0);
    const elevated = proj.project(cfg.targetX, cfg.targetY, 30);
    assert.ok(elevated.y < ground.y, '+Z rises upward on screen');
  }

  // With yaw=0, North (+Y) projects visually above South (-Y)
  const northProj = Engine.makeProjector(Engine.createCamera({ yaw: 0, pitch: 0.75 }), 1280, 720);
  assert.ok(northProj.project(0, 50, 0).y < northProj.project(0, -50, 0).y);
  // Dragging left (dx < 0 -> negative dYaw) moves front-half terrain (-Y) to the left (smaller screen X)
  const leftYawProj = Engine.makeProjector(Engine.createCamera({ yaw: -0.2, pitch: 0.75 }), 1280, 720);
  assert.ok(leftYawProj.project(0, -50, 0).x < northProj.project(0, -50, 0).x);
});

test('declusterPlots separates identical coordinates while keeping anchors intact', () => {
  const input = [
    { plot: '地块A', wx: 10, wy: 20, total: 120, offline: 15 },
    { plot: '地块B', wx: 10, wy: 20, total: 80, offline: 3 },
    { plot: '地块C', wx: 10, wy: 20, total: 40, offline: 0 },
    { plot: '地块D', wx: 10.5, wy: 20.2, total: 60, offline: 8 },
  ];
  const out = Engine.declusterPlots(input, 7.0);
  assert.equal(out.length, 4);
  for (const item of out) {
    assert.ok(Math.abs(item.origX - 10) <= 0.6);
    assert.ok(Math.abs(item.origY - 20) <= 0.3);
  }
  for (let i = 0; i < out.length; i++) {
    for (let j = i + 1; j < out.length; j++) {
      const d = Math.hypot(out[i].wx - out[j].wx, out[i].wy - out[j].wy);
      assert.ok(d >= 6.8, `plots ${out[i].plot} & ${out[j].plot} too close: ${d}`);
    }
  }
});

test('pillarMetrics computes stacked segments and primary alert status accurately', () => {
  const mixed = Engine.pillarMetrics({
    total: 100, healthy: 70, offline: 20, incomplete: 10, unlaunched: 0,
    machines: [{ id: 't1', heartbeat: '2026-12-15T00:00:00Z', online: true }],
  });
  assert.equal(mixed.segments.length, 3);
  const topZ = mixed.segments[mixed.segments.length - 1].z1;
  assert.ok(Math.abs(topZ - mixed.height) < 1e-6);
  assert.equal(mixed.primary, 'offline');

  const unlaunched = Engine.pillarMetrics({
    total: 50, healthy: 0, offline: 0, incomplete: 0, unlaunched: 50, machines: [],
  });
  assert.equal(unlaunched.primary, 'unlaunched');
  assert.equal(unlaunched.segments.length, 1);

  const termOffline = Engine.pillarMetrics({
    total: 80, healthy: 78, offline: 2, incomplete: 0, unlaunched: 0,
    machines: [{ id: 't2', heartbeat: '2026-12-15T00:00:00Z', online: false }],
  });
  assert.equal(termOffline.hasOfflineTerminal, true);
  assert.equal(termOffline.primary, 'offline');
});

test('jade, light, and dark 3D themes expose consistent palettes and wall shading', () => {
  assert.ok(Engine.THEMES.jade && Engine.THEMES.light && Engine.THEMES.dark);
  assert.equal(Engine.THEMES.jade.palette.healthy.hex, '#2dd8aa');
  assert.equal(Engine.THEMES.light.palette.healthy.hex, '#138770');
  assert.equal(Engine.THEMES.light.palette.offline.hex, '#cf6658');
  for (const theme of [Engine.THEMES.jade, Engine.THEMES.light, Engine.THEMES.dark]) {
    const rgb = theme.wallRgb(0.6);
    assert.equal(rgb.length, 3);
    assert.ok(rgb.every(v => v >= 0 && v <= 255));
  }
});

test('district layout spreads dense project and plot anchors without crossing district borders',()=>{
  const world=Engine.buildWorldGeo(kunmingGeo);
  for(const name of ['盘龙区','官渡区']){
    const district=world.districts.find(d=>d.name===name);
    for(const projects of [true,false]){
      const markers=Array.from({length:12},(_,i)=>({plot:String(i),wx:0,wy:0,
        ...(projects?{boundaryName:name,members:['test']}:{district:name})}));
      const result=Engine.districtLayout(markers,world.districts);
      assert.equal(result.length,12);
      for(const p of result){
        assert.ok(Engine.clearance(district,p.wx,p.wy)>0);
        assert.ok(p.gap>8);
        assert.deepEqual([p.origX,p.origY],[0,0]);
      }
      assert.deepEqual(Engine.districtLayout(markers.slice().reverse(),world.districts).reverse()
        .map(p=>[p.wx,p.wy]),result.map(p=>[p.wx,p.wy]));
    }
  }
});
test('district clearance excludes holes and includes detached polygons',()=>{
  const square=(x,w)=>[[x,x],[x+w,x],[x+w,x+w],[x,x+w],[x,x]];
  const d={polygons:[[square(0,50),square(10,20)],[square(60,10)]]};
  assert.ok(Engine.clearance(d,20,20)<0);
  assert.ok(Engine.clearance(d,65,65)>0);
  assert.equal(Engine.clearance(d,40,40),10);
});

test('project focus includes every district once and falls back safely for missing locations',()=>{
  const world=Engine.buildWorldGeo(kunmingGeo);
  const sites=['A','B','C'].map(plot=>({plot}));
  const coords={A:{district:'盘龙区'},B:{district:'昆明市盘龙区'},C:{district:'官渡区'}};
  const names=()=>Engine.projectDistricts(world,sites,coords).map(d=>d.name);
  assert.deepEqual(names(),['盘龙区','官渡区']);
  coords.C={district:'盘龙区'};
  assert.deepEqual(names(),['盘龙区']);
  assert.deepEqual(Engine.projectDistricts(world,sites,{}),[]);
  assert.deepEqual(Engine.projectDistricts(world,sites,{A:{lng:102.748,lat:25.095}}).map(d=>d.name),['盘龙区']);
  assert.ok(world.districts.length>2);
});

test('only Yitianfeng parcels 2 and 3 use architectural plot markers',()=>{
  for(const name of ['逸天峰2、3地块','逸天峰２，３地块','逸天峰2地块','逸天峰3号地块'])assert.ok(Engine.ytfLot(name));
  for(const name of ['逸天峰1地块','逸天峰4地块','逸天峰1、4地块','逸天峰１，４地块','逸天峰12地块','其他2地块','逸天峰项目'])assert.equal(Engine.ytfLot(name),0);
});

test('map cache only reuses coordinates and never retains previous counters or theme',()=>{
  const stage=Object.assign(Object.create(Engine.Kunming3DStage.prototype),{
    world:Engine.buildWorldGeo(kunmingGeo),theme:Engine.THEMES.jade,paused:true,cam:Engine.createCamera(),
  });
  const coords={A:{district:'盘龙区',lng:102.75,lat:25.11}};
  stage.setData([{plot:'A',total:10,healthy:10}],coords);
  const layout=stage._positions;
  stage.setData([{plot:'A',total:10,offline:10}],coords);
  assert.strictEqual(stage._positions,layout);
  assert.equal(stage.plots[0].metrics.primary,'offline');
  stage.setTheme('light');
  assert.strictEqual(stage._positions,layout);
  assert.equal(stage.plots[0].metrics.segments[0].color.hex,Engine.THEMES.light.palette.offline.hex);
  coords.A.lng=102.76;
  stage.setData([{plot:'A',total:10,healthy:10}],coords);
  assert.notStrictEqual(stage._positions,layout);
  assert.equal(stage.plots[0].lng,102.76);
});

test('paused map and settled camera stop drawing, return uses shortest orbit',()=>{
  let scheduled=0,drawn=0;
  const stage=Object.assign(Object.create(Engine.Kunming3DStage.prototype),{
    cam:Engine.createCamera({yaw:Math.PI*34+.2}),_pointers:new Map(),
    _requestDraw(){scheduled++},_render(){drawn++},
  });
  stage.flyTo({yaw:-.2});
  assert.ok(Math.abs(stage.flyTarget.yaw-stage.cam.yaw)<.5);
  for(let t=16;t<=640&&stage.flyTarget;t+=16)stage._loop(t);
  assert.equal(stage.flyTarget,null);
  assert.equal(scheduled,drawn);
  const settled=drawn;
  stage.setPaused(true);
  stage._loop(720);
  assert.equal(drawn,settled);
});

test('estate uses scoped batches, cancels stale reads and keeps only the latest plot',async()=>{
  const nodes=new Map();
  function el(key){
    if(key && nodes.has(key))return nodes.get(key);
    const node={
      value:'',dataset:{},style:{setProperty(){}},classList:{toggle(){}},
      querySelector:el,querySelectorAll:()=>[],addEventListener(){},append(){},
      replaceChildren(){},setAttribute(){},getContext:()=>({clearRect(){}}),
    };
    if(key)nodes.set(key,node);
    return node;
  }
  const document={createElement:()=>el(),createDocumentFragment:()=>el(),getElementById:el,addEventListener(){}};
  const window={};
  require('node:vm').runInNewContext(readFileSync(require.resolve('../management_web/estate.js'),'utf8'),{
    window,document,URLSearchParams,AbortController,ResizeObserver:class{observe(){}},
    requestAnimationFrame(){},cancelAnimationFrame(){},
  });
  const {open,close}=window.EstateView;
  el('sub-plot').value='__none__';el('scene').value='tag:火灾';el('brand').value='海康';el('project').value='P';
  let aborted=false;
  const previous=open({plot:'A'},(_,signal)=>new Promise(resolve=>{
    signal.addEventListener('abort',()=>{aborted=true;resolve({rows:[],total:0})});
  }),()=>{},{});
  assert.equal(el('#ev-loading').hidden,false);
  const requests=[];
  await open({plot:'B'},async url=>{
    const params=Object.fromEntries(new URL(url,'https://example.org').searchParams);
    requests.push(params);
    const start=(Number(params.page)-1)*Number(params.size);
    return {rows:Array.from({length:Math.min(500,501-start)},(_,i)=>({id:start+i,name:'5栋',tags:['火灾']})),total:501};
  },()=>{},{});
  await previous;
  assert.equal(aborted,true);
  assert.equal(requests.length,2);
  assert.deepEqual(requests[0],{plot:'B',project:'P',brand:'海康',sub_plot:'',scene:'tag:火灾',size:'500',page:'1',include_stats:'false',estate:'true'});
  assert.equal(requests[1].page,'2');
  assert.equal(el('#ev-loading').hidden,true);
  assert.match(el('#ev-count').textContent,/501 个点位/);
  el('#ev-search').oninput({target:{value:'淹水'}});
  assert.match(el('#ev-count').textContent,/0 个点位/);
  close();
});

test('cruising renders the first frame immediately on initial load and resume',()=>{
  let drawn=0;
  const stage=Object.assign(Object.create(Engine.Kunming3DStage.prototype),{
    autoOrbit:true,_pointers:new Map(),resize(){},_requestDraw(){},_stepPhysics(){},_render(){drawn++},
  });
  stage._loop(20);
  assert.equal(drawn,1);
  stage._loop(36);
  assert.equal(drawn,1);
  stage._loop(53);
  assert.equal(drawn,2);
  stage.setPaused(true);
  stage.setPaused(false);
  stage._loop(120);
  assert.equal(drawn,3);
});
