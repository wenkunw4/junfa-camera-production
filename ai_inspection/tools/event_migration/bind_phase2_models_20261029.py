"""Bind the prepared business bases by exact standard-site and subsite keys.

Only the two business table identifiers are submitted. Other writable cells are
compared privately and only their digest is saved; secrets never enter output.
"""
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor

import create_phase2_business_20261029 as C

M = C.M
OUT = C.OUT / 'model_binding'


def main():
    targets = json.loads((C.OUT / 'summary.json').read_text())['created']
    schema = M.fields(M.MAIN, M.MODELS)
    assert all(schema[n]['type'] == 1 for n in ['业务表token', '业务表id'])
    rows = M.rows(M.MAIN, M.MODELS, M.MODEL_FIELDS)
    by_key = {}
    for row in rows:
        if C.F.txt(row['fields'].get('状态')) == '有效':
            by_key.setdefault(M.key(row), []).append(row)

    def read_row(rid, site, subsite):
        names = [name for name, field in schema.items() if field['type'] in [1, 2, 3, 4, 5, 7, 11, 23]]
        data = M.api('POST', f'/bitable/v1/apps/{M.MAIN}/tables/{M.MODELS}/records/search', {
            'field_names': names,
            'filter': {'conjunction': 'and', 'conditions': [
                {'field_name': '标准地块', 'operator': 'is', 'value': [site]},
                {'field_name': '子地块', 'operator': 'is', 'value': [subsite]},
                {'field_name': '状态', 'operator': 'is', 'value': ['有效']},
            ]}}, {'page_size': 100})
        matches = data.get('items', [])
        assert not data.get('has_more') and len(matches) == 1 and matches[0]['record_id'] == rid
        return matches[0]

    def stable(fields):
        result = {}
        for name, field in schema.items():
            if name in ['业务表token', '业务表id'] or field['type'] not in [1, 2, 3, 4, 5, 7, 11, 23]:
                continue
            value = fields.get(name)
            if field['type'] in [1, 3]:
                value = C.F.txt(value)
            elif field['type'] in [11, 23]:
                value = sorted(x['id'] for x in (value or []) if isinstance(x, dict) and x.get('id'))
            result[name] = value
        return result

    def inspect(target):
        matches = by_key.get((target['site'], target['subsite']), [])
        assert len(matches) == 1, (target['site'], target['subsite'], 'nonunique')
        rid = matches[0]['record_id']
        if target.get('model_record_id'):
            assert target['model_record_id'] == rid
        row = read_row(rid, target['site'], target['subsite'])
        assert M.key(row) == (target['site'], target['subsite'])
        assert C.F.txt(row['fields'].get('状态')) == '有效'
        tables = C.F.tables(target['base'])
        assert tables['巡检记录'] == target['tables']['巡检记录'], target['name']
        want = {'业务表token': target['base'], '业务表id': tables['巡检记录']}
        fields = row['fields']
        for name, value in want.items():
            assert C.F.txt(fields.get(name)) in ['', value], (target['name'], name, 'Mapping conflict')
        other = stable(fields)
        safe = {'record_id': rid, 'site': target['site'], 'subsite': target['subsite'],
            'before': {name: C.F.txt(fields.get(name)) for name in want}, 'after': want,
            'other_writable_fields_sha256': hashlib.sha256(json.dumps(other, ensure_ascii=False, sort_keys=True).encode()).hexdigest()}
        return {'target': target, 'record_id': rid, 'want': want,
            'change': {name: value for name, value in want.items() if C.F.txt(fields.get(name)) != value},
            'stable': other, 'safe': safe}

    with ThreadPoolExecutor(max_workers=3) as pool:
        checked = list(pool.map(inspect, targets))
    assert len(checked) == 22 and len({x['record_id'] for x in checked}) == 22
    M.save(OUT / 'binding_plan_safe.json', [x['safe'] for x in checked])
    changes = [{'record_id': x['record_id'], 'fields': x['change']} for x in checked if x['change']]
    print('VERIFIED_UNIQUE_TARGETS ' + str(len(checked)), flush=True)
    if changes:
        receipt = M.api('POST', f'/bitable/v1/apps/{M.MAIN}/tables/{M.MODELS}/records/batch_update', {'records': changes})
        M.save(OUT / 'update_receipt_safe.json', {'record_ids': [r['record_id'] for r in receipt.get('records', [])],
            'updated_count': len(changes)})
        print('UPDATED ' + str(len(changes)), flush=True)

    def verify(item):
        row = read_row(item['record_id'], item['target']['site'], item['target']['subsite'])
        assert M.key(row) == (item['target']['site'], item['target']['subsite'])
        for name, value in item['want'].items():
            assert C.F.txt(row['fields'].get(name)) == value, (item['record_id'], name)
        assert stable(row['fields']) == item['stable'], (item['record_id'], 'Other fields differ')
        return {'record_id': item['record_id'], 'site': item['target']['site'], 'subsite': item['target']['subsite'],
            'base': item['want']['业务表token'], 'record_table': item['want']['业务表id'],
            'other_writable_fields_preserved': True}

    with ThreadPoolExecutor(max_workers=3) as pool:
        verified = list(pool.map(verify, checked))
    M.save(OUT / 'verified.json', {'count': len(verified), 'updated_count': len(changes), 'bindings': verified,
        'fields_updated': ['业务表token', '业务表id'], 'other_parameters_preserved': True, 'workflow_states_changed': False})
    print('READBACK_VERIFIED ' + json.dumps({'count': len(verified), 'updated': len(changes),
        'other_parameters_preserved': True}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
