"""Checkpointed production setup for the 22 explicitly requested new V1.3 bases.

Never create test records, change model bindings/keys/groups, or enable old flows.
Green headers and external-group sender identity require separate UI verification.
"""
import copy
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
import sys
import threading

import create_phase2_business_20261029 as C

M, F = C.M, C.F
OUT = C.OUT / 'production_enable_20261030'
ENTRIES = json.loads((C.OUT / 'summary.json').read_text())['created']
assert len(ENTRIES) == len({e['base'] for e in ENTRIES}) == 22
if (OUT/'scope.json').exists():
    ENTRIES = json.loads((OUT/'scope.json').read_text())['active']
BUTTON_FORMS = {'工单处理反馈': '工单反馈表', 'AI误判反馈': 'AI误判反馈表'}
SWITCH_LOCK=threading.Lock()


def definition(base, wid):
    d = M.api('GET', f'/base/v3/bases/{base}/workflows/{wid}')
    return d.get('workflow', d)


def audit_one(e, models):
    base, folder = e['base'], OUT / e['base']
    native, legacy = M.native(base), M.legacy(base)
    matches = [r for r in models if M.key(r) == (e['site'], e['subsite']) and
               F.txt(r['fields'].get('状态')) == '有效']
    assert len(matches) == 1, ('model mapping not unique', e['name'])
    model = copy.deepcopy(matches[0])
    key_present = bool(F.txt(model['fields'].pop('API KEY', None)))
    assert model['record_id'] == e['model_record_id']
    assert F.txt(model['fields'].get('业务表token')) == base
    assert F.txt(model['fields'].get('业务表id')) == e['tables']['巡检记录']
    groups = M.group_ids(model['fields'].get('推送群'))
    chats = {}
    for gid in groups:
        ch = M.api('GET', f'/im/v1/chats/{gid}')
        chats[gid] = {k: ch.get(k) for k in ['name', 'external', 'chat_mode', 'chat_type']}
    fields = {n: M.fields(base, tid) for n, tid in e['tables'].items()}
    duty = M.rows(base, e['tables']['责任人'], list(fields['责任人']))
    forms = {}
    for n in BUTTON_FORMS.values():
        tid = e['tables'][n]
        views = M.api('GET', f'/bitable/v1/apps/{base}/tables/{tid}/views', params={'page_size':100})['items']
        candidates = [v for v in views if v['view_type'] == 'form']
        assert len(candidates) == 1, (n, 'ambiguous form')
        view = candidates[0]
        form = M.api('GET', f'/bitable/v1/apps/{base}/tables/{tid}/forms/{view["view_id"]}')['form']
        forms[n] = {'table':tid, 'view':view, 'form':form}
    flows = [w for w in native if w['title'].startswith('V1.3_')]
    assert {w['title'] for w in flows} == {'V1.3_'+t for t in M.TITLES}
    assert len(flows) == 6
    definitions = {w['workflow_id']:definition(base,w['workflow_id']) for w in flows}
    for d in definitions.values():
        assert not any(s.get('data',{}).get('table_name') == '工单' for s in d['steps'])
        assert C.TEMPLATE not in json.dumps(d['steps'],ensure_ascii=False)
    missing = []
    for row in duty:
        for name in ['责任人','专业经理','地块主任','项目总','职能责任人']:
            if not row['fields'].get(name):
                missing.append({'scene':F.txt(row['fields'].get('场景分类')),'role':name})
    result = {'at':datetime.now().astimezone().isoformat(), 'entry':e, 'model':model,
              'api_key_present':key_present,'groups':chats, 'fields':fields,'owners':duty,
              'missing_roles':missing,'forms':forms,'native':native,'legacy':legacy,
              'definitions':definitions}
    M.save(folder/'audit.json',result)
    print('AUDITED '+json.dumps({'site':e['subsite'],'groups':len(groups),'external':any(x['external'] for x in chats.values()),'missing_roles':missing,'key_present':key_present},ensure_ascii=False),flush=True)
    return result


def audit():
    models = M.rows(M.MAIN,M.MODELS,M.MODEL_FIELDS+['API KEY'])
    results, errors = [], []
    with ThreadPoolExecutor(max_workers=3) as pool:
        pending = {}
        for e in ENTRIES:
            path=OUT/e['base']/'audit.json'
            if path.exists():
                prior=json.loads(path.read_text())
                if prior['entry']['site']==e['site'] and prior['entry']['subsite']==e['subsite']:
                    results.append(prior)
                    continue
            pending[pool.submit(audit_one,e,models)]=e
        for future in as_completed(pending):
            e=pending[future]
            try: results.append(future.result())
            except Exception as ex:
                err={'site':e['subsite'],'base':e['base'],'error':str(ex)}
                errors.append(err); print('ERROR '+json.dumps(err,ensure_ascii=False),flush=True)
    # No credential values are retained in persisted results.
    M.save(OUT/'audit_summary.json',{'audited':len(results),'errors':errors,
        'sites':[{'site':r['entry']['subsite'],'base':r['entry']['base'],
                  'groups':r['groups'],'missing_roles':r['missing_roles'],
                  'api_key_present':r['api_key_present']} for r in results]})


def apply_one(e):
    base, folder=e['base'],OUT/e['base']
    audit=json.loads((folder/'audit.json').read_text())
    assert audit['entry']['site']==e['site'] and audit['entry']['subsite']==e['subsite']
    assert audit['groups'] and all(ch.get('external') is False for ch in audit['groups'].values()), 'Missing/internal group identity unverified'
    fs=audit['fields']['巡检记录']
    required={'持续报警次数':2,'恢复照片':17,'责任人':11,'推送群组':23,
              '项目责任人':11,'地块主任':11,'项目总':11,'职能负责人':11,
              '地块名称':20,'AI误判反馈进度':20,'反馈情况':20,'处理反馈照片':20}
    for n,t in required.items(): assert fs[n]['type']==t,(e['name'],n,'unexpected field type')
    forms={}
    for name,v in audit['forms'].items():
        endpoint=f'/bitable/v1/apps/{base}/tables/{v["table"]}/forms/{v["view"]["view_id"]}'
        form=M.api('GET',endpoint)['form']
        if not form['shared']:
            M.api('PATCH',endpoint,{'shared':True,'shared_limit':'tenant_editable'})
            form=M.api('GET',endpoint)['form']
        assert form['shared'] and form['shared_url'] and form['shared_limit'] in ['tenant_editable','anyone_editable']
        forms[name]=form
        M.save(folder/f'form_enabled_{name}.json',form)
    changes=[]
    for wid,old in audit['definitions'].items():
        if old['title'] not in ['V1.3_首次报警群通知','V1.3_报警升级个人及群通知']: continue
        live=definition(base,wid)
        M.save(folder/f'before_links_{wid}.json',live)
        steps=copy.deepcopy(live['steps']);buttons=0
        for step in steps:
            for button in step.get('data',{}).get('btn_list',[]):
                name=BUTTON_FORMS[button['text']]
                first=button['link'][0]
                assert first['value_type']=='text' and '?' in first['value']
                prefix,query=first['value'].split('?',1)
                assert 'prefill_' in query
                first['value']=forms[name]['shared_url']+'?'+query
                buttons+=1
        assert buttons==(2 if '首次' in live['title'] else 10),(live['title'],buttons)
        if live['steps']!=steps:
            M.api('PUT',f'/base/v3/bases/{base}/workflows/{wid}',
                  {'title':live['title'],'status':live['status'],'steps':steps})
        got=definition(base,wid)
        assert got['steps']==steps
        M.save(folder/f'links_verified_{wid}.json',got)
        changes.append({'title':live['title'],'buttons':buttons})
    native=M.native(base)
    old_enabled=[w for w in native if not w['title'].startswith('V1.3_') and w['status']=='enabled']
    assert not old_enabled,'Old flow unexpectedly enabled; needs review'
    assert all(w['status']=='Disable' for w in M.legacy(base)), 'Legacy flow unexpectedly enabled'
    by_title={w['title']:w for w in native}
    # First alarm is enabled last, after its feedback and recovery paths.
    order=['AI误判反馈表工作流','AI误判反馈_工单反馈表','报警恢复群通知',
           '报警恢复升级责任人通知','报警升级个人及群通知','首次报警群通知']
    for title in order:
        w=by_title['V1.3_'+title]
        if w['status']!='enabled':
            with SWITCH_LOCK: M.set_native_enabled(base,w['workflow_id'],True)
    final=M.native(base)
    assert all(w['status']=='enabled' for w in final if w['title'].startswith('V1.3_'))
    assert all(w['status']=='disabled' for w in final if not w['title'].startswith('V1.3_'))
    result={'at':datetime.now().astimezone().isoformat(),'site':e['subsite'],'base':base,
            'forms':forms,'buttons':changes,'native':final,'missing_roles':audit['missing_roles'],
            'api_ready':True,'green_ui_verified':False,'production_ready':False,
            'pending':['green recovery UI verification','real event delivery validation']}
    M.save(folder/'api_enabled.json',result)
    print('API_ENABLED '+json.dumps({'site':e['subsite'],'flows':6,'forms':2,'buttons':sum(x['buttons'] for x in changes),'missing_roles':audit['missing_roles']},ensure_ascii=False),flush=True)
    return result


def apply():
    errors=[]
    with ThreadPoolExecutor(max_workers=3) as pool:
        pending={pool.submit(apply_one,e):e for e in ENTRIES}
        for future in as_completed(pending):
            e=pending[future]
            try: future.result()
            except Exception as ex:
                err={'site':e['subsite'],'base':e['base'],'error':str(ex)}
                errors.append(err);M.save(OUT/e['base']/'apply_error.json',err)
                print('APPLY_ERROR '+json.dumps(err,ensure_ascii=False),flush=True)
    M.save(OUT/'apply_errors.json',errors)


def verify():
    models=M.rows(M.MAIN,M.MODELS,M.MODEL_FIELDS)
    def one(e):
        base,folder=e['base'],OUT/e['base']
        audit=json.loads((folder/'audit.json').read_text())
        applied=json.loads((folder/'api_enabled.json').read_text())
        matches=[r for r in models if M.key(r)==(e['site'],e['subsite']) and F.txt(r['fields'].get('状态'))=='有效']
        assert len(matches)==1
        model=matches[0]
        assert model['record_id']==e['model_record_id']
        assert F.txt(model['fields']['业务表token'])==base
        assert F.txt(model['fields']['业务表id'])==e['tables']['巡检记录']
        assert M.group_ids(model['fields'].get('推送群'))==sorted(audit['groups'])
        native=M.native(base)
        assert len([w for w in native if w['title'].startswith('V1.3_') and w['status']=='enabled'])==6
        assert all(w['status']=='disabled' for w in native if not w['title'].startswith('V1.3_'))
        assert all(w['status']=='Disable' for w in M.legacy(base))
        checked=0
        for after_path in folder.glob('links_verified_*.json'):
            after=json.loads(after_path.read_text())
            before=json.loads((folder/f'before_links_{after["workflow_id"]}.json').read_text())
            reverted=copy.deepcopy(after['steps'])
            for si,step in enumerate(reverted):
                for bi,btn in enumerate(step.get('data',{}).get('btn_list',[])):
                    original=before['steps'][si]['data']['btn_list'][bi]
                    first=btn['link'][0]['value'];old=original['link'][0]['value']
                    assert first.split('?',1)[1]==old.split('?',1)[1]
                    assert first.split('?',1)[0]==applied['forms'][BUTTON_FORMS[btn['text']]]['shared_url']
                    assert btn['link'][1:]==original['link'][1:]
                    btn['link'][0]['value']=old
                    checked+=1
            assert reverted==before['steps'], 'Non-button workflow content changed'
        assert checked==12
        result={'site':e['subsite'],'name':e['name'],'base':base,'url':e['url'],
                'enabled_v13_flows':6,'old_flows_disabled':True,'forms_shared':2,
                'form_scopes':{n:f['shared_limit'] for n,f in applied['forms'].items()},
                'verified_buttons':checked,'dynamic_prefill_unchanged':True,
                'model_binding_and_groups_unchanged':True,'api_key_present':audit['api_key_present'],
                'missing_roles':audit['missing_roles'],'green_ui_verified':False,
                'delivery_tested':False}
        M.save(folder/'final_api_verified.json',result)
        return result
    results=[]
    with ThreadPoolExecutor(max_workers=3) as pool:
        for result in pool.map(one,ENTRIES): results.append(result)
    M.save(OUT/'final_summary.json',{'sites':results,'count':len(results),
        'enabled_v13_flows':sum(r['enabled_v13_flows'] for r in results),
        'shared_forms':sum(r['forms_shared'] for r in results),
        'verified_buttons':sum(r['verified_buttons'] for r in results),
        'superseded':json.loads((OUT/'scope.json').read_text())['superseded']})
    print('FINAL_API_VERIFIED '+json.dumps({'bases':len(results),'flows':len(results)*6,'forms':len(results)*2,'buttons':len(results)*12},ensure_ascii=False),flush=True)


def report():
    summary=json.loads((OUT/'final_summary.json').read_text())
    lines=['# 二批次 V1.3 业务表生产配置核对（2026-10-30）','',
        '范围：此前新建业务表中当前仍有效的20张。俊尚峰A3/A4、盛唐城G1/G2已分别合并，原拆分表已删除，本次跳过。其余历史业务表及模板未修改。','',
        '已通过API读回核验：120条V1.3工作流启用，旧流程全部停用；40个反馈表单开启企业内填写；240处按钮使用本表链接，原查询参数及动态预填引用保持不变。',
        '模型生产绑定、API KEY、推送群、责任人及历史业务记录未修改。未提交测试表单、未发送测试预览。', '',
        '首次报警推送群；升级推送个人并同步群；恢复推送群及此前已涉及升级的责任人；两条误判反馈流程直接回写巡检记录。处理反馈情况、照片由巡检记录公式读取本表工单反馈记录。','',
        '| 业务表 | 新流程 | 表单/按钮 | 绿色恢复表头 | 人员空缺 |','| --- | --- | --- | --- | --- |']
    green_count=0
    for r in summary['sites']:
        gp=OUT/r['base']/'green_ui_verified.json'
        verified=False
        if gp.exists():
            g=json.loads(gp.read_text()); verified=g.get('verified') is True and g.get('refreshed') is True
            assert len(g.get('nodes',[]))==6 and all('--G100' in n['style'] for n in g['nodes'])
        green_count+=verified
        r['green_ui_verified']=verified
        r['production_configuration_complete']=verified and not r['missing_roles']
        missing='；'.join(x['scene']+' '+x['role'] for x in r['missing_roles']) or '无'
        lines.append(f'| [{r["name"]}]({r["url"]}) | 6/6启用 | 2表单/12按钮已核验 | {"6节点刷新核验通过" if verified else "待界面保存/刷新核验"} | {missing} |')
    lines += ['',f'绿色恢复表头逐节点刷新验收：{green_count}/20张表。', '',
        '贵研自然界环境责任人、河畔俊园A9环境专业经理按用户此前“先空着”保留。对应个人通知层级不完整，不能认定为完整的人员升级链路。',
        '实际消息送达尚未通过真实报警/恢复事件验收，流程开启不代表消息已经送达。']
    (OUT/'生产配置验收清单.md').write_text('\n'.join(lines)+'\n')
    summary['green_verified_bases']=green_count
    summary['production_configuration_complete_bases']=sum(r['production_configuration_complete'] for r in summary['sites'])
    M.save(OUT/'final_summary.json',summary)
    print(json.dumps({'api_ready':20,'green_verified':green_count,'configuration_complete':summary['production_configuration_complete_bases']},ensure_ascii=False))


def verify_green_api():
    def semantic(v):
        if isinstance(v,list): return [semantic(x) for x in v]
        if isinstance(v,dict): return {k:semantic(x) for k,x in v.items() if k!='extra_info'}
        return v
    def one(e):
        folder=OUT/e['base']
        proof=json.loads((folder/'green_ui_verified.json').read_text())
        assert proof['verified'] and proof['refreshed'] and len(proof['nodes'])==6
        assert all('--G100' in n['style'] for n in proof['nodes'])
        audit=json.loads((folder/'audit.json').read_text())
        checked=[]
        for wid,before in audit['definitions'].items():
            if '恢复' not in before['title']: continue
            current=definition(e['base'],wid)
            assert current['status']=='enabled'
            assert semantic(current['steps'])==semantic(before['steps']), (e['subsite'],before['title'],'workflow logic changed')
            M.save(folder/f'after_green_{wid}.json',current)
            checked.append(wid)
        assert len(checked)==2
        M.save(folder/'green_api_verified.json',{'base':e['base'],'workflows':checked,
            'logic_unchanged':True,'enabled':True,'ui_color_nodes':6})
        return e['subsite']
    with ThreadPoolExecutor(max_workers=3) as pool:
        result=list(pool.map(one,ENTRIES))
    M.save(OUT/'green_api_verification.json',{'count':len(result),'sites':result})
    print('GREEN_FINAL_API_VERIFIED '+str(len(result)),flush=True)


if __name__ == '__main__':
    commands={'audit':audit,'apply':apply,'verify':verify,'report':report,'verify-green':verify_green_api}
    assert len(sys.argv)==2 and sys.argv[1] in commands
    if sys.argv[1] == 'apply':
        raise SystemExit('历史反馈初始化已停用：不得重新开启分享、反馈按钮或反馈回写流程。请使用当前接入流程。')
    commands[sys.argv[1]]()
