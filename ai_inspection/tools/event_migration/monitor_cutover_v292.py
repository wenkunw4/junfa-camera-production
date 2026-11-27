"""Monitor actual client reports; cut over only mapped, running 2.9.2 sites.

Recovery flows remain off until their green headers are published through the UI.
No release controls, historical records, form sharing, or workflow definitions change.
"""
import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path
import requests
import feishu as F

HERE = Path(__file__).resolve().parent
OUT = HERE / 'upgrade_cutover_20261014'
PREP = HERE / 'business_v13_apply_20261014'
MAIN = 'U7BCbPxHeaA9ZLsnXU9cPVSanag'
RELEASE = 'tblLoH8sXqiQCRsY'
MODELS = 'tblsq0qKGr9gh2Iu'
TARGETS = json.loads((HERE/'business_v13_plan_20261014/model_folder_reconciliation.json').read_text())['production_targets']
TITLES = ['首次报警群通知','报警升级个人及群通知','报警恢复群通知',
          '报警恢复升级责任人通知','AI误判反馈表工作流','AI误判反馈_工单反馈表']
MODEL_FIELDS = ['标准地块','子地块','状态','业务表token','业务表id','推送群']
REL_FIELDS = ['标准地块','子地块','当前版本','目标版本','是否升级','升级结果','上报时间','报错日志']
LAST_TRANSITION = 0.0

def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2))
    temp.replace(path)

def api(method, path, body=None, params=None):
    time.sleep(.22)
    headers = {'Authorization':'Bearer '+F.token(), 'Content-Type':'application/json; charset=utf-8', 'X-App-Id':F._creds()[0]}
    r = requests.request(method, F.BASE+path, headers=headers, json=body, params=params, timeout=35)
    j = r.json()
    if not r.ok or j.get('code') != 0:
        raise RuntimeError(f'{method} {path}: {j.get("code")} {j.get("msg")}')
    return j.get('data') or {}

def rows(base, table, names):
    result, page = [], None
    while True:
        params = {'page_size':500}
        if page: params['page_token'] = page
        d = api('POST',f'/bitable/v1/apps/{base}/tables/{table}/records/search',{'field_names':names},params)
        result.extend(d.get('items',[]))
        if not d.get('has_more'): return result
        page = d['page_token']

def key(row):
    f = row['fields']
    return F.txt(f.get('标准地块')), F.txt(f.get('子地块'))

def upgraded(row):
    # This field is written by the running client; desired-version alone is insufficient.
    return F.txt(row['fields'].get('当前版本')).lstrip('vV') == '2.9.2' and bool(row['fields'].get('上报时间'))

def fields(base, table):
    d = api('GET',f'/bitable/v1/apps/{base}/tables/{table}/fields',params={'page_size':200})
    assert not d.get('has_more')
    return {f['field_name']:f for f in d['items']}

def native(base):
    d = api('POST',f'/base/v3/bases/{base}/workflows/list',{'page_size':100})
    assert not d.get('has_more')
    return d['items']

def legacy(base):
    return api('GET',f'/bitable/v1/apps/{base}/workflows',params={'page_size':100})['workflows']

def set_native_enabled(base, workflow_id, enable):
    """Space workflow switches and reconcile a limited response before retrying."""
    global LAST_TRANSITION
    action='enable' if enable else 'disable'
    desired='enabled' if enable else 'disabled'
    for attempt in range(3):
        delay=max(0, LAST_TRANSITION+1.5-time.monotonic())
        if delay: time.sleep(delay)
        LAST_TRANSITION=time.monotonic()
        try:
            return api('PATCH',f'/base/v3/bases/{base}/workflows/{workflow_id}/{action}',{})
        except RuntimeError as e:
            if '800004135' not in str(e) or 'limited' not in str(e): raise
            current=next(w for w in native(base) if w['workflow_id']==workflow_id)
            if current['status']==desired: return current
            if attempt==2: raise

def group_ids(cell):
    if isinstance(cell,dict): cell=cell.get('value',[])
    return sorted({x['id'] for x in (cell or []) if isinstance(x,dict) and x.get('id')})

def cutover(target, release, model):
    base, records = target['base'], target['record_table']
    folder = OUT/base
    state_path=folder/'status.json'
    prior=json.loads(state_path.read_text()) if state_path.exists() else {}
    if prior.get('api_ready'): return prior
    # Recheck the client's actual report immediately before first mutation.
    live = api('GET',f'/bitable/v1/apps/{MAIN}/tables/{RELEASE}/records/{release["record_id"]}')['record']
    assert upgraded(live) and key(live)==key(release), 'Client is not currently reporting 2.9.2'
    mf=model['fields']
    assert F.txt(mf.get('业务表token'))==base and F.txt(mf.get('业务表id'))==records
    assert F.txt(mf.get('状态'))=='有效'
    baseline=json.loads((PREP/base/'baseline.json').read_text())
    tables={t['name']:t['table_id'] for t in baseline['tables']}
    current=fields(base,records)
    required={'持续报警次数':2,'恢复照片':17,'项目责任人':11,'地块主任':11,'项目总':11,'职能负责人':11,'地块名称':20,'AI误判反馈进度':20}
    for name,t in required.items(): assert current[name]['type']==t, (name,'wrong type')
    assert 'AI跟踪中' in [o['name'] for o in current['复核员判定结果']['property']['options']]
    for name,want in [('责任人',11),('推送群组',23)]: assert current[name]['type'] in [19,want]
    fs=fields(base,tables['AI误判反馈表'])
    progress=fs['查找引用反馈进度']
    assert progress['type'] in [19,20]
    workflows=native(base)
    by_title={w['title']:w for w in workflows}
    is_pilot=base=='QgMubqjWlaExD6si57qc7UcknOb'
    new=[by_title[('' if is_pilot else 'V1.3_')+t] for t in TITLES]
    olds=[w for w in workflows if w['workflow_id'] not in {n['workflow_id'] for n in new}]
    assert {w['title'] for w in olds} <= {'工作流','新增工单提醒','AI误判反馈表工作流','AI误判反馈_工单反馈表'}
    oldlegacy=legacy(base)
    if not (folder/'before.json').exists():
        save(folder/'before.json',{'release':live,'model':model,'fields':current,'feedback_fields':fs,'native':workflows,'legacy':oldlegacy})
        save(folder/'historical_people_groups.json',rows(base,records,['记录编号','责任人','推送群组']))
    push=group_ids(mf.get('推送群'))
    if not push:
        owner_rows=rows(base,tables['责任人'],['推送群组'])
        push=sorted({i for r in owner_rows for i in group_ids(r['fields'].get('推送群组'))})
        assert push, 'No configured destination group; refuse to enable notifications'
        api('PUT',f'/bitable/v1/apps/{MAIN}/tables/{MODELS}/records/{model["record_id"]}',{'fields':{'推送群':[{'id':i} for i in push]}})
        save(folder/'push_group_update.json',{'model_record_id':model['record_id'],'group_ids':push})
    # Retire every old order/reminder/feedback writer before enabling replacement flows.
    for w in olds:
        if w['status']=='enabled':
            set_native_enabled(base,w['workflow_id'],False)
    for w in oldlegacy:
        if w['status']=='Enable':
            api('PUT',f'/bitable/v1/apps/{base}/workflows/{w["workflow_id"]}',{'status':'Disable'})
    for name,want in [('责任人',11),('推送群组',23)]:
        if current[name]['type']==19:
            fid=current[name]['field_id']
            result=api('PUT',f'/bitable/v1/apps/{base}/tables/{records}/fields/{fid}',{'field_name':name,'type':want,'property':{'multiple':True}})
            save(folder/('converted_'+name+'.json'),result)
    formula=(f'bitable::$table[{records}].FILTER(CurrentValue.$column[{current["记录编号"]["field_id"]}]='
             f'bitable::$table[{tables["AI误判反馈表"]}].$field[{fs["巡检记录编号"]["field_id"]}]).'
             f'$column[{current["AI误判反馈进度"]["field_id"]}].LISTCOMBINE()')
    if progress['type']==19 or progress.get('property',{}).get('formula_expression')!=formula:
        result=api('PUT',f'/bitable/v1/apps/{base}/tables/{tables["AI误判反馈表"]}/fields/{progress["field_id"]}',
                   {'field_name':progress['field_name'],'type':20,'property':{'formula_expression':formula}})
        save(folder/'feedback_progress_update.json',result)
    for w in new:
        if '报警恢复' not in w['title'] and w['status']=='disabled':
            set_native_enabled(base,w['workflow_id'],True)
    latest=fields(base,records)
    assert latest['责任人']['type']==11 and latest['推送群组']['type']==23
    assert all(latest[n]['field_id']==current[n]['field_id'] for n in current)
    actual=native(base); old_now=legacy(base)
    assert all(w['status']=='disabled' for w in actual if w['workflow_id'] in {o['workflow_id'] for o in olds})
    assert all(w['status']=='Disable' for w in old_now)
    assert all(w['status']=='enabled' for w in actual if w['workflow_id'] in {n['workflow_id'] for n in new if '报警恢复' not in n['title']})
    result={'site':key(release)[0],'subsite':key(release)[1],'base':base,'record_table':records,'release_record_id':release['record_id'],
            'client_version':'2.9.2','api_ready':True,'green_verified':False,'complete':False,'pilot':is_pilot,
            'recovery_flows':[{'workflow_id':w['workflow_id'],'title':w['title']} for w in new if '报警恢复' in w['title']],
            'all_new_workflow_ids':[w['workflow_id'] for w in new],'at':datetime.now().isoformat()}
    save(state_path,result)
    print('API_READY '+json.dumps({k:result[k] for k in ['site','subsite','base']},ensure_ascii=False),flush=True)
    return result

def cycle():
    release=rows(MAIN,RELEASE,REL_FIELDS)
    models=rows(MAIN,MODELS,MODEL_FIELDS)
    save(OUT/'release_latest.json',release)
    target_by_key={}
    for t in TARGETS:
        for m in t['model_rows']:
            k=m['site'],m['subsite']
            assert k not in target_by_key
            target_by_key[k]=t
    grouped={}
    for r in release: grouped.setdefault(key(r),[]).append(r)
    eligible=[]; errors=[]
    for k,rs in grouped.items():
        if not any(upgraded(r) for r in rs): continue
        if len(rs)!=1:
            errors.append({'site':k,'error':'Duplicate release rows; manual reconciliation required'});continue
        r=rs[0]
        if k not in target_by_key:
            errors.append({'site':k,'error':'No prepared production table mapping'});continue
        hits=[m for m in models if key(m)==k and F.txt(m['fields'].get('状态'))=='有效' and F.txt(m['fields'].get('业务表token'))]
        if len(hits)!=1:
            errors.append({'site':k,'error':'Model mapping is not unique'});continue
        t=target_by_key[k]
        eligible.append({'site':k,'base':t['base']})
        try: cutover(t,r,hits[0])
        except Exception as e:
            error={'site':k,'base':t['base'],'error':str(e),'at':datetime.now().isoformat()}
            save(OUT/t['base']/'error.json',error); errors.append(error)
            print('ERROR '+json.dumps(error,ensure_ascii=False),flush=True)
    states=[]
    for p in OUT.glob('*/status.json'): states.append(json.loads(p.read_text()))
    summary={'at':datetime.now().isoformat(),'release_rows':len(release),'eligible':eligible,'errors':errors,'states':states,
             'ui_pending':[s for s in states if not s.get('green_verified')],
             'complete':[s['site']+'/'+s['subsite'] for s in states if s.get('complete')]}
    save(OUT/'monitor_summary.json',summary)
    print('POLL '+json.dumps({'at':summary['at'],'eligible':len(eligible),'api_ready':len(states),'complete':len(summary['complete']),'ui_pending':len(summary['ui_pending']),'errors':len(errors)},ensure_ascii=False),flush=True)

if __name__=='__main__':
    raise SystemExit('历史2.9.2切换监控已停用：其中旧切换逻辑会启用反馈回写，不适用于2026-11-15后的无反馈方案。')
    parser=argparse.ArgumentParser();parser.add_argument('--watch',action='store_true');args=parser.parse_args()
    while True:
        try: cycle()
        except Exception as e: print('MONITOR_ERROR '+str(e),flush=True)
        if not args.watch: break
        time.sleep(45)
