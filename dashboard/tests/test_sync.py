import datetime as dt
from unittest.mock import Mock
import pytest
from app import db
from app.config import Config
from app.mapping import Mapper
from app.sync import records as sync, registry


class Remote:
    def __init__(self, rows=(), revision=11, fail_page=False):
        self.rows, self.revision, self.fail_page = list(rows), revision, fail_page
        self.calls = []
    def search_records(self, *args, **kwargs):
        self.calls.append(kwargs)
        yield from self.rows
        if self.fail_page: raise RuntimeError('page 2 failed')
    def table_revisions(self, token): return {'table': self.revision}


@pytest.fixture
def source(conn,seed):
    seed('dash_source',id=1,app_token='base',table_id='table',table_kind='record',last_revision=10,
         watermark=dt.datetime.now(),last_full_sync_at=dt.datetime.now(),last_sync_at=dt.datetime.now())
    seed('dash_source_site',source_id=1,site_id=1,is_primary=1)
    return db.one(conn,'SELECT * FROM dash_source WHERE id=1')


def run(conn,source,fs,full=True):
    with db.transaction(conn):
        return sync.sync_one_source(conn,fs,Config(),Mapper([]),source,fs.revision,full)


def test_single_old_manual_edit_forces_record_full(conn,source):
    fs=Remote([{'record_id':'old','fields':{'AI 识别结论':'changed'}}])
    out=run(conn,source,fs,full=False)
    assert out['mode']=='full'
    assert len(fs.calls)==1 and 'filter_body' not in fs.calls[0]
    assert db.scalar(conn,"SELECT ai_conclusion FROM dash_record WHERE record_id='old'")=='changed'


def test_full_deletes_absent_and_restores_same_content(conn,source):
    fs=Remote([{'record_id':'old','fields':{}}, {'record_id':'keep','fields':{}}])
    run(conn,source,fs)
    out=run(conn,source,Remote([{'record_id':'keep','fields':{}}]))
    assert out['deleted']==1
    assert db.scalar(conn,"SELECT is_deleted FROM dash_record WHERE record_id='old'")==1
    run(conn,source,fs)
    assert db.scalar(conn,"SELECT is_deleted FROM dash_record WHERE record_id='old'")==0
    run(conn,source,Remote([]))
    assert db.scalar(conn,'SELECT COUNT(*) FROM dash_record WHERE is_deleted=0')==0


def test_partial_remote_pagination_never_deletes(conn,source):
    run(conn,source,Remote([{'record_id':'keep','fields':{}}]))
    with pytest.raises(RuntimeError,match='page 2'):
        run(conn,source,Remote([],fail_page=True))
    assert db.scalar(conn,'SELECT COUNT(*) FROM dash_record WHERE is_deleted=0')==1


def test_order_links_replace_even_when_entity_hash_unchanged(conn,source,seed):
    source.update(table_kind='order')
    seed('dash_source',id=2,app_token='base',table_kind='record')
    db.execute(conn,"UPDATE dash_source SET table_kind='order' WHERE id=1")
    fs=Remote([{'record_id':'O','fields':{'违规记录':['A','B']}}])
    run(conn,source,fs)
    assert db.scalar(conn,'SELECT COUNT(*) FROM dash_order_record')==2
    fs=Remote([{'record_id':'O','fields':{'违规记录':['B']}}])
    out=run(conn,source,fs)
    assert out['changed']==0
    assert db.query(conn,'SELECT insp_rec_id FROM dash_order_record')==[{'insp_rec_id':'B'}]
    run(conn,source,Remote([{'record_id':'O','fields':{}}]))
    assert db.scalar(conn,'SELECT COUNT(*) FROM dash_order_record')==0


def test_write_failure_rolls_back_records_links_and_watermark(conn,source,monkeypatch):
    execute=db.execute
    def fail_watermark(c,sql,args=None):
        if 'SET last_revision=' in sql: raise RuntimeError('watermark write failed')
        return execute(c,sql,args)
    monkeypatch.setattr(db,'execute',fail_watermark)
    monkeypatch.setattr(sync,'_backfill_site_ids',lambda c:None)
    monkeypatch.setattr(sync,'_backfill_finished_at',lambda c:None)
    out=sync.sync_all(conn,Remote([{'record_id':'new','fields':{}}]),Config(),Mapper([]))
    assert out['src_failed']==1
    assert db.scalar(conn,'SELECT COUNT(*) FROM dash_record')==0
    assert db.scalar(conn,'SELECT last_revision FROM dash_source WHERE id=1')==10
    assert db.scalar(conn,'SELECT consecutive_err FROM dash_source WHERE id=1')==1


def test_periodic_full_bypasses_unchanged_revision(conn,source,monkeypatch):
    old=dt.datetime.now()-dt.timedelta(days=2)
    db.execute(conn,'UPDATE dash_source SET last_full_sync_at=%s WHERE id=1',[old])
    monkeypatch.setattr(sync,'_backfill_site_ids',lambda c:None)
    monkeypatch.setattr(sync,'_backfill_finished_at',lambda c:None)
    fs=Remote([{'record_id':'new','fields':{}}],revision=10)
    out=sync.sync_all(conn,fs,Config(),Mapper([]))
    assert out['src_ok']==1 and out['src_skipped']==0
    assert db.scalar(conn,'SELECT last_full_sync_at FROM dash_source WHERE id=1')>old
    second=Remote(revision=10)
    out=sync.sync_all(conn,second,Config(),Mapper([]))
    assert out['src_skipped']==1 and second.calls==[]
    assert db.scalar(conn,'SELECT last_checked_at FROM dash_source WHERE id=1') is not None


def test_watermark_does_not_move_backwards(conn,source):
    out=run(conn,source,Remote([{'record_id':'old','fields':{'创建时间':1577836800000}}]))
    assert out['watermark']==source['watermark']


def test_owner_snapshot_failure_preserves_existing(conn,source,seed):
    db.execute(conn,"UPDATE dash_source SET table_kind='owner' WHERE id=1")
    seed('dash_site_owner',source_id=1,site_id=1,scene='环境类',owner='old')
    with pytest.raises(RuntimeError,match='责任人读取失败'):
        registry.sync_owners(conn,Remote([],fail_page=True),Config())
    assert db.scalar(conn,'SELECT owner FROM dash_site_owner')=='old'
    with db.transaction(conn): registry.sync_owners(conn,Remote([]),Config())
    assert db.scalar(conn,'SELECT COUNT(*) FROM dash_site_owner')==0


def test_whitelist_refresh_preserves_manual_local_grants(conn,seed):
    seed('dash_grant',user_id=1,site_id=1,origin='manual',role_label='人工授权')
    seed('dash_grant',user_id=2,site_id=1,origin='allow',role_label='白名单')
    registry.apply_whitelist(conn)
    assert db.query(conn,'SELECT user_id,origin FROM dash_grant')==[{'user_id':1,'origin':'manual'}]


def test_unknown_values_batch_insert_and_increment(conn):
    conn.raw.execute('CREATE UNIQUE INDEX unknown_key ON dash_unknown_value(field,raw_value)')
    mapper=Mapper([])
    mapper.map('status','unexpected')
    mapper.map('status','unexpected')
    mapper.map('review','another')
    assert mapper.flush_unknowns(conn)==2
    assert not mapper.unknowns
    mapper.map('status','unexpected')
    assert mapper.flush_unknowns(conn)==1
    assert db.scalar(conn,"SELECT hit_count FROM dash_unknown_value WHERE field='status'")==3


@pytest.mark.parametrize('fields,expected', [
    ({'工单反馈': {'type':3,'value':['已整改']},'AI误判反馈进度': {'type':1,'value':[{'text':'未反馈'}]}}, (1,0)),
    ({'AI误判反馈进度': {'type':1,'value':[{'text':'已反馈'}]}}, (0,1)),
    ({'工单反馈': {'type':3,'value':[]},'AI误判反馈进度':'未反馈'}, (0,0)),
    ({'工单反馈':[''], 'AI误判反馈进度':'未知进度'}, (0,None)),
    ({'AI误判反馈':['反馈内容']}, (0,1)),
])
def test_feedback_flags_distinguish_presence_from_unsubmitted_progress(fields,expected):
    flags=sync.feedback_flags(fields)
    assert (flags['has_order_feedback'],flags['has_ai_feedback'])==expected


def test_feedback_lookup_changes_refresh_on_full_sync_even_without_entity_time_change(conn,source):
    source.update(table_kind='order')
    db.execute(conn,"UPDATE dash_source SET table_kind='order' WHERE id=1")
    item={'record_id':'O','fields':{'AI误判反馈进度':{'value':[{'text':'未反馈'}]}}}
    run(conn,source,Remote([item]))
    assert db.scalar(conn,'SELECT has_ai_feedback FROM dash_order')==0
    item['fields']['AI误判反馈进度']={'value':[{'text':'已反馈'}]}
    run(conn,source,Remote([item]))
    assert db.scalar(conn,'SELECT has_ai_feedback FROM dash_order')==1
    item['fields']['AI误判反馈进度']={'value':[{'text':'未反馈'}]}
    run(conn,source,Remote([item]))
    assert db.scalar(conn,'SELECT has_ai_feedback FROM dash_order')==0


@pytest.mark.parametrize('value,expected', [({'type': 2, 'value': [26]}, 26),
    ({'type': 2, 'value': [25.75]}, 25.75), (0, 0), (-3, -3),
    (None, None), ({'type': 2, 'value': []}, None), ('NaN', None),
    ('Infinity', None), ('#ERROR!', None), (True, None)])
def test_source_alarm_duration_sync_preserves_formula_minutes(conn, source, value, expected):
    remote = Remote([{'record_id': 'duration', 'fields': {'报警时长': value}}])
    run(conn, source, remote)
    assert db.scalar(conn, "SELECT source_alarm_minutes FROM dash_record WHERE record_id='duration'") == expected
    updated = Remote([{'record_id': 'duration', 'fields': {'报警时长': {'type': 2, 'value': [37.5]}}}])
    assert run(conn, source, updated)['changed'] == 1
    assert db.scalar(conn, "SELECT source_alarm_minutes FROM dash_record WHERE record_id='duration'") == 37.5
