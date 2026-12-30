"use strict";
window.renderRuntimeFilters = function (container, select, groups, active, onSelect) {
  container.replaceChildren();
  for (const option of select.querySelectorAll("[data-runtime-option]")) option.remove();
  for (const [parent, counts] of Object.entries(groups || {})) {
    const group = document.createElement("div");
    group.className = "runtime-tags";
    const title = document.createElement("b");
    title.textContent = ({healthy:"在线巡检",offline:"连接诊断",unknown:"待确认"})[parent];
    group.append(title);
    for (const [label, count] of Object.entries(counts)) {
      if (!count && active !== label && parent !== "offline" && !["分析成功","分析失败","在线截图失败"].includes(label)) continue;
      const caption = label === "客户端离线" ? "终端掉线" : label;
      const option = new Option(caption, label);
      option.dataset.runtimeOption = "";
      select.add(option);
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = caption + " " + count;
      button.setAttribute("aria-pressed", String(active === label));
      button.onclick = () => onSelect(active === label ? "" : label);
      group.append(button);
    }
    container.append(group);
  }
  select.value = active;
};
