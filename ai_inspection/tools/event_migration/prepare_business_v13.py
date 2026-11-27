"""Prepare event fields and disabled flows; preserve all prior workflows and business records."""
import copy
import hashlib
import json
import re
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import requests
import feishu as F
import migrate

HERE=Path(__file__).resolve().parent
PLAN=json.loads((HERE/'business_v13_plan_20261014/proposed_plan.json').read_text())
SOURCE=HERE/'template_update_20261014'
OUT=HERE/'business_v13_apply_20261014'
OUT.mkdir(exist_ok=True)
TITLES=['首次报警群通知','报警升级个人及群通知','报警恢复群通知','报警恢复升级责任人通知','AI误判反馈表工作流','AI误判反馈_工单反馈表']
HEADERS={'Authorization':'Bearer '+F.token(),'Content-Type':'application/json; charset=utf-8','X-App-Id':F._creds()[0]}
RATE=threading.Lock()
NEXT=0.0
CREATE_LOCK=threading.Lock()
NEXT_CREATE=0.0

def save(path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value,ensure_ascii=False,indent=2))
    temporary.replace(path)

def api(method,path,body=None,params=None):
    global NEXT, NEXT_CREATE
    if method=='POST' and path.endswith('/workflows'):
        with CREATE_LOCK:
            delay=max(0,NEXT_CREATE-time.monotonic())
            if delay:time.sleep(delay)
            NEXT_CREATE=time.monotonic()+1.5
    with RATE:
        delay=max(0,NEXT-time.monotonic())
        if delay:time.sleep(delay)
        NEXT=time.monotonic()+0.22
    response=requests.request(method,F.BASE+path,headers=HEADERS,json=body,params=params,timeout=35)
    result=response.json()
    if not response.ok or result.get('code')!=0:
        raise RuntimeError(f'{method} {path}: {result.get("code")} {result.get("msg")}')
    return result.get('data') or {}

def get_fields(base,table):
    d=api('GET',f'/bitable/v1/apps/{base}/tables/{table}/fields',params={'page_size':200})
    assert not d.get('has_more')
    return d['items']

def native(base):
    d=api('POST',f'/base/v3/bases/{base}/workflows/list',{'page_size':100})
    assert not d.get('has_more')
    return d['items']

def legacy(base):
    return api('GET',f'/bitable/v1/apps/{base}/workflows',params={'page_size':100})['workflows']

def unchanged(base,baseline,with_definitions=True):
    now={x['workflow_id']:x for x in native(base)}
    for w in baseline['native']:
        assert now[w['workflow_id']]['status']==w['status'], 'Original native status changed'
        assert now[w['workflow_id']]['title']==w['title'], 'Original native title changed'
        if with_definitions:
            actual=api('GET',f'/base/v3/bases/{base}/workflows/{w["workflow_id"]}')
            original=baseline['definitions'][w['workflow_id']]
            assert actual['steps']==original['steps'], 'Original native definition changed'
    old={x['workflow_id']:x for x in legacy(base)}
    for w in baseline['legacy']:
        assert old[w['workflow_id']]['status']==w['status'], 'Original legacy status changed'

def site_formula(table,unit):
    v=f'bitable::$table[{table}].$field[{unit}]'
    def repeated(s):return f'AND(LEN({s})>=2,MOD(LEN({s}),2)=0,LEFT({s},LEN({s})/2)=RIGHT({s},LEN({s})/2))'
    clean=f'SUBSTITUTE({v},"地块","")'
    return f'IF({repeated(v)},LEFT({v},LEN({v})/2),IF({repeated(clean)},LEFT({clean},LEN({clean})/2),{v}))'

def prepare(item):
    base=item['base'];folder=OUT/base
    baseline_path=folder/'baseline.json'
    if baseline_path.exists():baseline=json.loads(baseline_path.read_text())
    else:
        metadata=api('GET',f'/bitable/v1/apps/{base}')['app']
        assert metadata['name'] in [item['name_before'],item['name_target']],metadata['name']
        tables=api('GET',f'/bitable/v1/apps/{base}/tables',params={'page_size':100})['items']
        table_map={t['name']:t['table_id'] for t in tables}
        schema={n:get_fields(base,table_map[n]) for n in ['巡检记录','工单反馈表','AI误判反馈表','责任人']}
        workflows=native(base)
        definitions={w['workflow_id']:api('GET',f'/base/v3/bases/{base}/workflows/{w["workflow_id"]}') for w in workflows}
        baseline={'metadata':metadata,'tables':tables,'fields':schema,'native':workflows,'legacy':legacy(base),'definitions':definitions}
        save(baseline_path,baseline)
    tables={t['name']:t['table_id'] for t in baseline['tables']}
    records=tables['巡检记录']
    current=get_fields(base,records)
    operations=migrate.without_convert(migrate.plan_record_fields(base,records,current))
    assert not any(op.kind=='conflict' for op in operations), [str(op) for op in operations]
    for op in operations:
        result=api(op.method,op.path,op.body)
        save(folder/('mutation_'+op.kind+'_'+op.target+'.json'),result)
    current=get_fields(base,records);by={f['field_name']:f for f in current}
    formulas={'地块名称':site_formula(records,by['巡检单位']['field_id']),
              'AI误判反馈进度':f'IF(OR(bitable::$table[{records}].$field[{by["是否属于AI误判"]["field_id"]}]="是",bitable::$table[{records}].$field[{by["是否属于AI误判"]["field_id"]}]="否"),"已反馈","")'}
    for name,formula in formulas.items():
        if name not in by:
            result=api('POST',f'/bitable/v1/apps/{base}/tables/{records}/fields',{'field_name':name,'type':20,'property':{'formula_expression':formula}})
            save(folder/('mutation_formula_'+name+'.json'),result)
        else:assert by[name]['type']==20,(name,by[name]['type'])
    target={n:get_fields(base,tables[n]) for n in ['巡检记录','工单反馈表','AI误判反馈表']}
    save(folder/'fields_prepared.json',target)
    # Verify existing computed fields, types, option IDs and properties are retained.
    actual={f['field_name']:f for f in target['巡检记录']}
    for prior in baseline['fields']['巡检记录']:
        latest=actual[prior['field_name']]
        assert (latest['field_id'],latest['type'])==(prior['field_id'],prior['type'])
        if prior['field_name']=='复核员判定结果':
            before=(prior.get('property') or {}).get('options',[])
            after=(latest.get('property') or {}).get('options',[])
            assert all(o in after for o in before)
        else:assert latest.get('property')==prior.get('property'),prior['field_name']
    links={}
    for name in ['工单反馈表','AI误判反馈表']:
        views=api('GET',f'/bitable/v1/apps/{base}/tables/{tables[name]}/views',params={'page_size':100})['items']
        view=next(v for v in views if v['view_type']=='form')
        form=api('GET',f'/bitable/v1/apps/{base}/tables/{tables[name]}/forms/{view["view_id"]}')['form']
        assert form['shared'] and form['shared_url']
        links[name]=form['shared_url']
    save(folder/'form_links.json',links)
    manifest_path=folder/'manifest.json'
    manifest=json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    if not item['pilot']:
        source_fields={n:json.loads((SOURCE/('target_fields_'+n+'.json')).read_text())['data']['items'] for n in target}
        existing={w['title']:w for w in native(base)}
        for title in TITLES:
            name='V1.3_'+title
            source=json.loads((SOURCE/('definition_'+title+'.json')).read_text())
            steps=copy.deepcopy(source['steps'])
            triggers={s['id']:s['data']['table_name'] for s in steps if s['type'] in ['AddRecordTrigger','SetRecordTrigger']}
            maps={}
            option_map={}
            for table_name,src in source_fields.items():
                dest={f['field_name']:f for f in target[table_name]}
                maps[table_name]={f['field_id']:dest[f['field_name']]['field_id'] for f in src if f['field_name'] in dest}
                for f in src:
                    if f['field_name'] not in dest:continue
                    options={o['name']:o for o in (dest[f['field_name']].get('property') or {}).get('options',[])}
                    for o in (f.get('property') or {}).get('options',[]):
                        if o['name'] in options:option_map[o['id']]=options[o['name']]
            def transform(value):
                if isinstance(value,list):return [transform(v) for v in value]
                if isinstance(value,dict):
                    result={k:transform(v) for k,v in value.items() if k!='extra_info'}
                    if value.get('value_type')=='ref':
                        m=re.match(r'^\$\.([^.]+)\.([^.]+)(.*)$',value['value']);assert m
                        result['value']=f'$.{m[1]}.{maps[triggers[m[1]]][m[2]]}{m[3]}'
                    elif value.get('value_type')=='option':
                        opt=option_map[value['value']['id']]
                        result['value']={'id':opt['id'],'name':opt['name']}
                    return result
                return value
            steps=transform(steps)
            for step in steps:
                if step['type']!='LarkMessageAction':continue
                for button in step['data'].get('btn_list',[]):
                    table='工单反馈表' if button['text']=='工单处理反馈' else 'AI误判反馈表'
                    first=button['link'][0];assert first['value_type']=='text'
                    url=first['value'];assert '?' in url
                    # Source order form used an internal view; remove its table/view parameters.
                    params=url.split('?',1)[1]
                    if '&prefill_' in params:params='prefill_'+params.split('&prefill_',1)[1]
                    assert params.startswith('prefill_'),params
                    first['value']=links[table]+'?'+params
            body={'title':name,'status':'disabled','steps':steps}
            save(folder/('definition_'+name+'.json'),body)
            if name in existing:
                wid=existing[name]['workflow_id']
                assert existing[name]['status']=='disabled','Unexpected active V1.3 flow'
                if wid not in manifest:
                    prior=api('GET',f'/base/v3/bases/{base}/workflows/{wid}')
                    assert len(prior['steps'])==len(steps) and [(x['id'],x['type']) for x in prior['steps']]==[(x['id'],x['type']) for x in steps]
                    manifest[wid]={'title':name,'source_title':title,'green_verified':False,'adopted_after_timeout':True}
                    save(manifest_path,manifest)
            else:
                result=api('POST',f'/base/v3/bases/{base}/workflows',dict(body,client_token=str(uuid.uuid5(uuid.NAMESPACE_URL,base+'/prepare-v1.3/20261014/'+title))))
                wid=result['workflow_id']
                manifest[wid]={'title':name,'source_title':title,'green_verified':False}
                save(manifest_path,manifest)
            actual_flow=api('GET',f'/base/v3/bases/{base}/workflows/{wid}')
            assert actual_flow['status']=='disabled' and actual_flow['title']==name
            assert all(s.get('data',{}).get('table_name')!='工单' for s in actual_flow['steps'])
            assert len(actual_flow['steps'])==len(steps)
            assert 'Bxdgbi0RTau5mBsb09qcaufcncE' not in json.dumps(actual_flow['steps'],ensure_ascii=False)
            save(folder/('readback_'+wid+'.json'),actual_flow)
    unchanged(base,baseline)
    result={'base':base,'name':item['name_before'],'pilot':item['pilot'],'stage':'api_prepared','workflow_ids':manifest,'old_states_verified':True,'original_fields_preserved':True,'new_flows_disabled':True}
    save(folder/'status.json',result)
    print(json.dumps({'base':base,'name':item['name_before'],'stage':'api_prepared','new_flows':len(manifest)},ensure_ascii=False),flush=True)
    return result

def prepare_many(items):
    results=[]
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs={pool.submit(prepare,item):item for item in items}
        for future in as_completed(jobs):
            item=jobs[future]
            try:results.append(future.result())
            except Exception as e:
                err={'base':item['base'],'name':item['name_before'],'stage':'failed','error':str(e)}
                save(OUT/item['base']/'error.json',err)
                print(json.dumps(err,ensure_ascii=False),flush=True);results.append(err)
    save(OUT/'api_results.json',results)


def projection(expected,actual,path=''):
    if isinstance(expected,dict):
        assert isinstance(actual,dict),path
        for k,v in expected.items():
            if k=='extra_info':continue
            if v is None and k not in actual:continue
            assert k in actual,(path,k)
            projection(v,actual[k],path+'/'+k)
    elif isinstance(expected,list):
        assert isinstance(actual,list) and len(expected)==len(actual),path
        for i,(v,a) in enumerate(zip(expected,actual)):projection(v,a,path+'/'+str(i))
    else:assert expected==actual,(path,expected,actual)

def finalize(item):
    base=item['base'];folder=OUT/base
    baseline=json.loads((folder/'baseline.json').read_text())
    state=json.loads((folder/'status.json').read_text())
    assert state['stage'] in ['api_prepared','complete']
    green=json.loads((folder/'green_verified.json').read_text())
    assert len(green['proofs'])==2 and sum(len(p['roles']) for p in green['proofs'])==6
    assert all(c['style']=='background-color: var(--G100);' for p in green['proofs'] for c in p['roles'])
    tables={t['name']:t['table_id'] for t in baseline['tables']}
    fields={n:get_fields(base,tables[n]) for n in ['巡检记录','工单反馈表','AI误判反馈表']}
    records={f['field_name']:f for f in fields['巡检记录']}
    for name in ['恢复照片','项目责任人','地块主任','项目总','职能负责人','地块名称','AI误判反馈进度']:
        assert name in records
    for prior in baseline['fields']['巡检记录']:
        latest=records[prior['field_name']]
        assert (latest['field_id'],latest['type'])==(prior['field_id'],prior['type'])
        if prior['field_name']!='复核员判定结果':assert latest.get('property')==prior.get('property')
        else:assert all(o in latest['property']['options'] for o in prior['property']['options'])
    for n in ['工单反馈表','AI误判反馈表']:
        assert fields[n]==baseline['fields'][n],n
    if not item['pilot']:
        manifest=json.loads((folder/'manifest.json').read_text())
        assert len(manifest)==6
        for wid,entry in manifest.items():
            actual=api('GET',f'/base/v3/bases/{base}/workflows/{wid}')
            expected=json.loads((folder/('definition_'+entry['title']+'.json')).read_text())
            assert actual['status']=='disabled'
            projection(expected['steps'],actual['steps'],entry['title'])
            save(folder/('final_'+wid+'.json'),actual)
            triggers={s['id']:s['data']['table_name'] for s in actual['steps'] if s['type'] in ['AddRecordTrigger','SetRecordTrigger']}
            def check_refs(v):
                if isinstance(v,list):
                    for x in v:check_refs(x)
                elif isinstance(v,dict):
                    if v.get('value_type')=='ref':
                        m=re.match(r'^\$\.([^.]+)\.([^.]+)',v['value']);assert m
                        assert m[2] in {f['field_id'] for f in fields[triggers[m[1]]]}
                    for x in v.values():check_refs(x)
            check_refs(actual['steps'])
    unchanged(base,baseline)
    metadata=api('GET',f'/bitable/v1/apps/{base}')['app']
    assert metadata['name'] in [item['name_before'],item['name_target']]
    if metadata['name']!=item['name_target']:
        updated=api('PUT',f'/bitable/v1/apps/{base}',{'name':item['name_target']})
        save(folder/'name_updated.json',updated)
    after=api('GET',f'/bitable/v1/apps/{base}')['app']
    assert after['name']==item['name_target'] and after['app_token']==base
    save(folder/'metadata_final.json',after)
    state.update(stage='complete',name=after['name'],green_verified=True,production_cutover=False)
    save(folder/'status.json',state)
    print(json.dumps({'base':base,'name':after['name'],'stage':'complete'},ensure_ascii=False),flush=True)
    return state

def finalize_many():
    ready=[i for i in PLAN['bases'] if (OUT/i['base']/'green_verified.json').exists() and json.loads((OUT/i['base']/'status.json').read_text())['stage']!='complete']
    results=[]
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs={pool.submit(finalize,item):item for item in ready}
        for future in as_completed(jobs):
            item=jobs[future]
            try:results.append(future.result())
            except Exception as e:
                error={'base':item['base'],'name':item['name_before'],'error':str(e)}
                save(OUT/item['base']/'finalize_error.json',error)
                print(json.dumps(error,ensure_ascii=False),flush=True)
    save(OUT/'finalize_results.json',results)


def verify_only(item):
    base=item['base'];folder=OUT/base
    baseline=json.loads((folder/'baseline.json').read_text())
    tables={t['name']:t['table_id'] for t in baseline['tables']}
    fields={n:get_fields(base,tables[n]) for n in ['巡检记录','工单反馈表','AI误判反馈表']}
    records={f['field_name']:f for f in fields['巡检记录']}
    for prior in baseline['fields']['巡检记录']:
        current=records[prior['field_name']]
        assert (current['field_id'],current['type'])==(prior['field_id'],prior['type'])
        if prior['field_name']!='复核员判定结果':assert current.get('property')==prior.get('property')
        else:assert all(o in current['property']['options'] for o in prior['property']['options'])
    for n in ['工单反馈表','AI误判反馈表']:assert fields[n]==baseline['fields'][n]
    manifest=json.loads((folder/'manifest.json').read_text()) if (folder/'manifest.json').exists() else {}
    for wid,entry in manifest.items():
        actual=api('GET',f'/base/v3/bases/{base}/workflows/{wid}')
        expected=json.loads((folder/('definition_'+entry['title']+'.json')).read_text())
        assert actual['status']=='disabled'
        projection(expected['steps'],actual['steps'],entry['title'])
    unchanged(base,baseline)
    metadata=api('GET',f'/bitable/v1/apps/{base}')['app']
    result={'base':base,'name':metadata['name'],'api_validated':True,'new_disabled':len(manifest),'old_workflows_unchanged':True,'old_fields_preserved':True}
    save(folder/'verification_ready.json',result)
    print(json.dumps(result,ensure_ascii=False),flush=True)
    return result

def verify_all():
    results=[]
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs={pool.submit(verify_only,i):i for i in PLAN['bases']}
        for future in as_completed(jobs):
            try:results.append(future.result())
            except Exception as e:
                result={'base':jobs[future]['base'],'api_validated':False,'error':str(e)}
                print(json.dumps(result,ensure_ascii=False),flush=True);results.append(result)
    save(OUT/'standby_verification.json',results)


def name_prepared(item):
    base=item['base'];folder=OUT/base
    verification=json.loads((folder/'verification_ready.json').read_text())
    assert verification['api_validated'] and verification['old_workflows_unchanged']
    assert (verification['new_disabled']==0) if item['pilot'] else (verification['new_disabled']==6)
    actual=api('GET',f'/bitable/v1/apps/{base}')['app']
    assert actual['name'] in [item['name_before'],item['name_target']]
    if actual['name']!=item['name_target']:
        changed=api('PUT',f'/bitable/v1/apps/{base}',{'name':item['name_target']})
        save(folder/'name_updated.json',changed)
    actual=api('GET',f'/bitable/v1/apps/{base}')['app']
    assert actual['name']==item['name_target'] and actual['app_token']==base
    save(folder/'metadata_final.json',actual)
    state=json.loads((folder/'status.json').read_text())
    state.update(stage='complete',name=actual['name'],green_verified=False,green_deferred_until_cutover=True,production_cutover=False)
    save(folder/'status.json',state)
    print(json.dumps({'base':base,'name':actual['name'],'stage':'complete','green':'deferred_until_cutover'},ensure_ascii=False),flush=True)
    return state

def finish_prepared():
    decision=json.loads((OUT/'user_decision.json').read_text())
    assert decision['keep_new_disabled'] and decision['defer_green'] and decision['rename_v13']
    # No table is renamed before the final full API verification passes.
    all_checks=[json.loads((OUT/i['base']/'verification_ready.json').read_text()) for i in PLAN['bases']]
    assert len(all_checks)==40 and all(c['api_validated'] for c in all_checks)
    results=[]
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs={pool.submit(name_prepared,i):i for i in PLAN['bases']}
        for future in as_completed(jobs):
            try:results.append(future.result())
            except Exception as e:
                error={'base':jobs[future]['base'],'error':str(e)}
                print(json.dumps(error,ensure_ascii=False),flush=True)
                save(OUT/jobs[future]['base']/'rename_error.json',error)
    assert len(results)==40,'Some names were not updated; read rename_error files and resume.'
    summary={'date':'2026-10-14','completed_bases':40,'new_disabled_workflows':sum(len(r['workflow_ids']) for r in results),'pilot_existing_workflows_preserved':True,'old_workflow_definitions_and_status_preserved':True,'old_lookup_types_preserved':True,'business_records_not_modified':True,'green_headers':'deferred until formal cutover by explicit user choice','production_cutover':False,'bases':[{'base':r['base'],'name':r['name'],'url':'https://i0x9p41p9t7.feishu.cn/base/'+r['base']} for r in results]}
    save(OUT/'completion_summary.json',summary)
    print('ALL_V13_PREPARED',len(results),flush=True)

if __name__=='__main__':
    mode=sys.argv[1]
    if mode != 'verify_only':
        raise SystemExit('历史V1.3反馈初始化已停用：2026-11-15起不再收集飞书反馈，请使用当前接入流程。')
    if mode=='first':prepare_many([next(i for i in PLAN['bases'] if not i['pilot'])])
    elif mode=='all':prepare_many(PLAN['bases'])
    elif mode=='retry':prepare_many([i for i in PLAN['bases'] if not (OUT/i['base']/'status.json').exists()])
    elif mode=='finalize':finalize_many()
    elif mode=='verify_only':verify_all()
    elif mode=='finish_prepared':finish_prepared()
    elif mode=='watch':
        deadline=time.monotonic()+3600
        while time.monotonic()<deadline:
            ready=[i for i in PLAN['bases'] if (OUT/i['base']/'green_verified.json').exists() and json.loads((OUT/i['base']/'status.json').read_text())['stage']!='complete']
            if ready:finalize_many()
            finished=sum((OUT/i['base']/'status.json').exists() and json.loads((OUT/i['base']/'status.json').read_text())['stage']=='complete' for i in PLAN['bases'])
            if finished==len(PLAN['bases']):
                print('ALL_COMPLETE',finished,flush=True);break
            failed=[i for i in ready if (OUT/i['base']/'finalize_error.json').exists() and json.loads((OUT/i['base']/'status.json').read_text())['stage']!='complete']
            if failed:raise RuntimeError('Final validation failed; watcher stopped')
            time.sleep(8)
    else:raise ValueError(mode)
