"""Create only the requested phase-two business bases; keep all flows off.

No model credentials, deployment controls, form sharing or existing bases change.
Each copy and workflow creation is checkpointed for safe resumption.
"""
import copy
import json
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import requests

import feishu as F
import monitor_cutover_v292 as M

_base_api = M.api


def retry_api(method, path, body=None, params=None):
    for attempt in range(6):
        try:
            return _base_api(method, path, body, params)
        except requests.RequestException:
            if attempt == 5:
                raise
        except RuntimeError as exc:
            if attempt == 5 or not any(str(code) in str(exc) for code in F.RETRYABLE | {800004135}):
                raise
        time.sleep(2 + attempt * 2)


M.api = retry_api

OUT = Path(__file__).resolve().parent / 'phase2_business_create_20261029'
TEMPLATE = 'Bxdgbi0RTau5mBsb09qcaufcncE'
FOLDER = 'ZQjCf2HI8lOROddiswQcrKF1nQb'
TABLE_NAMES = ['巡检记录', '工单', '工单反馈表', 'AI误判反馈表', '周常汇总', '责任人']
SOURCE_TABLES = dict(zip(TABLE_NAMES, ['tblFSL6TvXDoiKPb', 'tblcmFpl4AMDjh8w',
    'tblld5v7IJawttN0', 'tblF4uHHTtaOskUk', 'tblDAWkMDhXKfS0a', 'tblKRLCuDxf8yNv7']))
CREATE_LOCK = threading.Lock()
COPY_LOCK = threading.Lock()
NEXT_CREATE = 0.0
SOURCE_FIELDS = {n: json.loads((OUT / ('template_fields_' + n + '.json')).read_text()) for n in TABLE_NAMES}
SOURCE_FLOWS = {t: json.loads((OUT / ('source_workflow_' + t + '.json')).read_text()) for t in M.TITLES}
ROSTER = {r['record_id']: r['fields'] for r in json.loads((OUT / 'roster_safe.json').read_text())}
HEADS = {F.txt(r['fields']['场景分类']): r['fields']['职能责任人'] for r in
         json.loads((OUT / 'template_function_heads.json').read_text())}


def save(path, value):
    M.save(path, value)


def rows(base, table):
    return M.rows(base, table, list(M.fields(base, table)))


def _copy_one(entry):
    """Never repeat a copy whose response is already checkpointed or discoverable."""
    path = OUT / entry.get('checkpoint_key', entry['model_record_id']) / 'copy.json'
    if path.exists():
        return json.loads(path.read_text())['app']['app_token']
    full = json.loads((OUT / 'full_copy_jinshang.json').read_text())
    if full['app']['name'] == entry['name']:
        result = full
    else:
        inventory = F.api('GET', '/drive/v1/files', params={'folder_token': FOLDER, 'page_size': 200})
        assert not inventory.get('has_more')
        matches = [x for x in inventory['files'] if x['name'] == entry['name'] and x['type'] == 'bitable']
        assert len(matches) <= 1, ('Duplicate file name', entry['name'])
        if matches:
            result = {'app': {'app_token': matches[0]['token'], 'name': entry['name'], 'folder_token': FOLDER}}
        else:
            result = F.api('POST', f'/bitable/v1/apps/{TEMPLATE}/copy', json={
                'name': entry['name'], 'folder_token': FOLDER,
                'without_content': False, 'time_zone': 'Asia/Shanghai'})
    save(path, result)
    print('COPIED ' + json.dumps({'name': entry['name'], 'base': result['app']['app_token']}, ensure_ascii=False), flush=True)
    return result['app']['app_token']


def copy_one(entry):
    with COPY_LOCK:
        for attempt in range(5):
            try:
                base = _copy_one(entry)
                F.tables(base)  # Full copy is asynchronous; serialize source-template copies.
                return base
            except F.FeishuError as exc:
                if exc.code != 1254291 or attempt == 4:
                    raise
                time.sleep(3 + attempt * 2)


def workflow_body(title, fields, tables, forms):
    mapping = {SOURCE_TABLES[n]: tables[n] for n in TABLE_NAMES}
    for n in TABLE_NAMES:
        for name, source in SOURCE_FIELDS[n].items():
            dest = fields[n][name]
            assert source['type'] == dest['type'], (n, name, source['type'], dest['type'])
            mapping[source['field_id']] = dest['field_id']
            dest_options = {o['name']: o for o in (dest.get('property') or {}).get('options', [])}
            for option in (source.get('property') or {}).get('options', []):
                mapping[option['id']] = dest_options[option['name']]['id']

    def transform(v):
        if isinstance(v, list):
            return [transform(x) for x in v]
        if isinstance(v, dict):
            return {k: transform(x) for k, x in v.items() if k != 'extra_info'}
        if isinstance(v, str):
            for source, target in mapping.items():
                v = v.replace(source, target)
        return v

    steps = transform(copy.deepcopy(SOURCE_FLOWS[title]['steps']))
    for step in steps:
        if step['type'] != 'LarkMessageAction':
            continue
        for button in step['data'].get('btn_list', []):
            name = {'工单处理反馈': '工单反馈表', 'AI误判反馈': 'AI误判反馈表'}[button['text']]
            first = button['link'][0]
            assert first['value_type'] == 'text' and '?' in first['value']
            params = first['value'].split('?', 1)[1]
            if not params.startswith('prefill_'):
                assert '&prefill_' in params, params
                params = 'prefill_' + params.split('&prefill_', 1)[1]
            # These forms deliberately stay unshared. Use each copy's internal form view.
            first['value'] = forms[name]['internal_url'] + '&' + params
    text = json.dumps(steps, ensure_ascii=False)
    assert TEMPLATE not in text
    assert not any(s.get('data', {}).get('table_name') == '工单' for s in steps)
    known = {f['field_id'] for fs in fields.values() for f in fs.values()}
    for fid in re.findall(r'\$\.[^." ]+\.(fld[a-zA-Z0-9]+)', text):
        assert fid in known, (title, fid)
    return {'title': 'V1.3_' + title, 'status': 'disabled', 'steps': steps}


def prepare(entry):
    global NEXT_CREATE
    folder = OUT / entry.get('checkpoint_key', entry['model_record_id'])
    if (folder / 'verified.json').exists():
        return json.loads((folder / 'verified.json').read_text())
    base = copy_one(entry)
    tables = F.tables(base)
    assert set(tables) == set(TABLE_NAMES)
    fields = {n: M.fields(base, tables[n]) for n in TABLE_NAMES}
    save(folder / 'fields.json', fields)
    dashboards = F.api('GET', f'/bitable/v1/apps/{base}/dashboards', params={'page_size': 100})
    assert {x['name'] for x in dashboards.get('dashboards', [])} == {'摄像头智能巡检看板', '智能巡检数据分析看板'}, 'Missing dashboards'
    save(folder / 'dashboards.json', dashboards)
    for n, fs in fields.items():
        assert set(fs) == set(SOURCE_FIELDS[n]), (n, 'schema differs')
        for f in fs.values():
            prop = json.dumps(f.get('property'), ensure_ascii=False)
            assert not any(t in prop for t in SOURCE_TABLES.values()), (n, f['field_name'], 'source table reference')

    forms = {}
    for n in ['工单反馈表', 'AI误判反馈表']:
        views = M.api('GET', f'/bitable/v1/apps/{base}/tables/{tables[n]}/views', params={'page_size': 100})['items']
        view = next(v for v in views if v['view_type'] == 'form')
        form = M.api('GET', f'/bitable/v1/apps/{base}/tables/{tables[n]}/forms/{view["view_id"]}')['form']
        if form['shared']:
            M.api('PATCH', f'/bitable/v1/apps/{base}/tables/{tables[n]}/forms/{view["view_id"]}', {'shared': False})
            form = M.api('GET', f'/bitable/v1/apps/{base}/tables/{tables[n]}/forms/{view["view_id"]}')['form']
        assert not form['shared'], 'Do not expand form sharing'
        forms[n] = {'view': view, 'form': form,
            'internal_url': f'https://i0x9p41p9t7.feishu.cn/base/{base}?table={tables[n]}&view={view["view_id"]}'}
    save(folder / 'forms.json', forms)

    existing = {w['title']: w for w in M.native(base)}
    assert set(existing) <= {'V1.3_' + x for x in M.TITLES} | set(M.TITLES) | {'停用-旧方案_新增工单提醒', '[停用-旧方案] 工作流'}
    assert all(w['status'] == 'disabled' for w in existing.values())
    flows = []
    for title in M.TITLES:
        body = workflow_body(title, fields, tables, forms)
        save(folder / ('workflow_request_' + title + '.json'), body)
        if body['title'] in existing:
            wid = existing[body['title']]['workflow_id']
        elif title in existing:
            wid = existing[title]['workflow_id']
            result = M.api('PUT', f'/base/v3/bases/{base}/workflows/{wid}', body)
            save(folder / ('workflow_updated_' + title + '.json'), result)
        else:
            with CREATE_LOCK:
                delay = max(0, NEXT_CREATE - time.monotonic())
                if delay:
                    time.sleep(delay)
                NEXT_CREATE = time.monotonic() + 1.6
                result = M.api('POST', f'/base/v3/bases/{base}/workflows', dict(body,
                    client_token=str(uuid.uuid5(uuid.NAMESPACE_URL, base + '/phase2-v13-20261029/' + title))))
            wid = result['workflow_id']
            save(folder / ('workflow_created_' + title + '.json'), result)
        got = M.api('GET', f'/base/v3/bases/{base}/workflows/{wid}')
        assert got['status'] == 'disabled' and got['title'] == body['title']
        assert len(got['steps']) == len(body['steps'])
        assert TEMPLATE not in json.dumps(got['steps'], ensure_ascii=False)
        save(folder / ('workflow_verified_' + title + '.json'), got)
        flows.append({'workflow_id': wid, 'title': body['title'], 'status': got['status']})

    # Full copy preserves dashboards, but also contains only two template event rows.
    # Remove copied examples in this new, disabled and unmapped base only.
    clean_path = folder / 'copied_examples_cleaned.json'
    if not clean_path.exists() and not entry.get('retain_all_copied_data'):
        copied = {}
        for n in TABLE_NAMES:
            if n == '责任人':
                continue
            records = M.rows(base, tables[n], list(fields[n]))
            if n == '巡检记录' and entry.get('preserve_inspection_record_ids'):
                keep = set(entry['preserve_inspection_record_ids'])
                examples = set(entry['copied_example_record_ids'])
                assert keep.isdisjoint(examples)
                assert {r['record_id'] for r in records} == keep | examples, 'Unexpected rows; refuse cleanup'
                records = [r for r in records if r['record_id'] in examples]
            assert len(records) <= (2 if n == '巡检记录' else 0), (n, 'Unexpected data; refuse cleanup')
            copied[n] = records
        save(folder / 'copied_examples_before_cleanup.json', copied)
        for n, records in copied.items():
            if records:
                result = M.api('POST', f'/bitable/v1/apps/{base}/tables/{tables[n]}/records/batch_delete',
                    {'records': [r['record_id'] for r in records]})
                save(folder / ('copied_examples_deleted_' + n + '.json'), result)
        save(clean_path, {'removed': sum(map(len, copied.values())), 'source_template_unchanged': True})
    if entry.get('retain_all_copied_data'):
        save(folder / 'copied_data_retained.json', {'removed': 0, 'all_copied_records_retained': True})

    duty = M.rows(base, tables['责任人'], list(fields['责任人']))
    roster = ROSTER.get(entry['roster_record_id'], {})
    plans = []
    for scene, functional in HEADS.items():
        env = scene == '环境类'
        source = {'责任人': '地块环境主管姓名 (人员 )' if env else '地块秩序主管',
            '专业经理': '项目环境负责人姓名 (人员 )' if env else '项目秩序负责人姓名 (人员 )',
            '地块主任': '地块主任姓名 (人员 )', '项目总': '项目总姓名 (人员 )'}
        cells = {'场景分类': scene, '职能责任人': [{'id': p['id']} for p in functional],
            '审核人': [], '推送群组': []}
        for name, key in source.items():
            p = roster.get(key, [])
            cells[name] = [{'id': x['id']} for x in p]
        plans.append(cells)
    save(folder / 'duty_plan.json', plans)
    if not duty:
        result = M.api('POST', f'/bitable/v1/apps/{base}/tables/{tables["责任人"]}/records/batch_create',
            {'records': [{'fields': x} for x in plans]})
        save(folder / 'duty_created.json', result)
    else:
        assert len(duty) == 4
        changes = []
        for expected in plans:
            matches = [r for r in duty if F.txt(r['fields']['场景分类']) == expected['场景分类']]
            assert len(matches) == 1
            changes.append({'record_id': matches[0]['record_id'], 'fields': expected})
        result = M.api('POST', f'/bitable/v1/apps/{base}/tables/{tables["责任人"]}/records/batch_update',
            {'records': changes})
        save(folder / 'duty_updated.json', result)
    duty = M.rows(base, tables['责任人'], list(fields['责任人']))
    assert len(duty) == 4
    for expected in plans:
        row = next(r['fields'] for r in duty if F.txt(r['fields']['场景分类']) == expected['场景分类'])
        assert not row.get('推送群组'), 'No destination group configured in this preparation task'
        for name, cell in expected.items():
            if name == '场景分类':
                continue
            assert sorted(x['id'] for x in row.get(name, [])) == sorted(x['id'] for x in cell), name

    counts = {}
    for n in TABLE_NAMES:
        d = M.api('POST', f'/bitable/v1/apps/{base}/tables/{tables[n]}/records/search',
            {'field_names': []}, {'page_size': 1})
        counts[n] = d['total']
        expected_count = 4 if n == '责任人' else len(entry.get('preserve_inspection_record_ids', [])) if n == '巡检记录' else 0
        assert d['total'] == expected_count, (n, d['total'])
    final = M.native(base)
    assert len([w for w in final if w['title'].startswith('V1.3_')]) == 6 and all(w['status'] == 'disabled' for w in final)
    assert all(w['status'] == 'Disable' for w in M.legacy(base))
    meta = M.api('GET', f'/bitable/v1/apps/{base}')['app']
    assert meta['name'] == entry['name']
    result = dict(entry, base=base, tables=tables, workflows=flows, counts=counts,
        url=f'https://i0x9p41p9t7.feishu.cn/base/{base}?table={tables["巡检记录"]}',
        dashboards=dashboards['dashboards'], status='created_and_prepared', model_configuration_changed=False,
        notification_enabled=False, forms_shared=False, ui_green_pending=True)
    save(folder / 'verified.json', result)
    if (folder / 'error.json').exists():
        (folder / 'error.json').replace(folder / 'resolved_error.json')
    print('VERIFIED ' + json.dumps({'name': entry['name'], 'base': base, 'flows': 6,
        'roster_missing': entry['roster_missing']}, ensure_ascii=False), flush=True)
    return result


def main():
    entries = json.loads((OUT / 'creation_plan.json').read_text())
    new = [x for x in entries if not x['existing_base']]
    errors, results = [], []
    def run(entry):
        try:
            return prepare(entry)
        except Exception as exc:
            error = {'name': entry['name'], 'error': str(exc)}
            save(OUT / entry.get('checkpoint_key', entry['model_record_id']) / 'error.json', error)
            print('ERROR ' + json.dumps(error, ensure_ascii=False), flush=True)
            return error
    with ThreadPoolExecutor(max_workers=2) as pool:
        for result in pool.map(run, new):
            (errors if 'error' in result else results).append(result)
    inventory = F.api('GET', '/drive/v1/files', params={'folder_token': FOLDER, 'page_size': 200})
    assert not inventory.get('has_more')
    save(OUT / 'folder_after.json', inventory)
    for r in results:
        hits = [f for f in inventory['files'] if f['token'] == r['base']]
        assert len(hits) == 1 and hits[0]['parent_token'] == FOLDER and hits[0]['name'] == r['name']
    summary = {'created': results, 'existing_reused': [x for x in entries if x['existing_base']],
        'errors': errors, 'folder': FOLDER, 'model_configuration_changed': False,
        'notifications_enabled': False, 'forms_shared': False}
    save(OUT / 'summary.json', summary)
    print('SUMMARY ' + json.dumps({'created': len(results), 'reused': len(summary['existing_reused']),
        'errors': len(errors)}, ensure_ascii=False), flush=True)
    return bool(errors)


if __name__ == '__main__':
    raise SystemExit('历史一次性接入脚本已停用：2026-11-15起不再配置飞书反馈入口，请使用当前接入脚本和模板。')
