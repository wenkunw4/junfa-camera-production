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
