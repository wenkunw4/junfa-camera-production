'use strict';
(() => {
  const $ = id => document.getElementById(id);
  const form = $('point-form');
  const dialog = $('point-editor');
  const selected = new Set();
  const pageSize = 25;
  let data, editing, page = 1, requestId = 0, busy = false;
  const escape = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const options = (element, values, empty) => {
    element.replaceChildren(...(empty ? [new Option(empty, '')] : []),
      ...values.map(([value, label]) => new Option(label, value)));
  };
  async function api(path='', init={}) {
    const response = await fetch('/api/point-maintenance'+path, {
      cache:'no-store', ...init, headers:{'Content-Type':'application/json','X-Admin-Intent':'maintain-point'},
    });
    const result = await response.json().catch(()=>({}));
    if (!response.ok) {
      const error = new Error(typeof result.detail==='string' ? result.detail : '当前请求未完成，请检查输入或稍后重试。');
      error.status=response.status;
      throw error;
    }
    return result;
  }
  function message(text='') {
    $('point-message').textContent=text;
    $('point-message').hidden=!text;
  }
  let credentialPage = null, originalPassword = '';
  function loadPasswords(rows) {
    const recordIds = rows.filter(row=>data.writable && row.has_password).map(row=>row.record_id);
    if (!recordIds.length) { credentialPage=null; return; }
    const key = JSON.stringify([data.plot,recordIds]);
    if (credentialPage?.key !== key) {
      const request = api('/page-passwords',{
        method:'POST',body:JSON.stringify({plot:data.plot,record_ids:recordIds}),
      });
      credentialPage = {key,request};
    }
    const current = credentialPage;
    current.request.then(({passwords})=>{
      if (credentialPage!==current) return;
      for (const cell of document.querySelectorAll('[data-point-password]')) {
        const value = passwords[cell.dataset.pointPassword];
        cell.textContent = '密码：' + (value || '暂不可读取');
      }
    }).catch(()=>{
      if (credentialPage!==current) return;
      credentialPage=null;
      for (const cell of document.querySelectorAll('[data-point-password]')) cell.textContent='密码：读取失败';
    });
  }
  const tabs = ['basic','more'];
  function selectTab(active) {
    for (const tab of tabs) {
      const button = $('point-tab-'+tab);
      button.setAttribute('aria-selected',String(tab===active));
      button.tabIndex = tab===active ? 0 : -1;
      $('point-'+tab).hidden = tab!==active;
    }
  }
  for (const tab of tabs) {
    const button = $('point-tab-'+tab);
    button.onclick = () => selectTab(tab);
    button.onkeydown = event => {
      if (!['ArrowLeft','ArrowRight','Home','End'].includes(event.key)) return;
      event.preventDefault();
      const target = event.key==='Home' ? 'basic' : event.key==='End' ? 'more' : tabs.find(item=>item!==tab);
      selectTab(target);
      $('point-tab-'+target).focus();
    };
  }
  form.addEventListener('invalid', event => {
    const panel = event.target.closest('[role="tabpanel"]');
    if (panel?.hidden) selectTab(panel.id.replace('point-',''));
  }, true);
  function render() {
    const sub = $('point-sub').value;
    const state = $('point-state').value;
    const query = $('point-search').value.trim().toLowerCase();
    const rules = new Map(data.rules.map(rule => [rule.rule_code, rule.name]));
    const inScope = data.rows.filter(row => !sub || row.sub_plot===sub);
    const rows = inScope.filter(row => (!state || row.display_status===state) &&
      [row.name,row.auto_no,row.ip,row.rule_code,rules.get(row.rule_code)].some(value => String(value || '').toLowerCase().includes(query)));
    $('point-metrics').innerHTML = ['全部点位','在线','离线','未上线','信息缺失'].map((label,i) => {
      const value = i ? label : '';
      const total = i ? inScope.filter(row=>row.display_status===value).length : inScope.length;
      const tone = i===1 ? 'highlight' : i===2 ? 'alert' : '';
      return `<button type="button" class="metric point-status-card ${tone}" data-point-status="${value}" aria-pressed="${state===value}" aria-controls="point-rows"><span class="metric-top">${label}</span><strong>${total}</strong></button>`;
    }).join('');
    const pages = Math.max(1,Math.ceil(rows.length/pageSize));
    page = Math.min(pages,page);
    $('point-count').textContent = `当前筛选 ${rows.length} 台`;
    $('point-pagination').textContent = `第 ${page} / ${pages} 页`;
    $('point-prev').disabled=page<=1;
    $('point-next').disabled=page>=pages;
    const visible = rows.slice((page-1)*pageSize,page*pageSize);
    $('batch-open').disabled=!data.writable || !selected.size;
    $('batch-open').textContent=selected.size ? '批量维护（'+selected.size+'）' : '批量维护';
    $('batch-page').disabled=!data.writable || !visible.length;
    $('batch-page').checked=!!visible.length && visible.every(row=>selected.has(row.record_id));
    $('batch-page').onchange=event=>{
      visible.forEach(row=>event.target.checked ? selected.add(row.record_id) : selected.delete(row.record_id));
      render();
    };
    $('point-rows').innerHTML = visible.map(row => {
      const heartbeat = [row.last_ok_at,row.last_fail_at].filter(Boolean).sort().at(-1);
      const tone = {'在线':'healthy','离线':'offline','信息缺失':'incomplete','未上线':'unlaunched'}[row.display_status];
      return `<tr><td><input type="checkbox" aria-label="选择点位" data-select="${escape(row.record_id)}" ${selected.has(row.record_id)?"checked":""} ${data.writable?"":"disabled"}></td><td><strong>${escape(row.name || '未命名')}</strong><small>${escape(row.auto_no || row.record_id)}</small></td><td>${escape(row.sub_plot || '未登记')}</td><td class="point-connection">${escape(row.brand || '未登记')}<small>IP：${escape(row.ip || '未登记')}</small><small>账号：${escape(row.username || '未登记')}</small>${data.writable && row.has_password ? `<small data-point-password="${escape(row.record_id)}">密码：读取中…</small>` : `<small>密码：${row.has_password?'已设置':'未登记'}</small>`}</td><td>${escape(row.scene || '未登记')}</td><td>${escape(rules.get(row.rule_code) || row.rule_code || '未登记')}</td><td><span class="badge ${tone}">${escape(row.display_status)}</span><small>${escape(heartbeat?.replace('T',' ') || '无')}</small></td><td><button class="detail-link" data-point="${escape(row.record_id)}">${data.writable?'编辑':'查看'}</button></td></tr>`;
    }).join('') || '<tr><td colspan="8">没有符合条件的点位</td></tr>';
    loadPasswords(visible);
  }
  async function load(plot='') {
    const id = ++requestId;
    credentialPage = null;
    $('point-rows').replaceChildren();
    $('point-content').hidden=true;
    message('正在读取点位…');
    try {
      const result = await api(plot ? '?plot='+encodeURIComponent(plot) : '');
      if (id!==requestId) return;
      selected.clear();
      data = result;
      $('point-login').hidden=true;
      $('point-logout').hidden=!data.writable;
      if (!data.plots.length) {message('当前账号没有可维护的标准地块。'); return;}
      options($('point-plot'), data.plots.map(item => [item,item]));
      $('point-plot').value=data.plot;
      options($('point-sub'), data.sites.filter(site=>site.sub_plot).map(site => [site.sub_plot,site.sub_plot]),'全部子地块');
      $('point-add').disabled=data.writable && (!data.sites.some(site=>site.sub_plot) || !data.rules.length);
      page=1;
      render();
      $('point-content').hidden=false;
      message(data.live_test?'本地联调直接写入生产库。生产飞书同步仍在运行，后续同步可能覆盖本次修改。':(data.writable?'':'当前为只读预览。'));
    } catch (err) {
      if (id===requestId) {
        if (err.status===401) {
          location.replace('./');
          return;
        }
        message(err.message);
        $('point-login').hidden=false;
      }
    }
  }
  async function open(row) {
    editing=row;
    originalPassword='';
    form.reset();
    selectTab('basic');
    $('editor-title').textContent=row ? (data.writable?'编辑点位':'点位详情') : '新增点位';
    $('point-error').textContent='';
    $('point-delete').hidden=!row || !data.writable;
    const submit = form.querySelector('[type=submit]');
    submit.disabled=!data.writable;
    submit.textContent=data.writable?'保存点位':'只读预览，无法保存';
    for(const input of form.querySelectorAll('input,select,textarea')) input.disabled=!data.writable && !!row;
    const subPlots = data.sites.map(site=>site.sub_plot).filter(Boolean);
    options(form.elements.sub_plot, subPlots.map(sub=>[sub,sub]),'请选择子地块');
    options(form.elements.rule_code, data.rules.map(rule=>[rule.rule_code,`${rule.name || rule.rule_code} · ${rule.rule_code}`]),'请选择 AI 规则');
    for (const key of ['name','scene','brand','sub_plot','rule_code']) form.elements[key].value=row?.[key] || '';
    updateScene();
    if (!row) form.elements.sub_plot.value=subPlots.length===1 ? subPlots[0] : $('point-sub').value;
    form.elements.work_start.value=row ? (row.work_start || '') : '09:00';
    form.elements.work_duration.value=row ? (row.work_duration || '') : '9';
    form.elements.detect_region.value=row?.detect_region || '';
    form.elements.host.value=row?.ip || '';
    form.elements.username.value=row?.username || '';
    form.elements.password.required=!row?.has_password;
    form.elements.channel.value=row ? (row.channel || '') : '1';
    form.elements.channel.required=!row?.has_stream;
    options($('point-brands'),(data.templates || []).map(template=>[template.brand,template.brand]));
    const password = form.elements.password;
    password.value = '';
    const hint = $('point-stream-hint');
    hint.textContent = row?.has_password ? (data.writable ? '正在读取密码…' : '已设置密码') : '';
    updateStreamPreview();
    dialog.showModal();
    if (row?.has_password && data.writable) {
      try {
        const pending = credentialPage?.request;
        const result = pending && (await pending).passwords[row.record_id];
        if (!dialog.open || editing!==row) return;
        const value = result ?? (await api('/page-passwords',{
          method:'POST',body:JSON.stringify({plot:data.plot,record_ids:[row.record_id]}),
        })).passwords[row.record_id];
        if (!dialog.open || editing!==row) return;
        originalPassword = value ?? '';
        if (!password.value) password.value = originalPassword;
        hint.textContent = value ? '可直接修改摄像头密码。' : '暂不可读取密码。留空保留原值。';
      } catch (error) {
        if (dialog.open && editing===row) hint.textContent = '认证信息暂不可读取。留空保留原值。';
      }
    }
  }
  function updateScene() {
    const rule = data.rules.find(r=>r.rule_code===form.elements.rule_code.value);
    form.elements.scene.value=rule?.category || (editing?.rule_code===rule?.rule_code ? editing?.scene || '' : '');
  }
  form.elements.rule_code.onchange=updateScene;
  function updateStreamPreview() {
    const template = (data.templates || []).find(row => row.brand===form.elements.brand.value.trim());
    const host=form.elements.host.value.trim();
    const channel=form.elements.channel.value.trim();
    $('point-rtsp-preview').value=template && host && channel
      ? `rtsp://${form.elements.username.value || '账号'}:••••••@${host}:554${template.path_prefix}${channel}${template.stream_suffix}` : '';
  }
  for (const key of ['brand','host','channel','username']) form.elements[key].addEventListener('input',updateStreamPreview);
  async function mutate(path, method, body) {
    if (busy) return;
    busy=true;
    $('point-error').textContent='';
    form.querySelectorAll('button').forEach(button=>button.disabled=true);
    try {
      await api(path,{method,body});
      dialog.close();
      const plot=data.plot;
      await load(plot);
    } catch (err) {
      $('point-error').textContent=err.message;
    } finally {
      busy=false;
      form.querySelectorAll('button').forEach(button=>button.disabled=false);
    }
  }
  form.addEventListener('submit', event => {
    event.preventDefault();
    if (!data.writable) return;
    const body = Object.fromEntries(new FormData(form));
    for (const key of ['work_start','work_duration','detect_region']) {
      if (body[key] === (editing?.[key] || '')) delete body[key];
    }
    if (editing && body.password===originalPassword) delete body.password;
    body.plot=data.plot;
    body.version=editing?.content_hash || '';
    mutate(editing ? '/'+encodeURIComponent(editing.record_id) : '', editing ? 'PUT' : 'POST', JSON.stringify(body));
  });
  $('point-delete').onclick=()=>{
    if (editing && confirm(`删除「${editing.name || editing.record_id}」后，终端将停止巡检这个点位。确定删除？`)) {
      mutate('/'+encodeURIComponent(editing.record_id)+'?version='+encodeURIComponent(editing.content_hash),'DELETE');
    }
  };
  $('point-close').onclick=()=>{if (!busy) dialog.close();};
  dialog.addEventListener('cancel', event => {if (busy) event.preventDefault();});
  dialog.addEventListener('close',()=>{form.reset(); originalPassword=''; editing=null;});
  $('point-add').onclick=()=>open(null);
  $('point-rows').addEventListener('click',event=>{
    const id=event.target.closest('[data-point]')?.dataset.point;
    const row=data.rows.find(item=>item.record_id===id);
    if (row) open(row);
  });
  const batchForm=$('batch-form'), batchDialog=$('batch-dialog');
  $('point-rows').onchange=event=>{
    const id=event.target.dataset.select;
    if(id){ if(event.target.checked) selected.add(id); else selected.delete(id); render(); }
  };
  $('batch-open').onclick=()=>{
    batchForm.reset();
    options(batchForm.elements.brand, (data.templates || []).map(t=>[t.brand,t.brand]), '保留原厂家');
    options(batchForm.elements.sub_plot,data.sites.filter(s=>s.sub_plot).map(s=>[s.sub_plot,s.sub_plot]),'保留原子地块');
    $('batch-scope').textContent=data.plot+' · 已选 '+selected.size+' 个点位';
    $('batch-message').textContent='';
    batchDialog.showModal();
  };
  $('batch-cancel').onclick=()=>{if(!busy) batchDialog.close();};
  batchDialog.oncancel=event=>{if(busy) event.preventDefault();};
  batchDialog.onclose=()=>batchForm.reset();
  batchForm.onsubmit=async event=>{
    event.preventDefault();
    if(busy || !data.writable) return;
    const changes=Object.fromEntries(new FormData(batchForm));
    if(!changes.sub_plot && !changes.brand && !changes.username && !changes.password){
      $('batch-message').textContent='请选择要修改的项目'; return;
    }
    if(Boolean(changes.username.trim())!==Boolean(changes.password)){
      $('batch-message').textContent='请同时填写账号和密码'; return;
    }
    const versions=Object.fromEntries(data.rows.filter(r=>selected.has(r.record_id)).map(r=>[r.record_id,r.content_hash]));
    busy=true;
    $('batch-message').textContent='正在保存…';
    try {
      const result=await api('/batch',{method:'POST',body:JSON.stringify({...changes,plot:data.plot,versions})});
      batchDialog.close(); await load(data.plot); message('已更新 '+result.updated+' 个点位。');
    } catch(err) { $('batch-message').textContent=err.message; }
    finally { busy=false; }
  };
  $('point-metrics').addEventListener('click', event => {
    const card = event.target.closest('[data-point-status]');
    if (!card) return;
    const status = card.dataset.pointStatus;
    $('point-state').value = status;
    $('point-state').dispatchEvent(new Event('input'));
    $('point-metrics').querySelector('[aria-pressed="true"]')?.focus({preventScroll:true});
  });
  $('point-plot').onchange=event=>load(event.target.value);
  for(const id of ['point-sub','point-state','point-search']) $(id).oninput=()=>{page=1;selected.clear();render();};
  $('point-prev').onclick=()=>{page--;render();};
  $('point-next').onclick=()=>{page++;render();};
  $('point-logout').onclick=async()=>{
    try {
      await api('/logout',{method:'POST'});
      location.replace('./');
    } catch(err) {
      message(err.message);
    }
  };
  load();
})();
