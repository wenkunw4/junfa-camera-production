"use strict";
(() => {
  const selector = "#model-choice, .filters select, .point-filters select, #status-filter, select[id^='f-'], #machine-project, #machine-plot, #machine-sub";
  const controls = new Map();
  const popup = document.createElement("div");
  popup.className = "select-search-popup";
  popup.hidden = true;
  const search = document.createElement("input");
  search.type = "search";
  search.placeholder = "输入文字搜索选项";
  search.setAttribute("aria-label", "搜索下拉选项");
  const results = document.createElement("div");
  results.className = "select-search-results";
  popup.append(search,results);
  document.body.append(popup);
  let active;

  function sync(select, button) {
    const caption = select.selectedOptions[0]?.label || "请选择";
    if (button.textContent !== caption) button.textContent = caption;
    button.disabled = select.disabled;
    button.hidden = select.hidden;
  }

  function close(restoreFocus = false) {
    if (!active) return;
    const button = controls.get(active);
    button.setAttribute("aria-expanded","false");
    active = undefined;
    popup.hidden = true;
    if (restoreFocus) button.focus();
  }

  function choose(option) {
    const select = active;
    close(true);
    if (select.selectedIndex === option.index) return;
    select.selectedIndex = option.index;
    select.dispatchEvent(new Event("input",{bubbles:true}));
    select.dispatchEvent(new Event("change",{bubbles:true}));
    sync(select,controls.get(select));
  }

  function render() {
    if (!active) return;
    const query = search.value.trim().normalize("NFKC").toLocaleLowerCase();
    results.replaceChildren();
    for (const option of active.options) {
      if (option.hidden || option.disabled || option.closest("optgroup")?.disabled ||
          !option.label.normalize("NFKC").toLocaleLowerCase().includes(query)) continue;
      const item = document.createElement("button");
      item.type = "button";
      item.textContent = option.label;
      item.setAttribute("aria-pressed",String(option.selected));
      item.onclick = () => choose(option);
      results.append(item);
    }
    if (!results.childElementCount) {
      const empty = document.createElement("p");
      empty.textContent = "没有匹配的选项";
      results.append(empty);
    }
  }

  function open(select, button) {
    if (active === select) return close(true);
    close();
    active = select;
    (select.closest("dialog") || document.fullscreenElement || document.body).append(popup);
    const rect = button.getBoundingClientRect();
    const width = Math.min(Math.max(rect.width,220),window.innerWidth-16);
    popup.style.width = width+"px";
    popup.style.left = Math.max(8,Math.min(rect.left,window.innerWidth-width-8))+"px";
    popup.hidden = false;
    search.value = "";
    render();
    const above = window.innerHeight-rect.bottom < 270 && rect.top > window.innerHeight-rect.bottom;
    const space = above ? rect.top : window.innerHeight-rect.bottom;
    results.style.maxHeight = Math.min(226,Math.max(48,space-54))+"px";
    popup.style.top = (above ? Math.max(4,rect.top-popup.offsetHeight-4) : rect.bottom+4)+"px";
    button.setAttribute("aria-expanded","true");
    search.focus();
  }

  function update() {
    for (const [select,button] of controls) {
      if (!select.isConnected) {
        if (select===active) close();
        controls.delete(select);
      } else sync(select,button);
    }
    for (const select of document.querySelectorAll(selector)) {
      if (select.multiple || controls.has(select)) continue;
      const button = document.createElement("button");
      button.type="button";
      button.className="select-search-trigger";
      button.setAttribute("aria-expanded","false");
      const label = select.getAttribute("aria-label") || select.labels?.[0]?.textContent?.trim();
      if (label) button.setAttribute("aria-label",label);
      button.onclick=()=>open(select,button);
      controls.set(select,button);
      select.classList.add("select-search-native");
      select.after(button);
      sync(select,button);
      select.addEventListener("invalid",event=>{
        event.preventDefault();
        open(select,button);
      });
    }
  }

  search.addEventListener("input",render);
  popup.addEventListener("keydown",event=>{
    if (event.key==="Escape") {
      event.preventDefault();
      close(true);
    } else if (event.key==="ArrowDown" || event.key==="ArrowUp") {
      event.preventDefault();
      const items=Array.from(results.querySelectorAll("button"));
      const position=items.indexOf(document.activeElement);
      const index=position===-1 ? (event.key==="ArrowDown"?0:items.length-1) :
        position+(event.key==="ArrowDown"?1:-1);
      (items[index] || search).focus();
    } else if (event.key==="Enter" && event.target===search) {
      event.preventDefault();
      results.querySelector("button")?.click();
    }
  });
  document.addEventListener("pointerdown",event=>{
    if (active && !popup.contains(event.target) && !controls.get(active).contains(event.target)) close();
  });
  document.addEventListener("focusin",event=>{
    if (active && !popup.contains(event.target) && event.target!==controls.get(active)) close();
  });
  window.addEventListener("resize",()=>close());
  window.addEventListener("scroll",event=>{if (!popup.contains(event.target)) close();},true);
  let frame;
  function schedule() {
    if (!frame) frame=requestAnimationFrame(()=>{frame=0;update();});
  }
  new MutationObserver(records=>{
    if (records.some(record=>!popup.contains(record.target) && !record.target.closest?.(".select-search-trigger"))) schedule();
  }).observe(document.body,{childList:true,subtree:true,attributes:true,attributeFilter:["disabled","hidden","selected"]});
  for (const event of ["change","click","reset"]) document.addEventListener(event,schedule);
  update();
})();
