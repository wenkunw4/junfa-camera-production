"use strict";

/* ── 图表 ── */
function lineChart(data, series, H = 132) {
  if (!data.length) return `<div class="empty">该条件下没有数据</div>`;
  const W = 280, padL = 30, padR = 8, padT = 8, padB = 20;
  const maxV = Math.max(1, ...data.flatMap(d => series.map(s => d[s.key] || 0)));
  const times = data.map(d => Date.parse(String(d.d).slice(0, 10)));
  const span = times[times.length - 1] - times[0];
  const x = i => padL + (span ? (times[i] - times[0]) / span : .5) * (W - padL - padR);
  const y = v => H - padB - (v / maxV) * (H - padT - padB);
  const grid = [0, maxV].map(t =>
    `<line x1="${padL}" y1="${y(t)}" x2="${W - padR}" y2="${y(t)}"
      stroke="rgba(255,255,255,.08)"/>
     <text x="${padL - 5}" y="${y(t) + 3.5}" text-anchor="end" font-size="9.5"
      fill="#5a6e88">${t}</text>`).join("");
  const every = Math.ceil(data.length / 5);
  const xl = data.map((d, i) => (i % every === 0 || i === data.length - 1)
    ? `<text x="${x(i)}" y="${H - 6}" text-anchor="middle" font-size="9.5"
        fill="#5a6e88">${esc(String(d.d).slice(5))}</text>` : "").join("");
  const paths = series.map(s => {
    const pts = data.map((d, i) => `${x(i)},${y(d[s.key] || 0)}`).join(" ");
    return `<polyline points="${pts}" fill="none" stroke="${s.color}" stroke-width="1.8"
      stroke-linejoin="round" style="filter:drop-shadow(0 0 4px ${s.color})"/>` +
      (data.length === 1 ? `<circle cx="${x(0)}" cy="${y(data[0][s.key] || 0)}" r="2.5" fill="${s.color}"/>` : "");
  }).join("");
  const legend = series.map(s =>
    `<span style="color:${s.color}">■</span> ${esc(s.label)}`).join("　");
  return `<div style="font-size:11px;color:var(--ink-2);margin-bottom:4px">${legend}</div>
    <svg class="chart" viewBox="0 0 ${W} ${H}">${grid}${paths}${xl}</svg>`;
}

function bars(rows, label, value, color = "var(--cyan)") {
  if (!rows.length) return `<div class="empty">无数据</div>`;
  const max = Math.max(1, ...rows.map(r => r[value] || 0));
  return `<div class="bars">` + rows.map(r => `
    <div class="bar-row"><span class="lbl" title="${esc(r[label])}">${esc(r[label])}</span>
      <span class="bar-track"><span class="bar-fill"
        style="width:${Math.max(2, Math.round((r[value] || 0) / max * 100))}%;background:${color}"></span></span>
      <span class="num">${num(r[value])}</span></div>`).join("") + `</div>`;
}
