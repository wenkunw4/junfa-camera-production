"""Create and bind only the explicitly requested 水晶俊园 production business base."""
import json
import create_phase2_business_20261029 as C

M=C.M
OUT=C.OUT.parent/'shuijing_onboard_20261030'


def main():
    discovery=json.loads((OUT/'discovery_safe.json').read_text())
    assert len(discovery['models'])==len(discovery['roster'])==1
    model,roster=discovery['models'][0],discovery['roster'][0]
    assert M.key(model)==('水晶俊园','水晶俊园')
    assert C.F.txt(model['fields']['状态'])=='有效'
    assert model['api_key_present']
    for role in ['地块环境主管姓名 (人员 )','地块秩序主管','项目环境负责人姓名 (人员 )',
                 '项目秩序负责人姓名 (人员 )','地块主任姓名 (人员 )','项目总姓名 (人员 )']:
        assert roster['fields'].get(role),role
    C.ROSTER[roster['record_id']]=roster['fields']
    entry={'site':'水晶俊园','subsite':'水晶俊园','schedule_site':'水晶俊园',
           'model_record_id':model['record_id'],'roster_record_id':roster['record_id'],
           'checkpoint_key':'shuijing_20261030_'+model['record_id'],
           'roster_missing':[],'existing_base':'','name':'摄像头智能巡检方案_水晶俊园-V1.3'}
    content=json.loads((OUT/'copied_content_audit_safe.json').read_text())
    source={r['record_id']:r['fields'] for r in content['source']['巡检记录']}
    copied={r['record_id']:r['fields'] for r in content['copy']['巡检记录']}
    assert source==copied and len(copied)==5
    keep=[rid for rid,f in copied.items() if C.F.txt(f.get('巡检单位'))=='水晶俊园水晶俊园']
    old=[rid for rid,f in copied.items() if C.F.txt(f.get('巡检单位'))=='伊顿庄园A15伊顿庄园A15']
    assert len(keep)==3 and len(old)==2
    # Deletion review was rejected. Preserve every copied row and bypass cleanup
    # entirely; this flag does not execute any record-deletion API call.
    entry.update(preserve_inspection_record_ids=list(copied),retain_all_copied_data=True)
    M.save(OUT/'creation_entry.json',entry)
    prepared=C.prepare(entry)
    M.save(OUT/'created.json',prepared)
    current=[r for r in M.rows(M.MAIN,M.MODELS,M.MODEL_FIELDS) if M.key(r)==('水晶俊园','水晶俊园') and C.F.txt(r['fields'].get('状态'))=='有效']
    assert len(current)==1 and current[0]['record_id']==model['record_id']
    current=current[0]
    wanted={'业务表token':prepared['base'],'业务表id':prepared['tables']['巡检记录']}
    for name,value in wanted.items():assert C.F.txt(current['fields'].get(name)) in ['',value], 'Existing production mapping conflict'
    change={k:v for k,v in wanted.items() if C.F.txt(current['fields'].get(k))!=v}
    if change:M.api('PUT',f'/bitable/v1/apps/{M.MAIN}/tables/{M.MODELS}/records/{model["record_id"]}',{'fields':change})
    after=[r for r in M.rows(M.MAIN,M.MODELS,M.MODEL_FIELDS) if r['record_id']==model['record_id']]
    assert len(after)==1
    for name,value in wanted.items():assert C.F.txt(after[0]['fields'].get(name))==value
    assert M.group_ids(after[0]['fields'].get('推送群'))==M.group_ids(current['fields'].get('推送群'))
    M.save(OUT/'binding_verified.json',{'model_record_id':model['record_id'],**wanted,'fields_updated':list(change),'push_group_unchanged':True})
    forms=json.loads((C.OUT/entry['checkpoint_key']/'forms.json').read_text())
    links={}
    for name,v in forms.items():
        path=f'/bitable/v1/apps/{prepared["base"]}/tables/{prepared["tables"][name]}/forms/{v["view"]["view_id"]}'
        form=M.api('GET',path)['form']
        if not form['shared']:
            M.api('PATCH',path,{'shared':True,'shared_limit':'tenant_editable'})
            form=M.api('GET',path)['form']
        assert form['shared'] and form['shared_url'] and form['shared_limit']=='tenant_editable'
        links[name]=form
    M.save(OUT/'forms_enabled.json',links)
    import copy
    for w in prepared['workflows']:
        if w['title'] not in ['V1.3_首次报警群通知','V1.3_报警升级个人及群通知']:continue
        path=f'/base/v3/bases/{prepared["base"]}/workflows/{w["workflow_id"]}'
        live=M.api('GET',path);steps=copy.deepcopy(live['steps']);count=0
        for step in steps:
            for button in step.get('data',{}).get('btn_list',[]):
                name={'工单处理反馈':'工单反馈表','AI误判反馈':'AI误判反馈表'}[button['text']]
                first=button['link'][0];assert first['value_type']=='text' and '?' in first['value']
                first['value']=links[name]['shared_url']+'?'+first['value'].split('?',1)[1];count+=1
        assert count==(2 if '首次' in w['title'] else 10)
        if steps!=live['steps']:M.api('PUT',path,{'title':live['title'],'status':live['status'],'steps':steps})
        got=M.api('GET',path);assert got['steps']==steps
        M.save(OUT/f'buttons_verified_{w["workflow_id"]}.json',got)
    for w in prepared['workflows']:
        if w['title'] in ['V1.3_AI误判反馈表工作流','V1.3_AI误判反馈_工单反馈表']:
            M.set_native_enabled(prepared['base'],w['workflow_id'],True)
    M.save(OUT/'status.json',{'base':prepared['base'],'url':prepared['url'],
        'created':True,'binding_verified':True,'forms_enabled':2,'buttons_verified':12,
        'feedback_workflows_enabled':2,'notifications_pending':'production push group missing',
        'green_ui_verified':False,'production_ready':False,'native':M.native(prepared['base'])})
    print('CREATED_AND_FEEDBACK_READY '+prepared['url'],flush=True)


if __name__ == '__main__':
    raise SystemExit('历史水晶俊园接入脚本已停用：不得重新开启飞书反馈入口，请使用当前接入流程。')
