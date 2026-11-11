"""Reconcile published UI color evidence with live workflow and field states."""
import json
from datetime import datetime
import monitor_cutover_v292 as M

for proof in M.OUT.glob('*/green_ui_verified.json'):
    folder=proof.parent
    state=json.loads((folder/'status.json').read_text())
    if state.get('complete'): continue
    evidence=json.loads(proof.read_text())
    assert '--G100' in evidence['group']['style'] and len(evidence['private'])==5
    assert all('--G100' in x['style'] for x in evidence['private'])
    base=state['base']; flows=M.native(base); old=M.legacy(base)
    wanted=set(state['all_new_workflow_ids'])
    assert all(w['status']==('enabled' if w['workflow_id'] in wanted else 'disabled') for w in flows)
    assert len([w for w in flows if w['workflow_id'] in wanted])==6
    assert all(w['status']=='Disable' for w in old)
    f=M.fields(base,state['record_table'])
    assert f['责任人']['type']==11 and f['推送群组']['type']==23
    state.update(green_verified=True,complete=True,verified_at=datetime.now().isoformat())
    M.save(folder/'final_verification.json',{'native':flows,'legacy':old,'field_types':{n:f[n]['type'] for n in ['责任人','推送群组']},'green_ui':evidence})
    M.save(folder/'status.json',state)
    print('COMPLETE '+state['site']+'/'+state['subsite'],flush=True)

states=[json.loads(p.read_text()) for p in M.OUT.glob('*/status.json')]
completed=[s for s in states if s.get('complete') and s.get('green_verified')]
M.save(M.OUT/'completed_batch_report.json', {
    'at':datetime.now().isoformat(),
    'poll_interval_seconds':45,
    'criterion':'客户端上报当前版本2.9.2且存在上报时间；目标版本不作为完成凭据',
    'count':len(completed),
    'completed_sites':[{'site':s['site'],'subsite':s['subsite'],'base':s['base'],
        'url':f'https://i0x9p41p9t7.feishu.cn/base/{s["base"]}?table={s["record_table"]}'} for s in completed],
    'pending_sites':[{'site':s['site'],'subsite':s['subsite'],'base':s['base']} for s in states if not s.get('complete')],
    'goal_status':'active',
    'records_deleted':False,
    'release_controls_modified':False,
})
