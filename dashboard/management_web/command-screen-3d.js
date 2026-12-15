'use strict';

/**
 * Pure-JS True 3D Kunming Extruded Terrain & Plot Pillar Engine.
 * Zero external library dependencies (runs offline at 60fps on any HiDPI Canvas).
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  if (typeof window !== 'undefined') window.CommandScreen3D = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  const HIDDEN_DISTRICTS = new Set([530113, 530115, 530125, 530126, 530128, 530129]);
  const COS_LAT = Math.cos(25.04 * Math.PI / 180);
  const SLAB_DEPTH = 19;
  const HEX_ANGLES = Array.from({ length: 6 }, (_, i) => (i * Math.PI) / 3 + Math.PI / 6);
  const HEX_UNIT = HEX_ANGLES.map(a => [Math.cos(a), Math.sin(a)]);

  const PALETTES = {
    jade: {
      healthy:    { base: [45, 216, 170],  hex: '#2dd8aa', glow: 'rgba(45, 216, 170, 0.55)',  label: '在线' },
      offline:    { base: [242, 108, 92],  hex: '#f26c5c', glow: 'rgba(242, 108, 92, 0.62)',  label: '离线' },
      incomplete: { base: [242, 182, 74],  hex: '#f2b64a', glow: 'rgba(242, 182, 74, 0.52)',  label: '信息缺失' },
      unknown: { base: [152,131,219], hex: '#9883db', glow: 'rgba(152,131,219,0.4)', label: '待确认' },
      unlaunched: { base: [126, 168, 198], hex: '#7ea8c6', glow: 'rgba(126, 168, 198, 0.42)', label: '未上线' },
    },
    light: {
      healthy:    { base: [19, 148, 122],  hex: '#138770', glow: 'rgba(19, 135, 112, 0.45)',  label: '在线' },
      offline:    { base: [212, 92, 77],   hex: '#cf6658', glow: 'rgba(207, 102, 88, 0.50)',  label: '离线' },
      incomplete: { base: [204, 146, 46],  hex: '#bb8b37', glow: 'rgba(187, 139, 55, 0.45)',  label: '信息缺失' },
      unknown: { base: [152,131,219], hex: '#9883db', glow: 'rgba(152,131,219,0.4)', label: '待确认' },
      unlaunched: { base: [104, 138, 173], hex: '#6086ad', glow: 'rgba(96, 134, 173, 0.40)',  label: '未上线' },
    },
    dark: {
      healthy:    { base: [22, 224, 180],  hex: '#16e0b4', glow: 'rgba(22, 224, 180, 0.55)',  label: '在线' },
      offline:    { base: [255, 86, 107],  hex: '#ff566b', glow: 'rgba(255, 86, 107, 0.62)',  label: '离线' },
      incomplete: { base: [247, 183, 66],  hex: '#f7b742', glow: 'rgba(247, 183, 66, 0.52)',  label: '信息缺失' },
      unknown: { base: [152,131,219], hex: '#9883db', glow: 'rgba(152,131,219,0.4)', label: '待确认' },
      unlaunched: { base: [104, 146, 188], hex: '#6892bc', glow: 'rgba(104, 146, 188, 0.42)', label: '未上线' },
    },
  };
  const PALETTE = PALETTES.jade;

  const THEMES = {
    jade: {
      name: 'jade',
      palette: PALETTES.jade,
      bgStops: ['#184746', '#0e2c30', '#07191c'],
      gridStroke: 'rgba(124, 218, 190, 0.085)',
      radarStroke: 'rgba(97, 223, 189, 0.13)',
      radarMidStroke: 'rgba(97, 223, 189, 0.24)',
      sweepStops: ['rgba(74, 218, 176, 0.14)', 'rgba(74, 218, 176, 0)'],
      shadowFill: 'rgba(2, 10, 12, 0.60)',
      shadowSoftFill: 'rgba(2, 12, 14, 0.30)',
      wallRgb: (shade) => [
        Math.round(12 + shade * 34),
        Math.round(42 + shade * 92),
        Math.round(44 + shade * 76),
      ],
      wallStroke: (shade) => `rgba(156, 240, 213, ${(0.14 + shade * 0.20).toFixed(2)})`,
      wallRim: (shade) => `rgba(97, 223, 189, ${(0.20 + shade * 0.26).toFixed(2)})`,
      distFill: ['rgba(30, 92, 87, 0.94)', 'rgba(15, 50, 52, 0.96)'],
      distActiveFill: ['rgba(44, 130, 118, 0.97)', 'rgba(22, 76, 73, 0.97)'],
      distGlowStroke: 'rgba(108, 228, 194, 0.26)',
      distActiveGlowStroke: 'rgba(148, 246, 218, 0.48)',
      distBorderStroke: 'rgba(146, 232, 206, 0.80)',
      distActiveBorderStroke: '#bffae8',
      distLabelFill: 'rgba(246, 235, 204, 0.80)',
      distLabelHalo: 'rgba(6, 22, 24, 0.90)',
      tetherStroke: 'rgba(141, 226, 207, 0.68)',
      capStroke: 'rgba(255, 255, 255, 0.72)',
      crownFill: '#ffffff',
      crownStroke: null,
      pillBg: 'rgba(9, 29, 32, 0.84)',
      pillActiveBg: 'rgba(16, 56, 54, 0.96)',
      pillText: '#dcf2ec',
      pillActiveText: '#ffffff',
      pillShadow: 'rgba(2, 10, 12, 0.35)',
      particleRgb: '141, 226, 207',
      particleMaxAlpha: 0.32,
      pillarBaseAlpha: 0.90,
      pillarLightBias: 0.66,
    },
    light: {
      name: 'light',
      palette: PALETTES.light,
      bgStops: ['#f7fbf9', '#eaf3ef', '#dceae4'],
      gridStroke: 'rgba(18, 46, 50, 0.065)',
      radarStroke: 'rgba(19, 135, 112, 0.13)',
      radarMidStroke: 'rgba(19, 135, 112, 0.22)',
      sweepStops: ['rgba(19, 135, 112, 0.10)', 'rgba(19, 135, 112, 0)'],
      shadowFill: 'rgba(18, 46, 50, 0.19)',
      shadowSoftFill: 'rgba(18, 46, 50, 0.08)',
      wallRgb: (shade) => [
        Math.round(16 + shade * 36),
        Math.round(48 + shade * 74),
        Math.round(52 + shade * 64),
      ],
      wallStroke: (shade) => `rgba(217, 242, 232, ${(0.18 + shade * 0.22).toFixed(2)})`,
      wallRim: (shade) => `rgba(18, 46, 50, ${(0.28 + shade * 0.20).toFixed(2)})`,
      distFill: ['rgba(255, 255, 255, 0.97)', 'rgba(226, 240, 234, 0.96)'],
      distActiveFill: ['rgba(213, 242, 230, 0.99)', 'rgba(176, 227, 207, 0.98)'],
      distGlowStroke: 'rgba(19, 135, 112, 0.16)',
      distActiveGlowStroke: 'rgba(19, 135, 112, 0.34)',
      distBorderStroke: 'rgba(26, 118, 99, 0.62)',
      distActiveBorderStroke: '#0d7560',
      distLabelFill: 'rgba(28, 66, 68, 0.78)',
      distLabelHalo: 'rgba(255, 255, 255, 0.94)',
      tetherStroke: 'rgba(19, 135, 112, 0.55)',
      capStroke: 'rgba(255, 255, 255, 0.80)',
      crownFill: '#ffffff',
      crownStroke: '#122e32',
      pillBg: 'rgba(255, 255, 255, 0.93)',
      pillActiveBg: 'rgba(18, 46, 50, 0.95)',
      pillText: '#172f36',
      pillActiveText: '#f4fbf8',
      pillShadow: 'rgba(18, 46, 50, 0.14)',
      particleRgb: '19, 135, 112',
      particleMaxAlpha: 0.22,
      pillarBaseAlpha: 0.93,
      pillarLightBias: 0.70,
    },
    dark: {
      name: 'dark',
      palette: PALETTES.dark,
      bgStops: ['#0c2344', '#071429', '#020712'],
      gridStroke: 'rgba(42, 165, 224, 0.09)',
      radarStroke: 'rgba(56, 212, 245, 0.09)',
      radarMidStroke: 'rgba(56, 212, 245, 0.16)',
      sweepStops: ['rgba(34, 211, 238, 0.12)', 'rgba(34, 211, 238, 0)'],
      shadowFill: 'rgba(0, 4, 14, 0.62)',
      shadowSoftFill: null,
      wallRgb: (shade) => [
        Math.round(12 + shade * 26),
        Math.round(38 + shade * 74),
        Math.round(78 + shade * 104),
      ],
      wallStroke: (shade) => `rgba(82, 208, 248, ${(0.12 + shade * 0.16).toFixed(2)})`,
      wallRim: (shade) => `rgba(56, 212, 245, ${(0.16 + shade * 0.24).toFixed(2)})`,
      distFill: ['rgba(18, 56, 102, 0.88)', 'rgba(9, 28, 56, 0.94)'],
      distActiveFill: ['rgba(30, 96, 152, 0.90)', 'rgba(14, 48, 86, 0.92)'],
      distGlowStroke: 'rgba(64, 196, 238, 0.25)',
      distActiveGlowStroke: 'rgba(90, 232, 255, 0.45)',
      distBorderStroke: 'rgba(116, 218, 248, 0.78)',
      distActiveBorderStroke: '#8ef5ff',
      distLabelFill: 'rgba(246, 224, 174, 0.72)',
      distLabelHalo: 'rgba(4, 13, 28, 0.85)',
      tetherStroke: 'rgba(126, 232, 255, 0.6)',
      capStroke: 'rgba(255, 255, 255, 0.65)',
      crownFill: '#ffffff',
      crownStroke: null,
      pillBg: 'rgba(5, 16, 34, 0.76)',
      pillActiveBg: 'rgba(6, 22, 46, 0.94)',
      pillText: '#cfe5f8',
      pillActiveText: '#f0f8ff',
      pillShadow: null,
      particleRgb: '116, 224, 255',
      particleMaxAlpha: 0.36,
      pillarBaseAlpha: 0.86,
      pillarLightBias: 0.62,
    },
  };

  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }
  function lerp(a, b, t) { return a + (b - a) * t; }

  function shadeRgb(rgb, factor, alpha) {
    const r = clamp(Math.round(rgb[0] * factor), 0, 255);
    const g = clamp(Math.round(rgb[1] * factor), 0, 255);
    const b = clamp(Math.round(rgb[2] * factor), 0, 255);
    return alpha === undefined ? `rgb(${r},${g},${b})` : `rgba(${r},${g},${b},${alpha})`;
  }

  function filterGeography(geo) {
    if (!geo || !Array.isArray(geo.features)) return { type: 'FeatureCollection', features: [] };
    return {
      ...geo,
      features: geo.features.filter(f => !HIDDEN_DISTRICTS.has(Number(f?.properties?.adcode))),
    };
  }

  function ringArea(ring) {
    let sum = 0;
    for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
      sum += (ring[j][0] + ring[i][0]) * (ring[j][1] - ring[i][1]);
    }
    return sum * 0.5;
  }

  /**
   * Build normalized 3D world geometry from Kunming GeoJSON.
   * World space: +X = East, +Y = North, +Z = Up.
   */
  function buildWorldGeo(rawGeo) {
    const geo = filterGeography(rawGeo);
    let minLng = Infinity, maxLng = -Infinity, minLat = Infinity, maxLat = -Infinity;
    const scan = coords => {
      if (typeof coords[0] === 'number') {
        if (coords[0] < minLng) minLng = coords[0];
        if (coords[0] > maxLng) maxLng = coords[0];
        if (coords[1] < minLat) minLat = coords[1];
        if (coords[1] > maxLat) maxLat = coords[1];
      } else {
        for (let i = 0; i < coords.length; i++) scan(coords[i]);
      }
    };
    geo.features.forEach(f => scan(f.geometry.coordinates));
    if (!isFinite(minLng)) {
      minLng = 102.2; maxLng = 103.3; minLat = 24.6; maxLat = 25.6;
    }
    const centerLng = (minLng + maxLng) / 2;
    const centerLat = (minLat + maxLat) / 2;
    const spanX = Math.max(0.05, (maxLng - minLng) * COS_LAT);
    const spanY = Math.max(0.05, maxLat - minLat);
    const scale = 340 / Math.max(spanX, spanY);

    const toWorld = (lng, lat) => [
      (lng - centerLng) * COS_LAT * scale,
      (lat - centerLat) * scale,
    ];

    const districts = geo.features.map(f => {
      const adcode = String(f.properties.adcode || '');
      const rawName = String(f.properties.name || '');
      const shortName = rawName.replace(/(彝族|苗族|回族|自治县|自治州)/g, '');
      const multi = f.geometry.type === 'Polygon'
        ? [f.geometry.coordinates]
        : f.geometry.coordinates;
      const polygons = multi.map(poly => poly.map(ring => {
        const pts = ring.map(([lng, lat]) => toWorld(lng, lat));
        // Simplify micro-segments < 0.7 world units for silky 60fps extrusion
        const simplified = [];
        for (let i = 0; i < pts.length; i++) {
          const p = pts[i];
          const prev = simplified[simplified.length - 1];
          if (!prev || i === pts.length - 1 || Math.hypot(p[0] - prev[0], p[1] - prev[1]) >= 0.75) {
            simplified.push(p);
          }
        }
        return simplified.length >= 4 ? simplified : pts;
      }));

      // Pick largest outer ring for centroid label
      let bestRing = polygons[0][0], bestLen = 0;
      polygons.forEach(p => {
        if (p[0].length > bestLen) { bestLen = p[0].length; bestRing = p[0]; }
      });
      let cx = 0, cy = 0;
      bestRing.forEach(pt => { cx += pt[0]; cy += pt[1]; });
      cx /= Math.max(1, bestRing.length);
      cy /= Math.max(1, bestRing.length);

      // Precompute outer wall segments with consistent outward normals
      const walls = [];
      polygons.forEach(poly => {
        const outer = poly[0];
        if (!outer || outer.length < 3) return;
        const ccw = ringArea(outer) < 0; // In +X east, +Y north, shoelace sign flips
        for (let i = 0; i < outer.length - 1; i++) {
          const a = outer[i], b = outer[i + 1];
          const ex = b[0] - a[0], ey = b[1] - a[1];
          const len = Math.hypot(ex, ey);
          if (len < 0.25) continue;
          // Outward perpendicular normal
          let nx = ccw ? ey / len : -ey / len;
          let ny = ccw ? -ex / len : ex / len;
          walls.push({ ax: a[0], ay: a[1], bx: b[0], by: b[1], mx: (a[0] + b[0]) * 0.5, my: (a[1] + b[1]) * 0.5, nx, ny });
        }
      });

      return { adcode, name: rawName, shortName, polygons, centroid: [cx, cy], walls };
    });

    return { districts, toWorld, centerLng, centerLat, scale };
  }

  /**
   * Deterministically spread co-located plots in world space so 3D pillars never overlap.
   */
  function declusterPlots(items, minDist = 7.2) {
    const out = items.map((item, idx) => ({
      ...item,
      origX: item.wx,
      origY: item.wy,
      wx: item.wx,
      wy: item.wy,
      _idx: idx,
    }));
    // Stable sort: higher-volume or alert plots stay closest to exact anchor
    const ordered = [...out].sort((a, b) =>
      (b.offline || 0) - (a.offline || 0) ||
      (b.total || 0) - (a.total || 0) ||
      String(a.plot).localeCompare(String(b.plot), 'zh-CN')
    );

    // First separate exact/near-identical coordinate clusters into tidy spiral rings
    const visited = new Set();
    for (let i = 0; i < ordered.length; i++) {
      if (visited.has(i)) continue;
      const cluster = [ordered[i]];
      visited.add(i);
      for (let j = i + 1; j < ordered.length; j++) {
        if (visited.has(j)) continue;
        if (Math.hypot(ordered[i].wx - ordered[j].wx, ordered[i].wy - ordered[j].wy) < 2.2) {
          cluster.push(ordered[j]);
          visited.add(j);
        }
      }
      if (cluster.length > 1) {
        const cx = cluster[0].wx, cy = cluster[0].wy;
        const golden = 2.399963229728653;
        for (let k = 1; k < cluster.length; k++) {
          const r = minDist * 0.85 * Math.sqrt(k);
          const ang = k * golden;
          cluster[k].wx = cx + Math.cos(ang) * r;
          cluster[k].wy = cy + Math.sin(ang) * r;
        }
      }
    }

    // Gentle iterative relaxation to clear residual collisions
    for (let iter = 0; iter < 18; iter++) {
      let moved = false;
      for (let i = 0; i < ordered.length; i++) {
        for (let j = i + 1; j < ordered.length; j++) {
          const a = ordered[i], b = ordered[j];
          let dx = b.wx - a.wx, dy = b.wy - a.wy;
          let d = Math.hypot(dx, dy);
          if (d < minDist) {
            if (d < 0.001) { dx = 1; dy = 0; d = 1; }
            const push = (minDist - d) * 0.52;
            const ux = dx / d, uy = dy / d;
            a.wx -= ux * push * 0.35;
            a.wy -= uy * push * 0.35;
            b.wx += ux * push * 0.65;
            b.wy += uy * push * 0.65;
            moved = true;
          }
        }
      }
      if (!moved) break;
    }
    return ordered;
  }

  /**
   * Pure 3D perspective projection math (exported for unit testing).
   */
  function createCamera(opts = {}) {
    return {
      yaw: opts.yaw ?? -0.26,
      pitch: opts.pitch ?? 0.74,
      zoom: opts.zoom ?? 1.45,
      targetX: opts.targetX ?? 0,
      targetY: opts.targetY ?? 0,
      offsetX: opts.offsetX ?? 0,
      dist: opts.dist ?? 420,
      fov: opts.fov ?? 540,
    };
  }

  function makeProjector(cam, width, height) {
    const cx = width * (0.5 + (cam.offsetX || 0));
    const cy = height * 0.51;
    const cosY = Math.cos(cam.yaw), sinY = Math.sin(cam.yaw);
    const cosP = Math.cos(cam.pitch), sinP = Math.sin(cam.pitch);
    const fov = cam.fov * cam.zoom * (Math.min(width, height) / 760);
    const D = cam.dist;

    function project(wx, wy, wz = 0) {
      const dx = wx - cam.targetX;
      const dy = wy - cam.targetY;
      const rx = dx * cosY - dy * sinY;
      const ry = dx * sinY + dy * cosY;
      const camY = ry * sinP + wz * cosP;
      const camZ = -ry * cosP + wz * sinP;
      const denom = Math.max(40, D - camZ);
      const s = fov / denom;
      return { x: cx + rx * s, y: cy - camY * s, z: camZ, s };
    }

    function unprojectGround(sx, sy) {
      const u = (sx - cx) / fov;
      const v = (cy - sy) / fov;
      const denom = sinP - v * cosP;
      if (Math.abs(denom) < 0.04) return null;
      const ry = (v * D) / denom;
      const rx = u * (D + ry * cosP);
      const dx = rx * cosY + ry * sinY;
      const dy = -rx * sinY + ry * cosY;
      return [cam.targetX + dx, cam.targetY + dy];
    }

    // Camera view direction projected on XY ground plane (pointing from world toward camera)
    const camDirX = -sinY * cosP;
    const camDirY = -cosY * cosP;
    return { project, unprojectGround, cosY, sinY, cosP, sinP, camDirX, camDirY, cx, cy, fov };
  }

  function pillarMetrics(site, palette = PALETTE) {
    const total = Math.max(0, Number(site.total) || 0);
    const healthy = Math.max(0, Number(site.healthy) || 0);
    const offline = Math.max(0, Number(site.offline) || 0);
    const incomplete = Math.max(0, Number(site.incomplete) || 0);
    const unknown = Math.max(0, Number(site.unknown) || 0);
    const unlaunched = Math.max(0, Number(site.unlaunched) || 0);
    const height = total > 0 ? clamp(15 + Math.sqrt(total) * 4.2, 16, 78) : 10;
    const radius = clamp(2.8 + Math.sqrt(total) * 0.18, 3.0, 5.2);
    const hasOfflineTerminal = Array.isArray(site.machines) &&
      site.machines.some(m => m.heartbeat && !m.online);

    const segments = [];
    const order = [
      ['healthy', healthy],
      ['offline', offline],
      ['incomplete', incomplete],
      ['unlaunched', unlaunched],
      ['unknown', unknown],
    ];
    let z0 = 0;
    const sum = Math.max(1, healthy + offline + incomplete + unlaunched + unknown);
    for (const [kind, count] of order) {
      if (!count) continue;
      const h = (count / sum) * height;
      segments.push({ kind, count, z0, z1: z0 + h, color: palette[kind] || PALETTE[kind] });
      z0 += h;
    }
    if (!segments.length) {
      segments.push({ kind: 'unlaunched', count: 0, z0: 0, z1: height, color: palette.unlaunched || PALETTE.unlaunched });
    }

    let primary = 'healthy';
    if (unlaunched === total && total > 0) primary = 'unlaunched';
    else if (hasOfflineTerminal || (offline > 0 && offline >= healthy * 0.45)) primary = 'offline';
    else if (incomplete > 0 && healthy === 0) primary = 'incomplete';
    else if (offline > 0 && offline > incomplete) primary = 'offline';
    else if (incomplete > healthy) primary = 'incomplete';

    if (unknown > healthy && primary === 'healthy') primary = 'unknown';
    const onlineRate = total > 0 ? healthy / total : 0;
    return { height, radius, segments, primary, hasOfflineTerminal, onlineRate };
  }

  /**
   * Interactive 3D Canvas Stage Controller.
   */
  class Kunming3DStage {
    constructor(canvas, callbacks = {}) {
      this.canvas = canvas;
      this.ctx = canvas.getContext('2d');
      this.cb = callbacks;
      this.theme = THEMES[callbacks.theme] || THEMES.jade;
      this.zoomBoost = Number(callbacks.zoomBoost) || 1;
      this.defaultOffsetX = Number(callbacks.offsetX) || 0;
      this.world = null;
      this.plots = [];
      this.selectedPlot = null;
      this.hoveredPlot = null;
      this.hoveredDistrict = null;
      this.autoOrbit = false;
      this.paused = false;
      this.cam = createCamera({ offsetX: this.defaultOffsetX });
      this.homeCam = createCamera({ offsetX: this.defaultOffsetX });
      this.flyTarget = null;
      this.velYaw = 0;
      this.velPitch = 0;
      this.hitBoxes = [];
      this.particles = Array.from({ length: 42 }, (_, i) => ({
        x: ((Math.sin(i * 78.233) * 43758.5453) % 1 + 1) % 1 * 420 - 210,
        y: ((Math.sin(i * 39.425) * 21345.1234) % 1 + 1) % 1 * 420 - 210,
        z: 10 + ((i * 19) % 75),
        speed: 0.22 + (i % 5) * 0.1,
        size: 0.85 + (i % 3) * 0.55,
      }));
      this._raf = null;
      this._destroyed = false;
      this._pointers = new Map();
      this._dragMode = null;
      this._dragStart = null;
      this._moved = false;
      this._lastPinchDist = 0;
      this._dpr = Math.min(window.devicePixelRatio || 1, 2);
      this._w = 960;
      this._h = 560;
      this._bindEvents();
      this.resize();
      this._loop = this._loop.bind(this);
      this._raf = requestAnimationFrame(this._loop);
    }

    setTheme(name) {
      this.theme = THEMES[name] || THEMES.jade;
      this._recomputePlotPositions();
    }

    setOffsetX(offsetX) {
      this.defaultOffsetX = Number(offsetX) || 0;
      this.homeCam.offsetX = this.defaultOffsetX;
      this.cam.offsetX = this.defaultOffsetX;
    }

    setPaused(paused) {
      this.paused = !!paused;
      if (this.paused) {
        if (this._raf) {
          cancelAnimationFrame(this._raf);
          this._raf = null;
        }
      } else if (!this._destroyed && !this._raf) {
        this.resize();
        this._raf = requestAnimationFrame(this._loop);
      }
    }

    setGeography(geo) {
      this.world = buildWorldGeo(geo);
      this._recomputePlotPositions();
    }

    setData(sites, coordsMap) {
      this._rawSites = Array.isArray(sites) ? sites : [];
      this._coordsMap = coordsMap || {};
      this._recomputePlotPositions();
    }

    _recomputePlotPositions() {
      if (!this.world || !this._rawSites) return;
      const placed = [];
      for (const s of this._rawSites) {
        const meta = this._coordsMap[s.plot];
        if (!meta || !meta.lng || !meta.lat) continue;
        const [wx, wy] = this.world.toWorld(meta.lng, meta.lat);
        placed.push({
          ...s,
          lng: meta.lng,
          lat: meta.lat,
          district: meta.district || '',
          project: meta.project || '',
          wx,
          wy,
          metrics: pillarMetrics(s, this.theme.palette),
        });
      }
      this.plots = declusterPlots(placed, 6.8);

      // Compute balanced initial home focus over the placed plots
      if (this.plots.length && !this._hasAutoFramed) {
        this._hasAutoFramed = true;
        this._updateHomeFocus();
        Object.assign(this.cam, this.homeCam);
      } else if (this.plots.length) {
        this._updateHomeFocus();
      }
    }

    _updateHomeFocus() {
      if (!this.plots.length) return;
      let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
      let sx = 0, sy = 0;
      for (const p of this.plots) {
        sx += p.wx; sy += p.wy;
        if (p.wx < minX) minX = p.wx;
        if (p.wx > maxX) maxX = p.wx;
        if (p.wy < minY) minY = p.wy;
        if (p.wy > maxY) maxY = p.wy;
      }
      const cx = sx / this.plots.length;
      const cy = sy / this.plots.length;
      const span = Math.max(55, maxX - minX, maxY - minY);
      const fitZoom = clamp((178 / span) * this.zoomBoost, 0.86, 2.45);
      this.homeCam = createCamera({
        yaw: -0.24,
        pitch: 0.70,
        zoom: fitZoom,
        targetX: cx * 0.65,
        targetY: cy * 0.65,
        offsetX: this.defaultOffsetX,
      });
    }

    setSelectedPlot(plotName, { fly = true } = {}) {
      this.selectedPlot = plotName || null;
      if (fly && plotName) {
        const target = this.plots.find(p => p.plot === plotName);
        if (target) {
          this.autoOrbit = false;
          this.cb.onAutoOrbitChange?.(false);
          this.flyTo({
            targetX: target.wx,
            targetY: target.wy,
            zoom: Math.max(this.cam.zoom, 2.55),
            pitch: clamp(this.cam.pitch, 0.56, 0.92),
          });
        }
      }
    }

    flyTo(target) {
      this.velYaw = 0;
      this.velPitch = 0;
      this.flyTarget = {
        yaw: target.yaw ?? this.cam.yaw,
        pitch: target.pitch ?? this.cam.pitch,
        zoom: target.zoom ?? this.cam.zoom,
        targetX: target.targetX ?? this.cam.targetX,
        targetY: target.targetY ?? this.cam.targetY,
      };
    }

    setPreset(mode) {
      this.autoOrbit = false;
      this.cb.onAutoOrbitChange?.(false);
      if (mode === '3d') {
        this.flyTo({ ...this.homeCam, yaw: -0.28, pitch: 0.70 });
      } else if (mode === 'top') {
        this.flyTo({ ...this.homeCam, yaw: 0, pitch: 1.38, zoom: this.homeCam.zoom * 0.96 });
      } else if (mode === 'reset') {
        this.selectedPlot = null;
        this.flyTo({ ...this.homeCam });
      }
    }

    fitToData() {
      this._updateHomeFocus();
      this.flyTo({ ...this.homeCam });
    }

    setAutoOrbit(enabled) {
      this.autoOrbit = !!enabled;
      if (this.autoOrbit) this.flyTarget = null;
      this.cb.onAutoOrbitChange?.(this.autoOrbit);
    }

    zoomBy(factor) {
      this.flyTarget = null;
      this.cam.zoom = clamp(this.cam.zoom * factor, 0.45, 4.8);
    }

    resize() {
      const rect = this.canvas.parentElement.getBoundingClientRect();
      this._w = Math.max(320, Math.round(rect.width));
      this._h = Math.max(320, Math.round(rect.height));
      this._dpr = Math.min(window.devicePixelRatio || 1, 2);
      this.canvas.width = Math.round(this._w * this._dpr);
      this.canvas.height = Math.round(this._h * this._dpr);
      this.canvas.style.width = this._w + 'px';
      this.canvas.style.height = this._h + 'px';
    }

    destroy() {
      this._destroyed = true;
      if (this._raf) cancelAnimationFrame(this._raf);
      window.removeEventListener('resize', this._onResize);
      if (this._ro) this._ro.disconnect();
    }

    _hitTestPlot(sx, sy) {
      // Hit test from nearest (last rendered) to farthest
      for (let i = this.hitBoxes.length - 1; i >= 0; i--) {
        const hb = this.hitBoxes[i];
        if (sx >= hb.x0 && sx <= hb.x1 && sy >= hb.y0 && sy <= hb.y1) {
          return hb.plot;
        }
      }
      return null;
    }

    _bindEvents() {
      this._onResize = () => this.resize();
      window.addEventListener('resize', this._onResize);
      if (typeof ResizeObserver !== 'undefined' && this.canvas.parentElement) {
        this._ro = new ResizeObserver(() => this.resize());
        this._ro.observe(this.canvas.parentElement);
      }

      const el = this.canvas;
      el.addEventListener('contextmenu', e => e.preventDefault());

      el.addEventListener('pointerdown', e => {
        el.setPointerCapture(e.pointerId);
        this.flyTarget = null;
        this.velYaw = 0;
        this.velPitch = 0;
        if (this.autoOrbit) {
          this.autoOrbit = false;
          this.cb.onAutoOrbitChange?.(false);
        }
        this._pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
        const rect = el.getBoundingClientRect();
        const sx = e.clientX - rect.left, sy = e.clientY - rect.top;

        if (this._pointers.size === 1) {
          this._moved = false;
          const isPan = e.button === 2 || e.button === 1 || e.shiftKey;
          this._dragMode = isPan ? 'pan' : 'orbit';
          const proj = makeProjector(this.cam, this._w, this._h);
          this._dragStart = {
            x: e.clientX, y: e.clientY,
            yaw: this.cam.yaw, pitch: this.cam.pitch,
            targetX: this.cam.targetX, targetY: this.cam.targetY,
            ground: proj.unprojectGround(sx, sy),
          };
        } else if (this._pointers.size === 2) {
          const pts = [...this._pointers.values()];
          this._lastPinchDist = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
          this._dragMode = 'pinch';
          this._moved = true;
        }
        el.classList.add('grabbing');
      });

      el.addEventListener('pointermove', e => {
        const rect = el.getBoundingClientRect();
        const sx = e.clientX - rect.left, sy = e.clientY - rect.top;

        if (!this._pointers.has(e.pointerId)) {
          const hit = this._hitTestPlot(sx, sy);
          if (hit !== this.hoveredPlot) {
            this.hoveredPlot = hit;
            el.style.cursor = hit ? 'pointer' : 'grab';
          }
          this.cb.onHover?.(hit, e.clientX, e.clientY);
          return;
        }

        const prev = this._pointers.get(e.pointerId);
        const dx = e.clientX - prev.x;
        const dy = e.clientY - prev.y;
        this._pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });

        if (this._dragMode === 'pinch' && this._pointers.size === 2) {
          const pts = [...this._pointers.values()];
          const dist = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
          if (this._lastPinchDist > 10) {
            this.cam.zoom = clamp(this.cam.zoom * (dist / this._lastPinchDist), 0.45, 4.8);
          }
          this._lastPinchDist = dist;
          return;
        }

        if (Math.hypot(e.clientX - this._dragStart.x, e.clientY - this._dragStart.y) > 4) {
          this._moved = true;
          this.cb.onHover?.(null, 0, 0);
        }

        if (this._dragMode === 'orbit') {
          const dYaw = dx * 0.0062;
          const dPitch = dy * 0.0052;
          this.cam.yaw += dYaw;
          this.cam.pitch = clamp(this.cam.pitch + dPitch, 0.34, 1.42);
          this.velYaw = dYaw * 0.65;
          this.velPitch = dPitch * 0.55;
        } else if (this._dragMode === 'pan') {
          const proj = makeProjector(this.cam, this._w, this._h);
          const cur = proj.unprojectGround(sx, sy);
          const before = proj.unprojectGround(sx - dx, sy - dy);
          if (cur && before) {
            this.cam.targetX = clamp(this.cam.targetX - (cur[0] - before[0]), -220, 220);
            this.cam.targetY = clamp(this.cam.targetY - (cur[1] - before[1]), -220, 220);
          }
        }
      });

      const release = e => {
        if (!this._pointers.has(e.pointerId)) return;
        this._pointers.delete(e.pointerId);
        if (!this._pointers.size) {
          el.classList.remove('grabbing');
          if (!this._moved && e.type === 'pointerup' && e.button === 0) {
            const rect = el.getBoundingClientRect();
            const hit = this._hitTestPlot(e.clientX - rect.left, e.clientY - rect.top);
            this.cb.onSelect?.(hit);
          }
          this._dragMode = null;
        }
      };
      el.addEventListener('pointerup', release);
      el.addEventListener('pointercancel', release);
      el.addEventListener('pointerleave', () => {
        if (!this._pointers.size) {
          this.hoveredPlot = null;
          this.cb.onHover?.(null, 0, 0);
        }
      });

      el.addEventListener('wheel', e => {
        e.preventDefault();
        this.flyTarget = null;
        const factor = e.deltaY < 0 ? 1.12 : 1 / 1.12;
        this.cam.zoom = clamp(this.cam.zoom * factor, 0.45, 4.8);
      }, { passive: false });
    }

    _stepPhysics() {
      if (this.flyTarget) {
        const t = this.flyTarget;
        this.cam.yaw = lerp(this.cam.yaw, t.yaw, 0.11);
        this.cam.pitch = lerp(this.cam.pitch, t.pitch, 0.11);
        this.cam.zoom = lerp(this.cam.zoom, t.zoom, 0.11);
        this.cam.targetX = lerp(this.cam.targetX, t.targetX, 0.12);
        this.cam.targetY = lerp(this.cam.targetY, t.targetY, 0.12);
        const rem =
          Math.abs(this.cam.yaw - t.yaw) +
          Math.abs(this.cam.pitch - t.pitch) +
          Math.abs(this.cam.zoom - t.zoom) * 0.4 +
          Math.hypot(this.cam.targetX - t.targetX, this.cam.targetY - t.targetY) * 0.01;
        if (rem < 0.006) {
          Object.assign(this.cam, t);
          this.flyTarget = null;
        }
      } else if (this.autoOrbit && !this._pointers.size) {
        this.cam.yaw += 0.0022;
      } else if (!this._pointers.size) {
        if (Math.abs(this.velYaw) > 0.0002 || Math.abs(this.velPitch) > 0.0002) {
          this.cam.yaw += this.velYaw;
          this.cam.pitch = clamp(this.cam.pitch + this.velPitch, 0.34, 1.42);
          this.velYaw *= 0.88;
          this.velPitch *= 0.86;
        }
      }
    }

    _loop(now) {
      if (this._destroyed || this.paused) {
        this._raf = null;
        return;
      }
      this._stepPhysics();
      this._render(now * 0.001);
      this._raf = requestAnimationFrame(this._loop);
    }

    _render(timeSec) {
      const ctx = this.ctx;
      const W = this._w, H = this._h;
      const th = this.theme;
      ctx.save();
      ctx.scale(this._dpr, this._dpr);

      // 1. Atmospheric backdrop matching active theme
      const bg = ctx.createRadialGradient(W * 0.5, H * 0.44, 30, W * 0.5, H * 0.5, Math.max(W, H) * 0.78);
      bg.addColorStop(0, th.bgStops[0]);
      bg.addColorStop(0.48, th.bgStops[1]);
      bg.addColorStop(1, th.bgStops[2]);
      ctx.fillStyle = bg;
      ctx.fillRect(0, 0, W, H);

      const proj = makeProjector(this.cam, W, H);

      // 2. 3D Perspective drafting/tactical grid & radar rings underneath terrain
      this._drawBaseGrid(ctx, proj, timeSec);

      // 3. True 3D Extruded Kunming Terrain Slab
      if (this.world) {
        this._drawExtrudedTerrain(ctx, proj);
      }

      // 4. 3D Stacked Hexagonal Plot Pillars (depth-sorted back-to-front)
      this._drawPlotPillars(ctx, proj, timeSec);

      // 5. Floating atmospheric data motes
      this._drawParticles(ctx, proj, timeSec);

      ctx.restore();
    }

    _drawBaseGrid(ctx, proj, timeSec) {
      const th = this.theme;
      const z = -SLAB_DEPTH - 2;
      ctx.save();
      ctx.lineWidth = 1;
      ctx.strokeStyle = th.gridStroke;
      const extent = 260, step = 32;
      ctx.beginPath();
      for (let v = -extent; v <= extent; v += step) {
        const a = proj.project(v, -extent, z);
        const b = proj.project(v, extent, z);
        ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y);
        const c = proj.project(-extent, v, z);
        const d = proj.project(extent, v, z);
        ctx.moveTo(c.x, c.y); ctx.lineTo(d.x, d.y);
      }
      ctx.stroke();

      // Concentric radar circles centered on home focus
      const fx = this.homeCam.targetX, fy = this.homeCam.targetY;
      for (const rad of [65, 130, 200]) {
        ctx.beginPath();
        for (let i = 0; i <= 64; i++) {
          const ang = (i / 64) * Math.PI * 2;
          const pt = proj.project(fx + Math.cos(ang) * rad, fy + Math.sin(ang) * rad, z);
          if (i === 0) ctx.moveTo(pt.x, pt.y);
          else ctx.lineTo(pt.x, pt.y);
        }
        ctx.strokeStyle = rad === 130 ? th.radarMidStroke : th.radarStroke;
        ctx.setLineDash(rad === 200 ? [5, 8] : []);
        ctx.stroke();
      }
      ctx.setLineDash([]);

      // Subtle animated radar sweep wedge
      const sweepAng = timeSec * 0.30;
      const centerPt = proj.project(fx, fy, z + 0.2);
      ctx.beginPath();
      ctx.moveTo(centerPt.x, centerPt.y);
      for (let i = 0; i <= 16; i++) {
        const a = sweepAng - (i / 16) * 0.55;
        const pt = proj.project(fx + Math.cos(a) * 195, fy + Math.sin(a) * 195, z + 0.2);
        ctx.lineTo(pt.x, pt.y);
      }
      ctx.closePath();
      const sw = ctx.createRadialGradient(centerPt.x, centerPt.y, 4, centerPt.x, centerPt.y, 260);
      sw.addColorStop(0, th.sweepStops[0]);
      sw.addColorStop(1, th.sweepStops[1]);
      ctx.fillStyle = sw;
      ctx.fill();
      ctx.restore();
    }

    _drawExtrudedTerrain(ctx, proj) {
      const th = this.theme;
      const districts = this.world.districts;

      // 3a. Floating drop-shadow under entire Kunming landmass
      const shadowLayers = th.shadowSoftFill
        ? [[th.shadowSoftFill, -SLAB_DEPTH - 5, 4], [th.shadowFill, -SLAB_DEPTH - 1.5, 0]]
        : [[th.shadowFill, -SLAB_DEPTH - 1.5, 0]];
      for (const [fill, zOff, xyOff] of shadowLayers) {
        ctx.save();
        ctx.fillStyle = fill;
        for (const dist of districts) {
          ctx.beginPath();
          for (const poly of dist.polygons) {
            for (const ring of poly) {
              for (let i = 0; i < ring.length; i++) {
                const pt = proj.project(ring[i][0] + xyOff, ring[i][1] - xyOff, zOff);
                if (i === 0) ctx.moveTo(pt.x, pt.y);
                else ctx.lineTo(pt.x, pt.y);
              }
              ctx.closePath();
            }
          }
          ctx.fill('evenodd');
        }
        ctx.restore();
      }

      // 3b. True 3D extruded vertical side walls with directional lighting
      const lightX = -0.58, lightY = 0.81;
      const visibleWalls = [];
      for (const dist of districts) {
        for (const w of dist.walls) {
          const midTop = proj.project(w.mx, w.my, 0);
          const facing = w.nx * proj.camDirX + w.ny * proj.camDirY;
          if (facing < -0.18) continue;
          const aTop = proj.project(w.ax, w.ay, 0);
          const bTop = proj.project(w.bx, w.by, 0);
          const aBot = proj.project(w.ax, w.ay, -SLAB_DEPTH);
          const bBot = proj.project(w.bx, w.by, -SLAB_DEPTH);
          const shade = clamp(0.42 + (w.nx * lightX + w.ny * lightY) * 0.42 + 0.18, 0.25, 1.0);
          visibleWalls.push({ z: midTop.z, aTop, bTop, aBot, bBot, shade });
        }
      }
      visibleWalls.sort((a, b) => a.z - b.z);

      for (const w of visibleWalls) {
        ctx.beginPath();
        ctx.moveTo(w.aTop.x, w.aTop.y);
        ctx.lineTo(w.bTop.x, w.bTop.y);
        ctx.lineTo(w.bBot.x, w.bBot.y);
        ctx.lineTo(w.aBot.x, w.aBot.y);
        ctx.closePath();
        const [r, g, b] = th.wallRgb(w.shade);
        ctx.fillStyle = `rgb(${r},${g},${b})`;
        ctx.fill();
        ctx.strokeStyle = th.wallStroke(w.shade);
        ctx.lineWidth = 0.65;
        ctx.stroke();

        ctx.beginPath();
        ctx.moveTo(w.aBot.x, w.aBot.y);
        ctx.lineTo(w.bBot.x, w.bBot.y);
        ctx.strokeStyle = th.wallRim(w.shade);
        ctx.lineWidth = 0.9;
        ctx.stroke();
      }

      // 3c. Top extruded district surfaces (z = 0)
      const selectedDistrict = this.selectedPlot
        ? (this.plots.find(p => p.plot === this.selectedPlot)?.district || '')
        : '';

      for (const dist of districts) {
        const isActive = selectedDistrict && dist.shortName && selectedDistrict.includes(dist.shortName);
        ctx.save();
        ctx.beginPath();
        for (const poly of dist.polygons) {
          for (const ring of poly) {
            for (let i = 0; i < ring.length; i++) {
              const pt = proj.project(ring[i][0], ring[i][1], 0);
              if (i === 0) ctx.moveTo(pt.x, pt.y);
              else ctx.lineTo(pt.x, pt.y);
            }
            ctx.closePath();
          }
        }
        const cPt = proj.project(dist.centroid[0], dist.centroid[1], 0);
        const grad = ctx.createRadialGradient(cPt.x, cPt.y, 6, cPt.x, cPt.y, 260 * this.cam.zoom);
        const stops = isActive ? th.distActiveFill : th.distFill;
        grad.addColorStop(0, stops[0]);
        grad.addColorStop(1, stops[1]);
        ctx.fillStyle = grad;
        ctx.fill('evenodd');

        ctx.strokeStyle = isActive ? th.distActiveGlowStroke : th.distGlowStroke;
        ctx.lineWidth = isActive ? 4.0 : 2.6;
        ctx.stroke();

        ctx.strokeStyle = isActive ? th.distActiveBorderStroke : th.distBorderStroke;
        ctx.lineWidth = isActive ? 1.65 : 1.1;
        ctx.stroke();
        ctx.restore();
      }

      // 3d. Crisp District Labels (projected on top plane)
      ctx.save();
      ctx.font = '600 13px "PingFang SC", "Microsoft YaHei", system-ui, sans-serif';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      for (const dist of districts) {
        const pt = proj.project(dist.centroid[0], dist.centroid[1], 1.2);
        if (pt.x < -40 || pt.x > this._w + 40 || pt.y < -20 || pt.y > this._h + 20) continue;
        ctx.lineWidth = 3.4;
        ctx.strokeStyle = th.distLabelHalo;
        ctx.strokeText(dist.shortName, pt.x, pt.y);
        ctx.fillStyle = th.distLabelFill;
        ctx.fillText(dist.shortName, pt.x, pt.y);
      }
      ctx.restore();
    }

    _drawPlotPillars(ctx, proj, timeSec) {
      this.hitBoxes = [];
      if (!this.plots.length) return;
      const th = this.theme;
      const pal = th.palette;

      // Sort strictly back-to-front by camera-space depth
      const sorted = this.plots.map(p => {
        const base = proj.project(p.wx, p.wy, 0);
        return { p, base };
      }).sort((a, b) => a.base.z - b.base.z);

      // Compute visible face winding for hexagonal prism relative to current yaw
      const lightDir = [-0.55, 0.83];
      const labelCandidates = [];

      for (const { p, base } of sorted) {
        if (base.x < -80 || base.x > this._w + 80 || base.y < -80 || base.y > this._h + 120) continue;
        const m = p.metrics;
        const isSel = p.plot === this.selectedPlot;
        const isHov = p.plot === this.hoveredPlot;
        const primaryPal = pal[m.primary] || pal.healthy;
        const r = m.radius * (isSel ? 1.22 : isHov ? 1.12 : 1.0);
        const hScale = isSel ? 1.12 : isHov ? 1.06 : 1.0;

        // Subtle anchor tether if declustered away from original community coordinate
        if (Math.hypot(p.wx - p.origX, p.wy - p.origY) > 2.5 && (isSel || isHov)) {
          const orig = proj.project(p.origX, p.origY, 0.3);
          ctx.save();
          ctx.beginPath();
          ctx.moveTo(orig.x, orig.y);
          ctx.lineTo(base.x, base.y);
          ctx.strokeStyle = th.tetherStroke;
          ctx.lineWidth = 1.2;
          ctx.setLineDash([3, 3]);
          ctx.stroke();
          ctx.restore();
        }

        // Animated ground radar ring
        const pulseSpeed = m.primary === 'offline' ? 1.35 : 0.68;
        const phase = (timeSec * pulseSpeed + (p._idx * 0.17)) % 1;
        const ringRad = r * (1.25 + phase * (isSel ? 2.8 : 1.85));
        ctx.save();
        ctx.beginPath();
        for (let i = 0; i <= 20; i++) {
          const ang = (i / 20) * Math.PI * 2;
          const rp = proj.project(p.wx + Math.cos(ang) * ringRad, p.wy + Math.sin(ang) * ringRad, 0.3);
          if (i === 0) ctx.moveTo(rp.x, rp.y);
          else ctx.lineTo(rp.x, rp.y);
        }
        ctx.strokeStyle = shadeRgb(primaryPal.base, 1.0, (1 - phase) * (isSel ? 0.8 : 0.45));
        ctx.lineWidth = isSel ? 1.8 : 1.1;
        ctx.stroke();

        // Solid ground pedestal ring
        ctx.beginPath();
        for (let i = 0; i < 6; i++) {
          const hp = proj.project(p.wx + HEX_UNIT[i][0] * r * 1.35, p.wy + HEX_UNIT[i][1] * r * 1.35, 0.25);
          if (i === 0) ctx.moveTo(hp.x, hp.y);
          else ctx.lineTo(hp.x, hp.y);
        }
        ctx.closePath();
        ctx.fillStyle = shadeRgb(primaryPal.base, 0.9, isSel ? 0.34 : 0.18);
        ctx.fill();
        ctx.restore();

        // Draw each 3D stacked hexagonal segment from bottom to top
        let minSx = base.x, maxSx = base.x, minSy = base.y, maxSy = base.y;
        const topZ = m.height * hScale;

        for (const seg of m.segments) {
          const z0 = seg.z0 * hScale;
          const z1 = seg.z1 * hScale;
          const botRing = HEX_UNIT.map(([ux, uy]) => proj.project(p.wx + ux * r, p.wy + uy * r, z0));
          const topRing = HEX_UNIT.map(([ux, uy]) => proj.project(p.wx + ux * r, p.wy + uy * r, z1));

          const faces = [];
          for (let i = 0; i < 6; i++) {
            const j = (i + 1) % 6;
            const nx = (HEX_UNIT[i][0] + HEX_UNIT[j][0]) * 0.5;
            const ny = (HEX_UNIT[i][1] + HEX_UNIT[j][1]) * 0.5;
            const nLen = Math.hypot(nx, ny) || 1;
            const unx = nx / nLen, uny = ny / nLen;
            const facing = unx * proj.camDirX + uny * proj.camDirY;
            if (facing < -0.05) continue;
            const light = clamp(th.pillarLightBias + (unx * lightDir[0] + uny * lightDir[1]) * 0.32 + (isSel ? 0.12 : isHov ? 0.08 : 0), 0.48, 1.24);
            const fz = (botRing[i].z + botRing[j].z) * 0.5;
            faces.push({ i, j, light, fz });
          }
          faces.sort((a, b) => a.fz - b.fz);

          for (const f of faces) {
            const a0 = botRing[f.i], b0 = botRing[f.j], b1 = topRing[f.j], a1 = topRing[f.i];
            for (const pt of [a0, b0, b1, a1]) {
              if (pt.x < minSx) minSx = pt.x;
              if (pt.x > maxSx) maxSx = pt.x;
              if (pt.y < minSy) minSy = pt.y;
              if (pt.y > maxSy) maxSy = pt.y;
            }
            ctx.beginPath();
            ctx.moveTo(a0.x, a0.y);
            ctx.lineTo(b0.x, b0.y);
            ctx.lineTo(b1.x, b1.y);
            ctx.lineTo(a1.x, a1.y);
            ctx.closePath();
            ctx.fillStyle = shadeRgb(seg.color.base, f.light, isSel || isHov ? 0.98 : th.pillarBaseAlpha);
            ctx.fill();
            ctx.strokeStyle = shadeRgb(seg.color.base, f.light * 1.18, 0.32);
            ctx.lineWidth = 0.65;
            ctx.stroke();
          }

          if (seg === m.segments[m.segments.length - 1]) {
            ctx.beginPath();
            topRing.forEach((pt, idx) => {
              if (idx === 0) ctx.moveTo(pt.x, pt.y);
              else ctx.lineTo(pt.x, pt.y);
            });
            ctx.closePath();
            ctx.fillStyle = shadeRgb(seg.color.base, 1.22, 0.98);
            ctx.fill();
            ctx.strokeStyle = th.capStroke;
            ctx.lineWidth = isSel ? 1.4 : 0.85;
            ctx.stroke();
          }
        }

        // Floating energy beam & diamond crown for selected / alert plots
        const topCenter = proj.project(p.wx, p.wy, topZ);
        if (isSel || isHov || m.primary === 'offline') {
          const beamTop = proj.project(p.wx, p.wy, topZ + (isSel ? 24 : 12));
          const beamGrad = ctx.createLinearGradient(topCenter.x, topCenter.y, beamTop.x, beamTop.y);
          beamGrad.addColorStop(0, shadeRgb(primaryPal.base, 1.05, isSel ? 0.85 : 0.48));
          beamGrad.addColorStop(1, shadeRgb(primaryPal.base, 1.05, 0));
          ctx.beginPath();
          ctx.moveTo(topCenter.x, topCenter.y);
          ctx.lineTo(beamTop.x, beamTop.y);
          ctx.strokeStyle = beamGrad;
          ctx.lineWidth = isSel ? 2.2 : 1.25;
          ctx.stroke();

          if (isSel || isHov) {
            const floatZ = topZ + 10 + Math.sin(timeSec * 3.5) * 2.0;
            const dPt = proj.project(p.wx, p.wy, floatZ);
            ctx.save();
            ctx.translate(dPt.x, dPt.y);
            ctx.beginPath();
            ctx.moveTo(0, -6); ctx.lineTo(5, 0); ctx.lineTo(0, 6); ctx.lineTo(-5, 0);
            ctx.closePath();
            ctx.fillStyle = th.crownFill;
            ctx.shadowColor = primaryPal.hex;
            ctx.shadowBlur = 12;
            ctx.fill();
            if (th.crownStroke) {
              ctx.shadowBlur = 0;
              ctx.strokeStyle = th.crownStroke;
              ctx.lineWidth = 1.2;
              ctx.stroke();
            }
            ctx.restore();
          }
        }

        const pad = 7;
        this.hitBoxes.push({
          plot: p.plot,
          x0: minSx - pad,
          x1: maxSx + pad,
          y0: Math.min(minSy, topCenter.y) - pad,
          y1: maxSy + pad,
        });

        labelCandidates.push({ p, topCenter, isSel, isHov, primaryPal });
      }

      this._drawPlotLabels(ctx, labelCandidates);
    }

    _drawPlotLabels(ctx, candidates) {
      const th = this.theme;
      const ordered = [...candidates].sort((a, b) =>
        Number(b.isSel) - Number(a.isSel) ||
        Number(b.isHov) - Number(a.isHov) ||
        (b.p.offline || 0) - (a.p.offline || 0) ||
        (b.p.total || 0) - (a.p.total || 0)
      );
      const placed = [];
      const maxLabels = Math.min(26, Math.round(9 + this.cam.zoom * 7));

      ctx.save();
      ctx.textBaseline = 'middle';
      for (const item of ordered) {
        if (!item.isSel && !item.isHov && placed.length >= maxLabels) break;
        const { p, topCenter, isSel, isHov, primaryPal } = item;
        const name = p.plot.length > 10 ? p.plot.slice(0, 9) + '…' : p.plot;
        const rate = p.total ? Math.round((p.healthy / p.total) * 100) + '%' : '0%';
        const text = isSel || isHov ? `${p.plot}  ${p.healthy}/${p.total} (${rate})` : name;
        ctx.font = (isSel || isHov)
          ? '600 12px "PingFang SC", "Microsoft YaHei", system-ui, sans-serif'
          : '500 11px "PingFang SC", "Microsoft YaHei", system-ui, sans-serif';
        const tw = ctx.measureText(text).width;
        const bw = tw + 22;
        const bh = isSel || isHov ? 24 : 20;
        const bx = topCenter.x - bw * 0.5;
        const by = topCenter.y - (isSel || isHov ? 38 : 26) - bh * 0.5;

        if (bx < 8 || bx + bw > this._w - 8 || by < 14 || by + bh > this._h - 14) continue;
        const collides = placed.some(b =>
          !(bx + bw + 6 < b[0] || bx - 6 > b[2] || by + bh + 4 < b[1] || by - 4 > b[3])
        );
        if (collides && !isSel && !isHov) continue;

        placed.push([bx, by, bx + bw, by + bh]);

        // Thin leader stem connecting pillar cap to floating label pill
        ctx.beginPath();
        ctx.moveTo(topCenter.x, topCenter.y - 3);
        ctx.lineTo(topCenter.x, by + bh);
        ctx.strokeStyle = shadeRgb(primaryPal.base, 1.0, isSel || isHov ? 0.85 : 0.45);
        ctx.lineWidth = isSel || isHov ? 1.4 : 0.9;
        ctx.stroke();

        // Rounded pill tag
        ctx.beginPath();
        const rad = 6;
        ctx.moveTo(bx + rad, by);
        ctx.lineTo(bx + bw - rad, by);
        ctx.quadraticCurveTo(bx + bw, by, bx + bw, by + rad);
        ctx.lineTo(bx + bw, by + bh - rad);
        ctx.quadraticCurveTo(bx + bw, by + bh, bx + bw - rad, by + bh);
        ctx.lineTo(bx + rad, by + bh);
        ctx.quadraticCurveTo(bx, by + bh, bx, by + bh - rad);
        ctx.lineTo(bx, by + rad);
        ctx.quadraticCurveTo(bx, by, bx + rad, by);
        ctx.closePath();

        ctx.save();
        if (th.pillShadow) {
          ctx.shadowColor = th.pillShadow;
          ctx.shadowBlur = isSel || isHov ? 12 : 6;
          ctx.shadowOffsetY = 2;
        }
        ctx.fillStyle = isSel || isHov ? th.pillActiveBg : th.pillBg;
        ctx.fill();
        ctx.restore();

        ctx.strokeStyle = isSel || isHov ? primaryPal.hex : shadeRgb(primaryPal.base, 0.9, 0.42);
        ctx.lineWidth = isSel || isHov ? 1.4 : 0.95;
        ctx.stroke();

        ctx.fillStyle = primaryPal.hex;
        ctx.beginPath();
        ctx.arc(bx + 7, by + bh * 0.5, 2.7, 0, Math.PI * 2);
        ctx.fill();

        ctx.fillStyle = isSel || isHov ? th.pillActiveText : th.pillText;
        ctx.textAlign = 'left';
        ctx.fillText(text, bx + 13, by + bh * 0.5 + 0.5);
      }
      ctx.restore();
    }

    _drawParticles(ctx, proj, timeSec) {
      const th = this.theme;
      ctx.save();
      for (const pt of this.particles) {
        const z = (pt.z + timeSec * pt.speed * 8) % 90;
        const p = proj.project(pt.x, pt.y, z);
        if (p.x < 0 || p.x > this._w || p.y < 0 || p.y > this._h) continue;
        const alpha = Math.sin((z / 90) * Math.PI) * th.particleMaxAlpha;
        if (alpha <= 0.015) continue;
        ctx.fillStyle = `rgba(${th.particleRgb}, ${alpha.toFixed(2)})`;
        ctx.beginPath();
        ctx.arc(p.x, p.y, pt.size, 0, Math.PI * 2);
        ctx.fill();
      }
      ctx.restore();
    }
  }

  return {
    PALETTE,
    PALETTES,
    THEMES,
    HIDDEN_DISTRICTS,
    filterGeography,
    buildWorldGeo,
    declusterPlots,
    createCamera,
    makeProjector,
    pillarMetrics,
    Kunming3DStage,
  };
});
