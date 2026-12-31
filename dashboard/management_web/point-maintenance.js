'use strict';
(() => {
  const $ = id => document.getElementById(id);
  const form = $('point-form');
  const dialog = $('point-editor');
  const selected = new Set();
  const pageSize = 25;
  let data, editing, page = 1, requestId = 0, busy = false, filteredRows = [];
  const escape = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const options = (element, values, empty) => {
    element.replaceChildren(...(empty ? [new Option(empty, '')] : []),
      ...values.map(([value, label]) => new Option(label, value)));
  };
  async function api(path='', init={}) {
    const response = await fetch('/api/point-maintenance'+path, {
      cache:'no-store', ...init,
      headers:{'Content-Type':'application/json','X-Admin-Intent':'maintain-point', ...init.headers},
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
  const tabs = ['basic','more','photos'];
  const photoList = $('point-photo-list');
  const photoStatus = $('point-photo-status');
  const photoInput = $('point-photo-input');
  let photoRequest = 0;
  const photosPath = row => '/' + encodeURIComponent(row.record_id) + '/photos';
  const photoUrl = (row,id) => '/api/point-maintenance' + photosPath(row) + '/' + encodeURIComponent(id);
  const photoViewer = $('point-photo-viewer');
  const fullPhoto = $('point-photo-full');
  const viewStatus = $('point-photo-view-status');
  let viewing = null, photoIndex = 0;

  function showPhoto(index) {
    const ids = viewing?.photo_ids;
    if (!ids || index < 0 || index >= ids.length) return;
    photoIndex = index;
    fullPhoto.hidden=true;
    viewStatus.hidden=false;
    viewStatus.textContent='正在加载照片…';
    fullPhoto.alt=(viewing.name || '点位')+' · 照片 '+(index+1);
    fullPhoto.src=photoUrl(viewing,ids[index]);
    $('point-photo-controls').hidden=ids.length<2;
    $('point-photo-position').textContent=(index+1)+' / '+ids.length;
    $('point-photo-prev').disabled=index===0;
    $('point-photo-next').disabled=index===ids.length-1;
  }

  fullPhoto.onload=()=>{
    fullPhoto.hidden=false;
    viewStatus.hidden=true;
  };
  fullPhoto.onerror=()=>{
    if (viewing) viewStatus.textContent='照片暂时无法加载，请关闭后重试。';
  };
  $('point-photo-prev').onclick=()=>showPhoto(photoIndex-1);
  $('point-photo-next').onclick=()=>showPhoto(photoIndex+1);
  $('point-photo-close').onclick=()=>photoViewer.close();
  photoViewer.addEventListener('keydown',event=>{
    if (!['ArrowLeft','ArrowRight'].includes(event.key)) return;
    event.preventDefault();
    showPhoto(photoIndex+(event.key==='ArrowRight' ? 1 : -1));
  });
  photoViewer.addEventListener('close',()=>{
    viewing=null;
    fullPhoto.removeAttribute('src');
  });

  async function loadPhotos(row, notice='') {
    const id = ++photoRequest;
    photoList.replaceChildren();
    $('point-photo-toolbar').hidden=true;
    photoStatus.textContent=row ? '正在读取点位照片…' : '保存新点位后即可上传照片。';
    if (!row) return;
    try {
      const {photos} = await api(photosPath(row));
      if (id!==photoRequest || !dialog.open || editing!==row) return;
      const ids=photos.map(photo=>photo.photo_id);
      if (JSON.stringify(ids)!==JSON.stringify(row.photo_ids || [])) {
        row.photo_ids=ids;
        render();
      }
      $('point-photo-toolbar').hidden=!data.writable;
      photoStatus.textContent=notice || (photos.length ? '共 '+photos.length+' 张照片，可点击图片放大。' : '暂无点位照片。');
      for (const [index, photo] of photos.entries()) {
        const url=photosPath(row)+'/'+encodeURIComponent(photo.photo_id);
        const item=document.createElement('li');
        const zoom=document.createElement('button');
        zoom.type='button';
        zoom.className='point-photo-preview';
        zoom.setAttribute('aria-expanded','false');
        const image=new Image();
        image.loading='lazy';
        image.alt='点位照片 '+(index+1);
        image.src='/api/point-maintenance'+url;
        zoom.append(image);
        zoom.onclick=()=>{
          const expanded=item.classList.toggle('photo-expanded');
          zoom.setAttribute('aria-expanded',String(expanded));
        };
        item.append(zoom);
        if (data.writable) {
          const remove=document.createElement('button');
          remove.type='button';
          remove.className='detail-link danger';
          remove.textContent='删除照片';
          remove.onclick=()=>{
            if (!busy && confirm('确定删除这张点位照片？')) {
              editPhotos(row, ()=>api(url,{method:'DELETE'}), '已删除照片。');
            }
          };
          item.append(remove);
        }
        photoList.append(item);
      }
    } catch (err) {
      if (id===photoRequest) photoStatus.textContent=err.message;
    }
  }

  async function uploadImage(file) {
    // Keep uploads below the default reverse proxy request size.
    if (file.size<=900000) return file;
    if (file.size>12*1024*1024) throw new Error('请选择 12 MB 以内的图片。');
    const bitmap=await createImageBitmap(file);
    try {
      const canvas=document.createElement('canvas');
      const context=canvas.getContext('2d');
      const scale=Math.min(1,1600/Math.max(bitmap.width,bitmap.height));
      canvas.width=Math.max(1,Math.round(bitmap.width*scale));
      canvas.height=Math.max(1,Math.round(bitmap.height*scale));
      context.fillStyle='white';
      context.fillRect(0,0,canvas.width,canvas.height);
      context.drawImage(bitmap,0,0,canvas.width,canvas.height);
      for (const quality of [0.85,0.7,0.5]) {
        const blob=await new Promise(resolve=>canvas.toBlob(resolve,'image/jpeg',quality));
        if (blob?.size && blob.size<=900000) return blob;
      }
      throw new Error('图片压缩后仍过大，请选择较小的图片。');
    } finally {
      bitmap.close();
    }
  }

  async function editPhotos(row, action, notice) {
    if (busy) return;
    busy=true;
    photoStatus.textContent='正在保存照片…';
    $('point-photo-add').disabled=true;
    try {
      await action();
      await loadPhotos(row, notice);
    } catch (err) {
      await loadPhotos(row,err.message);
    } finally {
      $('point-photo-add').disabled=false;
      busy=false;
    }
  }

  $('point-photo-add').onclick=()=>photoInput.click();
  photoInput.onchange=()=>{
    const files=Array.from(photoInput.files);
    photoInput.value='';
    if (!editing || !data.writable || !files.length) return;
    const row=editing;
    editPhotos(row, async ()=>{
      const failed=[];
      for (const file of files) {
        try {
          const body=await uploadImage(file);
          await api(photosPath(row), {method:'POST', body, headers:{'Content-Type':'application/octet-stream'}});
        } catch (err) {
          failed.push(file.name+'（'+err.message+'）');
        }
      }
      if (failed.length) throw new Error(failed.length+' 张上传失败：'+failed.join('、'));
    }, '已上传 '+files.length+' 张照片。');
  };

  function selectTab(active) {
    for (const tab of tabs) {
      const button = $('point-tab-'+tab);
      button.setAttribute('aria-selected',String(tab===active));
      button.tabIndex = tab===active ? 0 : -1;
      $('point-'+tab).hidden = tab!==active;
    }
    if (active==='photos') loadPhotos(editing);
  }
  for (const tab of tabs) {
    const button = $('point-tab-'+tab);
    button.onclick = () => selectTab(tab);
    button.onkeydown = event => {
      if (!['ArrowLeft','ArrowRight','Home','End'].includes(event.key)) return;
      event.preventDefault();
      const step = event.key==='ArrowLeft' ? -1 : 1;
      const target = event.key==='Home' ? tabs[0] : event.key==='End' ? tabs.at(-1) :
        tabs[(tabs.indexOf(tab)+step+tabs.length)%tabs.length];
      selectTab(target);
      $('point-tab-'+target).focus();
    };
  }
  form.addEventListener('invalid', event => {
    const panel = event.target.closest('[role="tabpanel"]');
    if (panel?.hidden) selectTab(panel.id.replace('point-',''));
  }, true);
  function showSelection(){
    const visible = filteredRows.slice((page-1)*pageSize,page*pageSize);
    $('select-scope').hidden=!data.writable || !filteredRows.length || filteredRows.length>500 || selected.size===filteredRows.length;
    $('clear-selected').hidden=!selected.size;
    $('tags-open').disabled=!data.writable||!selected.size;
    $('tags-open').textContent=selected.size?'批量标签（'+selected.size+'）':'批量标签';
    $('batch-open').disabled=!data.writable || !data.plot || !selected.size;
    $('batch-open').textContent=selected.size ? '批量维护（'+selected.size+'）' : '批量维护';
    $('batch-page').disabled=!data.writable || !visible.length;
    $('batch-page').checked=!!visible.length && visible.every(row=>selected.has(row.record_id));
    $('batch-page').indeterminate=!$('batch-page').checked && visible.some(row=>selected.has(row.record_id));
    for(const el of $('point-rows').querySelectorAll('[data-select]'))el.checked=selected.has(el.dataset.select);
  }
  $('batch-page').onchange=event=>{
    for(const row of filteredRows.slice((page-1)*pageSize,page*pageSize)){
      if(event.target.checked)selected.add(row.record_id);else selected.delete(row.record_id);
    }
    showSelection();
  };
  $('select-scope').onclick=()=>{if(filteredRows.length<=500)filteredRows.forEach(r=>selected.add(r.record_id));showSelection()};
  $('clear-selected').onclick=()=>{selected.clear();showSelection()};
  function render() {
    const sub = $('point-sub').value;
    const state = $('point-state').value;
    const query = $('point-search').value.trim().toLowerCase();
    const tag=$('point-tag').value;
    const inScope = data.rows.filter(row => (!sub || row.sub_plot===sub) &&
      (!tag || (tag==='__empty__'?!codesOf(row).length:codesOf(row).includes(tag))) &&
      (!query || [row.name,row.auto_no,row.ip,...codesOf(row),...codesOf(row).map(tagName)].some(value => String(value || '').toLowerCase().includes(query))));
    const matches = (row, value) => row.display_status===value || row.runtime_detail===value ||
      (['待确认','信息缺失'].includes(value) && row.diagnostic_status===value);
    const rows = inScope.filter(row => !state || matches(row,state));
    filteredRows=rows;
    $('point-export').disabled=!rows.length;
    $('point-metrics').innerHTML = ['全部点位','在线','掉线','未上线'].map((label,i) => {
      const value = i ? label : '';
      const total = i ? inScope.filter(row=>matches(row,value)).length : inScope.length;
      const tone = i===1 ? 'highlight' : i===2 ? 'alert' : '';
      return `<button type="button" class="metric point-status-card ${tone}" data-point-status="${value}" aria-pressed="${state===value}" aria-controls="point-rows"><span class="metric-top">${label}</span><strong>${total}</strong></button>`;
    }).join('');
    const details = {};
    for (const [parent, labels] of Object.entries(data.runtime_details || {})) {
      details[parent] = Object.fromEntries(labels.map(label => [label, 0]));
    }
    for (const row of inScope) {
      const group = details[row.display_status === '在线' ? 'healthy' : row.diagnostic_status==='待确认' ? 'unknown' : 'offline'];
      if (group && Object.hasOwn(group, row.runtime_detail)) group[row.runtime_detail]++;
    }
    renderRuntimeFilters($('point-runtime-tags'), $('point-state'), details, state, value => {
      $('point-state').value = value;
      $('point-state').dispatchEvent(new Event('input'));
    });
    const pages = Math.max(1,Math.ceil(rows.length/pageSize));
    page = Math.min(pages,page);
    $('point-count').textContent = `当前筛选 ${rows.length} 台`;
    $('point-pagination').textContent = `第 ${page} / ${pages} 页`;
    $('point-prev').disabled=page<=1;
    $('point-next').disabled=page>=pages;
    const visible = rows.slice((page-1)*pageSize,page*pageSize);
    $('point-rows').innerHTML = visible.map(row => {
      const heartbeat = [row.runtime_at,row.last_ok_at,row.last_fail_at].filter(Boolean).sort().at(-1);
      const tone = {'待确认':'unknown','在线':'healthy','掉线':'offline','信息缺失':'incomplete','未上线':'unlaunched'}[row.display_status];
      const photos = row.photo_ids || [];
      const thumbnail = photos.length ? `<button type="button" class="point-row-photo" data-photo-point="${escape(row.record_id)}" aria-label="预览 ${escape(row.name || '该点位')} 的 ${photos.length} 张照片"><img src="${escape(photoUrl(row,photos[0]))}?thumbnail=true" loading="lazy" width="72" height="50" alt="">${photos.length>1 ? `<span aria-hidden="true">${photos.length}</span>` : ''}</button>` : '<span class="muted">暂无照片</span>';
      const hostEvidence = (row.offline_hosts || []).map(host =>
        `<small>${escape(host.id)} · 终端最后心跳 ${escape(String(host.heartbeat).replace('T',' '))}</small>`
      ).join('');
      return `<tr><td><input type="checkbox" aria-label="选择点位" data-select="${escape(row.record_id)}" ${selected.has(row.record_id)?"checked":""} ${data.writable?"":"disabled"}></td><td><strong>${escape(row.name || '未命名')}</strong><small>${escape(row.auto_no || row.record_id)}</small></td><td>${thumbnail}</td><td>${!data.plot ? '<strong>'+escape(row.plot)+'</strong><small>'+escape(row.sub_plot || '未登记')+'</small>' : escape(row.sub_plot || '未登记')}</td><td class="point-connection">品牌：${escape(row.brand || '未登记')}<small>IP：${escape(row.ip || '未登记')}</small><small>账号：${escape(row.username || '未登记')}</small>${data.writable && row.has_password ? `<small data-point-password="${escape(row.record_id)}">密码：读取中…</small>` : `<small>密码：${row.has_password?'已设置':'未登记'}</small>`}</td><td>${escape(row.scene || '未登记')}</td><td>${tagCell(row)}</td><td><span class="badge ${tone}">${escape(row.display_status)}</span><small>${escape(row.offline_reason==='客户端离线'?'所属终端心跳超时，摄像头当前连接待确认':row.offline_reason || row.runtime_detail)}</small>${row.runtime_error_detail ? `<small>${escape(row.runtime_error_detail)}</small>` : ""}${hostEvidence}<small>${escape(heartbeat?.replace('T',' ') || '无')}</small></td><td><button class="detail-link" data-point="${escape(row.record_id)}">${data.writable?'编辑':'查看'}</button></td></tr>`;
    }).join('') || '<tr><td colspan="9">没有符合条件的点位</td></tr>';
    showSelection();
    loadPasswords(visible);
  }
  let pointLoadController;
  async function load(plot='') {
    const id = ++requestId;
    pointLoadController?.abort();
    pointLoadController = new AbortController();
    credentialPage = null;
    $('point-rows').replaceChildren();
    $('point-content').hidden=true;
    message('正在读取点位…');
    try {
      const project = $('point-project').value;
      const query = new URLSearchParams({plot,project});
      const result = await api('?'+query, {signal:pointLoadController.signal});
      if (id!==requestId) return;
      selected.clear();
      data = result;
      ruleMap=new Map(data.rules.map(r=>[r.rule_code,r]));
      const tag=$('point-tag').value;
      options($('point-tag'),[['__empty__','未绑定标签'],...data.rules.map(r=>[r.rule_code,tagName(r.rule_code)])],'全部标签');
      if(tag==='__empty__'||ruleMap.has(tag))$('point-tag').value=tag;
      $('point-login').hidden=true;
      $('point-logout').hidden=!data.writable;
      if (!data.plots.length) {message('当前账号没有可维护的标准地块。'); return;}
      const projects = [...new Set(Object.values(data.plot_projects || {}))].sort((a,b)=>a.localeCompare(b,'zh'));
      options($('point-project'), projects.map(name=>[name,name]), '所有项目');
      $('point-project').value=project;
      const plots = data.plots.filter(name=>!project || data.plot_projects[name]===project);
      options($('point-plot'), plots.map(item => [item,item]), data.all_plots ? '所有地块' : undefined);
      $('point-plot').value=data.plot;
      options($('point-sub'), [...new Set(data.sites.map(site=>site.sub_plot).filter(Boolean))].map(sub => [sub,sub]),'全部子地块');
      $('point-add').disabled=data.writable && (!data.plot || !data.sites.some(site=>site.sub_plot) || !data.rules.length);
      for (const id of ['point-add','point-import-open','batch-open']) {
        $(id).title = data.plot ? '' : '请先选择具体标准地块';
      }
      $('point-add').hidden=!data.writable;
      $('point-import-open').disabled=!data.writable || !data.plot || !data.sites.some(site=>site.sub_plot) || !data.rules.length;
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
    const plot = row?.plot || data.plot;
    const subPlots = data.sites.filter(site=>site.plot===plot).map(site=>site.sub_plot).filter(Boolean);
    form.elements.plot.value=plot;
    options(form.elements.sub_plot, subPlots.map(sub=>[sub,sub]),'请选择子地块');
    showRules($('point-rule-codes'),row?[row]:[]);
    for (const key of ['name','scene','brand','sub_plot']) form.elements[key].value=row?.[key] || '';
    updateScene();
    if (!row) form.elements.sub_plot.value=subPlots.length===1 ? subPlots[0] : $('point-sub').value;
    form.elements.work_start.value=row ? (row.work_start || '') : data.defaults.work_start;
    form.elements.work_duration.value=row ? (row.work_duration || '') : data.defaults.work_duration;
    form.elements.detect_region.value=row?.detect_region || '';
    form.elements.host.value=row?.ip || '';
    validateIP();
    form.elements.username.value=row?.username || '';
    form.elements.password.required=!row?.has_password;
    $('point-password-required').hidden=!!row?.has_password;
    form.elements.channel.value=row ? (row.channel || '') : data.defaults.channel;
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
          method:'POST',body:JSON.stringify({plot:row.plot || data.plot,record_ids:[row.record_id]}),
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
  const codesOf=row=>row.rule_codes ?? (row.rule_code?[row.rule_code]:[]);
  const tagName=code=>ruleMap.get(code)?.tag || ruleMap.get(code)?.name || code+'（不可用）';
  let ruleMap=new Map();
  function showRules(target, rows) {
    const counts=new Map();
    for(const row of rows)for(const code of codesOf(row))counts.set(code,(counts.get(code)||0)+1);
    const codes=new Set([...ruleMap.keys(),...counts.keys()]);
    target.innerHTML=Array.from(codes,code=>{
      const n=counts.get(code)||0, count=rows.length>1?' · 原有 '+n+'/'+rows.length:'';
      const state=n===0?'none':n===rows.length?'all':'some';
      return '<label><input type="checkbox" data-initial="'+state+'" value="'+escape(code)+'" '+(state==='all'?'checked ':'')+(data.writable?'':'disabled')+'><span>'+escape(tagName(code))+'<small>'+escape(code)+count+'</small></span></label>';
    }).join('');
    target.querySelectorAll('[data-initial=some]').forEach(el=>el.indeterminate=true);
  }
  function tagCell(row){
    const labels=codesOf(row).map(code=>'<span>'+escape(tagName(code))+'</span>').join('');
    return '<button type="button" class="point-tags" data-tags="'+escape(row.record_id)+'" title="维护巡检标签" '+(data.writable?'':'disabled')+'>'+(labels||'<span>未绑定 · 添加</span>')+'</button>';
  }
  const tagDialog=$('tags-dialog');
  let targets=[];
  function openTags(row){
    if(!data.writable||busy)return;
    targets=row&&!selected.has(row.record_id)?[row]:data.rows.filter(r=>selected.has(r.record_id));
    if(!targets.length)return;
    if(targets.length>500){message('每批最多调整 500 个点位。');return}
    $('tags-title').textContent=targets.length>1?'批量维护巡检标签':'维护巡检标签';
    $('tags-scope').textContent=targets.length>1?'已选 '+targets.length+' 个点位，涉及 '+new Set(targets.map(r=>r.plot)).size+' 个地块':targets[0].plot+' · '+targets[0].name;
    showRules($('tags-options'),targets);
    $('tags-error').textContent='';previewTags();tagDialog.showModal();
  }
  function previewTags(){
    const add=[],remove=[];
    for(const el of $('tags-options').querySelectorAll('input')){
      if(el.indeterminate)continue;
      if(el.checked&&el.dataset.initial!=='all')add.push(el.value);
      if(!el.checked&&el.dataset.initial!=='none')remove.push(el.value);
    }
    const paused=add.length?0:targets.filter(r=>codesOf(r).length&&codesOf(r).every(k=>remove.includes(k))).length;
    $('tags-preview').textContent='添加 '+add.length+' 个标签，移除 '+remove.length+' 个标签'+(paused?'。将暂停 '+paused+' 个点位的巡检':'');
    $('tags-save').disabled=busy||!(add.length+remove.length);
    return {add,remove,paused};
  }
  $('tags-options').onchange=previewTags;
  $('tags-open').onclick=()=>openTags();
  $('tags-close').onclick=()=>{if(!busy)tagDialog.close()};
  tagDialog.oncancel=event=>{if(busy)event.preventDefault()};
  $('tags-form').onsubmit=async event=>{
    event.preventDefault();
    if(busy)return;
    const {add,remove,paused}=previewTags();
    if(paused&&!confirm('有 '+paused+' 个点位将不再绑定任何标签，重新添加前会暂停巡检。确认移除？'))return;
    const points=Object.fromEntries(targets.map(r=>[r.record_id,{version:r.content_hash,codes:codesOf(r)}]));
    busy=true;$('tags-save').disabled=true;
    try{
      const result=await api('/tags',{method:'POST',body:JSON.stringify({points,add,remove,allow_empty:!!paused})});
      for(const row of targets)if(Object.hasOwn(result.points,row.record_id))row.rule_codes=result.points[row.record_id];
      selected.clear();tagDialog.close();render();message('已更新 '+result.updated+' 个点位的巡检标签。');
    }catch(err){$('tags-error').textContent=err.message}
    finally{busy=false;previewTags()}
  };
  function editorCodes(){
    const checked=Array.from($('point-rule-codes').querySelectorAll('input:checked'),el=>el.value);
    const original=editing?codesOf(editing):[];
    return [...original.filter(k=>checked.includes(k)),...checked.filter(k=>!original.includes(k))];
  }
  function updateScene(){
    const codes=editorCodes();
    const primary=codes.includes(editing?.rule_code)?editing.rule_code:codes[0];
    const same=editing && codes.length===codesOf(editing).length && codes.every((k,i)=>k===codesOf(editing)[i]);
    form.elements.scene.value=(same?editing.scene:ruleMap.get(primary)?.category) || editing?.scene || '';
  }
  $('point-rule-codes').onchange=updateScene;
  function validateIP() {
    const field=form.elements.host;
    const ip=field.value.trim();
    let valid=!ip || /^(?:(?:0|[1-9]\d{0,2})\.){3}(?:0|[1-9]\d{0,2})$/.test(ip) &&
      ip.split('.').every(part=>Number(part)<=255);
    if (!valid && ip.includes(':') && /^[0-9a-f:.]+$/i.test(ip)) {
      try { valid=new URL('http://['+ip+']/').hostname.startsWith('['); } catch {}
    }
    field.setCustomValidity(valid ? '' : '请输入有效的 IPv4 或 IPv6 地址。');
  }
  form.elements.host.addEventListener('input',validateIP);
  function updateStreamPreview() {
    const template = (data.templates || []).find(row => row.brand===form.elements.brand.value.trim());
    const host=form.elements.host.value.trim();
    const address=host.includes(':') ? '['+host+']' : host;
    const channel=form.elements.channel.value.trim();
    $('point-rtsp-preview').value=template && host && channel
      ? `rtsp://${form.elements.username.value || '账号'}:••••••@${address}:554${template.path_prefix}${channel}${template.stream_suffix}` : '';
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
    body.rule_codes=editorCodes();
    if(!body.rule_codes.length&&(!editing||codesOf(editing).length)){selectTab('basic');$('point-error').textContent='请至少选择一个巡检标签。';return}
    body.rule_code=body.rule_codes.includes(editing?.rule_code)?editing.rule_code:(body.rule_codes[0]||editing?.rule_code);
    if(editing)body.previous_codes=codesOf(editing);
    for (const key of ['work_start','work_duration','detect_region']) {
      if (body[key] === (editing?.[key] || '')) delete body[key];
    }
    if (editing && body.password===originalPassword) delete body.password;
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
  dialog.addEventListener('close',()=>{
    photoRequest++;
    photoList.replaceChildren();
    form.reset();
    originalPassword='';
    editing=null;
  });
  $('point-add').onclick=()=>open(null);
  $('point-export').onclick=()=>{
    const labels=['标准地块','子地块','摄像头名称','编号','摄像头品牌','摄像头 IP','摄像头场景',
      '巡检标签','巡检规则编码','状态','最近摄像头心跳','摄像头通道','开始工作时间','工作时长（小时）','检测点位（截图区域）','点位照片数'];
    const records=filteredRows.map(row=>[row.plot || data.plot,row.sub_plot,row.name,row.auto_no || row.record_id,row.brand,
      row.ip,row.scene,codesOf(row).map(tagName).join('、'),codesOf(row).join('、'),row.display_status,[row.runtime_at,row.last_ok_at,row.last_fail_at].filter(Boolean).sort().at(-1),
      row.channel,row.work_start,row.work_duration,row.detect_region,row.photo_ids?.length || 0]);
    const cell=value=>'"'+String(value ?? '').replace(/^(?=\s*[=+@-]|[\t\r\n])/, "'").replace(/"/g,'""')+'"';
    const csv='\ufeff'+[labels,...records].map(row=>row.map(cell).join(',')).join('\r\n');
    const url=URL.createObjectURL(new Blob([csv],{type:'text/csv;charset=utf-8'}));
    const link=document.createElement('a');
    link.href=url;
    link.download='摄像头点位明细.csv';
    link.click();
    setTimeout(()=>URL.revokeObjectURL(url),1000);
  };
  const importDialog=$('point-import-dialog');
  const importForm=$('point-import-form');
  const importSub=$('point-import-sub');
  const importTemplate=$('point-import-template');
  const importStatus=$('point-import-status');
  function updateImportTemplate() {
    if (importSub.value) {
      importTemplate.href='/api/point-maintenance/import-template?'+new URLSearchParams({
        plot:data.plot, sub_plot:importSub.value,
      });
    } else {
      importTemplate.removeAttribute('href');
    }
    importTemplate.setAttribute('aria-disabled',String(!importSub.value));
  }
  importSub.onchange=updateImportTemplate;
  $('point-import-open').onclick=()=>{
    importForm.reset();
    importStatus.textContent='';
    $('point-import-plot').value=data.plot;
    const subs=data.sites.map(site=>site.sub_plot).filter(Boolean);
    options(importSub,subs.map(sub=>[sub,sub]),'请选择模板默认子地块');
    importSub.value=subs.length===1 ? subs[0] : $('point-sub').value;
    updateImportTemplate();
    $('point-import-rules').replaceChildren(...data.rules.filter(rule=>rule.category).map(rule=>{
      const item=document.createElement('li');
      item.textContent=rule.rule_code+' · '+(rule.name || rule.category);
      return item;
    }));
    importDialog.showModal();
  };
  $('point-import-close').onclick=()=>{if (!busy) importDialog.close();};
  importDialog.addEventListener('cancel',event=>{if (busy) event.preventDefault();});
  importForm.addEventListener('submit',async event=>{
    event.preventDefault();
    if (busy || !data.writable) return;
    const file=importForm.elements.file.files[0];
    if (!file) return;
    busy=true;
    const submit=importForm.querySelector('[type=submit]');
    submit.disabled=true;
    importStatus.dataset.error='false';
    importStatus.textContent='正在校验并导入点位…';
    try {
      const result=await api('/import',{method:'POST',body:file,headers:{'Content-Type':'application/octet-stream'}});
      importDialog.close();
      await load(data.plot);
      $('point-table-status').textContent='成功导入 '+result.imported+' 个点位。';
      $('point-table-status').hidden=false;
    } catch (err) {
      importStatus.dataset.error='true';
      importStatus.textContent='导入失败。'+err.message;
    } finally {
      submit.disabled=false;
      busy=false;
    }
  });
  $('point-rows').addEventListener('click',event=>{
    const tagId=event.target.closest('[data-tags]')?.dataset.tags;
    if(tagId){openTags(data.rows.find(r=>r.record_id===tagId));return}
    const photoId=event.target.closest('[data-photo-point]')?.dataset.photoPoint;
    if (photoId) {
      viewing=data.rows.find(item=>item.record_id===photoId);
      if (viewing?.photo_ids?.length) {
        $('point-photo-title').textContent=viewing.name || '点位照片';
        photoViewer.showModal();
        showPhoto(0);
      }
      return;
    }
    const id=event.target.closest('[data-point]')?.dataset.point;
    const row=data.rows.find(item=>item.record_id===id);
    if (row) open(row);
  });
  const batchForm=$('batch-form'), batchDialog=$('batch-dialog');
  $('point-rows').onchange=event=>{
    const id=event.target.dataset.select;
    if(id){ if(event.target.checked) selected.add(id); else selected.delete(id); showSelection(); }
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
  $('point-project').onchange=()=>load('');
  $('point-plot').onchange=event=>load(event.target.value);
  for(const id of ['point-sub','point-state','point-tag','point-search']) $(id).oninput=()=>{page=1;selected.clear();render();};
  $('point-prev').onclick=()=>{page--;render();};
  $('point-next').onclick=()=>{page++;render();};
  $('point-logout').onclick=async()=>{
    try {
      await api('/logout',{method:'POST'});
      location.replace('./?signed_out=1');
    } catch(err) {
      message(err.message);
    }
  };
  load();
})();
