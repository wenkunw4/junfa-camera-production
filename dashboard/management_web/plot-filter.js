"use strict";
// Keep the selection while refreshing records, but never carry a plot across projects.
function standardPlotScope(rows, project, plot, name = r => r.project) {
  function fill(select, values, label) {
    const selected = select.value;
    const names = [...new Set(values.filter(Boolean))].sort((a,b)=>a.localeCompare(b,"zh"));
    if (select.options.length !== names.length+1 || names.some((v,i)=>select.options[i+1].value!==v))
      select.replaceChildren(new Option(label,""), ...names.map(v=>new Option(v,v)));
    select.value = names.includes(selected) ? selected : "";
  }
  fill(project,rows.map(name),"所有项目");
  const scoped = project.value ? rows.filter(r=>name(r)===project.value) : rows;
  fill(plot,scoped.map(r=>r.plot),"全部标准地块");
  return plot.value ? scoped.filter(r=>r.plot===plot.value) : scoped;
}
