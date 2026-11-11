"""Receive approved keys through hidden terminal input and bind only API KEY.

The UI creates the provider keys. This script never creates provider credentials,
logs a secret, puts it in command arguments, or writes plaintext secrets to disk.
"""
import getpass
import argparse
import hashlib
import json
import os
import re

import create_phase2_business_20261029 as C

M = C.M
OUT = C.OUT / 'zhipu_keys'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--fifo')
    args = parser.parse_args()
    plan = json.loads((OUT / 'creation_plan_safe.json').read_text())
    bindings = {x['record_id']: x for x in json.loads((C.OUT / 'model_binding/verified.json').read_text())['bindings']}
    schema = M.fields(M.MAIN, M.MODELS)
    assert schema['API KEY']['type'] == 1
    names = [n for n, f in schema.items() if f['type'] in [1, 2, 3, 4, 5, 7, 11, 23]]
    progress_file = OUT / 'writeback_progress_safe.json'
    progress = json.loads(progress_file.read_text()) if progress_file.exists() else {}
    stream = os.fdopen(os.open(args.fifo, os.O_RDWR), 'r') if args.fifo else None

    def read(item):
        data = M.api('POST', f'/bitable/v1/apps/{M.MAIN}/tables/{M.MODELS}/records/search', {
            'field_names': names, 'filter': {'conjunction': 'and', 'conditions': [
                {'field_name': '标准地块', 'operator': 'is', 'value': [item['site']]},
                {'field_name': '子地块', 'operator': 'is', 'value': [item['subsite']]},
                {'field_name': '状态', 'operator': 'is', 'value': ['有效']},
            ]}}, {'page_size': 100})
        assert not data.get('has_more') and len(data['items']) == 1
        row = data['items'][0]
        assert row['record_id'] == item['record_id']
        binding = bindings[item['record_id']]
        assert C.F.txt(row['fields'].get('业务表token')) == binding['base']
        assert C.F.txt(row['fields'].get('业务表id')) == binding['record_table']
        return row['fields']

    def stable(fields):
        result = {}
        for name in names:
            if name == 'API KEY':
                continue
            value = fields.get(name)
            if schema[name]['type'] in [1, 3]:
                value = C.F.txt(value)
            elif schema[name]['type'] in [11, 23]:
                value = sorted(x['id'] for x in (value or []) if isinstance(x, dict) and x.get('id'))
            result[name] = value
        return result

    for index, item in enumerate(plan, 1):
        fields = read(item)
        current = C.F.txt(fields.get('API KEY'))
        digest = hashlib.sha256(current.encode()).hexdigest() if current else None
        if item['record_id'] in progress:
            prior = progress[item['record_id']]
            if current:
                assert digest == prior['sha256'], 'Previously written key differs'
                other_hash = hashlib.sha256(json.dumps(stable(fields), ensure_ascii=False, sort_keys=True).encode()).hexdigest()
                assert other_hash == prior['other_fields_sha256']
                prior['readback_verified'] = True
                C.save(progress_file, progress)
                print(f'已核验并跳过：{item["key_name"]}', flush=True)
                continue
            assert not prior.get('readback_verified'), 'Previously verified key was cleared'
        assert not current, f'{item["key_name"]} 已有密钥，停止以避免覆盖'
        baseline = stable(fields)
        print(f'等待 {index}/{len(plan)}：{item["key_name"]}', flush=True)
        if stream:
            packet = json.loads(stream.readline())
            assert packet['record_id'] == item['record_id'] and packet['key_name'] == item['key_name'], '地块对应不一致；没有写入'
            secret = packet.pop('key')
        else:
            secret = getpass.getpass('粘贴此地块密钥（不回显），按回车：')
        secret = secret.replace('\x1b[200~', '').replace('\x1b[201~', '').strip()
        assert re.fullmatch(r'(?:[0-9a-fA-F]{24,64}\.[A-Za-z0-9_-]{8,256}|sk-[A-Za-z0-9_-]{20,256})', secret), '密钥格式未通过检查；没有写入'
        digest = hashlib.sha256(secret.encode()).hexdigest()
        assert digest not in {p['sha256'] for p in progress.values()}, '与其他地块密钥重复；没有写入'
        latest = read(item)
        assert not C.F.txt(latest.get('API KEY')) and stable(latest) == baseline, '配置已变化，停止以避免覆盖'
        progress[item['record_id']] = {'key_name': item['key_name'], 'site': item['site'], 'subsite': item['subsite'],
            'sha256': digest, 'readback_verified': False, 'other_fields_preserved': True,
            'other_fields_sha256': hashlib.sha256(json.dumps(baseline, ensure_ascii=False, sort_keys=True).encode()).hexdigest()}
        C.save(progress_file, progress)
        M.api('PUT', f'/bitable/v1/apps/{M.MAIN}/tables/{M.MODELS}/records/{item["record_id"]}', {'fields': {'API KEY': secret}})
        after = read(item)
        assert C.F.txt(after.get('API KEY')) == secret and stable(after) == baseline
        progress[item['record_id']]['readback_verified'] = True
        C.save(progress_file, progress)
        secret = current = None
        print(f'已写入并核验：{item["key_name"]}', flush=True)
    C.save(OUT / 'completed_safe.json', {'count': len(progress), 'fields_updated': ['API KEY'],
        'plaintext_secrets_saved': False, 'other_model_parameters_preserved': True})
    print(f'全部完成：{len(progress)} 条', flush=True)


if __name__ == '__main__':
    main()
