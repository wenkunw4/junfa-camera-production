"use strict";
window.renderRuntimeFilters = function (container, select, groups, active, onSelect) {
  container.replaceChildren();
  for (const option of select.querySelectorAll("[data-runtime-option]")) option.remove();
  for (const [parent, counts] of Object.entries(groups || {})) {
    const group = document.createElement("div");
    group.className = "runtime-tags";
    const title = document.createElement("b");
    title.textContent = parent === "healthy" ? "在线分析" : "离线原因";
    group.append(title);
    for (const [label, count] of Object.entries(counts)) {
      if (!count && active !== label && !["分析成功","分析失败","取流连接失败","账号或密码校验失败"].includes(label)) continue;
      const caption = label === "客户端离线" ? "终端心跳超时" : label;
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
