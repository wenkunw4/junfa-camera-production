const root="/catalog/eval";
const escapeText=value=>String(value??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const option=(value,label)=>'<option value="'+escapeText(value)+'">'+escapeText(label)+'</option>';
const ratio=(a,b)=>b?(100*a/b).toFixed(1)+"%":"—";

export function metrics(rows){
  let fp=0,fn=0,p=0,n=0,complete=0,unknown=0,ms=0,timed=0;
  for(const {expected,result} of rows){
    if(result.ms!=null){ms+=result.ms;timed++;}
    if(!result.scenes)continue;
    complete++;
    const hit=result.scenes.some(s=>s.status==="违规");
    if(!hit && !result.scenes.every(s=>s.status==="正常")){unknown++;continue;}
    if(expected==="违规"){p++;if(!hit)fn++;}
    if(expected==="正常"){n++;if(hit)fp++;}
  }
  return {total:rows.length,complete,unknown,fp,fn,p,n,accuracy:ratio(p+n-fp-fn,p+n),
    falsePositive:ratio(fp,n),miss:ratio(fn,p),avgMs:timed?Math.round(ms/timed):null};
}

export async function openEvaluation({api,postJSON,definitions}){
  const models=definitions.filter(m=>m.id);
  if(!models.length)throw Error("请先将待测模型存入模型库");
  const dialog=document.createElement("dialog");
  dialog.className="model-trials";
  dialog.innerHTML=`<style>
  dialog.model-trials{width:min(1160px,95vw);max-width:95vw;max-height:92vh;overflow:auto;padding:20px;border:0;border-radius:16px;color:#173c42;background:#fff;font-size:14px}
  .model-trials::backdrop{background:#071f27aa}
  .model-trials .line{display:flex;flex-wrap:wrap;align-items:center;gap:10px;margin:10px 0}
  .model-trials .line>*{min-width:0;max-width:100%;width:auto}
  .model-trials fieldset{border:1px solid #dbe8e5;border-radius:10px;padding:12px;min-width:0;margin:12px 0}
  .model-trials label{display:inline-flex;align-items:center;gap:6px;margin-right:10px}
  .model-trials input[type=checkbox]{width:16px;height:16px;accent-color:#087961}
  .model-trials .trial{padding:12px 0;border-top:1px solid #dbe8e5;display:grid;grid-template-columns:repeat(auto-fit,minmax(min(280px,100%),1fr));gap:16px;overflow-wrap:anywhere}
  .model-trials .photo{position:relative;cursor:zoom-in;margin:6px 0}
  .model-trials img{display:block;width:100%;border-radius:6px}
  .model-trials i{position:absolute;border:2px solid #ff4733;pointer-events:none}
  .model-trials .large{position:fixed;z-index:3;inset:0;background:#000c;display:grid;place-items:center;cursor:zoom-out}
  .model-trials .large img{max-height:88vh;width:auto;max-width:94vw}
  .model-trials .summary{background:#eaf6f2;padding:10px;line-height:2;border-radius:8px}
  .model-trials .tools{position:sticky;top:-20px;z-index:2;background:white;padding:6px 0}
  .model-trials p{margin:5px 0;color:#49686c;line-height:1.6}
  </style>
  <div class="line"><strong style="font-size:20px;margin-right:auto">巡检模型评测</strong><button id="exit">关闭</button></div>
  <p>使用历史首次报警原图和当前规则。仅评测模型首轮输出，不派单、不回写巡检。历史反馈仅供参考，人工标注以本次所选标签为准。</p>
  <fieldset id="config" disabled><legend>模型与巡检标签</legend><div id="targets"></div><div id="tags"></div></fieldset>
  <fieldset id="filters" disabled><legend>历史样本 · 最近 30 条匹配记录</legend>
  <div class="line"><select id="plot"></select><select id="tag"></select><select id="feedback"><option value="">全部反馈</option><option value="false">误判记录</option><option value="done">已完成</option></select>
  <button id="search">查询样本</button></div></fieldset>
  <div class="tools"><div class="line"><button id="start" disabled>开始评测</button><button id="stop" disabled>停止后续请求</button><button id="download" disabled>导出结果</button><span role="status">读取配置中…</span></div>
  <div id="stats"></div></div>
  <p>准确率仅统计人工已标注且有明确结论的图片。任一标签违规即为违规。误报率按正常样本计算，漏报率按违规样本计算。历史报警样本不能代表全部巡检。</p>
  <div id="list"></div>`;
  document.body.append(dialog);
  dialog.showModal();
  const $=id=>dialog.querySelector("#"+id), status=dialog.querySelector("[role=status]");
  let stopped=false, data=[],report=null;
  $("exit").onclick=()=>dialog.close();
  dialog.onclose=()=>{stopped=true;dialog.remove();};
  $("stop").onclick=()=>{stopped=true;status.textContent="当前请求结束后停止";};
  try{
    const [sites,all]=await Promise.all([api(),api("/api/manage/config/rules")]);
    if(!dialog.open)return;
    const rules=all.filter(r=>r.fs_status!=="无效"&&r.rule_code);
    const name=r=>r.tag||r.scene||r.rule_code;
    const options=models.map((m,i)=>option(i,m.name+" · "+m.model)).join("");
    const targets=["模型 A","对照 B"].map((label,i)=>{
      const line=document.createElement("div");
      line.className="line";
      line.innerHTML=label+'<select>'+(i?option("","不对照"):"")+options+'</select><select></select><input type="password" autocomplete="off" placeholder="临时 API Key"><small></small>';
      $("targets").append(line);
      const [select,key]=line.querySelectorAll("select"), secret=line.querySelector("input");
      select.onchange=()=>{
        const m=models[select.value];
        secret.value="";
        key.hidden=secret.hidden=!m||!!m.direct;
        key.innerHTML=option("","手动输入 Key")+sites.filter(s=>s.item_key&&s.model_status==="已配置"&&s.model_name===m?.model&&s.provider===m?.provider).map(s=>option(s.item_key,"复用 "+s.plot+" / "+s.sub_plot)).join("");
        line.querySelector("small").textContent=m?.vllm?"本机 vLLM 直连":m?.direct?"本机 Ollama 直连":m?.base||"";
      };
      key.onchange=()=>{secret.hidden=!!key.value;secret.value="";};
      select.onchange();
      return ()=>select.value===""?null:{model:models[select.value],key:key.value,secret:secret.value};
    });
    const checks=[];
    for(const r of rules){
      const label=document.createElement("label"),c=document.createElement("input");
      c.type="checkbox";label.append(c,name(r));$("tags").append(label);checks.push({c,r});
    }
    $("plot").innerHTML=option("","全部标准地块")+[...new Set(sites.map(s=>s.plot).filter(Boolean))].sort().map(p=>option(p,p)).join("");
    $("tag").innerHTML=option("","全部历史场景")+rules.map(r=>option(r.rule_code,name(r))).join("");
    $("filters").disabled=$("config").disabled=false;
    status.textContent="选择标签，查询并勾选样本";
    function photo(sample,boxes=[]){
      const wrap=document.createElement("div"),img=new Image();
      wrap.className="photo";img.loading="lazy";img.alt="原图不可用或已过保留期";
      img.src="/api/manage/config/models"+root+"/image/"+encodeURIComponent(sample.event_id);
      wrap.append(img);
      for(const [l,t,r,b] of boxes){
        const mark=document.createElement("i");
        mark.style.cssText=`left:`+(l/10)+"%;top:"+t/10+"%;width:"+(r-l)/10+"%;height:"+(b-t)/10+"%";
        wrap.append(mark);
      }
      wrap.onclick=()=>{
        const zoom=document.createElement("div"),copy=wrap.cloneNode(true);
        zoom.className="large";zoom.append(copy);dialog.append(zoom);zoom.onclick=()=>zoom.remove();
      };
      return wrap;
    }
    function summary(){
      if(!report)return;
      $("stats").className="summary";
      $("stats").replaceChildren(...report.models.map((m,i)=>{
        const line=document.createElement("div");
        const a=metrics(report.samples.filter(s=>s.results[i]).map(s=>({expected:s.expected,result:s.results[i]})));
        line.textContent=m.name+" · 完整 "+a.complete+"/"+a.total+"　未判定 "+a.unknown+"　已标注明确 "+(a.p+a.n)+"　准确率 "+a.accuracy+"　误报 "+a.fp+"/"+a.n+" "+a.falsePositive+"　漏报 "+a.fn+"/"+a.p+" "+a.miss+"　平均 "+(a.avgMs??"—")+" ms";
        return line;
      }));
    }
    $("search").onclick=async()=>{
      $("filters").disabled=$("start").disabled=true;
      status.textContent="查询中…";
      try{
        const list=await api(root+"/samples?"+new URLSearchParams({plot:$("plot").value,feedback:$("feedback").value,tag:$("tag").value}));
        report=null;$("download").disabled=true;$("stats").replaceChildren();$("stats").className="";
        $("list").replaceChildren();
        data=list.map(sample=>{
          const line=document.createElement("div");line.className="trial";
          const info=document.createElement("div");
          const feedback=sample.is_misjudge||sample.handling_status===2?"误判记录":sample.handling_status===1?"已完成":"未确认";
          info.innerHTML='<label><input type="checkbox">选入评测</label><select><option value="">未标注</option><option>正常</option><option>违规</option></select><p></p>';
          info.querySelector("p").textContent=[sample.plot,sample.sub_plot,sample.point_name,sample.first_alarm_at,sample.scene,feedback].filter(Boolean).join(" · ");
          info.append(photo(sample));line.append(info);$("list").append(line);
          const item={sample,expected:"",results:[]};
          info.querySelector("select").onchange=e=>{item.expected=e.target.value;summary();};
          return {line,info,item,check:info.querySelector("input")};
        });
        status.textContent=list.length+" 张候选图片";$("start").disabled=!list.length;
      }catch(e){status.textContent=e.message;}
      finally{$("filters").disabled=false;}
    };
    $("tags").onchange=()=>{
      if(data.length){$("start").disabled=true;status.textContent="标签已变更，请重新查询并标注样本";}
    };
    $("download").onclick=()=>{
      const a=document.createElement("a");
      a.href=URL.createObjectURL(new Blob([JSON.stringify(report,null,2)],{type:"application/json"}));
      a.download="巡检评测-"+Date.now()+".json";a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000);
    };
    $("start").onclick=async()=>{
      const chosen=targets.map(f=>f()).filter(Boolean), selected=data.filter(d=>d.check.checked);
      const tags=checks.filter(x=>x.c.checked).map(({r})=>({code:r.rule_code,name:name(r)}));
      if(!tags.length||tags.length>12||!selected.length){status.textContent="请选择 1–12 个标签和至少一张样本";return;}
      if(chosen.some(m=>!m.model.direct&&!m.key&&!m.secret)){status.textContent="请指定每个模型的 Key";return;}
      if(new Set(chosen.map(x=>x.model.id)).size!==chosen.length){status.textContent="请选择不同模型";return;}
      const total=selected.length*chosen.length;
      if(!confirm("将把 "+selected.length+" 张真实巡检图及规则发送到以下接口，共 "+total+" 次调用，可能计费。确认已获授权并开始？\n"+chosen.map(x=>x.model.vllm?"本机 vLLM":x.model.direct?"本机 Ollama":x.model.base).join("\n")))return;
      stopped=false;
      $("start").disabled=$("filters").disabled=$("config").disabled=$("download").disabled=true;
      $("stop").disabled=false;
      for(const d of data){d.check.disabled=true;d.line.replaceChildren(d.info);d.item.results=[];}
      report={at:new Date().toISOString(),tags,models:chosen.map(({model:m})=>({id:m.id,name:m.name,model:m.model,version:m.version})),samples:selected.map(d=>d.item)};
      let count=0;
      summary();
      try{
        for(const {line,item} of selected){
          let signature="";
          for(const {model:m,key,secret} of chosen){
            if(stopped||!dialog.open)return;
            status.textContent="正在评测 "+(count+1)+" / "+total;
            const cell=document.createElement("div");line.append(cell);cell.textContent=m.name+" · 分析中…";
            let result;
            try{
              result=await api(root+"/run",postJSON({event_id:item.sample.event_id,codes:tags.map(t=>t.code),signature,model_id:m.id,model:m.model,provider:m.provider,base:m.base,key,secret}));
              signature=result.signature;
            }catch(e){
              result={error:e.message};
              if(/HTTP (401|403|429)|未授权|已有评测|API Key|请先存入|提示词已变化/.test(e.message))stopped=true;
            }
            if(!dialog.open)return;
            item.results.push(result);count++;
            cell.textContent=m.name+" · "+(result.ms!=null?result.ms+" ms ":"")+(result.error||"");
            if(result.scenes){
              const boxes=result.scenes.flatMap(s=>s.boxes);
              if(boxes.length)cell.append(photo(item.sample,boxes));
              result.scenes.forEach((s,i)=>{
                const p=document.createElement("p");p.textContent=tags[i].name+" · "+s.status+"　"+s.reason;
                if(s.status==="违规")p.style.color="#ac3724";cell.append(p);
              });
            }
            summary();
          }
        }
      }finally{
        $("targets").querySelectorAll("input").forEach(input=>input.value="");
        $("start").disabled=$("config").disabled=$("filters").disabled=false;
        $("stop").disabled=true;$("download").disabled=!count;
        data.forEach(d=>d.check.disabled=false);
        status.textContent=(stopped?"已停止 ":"已完成 ")+count+" / "+total+" · 关闭前可导出";
      }
    };
  }catch(e){status.textContent=e.message;}
}
