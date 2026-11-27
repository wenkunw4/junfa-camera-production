"""Checkpointed setup of the explicitly requested 伊顿庄园A16 only.

User approved leaving the environmental professional manager vacant.
"""
import copy
import json
import uuid

import create_phase2_business_20261029 as C

M, F = C.M, C.F
OUT = M.HERE / 'yidun_a16_20261104'
SITE = '伊顿庄园A16'


def save(name, value):
    M.save(OUT / (name + '.json'), value)


def setup():
    discovery = json.loads((OUT / 'discovery.json').read_text())
    model = next(r for r in discovery['model'] if M.key(r) == (SITE, SITE))
    roster = next(r for r in discovery['roster'] if F.txt(r['fields']['标准地块']) == SITE)
    live_model = next(r for r in M.rows(M.MAIN, M.MODELS, M.MODEL_FIELDS + ['API KEY']) if r['record_id'] == model['record_id'])
    assert M.key(live_model) == (SITE, SITE)
    assert F.txt(live_model['fields'].get('状态')) == '有效'
    assert not F.txt(live_model['fields'].get('业务表token')) or (OUT / 'binding_verified.json').exists()
    assert not M.group_ids(live_model['fields'].get('推送群')) or (OUT / 'binding_verified.json').exists()
    # Never print or persist the credential.
    print('MODEL_API_KEY_PRESENT', bool(F.txt(live_model['fields'].get('API KEY'))), flush=True)
    del live_model
    C.ROSTER[roster['record_id']] = roster['fields']
    missing = [n for n in ['地块环境主管姓名 (人员 )', '地块秩序主管',
        '项目环境负责人姓名 (人员 )', '项目秩序负责人姓名 (人员 )',
        '地块主任姓名 (人员 )', '项目总姓名 (人员 )'] if not roster['fields'].get(n)]
    assert missing == ['项目环境负责人姓名 (人员 )'], missing
    # The shared preparer verifies every copied field against these audited
    # V1.3 definitions. Current template rows were separately read this turn.
    source_rows = json.loads((OUT / 'template_records_before_copy.json').read_text())
    assert all(not source_rows[n] for n in C.TABLE_NAMES if n not in ['责任人', '巡检记录'])
    save('source_records', source_rows)
    source_duty = source_rows['责任人']
    C.HEADS = {F.txt(r['fields']['场景分类']): r['fields']['职能责任人'] for r in source_duty}
    assert set(C.HEADS) == {'环境类', '秩序类', '监控室类', '门岗类'}
    entry = {'site': SITE, 'subsite': SITE, 'schedule_site': SITE,
        'model_record_id': model['record_id'], 'roster_record_id': roster['record_id'],
        'checkpoint_key': 'yidun_a16_20261104_' + model['record_id'],
        'roster_missing': missing, 'existing_base': '',
        'name': '摄像头智能巡检方案_' + SITE + '-V1.3',
        'retain_all_copied_data': True,
        'preserve_inspection_record_ids': [r['record_id'] for r in source_rows['巡检记录']]}
    save('entry', entry)
    print('PREPARING_BASE', entry['name'], flush=True)
    prepared = C.prepare(entry)
    save('prepared', prepared)
    print('BASE_PREPARED', prepared['url'], flush=True)


def group():
    discovery = json.loads((OUT / 'discovery.json').read_text())
    roster = next(r for r in discovery['roster'] if F.txt(r['fields']['标准地块']) == SITE)['fields']
    model = next(r for r in discovery['model'] if M.key(r) == (SITE, SITE))['fields']
    owner = discovery['chats'][0]['owner_id']
    members = {owner}
    for n in ['地块环境主管姓名 (人员 )', '地块秩序主管', '项目环境负责人姓名 (人员 )',
              '项目秩序负责人姓名 (人员 )', '地块主任姓名 (人员 )', '项目总姓名 (人员 )']:
        members.update(p['id'] for p in roster.get(n, []))
    for n in ['信息人员', '智能化责任人']:
        members.update(p['id'] for p in model.get(n, []))
    # Functional escalation contacts are already present in the template configuration.
    for people in C.HEADS.values():
        members.update(p['id'] for p in people)
    name = SITE + '_AI视频巡检'
    found = M.api('GET', '/im/v1/chats/search', params={'query': name, 'page_size': 100})
    matches = [x for x in found.get('items', []) if x['name'] == name]
    assert len(matches) <= 1
    if (OUT / 'chat_created.json').exists():
        chat = json.loads((OUT / 'chat_created.json').read_text())
    elif matches:
        chat = matches[0]
    else:
        # Automatic approval rejected derived member invitations. Create only
        # the authorized group; keep the proposed users pending explicit approval.
        body = {'name': name, 'chat_mode': 'group', 'chat_type': 'private', 'external': False}
        save('chat_creation_plan', {'body': body, 'pending_member_ids': sorted(members),
            'missing_role_authorized': '环境类专业经理赵伟'})
        chat = M.api('POST', '/im/v1/chats', body, {'user_id_type': 'open_id',
            'uuid': str(uuid.uuid5(uuid.NAMESPACE_URL, 'inspection/' + SITE + '/20261104'))})
        save('chat_created', chat)
    gid = chat['chat_id']
    actual = M.api('GET', f'/im/v1/chats/{gid}')
    assert actual['name'] == name and not actual['external']
    users = M.api('GET', f'/im/v1/chats/{gid}/members', params={'member_id_type': 'open_id', 'page_size': 100})
    assert not users.get('has_more')
    actual_ids = {p['member_id'] for p in users['items']}
    save('chat_verified', {'chat': actual, 'members': users, 'pending_member_ids': sorted(members - actual_ids)})
    print('GROUP_VERIFIED', name, 'human_members', len(actual_ids), flush=True)


def activate(complete_feedback=False, expected_missing=None):
    prepared = json.loads((OUT / 'prepared.json').read_text())
    base, tables = prepared['base'], prepared['tables']
    gid = json.loads((OUT / 'chat_created.json').read_text())['chat_id']
    assert base != C.TEMPLATE and prepared['site'] == SITE
    # After separate user approval, remove only the nine recorded template
    # copies. Preserve any subsequently created records from the A16 client.
    if complete_feedback and not (OUT / 'copied_template_records_removed.json').exists():
        source = json.loads((OUT / 'source_records.json').read_text())
        copied = {}
        for n in C.TABLE_NAMES:
            if n == '责任人': continue
            records = M.rows(base, tables[n], list(M.fields(base, tables[n])))
            ids = {r['record_id'] for r in source[n]}
            copied[n] = [r for r in records if r['record_id'] in ids]
        assert sum(map(len, copied.values())) == sum(len(v) for n, v in source.items() if n != '责任人')
        save('copied_template_records_backup', copied)
        for n, records in copied.items():
            if records:
                M.api('POST', f'/bitable/v1/apps/{base}/tables/{tables[n]}/records/batch_delete',
                      {'records': [r['record_id'] for r in records]})
            remaining = M.rows(base, tables[n], ['记录编号'] if n == '巡检记录' else [])
            assert not ({r['record_id'] for r in remaining} & {r['record_id'] for r in copied[n]})
        save('copied_template_records_removed', {'removed': sum(map(len, copied.values())), 'source_template_unchanged': True})
    duty_fields = M.fields(base, tables['责任人'])
    assert duty_fields['推送群组']['type'] == 23
    duty = M.rows(base, tables['责任人'], list(duty_fields))
    assert len(duty) == 4
    changes = [{'record_id': r['record_id'], 'fields': {'推送群组': [{'id': gid}]}} for r in duty if M.group_ids(r['fields'].get('推送群组')) != [gid]]
    if changes:
        M.api('POST', f'/bitable/v1/apps/{base}/tables/{tables["责任人"]}/records/batch_update', {'records': changes})
    duty = M.rows(base, tables['责任人'], list(duty_fields))
    missing = []
    for r in duty:
        assert M.group_ids(r['fields'].get('推送群组')) == [gid]
        scene = F.txt(r['fields']['场景分类'])
        for role in ['责任人', '专业经理', '地块主任', '项目总', '职能责任人']:
            if not r['fields'].get(role): missing.append([scene, role])
    assert missing == (expected_missing if expected_missing is not None else [['环境类', '专业经理']]), missing
    save('duty_verified', {'records': duty, 'approved_missing_roles': missing})
    rid = prepared['model_record_id']
    current = next(r for r in M.rows(M.MAIN, M.MODELS, M.MODEL_FIELDS) if r['record_id'] == rid)
    wanted = {'业务表token': base, '业务表id': tables['巡检记录'], '推送群': [{'id': gid}]}
    for n in ['业务表token', '业务表id']:
        assert F.txt(current['fields'].get(n)) in ['', wanted[n]]
    assert M.group_ids(current['fields'].get('推送群')) in [[], [gid]]
    M.api('PUT', f'/bitable/v1/apps/{M.MAIN}/tables/{M.MODELS}/records/{rid}', {'fields': wanted})
    after = next(r for r in M.rows(M.MAIN, M.MODELS, M.MODEL_FIELDS) if r['record_id'] == rid)
    assert F.txt(after['fields']['业务表token']) == base
    assert F.txt(after['fields']['业务表id']) == tables['巡检记录']
    assert M.group_ids(after['fields']['推送群']) == [gid]
    save('binding_verified', after)
    print('MODEL_AND_GROUP_BOUND', flush=True)
    if not complete_feedback:
        # The approval reviewer explicitly allowed binding and activation, but
        # withheld sample cleanup and form sharing. Do neither in this branch.
        native = M.native(base)
        assert all(w['status'] == 'disabled' for w in native if not w['title'].startswith('V1.3_'))
        assert all(w['status'] == 'Disable' for w in M.legacy(base))
        for title in ['AI误判反馈表工作流', 'AI误判反馈_工单反馈表', '报警恢复群通知',
                      '报警恢复升级责任人通知', '报警升级个人及群通知', '首次报警群通知']:
            w = next(w for w in native if w['title'] == 'V1.3_' + title)
            if w['status'] != 'enabled': M.set_native_enabled(base, w['workflow_id'], True)
            print('ENABLED', title, flush=True)
        final = M.native(base)
        assert len([w for w in final if w['title'].startswith('V1.3_') and w['status'] == 'enabled']) == 6
        assert all(w['status'] == 'disabled' for w in final if not w['title'].startswith('V1.3_'))
        save('activation_verified', {'url': prepared['url'], 'base': base, 'chat_id': gid,
            'native': final, 'enabled_v13_flows': 6, 'approved_missing_roles': missing,
            'feedback_sharing_pending_approval': True, 'copied_sample_cleanup_pending_approval': True,
            'ui_verified': False, 'delivery_tested': False})
        print('BINDING_AND_SIX_FLOWS_VERIFIED', prepared['url'], flush=True)
        return
    forms = {}
    for n in ['工单反馈表', 'AI误判反馈表']:
        views = M.api('GET', f'/bitable/v1/apps/{base}/tables/{tables[n]}/views', params={'page_size': 100})['items']
        view = next(v for v in views if v['view_type'] == 'form')
        endpoint = f'/bitable/v1/apps/{base}/tables/{tables[n]}/forms/{view["view_id"]}'
        form = M.api('GET', endpoint)['form']
        if not form['shared']:
            M.api('PATCH', endpoint, {'shared': True, 'shared_limit': 'tenant_editable'})
            form = M.api('GET', endpoint)['form']
        assert form['shared'] and form['shared_url'] and form['shared_limit'] == 'tenant_editable'
        forms[n] = form
    save('forms_enabled', forms)
    checked = 0
    for w in M.native(base):
        if w['title'] not in ['V1.3_首次报警群通知', 'V1.3_报警升级个人及群通知']: continue
        endpoint = f'/base/v3/bases/{base}/workflows/{w["workflow_id"]}'
        live = M.api('GET', endpoint)
        steps = copy.deepcopy(live['steps'])
        for step in steps:
            for button in step.get('data', {}).get('btn_list', []):
                n = {'工单处理反馈': '工单反馈表', 'AI误判反馈': 'AI误判反馈表'}[button['text']]
                first = button['link'][0]
                assert first['value_type'] == 'text' and '?' in first['value']
                first['value'] = forms[n]['shared_url'] + '?' + first['value'].split('?', 1)[1]
                checked += 1
        if steps != live['steps']:
            M.api('PUT', endpoint, {'title': live['title'], 'status': live['status'], 'steps': steps})
        actual = M.api('GET', endpoint)
        assert actual['steps'] == steps
        save('buttons_verified_' + w['workflow_id'], {'before': live, 'after': actual})
    assert checked == 12
    print('FORMS_AND_12_BUTTONS_VERIFIED', flush=True)
    native = M.native(base)
    by = {w['title']: w for w in native}
    order = ['AI误判反馈表工作流', 'AI误判反馈_工单反馈表', '报警恢复群通知',
             '报警恢复升级责任人通知', '报警升级个人及群通知', '首次报警群通知']
    assert all(w['status'] == 'disabled' for w in native if not w['title'].startswith('V1.3_'))
    assert all(w['status'] == 'Disable' for w in M.legacy(base))
    for title in order:
        w = by['V1.3_' + title]
        if w['status'] != 'enabled': M.set_native_enabled(base, w['workflow_id'], True)
        print('ENABLED', title, flush=True)
    final = M.native(base)
    assert len([w for w in final if w['title'].startswith('V1.3_') and w['status'] == 'enabled']) == 6
    assert all(w['status'] == 'disabled' for w in final if not w['title'].startswith('V1.3_'))
    save('activation_verified', {'url': prepared['url'], 'base': base, 'chat_id': gid,
         'native': final, 'enabled_v13_flows': 6, 'shared_forms': 2, 'verified_buttons': checked,
         'approved_missing_roles': missing, 'ui_verified': False, 'delivery_tested': False})
    print('ACTIVATION_VERIFIED', prepared['url'], flush=True)


def invite_approved_members():
    """Use only the user's revised, explicitly authorized role/person list."""
    gid = json.loads((OUT / 'chat_created.json').read_text())['chat_id']
    names = json.loads((OUT / 'approved_member_names.json').read_text())
    assert len(names) == 8
    assert set(names.values()) == {'彭杨怡', '邓越超', '王红梅', '冯志波', '郭育豪', '王文坤', '林巧丹', '盛刚'}
    members = M.api('GET', f'/im/v1/chats/{gid}/members', params={'member_id_type': 'open_id', 'page_size': 100})
    existing = {r['member_id'] for r in members['items']}
    pending = sorted(set(names) - existing)
    if pending:
        result = M.api('POST', f'/im/v1/chats/{gid}/members', {'id_list': pending}, {'member_id_type': 'open_id'})
        save('member_invitation_result', result)
    after = M.api('GET', f'/im/v1/chats/{gid}/members', params={'member_id_type': 'open_id', 'page_size': 100})
    actual = {r['member_id'] for r in after['items']}
    save('members_verified', {'members': after, 'missing': {k: v for k, v in names.items() if k not in actual}})
    assert set(names) <= actual, 'Some approved users could not be invited'
    print('EIGHT_APPROVED_MEMBERS_VERIFIED', flush=True)


if __name__ == '__main__':
    raise SystemExit('历史伊顿A16接入脚本已停用：不得重新开启飞书反馈入口，请使用当前接入流程。')
    import sys
    {'prepare': setup, 'group': group, 'activate': activate,
     'finalize-approved': lambda: activate(complete_feedback=True),
     'invite-approved': invite_approved_members}[sys.argv[1]]()
