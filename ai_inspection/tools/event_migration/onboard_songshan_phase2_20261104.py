"""嵩山溪谷二期: repeat the user's approved V1.3 setup and role scope.

The user explicitly approved leaving the vacant environment supervisor empty.
The actual subsite and smart-systems owner come from this site's live records.
"""
import json
import sys
import uuid

import create_phase2_business_20261029 as C
import onboard_yidun_a16_20261104 as A

M, F = C.M, C.F
OUT = M.HERE / 'songshan_phase2_20261104'
SITE, SUB = '嵩山溪谷二期', '1号地块二期'
OWNER = 'ou_0b2a756709987f464189a98f04bc7d74'
INFO = {'ou_0b2a756709987f464189a98f04bc7d74': '郭育豪',
        'ou_2dce845bb19349bf0378f93b4e178886': '王文坤',
        'ou_ad31e8ee2bb733714f5cfcb0ede9c8db': '林巧丹'}


def save(name, value):
    M.save(OUT / (name + '.json'), value)


def prepare():
    d = json.loads((OUT / 'discovery.json').read_text())
    model = next(r for r in d['model'] if M.key(r) == (SITE, SUB))
    roster = next(r for r in d['roster'] if F.txt(r['fields']['标准地块']) == SITE)
    current = next(r for r in M.rows(M.MAIN, M.MODELS, M.MODEL_FIELDS + ['API KEY']) if r['record_id'] == model['record_id'])
    assert M.key(current) == (SITE, SUB) and F.txt(current['fields']['状态']) == '有效'
    assert not F.txt(current['fields'].get('业务表token')) or (OUT / 'binding_verified.json').exists()
    print('MODEL_API_KEY_PRESENT', bool(F.txt(current['fields'].get('API KEY'))), flush=True)
    assert F.txt(current['fields'].get('API KEY')), 'Existing model credential missing'
    del current
    required = ['地块环境主管姓名 (人员 )', '地块秩序主管', '项目环境负责人姓名 (人员 )',
                '项目秩序负责人姓名 (人员 )', '地块主任姓名 (人员 )', '项目总姓名 (人员 )']
    missing = [n for n in required if not roster['fields'].get(n)]
    assert missing == ['地块环境主管姓名 (人员 )'], missing
    C.ROSTER[roster['record_id']] = roster['fields']
    source = json.loads((OUT / 'template_records_before_copy.json').read_text())
    assert all(not source[n] for n in C.TABLE_NAMES if n not in ['巡检记录', '责任人'])
    save('source_records', source)
    C.HEADS = {F.txt(r['fields']['场景分类']): r['fields']['职能责任人'] for r in source['责任人']}
    entry = {'site': SITE, 'subsite': SUB, 'schedule_site': SITE,
             'model_record_id': model['record_id'], 'roster_record_id': roster['record_id'],
             'checkpoint_key': 'songshan_phase2_20261104_' + model['record_id'],
             'roster_missing': missing, 'existing_base': '',
             'name': '摄像头智能巡检方案_' + SITE + '-V1.3',
             'retain_all_copied_data': True,
             'preserve_inspection_record_ids': [r['record_id'] for r in source['巡检记录']]}
    save('entry', entry)
    result = C.prepare(entry)
    save('prepared', result)
    print('BASE_PREPARED', result['url'], flush=True)


def group(invite=False):
    d = json.loads((OUT / 'discovery.json').read_text())
    roster = next(r['fields'] for r in d['roster'] if F.txt(r['fields']['标准地块']) == SITE)
    model = next(r['fields'] for r in d['model'] if M.key(r) == (SITE, SUB))
    members = dict(INFO)
    for field in ['地块主任姓名 (人员 )', '地块秩序主管', '地块环境主管姓名 (人员 )',
                  '项目环境负责人姓名 (人员 )', '项目秩序负责人姓名 (人员 )']:
        members.update({p['id']: p['name'] for p in roster.get(field, [])})
    members.update({p['id']: p['name'] for p in model['智能化责任人']})
    assert set(members.values()) == {'方瑜', '王德猛', '李一洁', '郭育豪', '王文坤', '林巧丹', '宋江龙'}
    assert len(members) == 7
    save('approved_member_names', members)
    name = SITE + '_AI视频巡检'
    found = M.api('GET', '/im/v1/chats/search', params={'query': name, 'page_size': 100})
    matches = [x for x in found.get('items', []) if x['name'] == name]
    assert len(matches) <= 1
    if (OUT / 'chat_created.json').exists():
        chat = json.loads((OUT / 'chat_created.json').read_text())
    elif matches:
        chat = matches[0]
        save('chat_created', chat)
    else:
        body = {'name': name, 'chat_mode': 'group', 'chat_type': 'private', 'external': False}
        if invite:
            body.update(owner_id=OWNER, user_id_list=sorted(members))
        save('chat_creation_plan', body)
        chat = M.api('POST', '/im/v1/chats', body,
                     {'user_id_type': 'open_id', 'uuid': str(uuid.uuid5(uuid.NAMESPACE_URL, 'inspection/' + SITE + '/20261104'))})
        save('chat_created', chat)
    gid = chat['chat_id']
    current = M.api('GET', f'/im/v1/chats/{gid}', params={'user_id_type': 'open_id'})
    assert current['name'] == name and not current['external']
    if not invite:
        save('chat_verified', {'chat_id': gid, 'chat': current, 'membership_pending_approval': True})
        print('EMPTY_GROUP_CREATED', name, flush=True)
        return
    users = M.api('GET', f'/im/v1/chats/{gid}/members', params={'member_id_type': 'open_id', 'page_size': 100})
    existing = {p['member_id'] for p in users['items']}
    pending = sorted(set(members) - existing)
    if pending:
        result = M.api('POST', f'/im/v1/chats/{gid}/members', {'id_list': pending}, {'member_id_type': 'open_id'})
        save('member_invitation_result', result)
    if current.get('owner_id') != OWNER:
        M.api('PUT', f'/im/v1/chats/{gid}', {'owner_id': OWNER}, {'user_id_type': 'open_id'})
    users = M.api('GET', f'/im/v1/chats/{gid}/members', params={'member_id_type': 'open_id', 'page_size': 100})
    current = M.api('GET', f'/im/v1/chats/{gid}', params={'user_id_type': 'open_id'})
    assert current['owner_id'] == OWNER
    assert not users.get('has_more')
    assert {p['member_id'] for p in users['items']} == set(members)
    save('chat_verified', {'chat_id': gid, 'chat': current, 'members': users})
    print('GROUP_AND_OWNER_VERIFIED', name, 'seven_human_members', flush=True)


def activate(complete_feedback=False):
    A.OUT, A.SITE = OUT, SITE
    A.activate(complete_feedback=complete_feedback, expected_missing=[['环境类', '责任人']])
    prepared = json.loads((OUT / 'prepared.json').read_text())
    current = next(r for r in M.rows(M.MAIN, M.MODELS, M.MODEL_FIELDS + ['API KEY', '厂商', '接口地址', '模型版本', '智能化责任人']) if r['record_id'] == prepared['model_record_id'])
    assert M.key(current) == (SITE, SUB)
    safe = {k: (bool(F.txt(v)) if k == 'API KEY' else v) for k, v in current['fields'].items()}
    save('model_verified', {'record_id': current['record_id'], 'fields': safe})
    print('SONGSHAN_PHASE2_' + ('COMPLETE' if complete_feedback else 'BOUND_AND_ENABLED'), prepared['url'], flush=True)


if __name__ == '__main__':
    raise SystemExit('历史嵩山溪谷二期接入脚本已停用：不得重新开启飞书反馈入口，请使用当前接入流程。')
    {'prepare': prepare, 'group': group, 'group-approved': lambda: group(invite=True),
     'activate': activate, 'finalize-approved': lambda: activate(complete_feedback=True)}[sys.argv[1]]()
