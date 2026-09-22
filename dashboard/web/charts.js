"use strict";

/* ── 图表 ── */
function lineChart(data, series, H = 132, W = 280) {
  if (!data.length) return `<div class="empty">该条件下没有数据</div>`;
  const padL = 30, padR = 8, padT = 8, padB = 20;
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
  const targets = data.map((d,i) => {
    const left = i ? (x(i-1)+x(i))/2 : padL;
    const right = i+1<data.length ? (x(i)+x(i+1))/2 : W-padR;
    const detail = { date:String(d.d).slice(0,10), values:series.map(s=>({label:s.label,value:d[s.key]||0,color:s.color})) };
    const label = `${detail.date} ${detail.values.map(v=>`${v.label} ${v.value}`).join("，")}`;
    return `<g class="chart-day-group"><line class="chart-guide" x1="${x(i)}" x2="${x(i)}" y1="${padT}" y2="${H-padB}"/>
      <rect class="chart-day" x="${left}" y="${padT}" width="${Math.max(.1,right-left)}" height="${H-padT-padB}"
        tabindex="0" aria-label="${esc(label)}" data-chart-day="${esc(JSON.stringify(detail))}"/></g>`;
  }).join("");
  const legend = series.map(s =>
    `<span style="color:${s.color}">■</span> ${esc(s.label)}`).join("　");
  return `<div style="font-size:11px;color:var(--ink-2);margin-bottom:4px">${legend}</div>
    <svg class="chart trend-chart" aria-label="按创建日期的巡检批次" viewBox="0 0 ${W} ${H}">${grid}${paths}${xl}${targets}</svg>`;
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

function bindChartTips(root) {
  const tip = $("#chart-tip");
  tip.hidden=true;
  root.querySelectorAll(".trend-chart").forEach(chart => {
    const hide = () => { tip.hidden=true; chart.querySelectorAll(".on").forEach(el=>el.classList.remove("on")); };
    const show = (target,x,y) => {
      if (!target) { hide(); return; }
      const d=JSON.parse(target.dataset.chartDay);
      tip.innerHTML=`<b>${esc(d.date)}</b><div class="g">${d.values.map(v=>`<span>${esc(v.label)}</span><span>${num(v.value)}</span>`).join("")}</div>`;
      tip.hidden=false;
      tip.style.left=Math.max(8,Math.min(x+12,innerWidth-tip.offsetWidth-8))+"px";
      tip.style.top=Math.max(8,Math.min(y+12,innerHeight-tip.offsetHeight-8))+"px";
      chart.querySelectorAll(".on").forEach(el=>el.classList.remove("on"));
      target.parentElement.classList.add("on");
    };
    chart.addEventListener("pointermove",e=>show(e.target.closest("[data-chart-day]"),e.clientX,e.clientY));
    chart.addEventListener("pointerleave",hide);
    chart.addEventListener("focusin",e=>{const r=e.target.getBoundingClientRect();show(e.target.closest("[data-chart-day]"),r.left+r.width/2,r.top);});
    chart.addEventListener("focusout",hide);
    chart.addEventListener("keydown",e=>{
      if(e.key==='Escape'){hide();return;}
      if(!['ArrowLeft','ArrowRight'].includes(e.key))return;
      const days=[...chart.querySelectorAll('[data-chart-day]')],i=days.indexOf(e.target);
      const next=days[i+(e.key==='ArrowRight'?1:-1)];if(next){e.preventDefault();next.focus();}
    });
  });
}
