"""Offline SQL regression harness. MySQL-specific syntax is adapted for SQLite.

These exercise real query predicates and joins; deployment still needs MySQL
migration validation. No environment config, network or production data is read.
"""
from __future__ import annotations
import datetime as dt
import re
import sqlite3
import sys
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

sqlite3.register_converter('DATETIME', lambda b: dt.datetime.fromisoformat(b.decode()))
sqlite3.register_adapter(dt.datetime, lambda d: d.isoformat(' '))

class Cursor:
    def __init__(self, connection):
        self.cursor = connection.raw.cursor()
    def __enter__(self): return self
    def __exit__(self, *args): self.cursor.close()
    def execute(self, sql, args=()):
        sql = sql.replace('%s', '?').replace('INSERT IGNORE', 'INSERT OR IGNORE')
        sql = re.sub(r'DATE_SUB\(NOW\(\), INTERVAL (\d+) DAY\)', r"datetime('now', '-\1 days')", sql)
        sql = sql.replace('CURDATE()', "date('now')")
        sql = sql.replace('LAST_INSERT_ID()', 'last_insert_rowid()')
        if 'ON DUPLICATE KEY UPDATE' in sql:
            sql = sql.replace('ON DUPLICATE KEY UPDATE', 'ON CONFLICT DO UPDATE SET')
            sql = re.sub(r'VALUES\(`?(\w+)`?\)', r'excluded.\1', sql)
        self.cursor.execute(sql, args or ())
        return max(0, self.cursor.rowcount)
    def executemany(self, sql, rows):
        return sum(self.execute(sql, row) for row in rows)
    def fetchall(self): return [dict(row) for row in self.cursor.fetchall()]

class Connection:
    def __init__(self):
        self.raw = sqlite3.connect(':memory:', isolation_level=None, check_same_thread=False,
                                   detect_types=sqlite3.PARSE_DECLTYPES)
        self.raw.row_factory = sqlite3.Row
        self.raw.create_function('DATEDIFF', 2, lambda a,b: (dt.date.fromisoformat(a) - dt.date.fromisoformat(b)).days if a and b else None)
    def cursor(self): return Cursor(self)
    def begin(self): self.raw.execute('BEGIN')
    def commit(self): self.raw.commit()
    def rollback(self): self.raw.rollback()

@pytest.fixture
def conn():
    c = Connection()
    sql = (ROOT / 'migrations/001_init.sql').read_text()
    for name, body in re.findall(r'CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\) ENGINE', sql, re.S):
        columns = []
        for line in body.splitlines():
            m = re.match(r'\s*(\w+)\s+(\w+)', line)
            if not m or m[1] in ('PRIMARY','UNIQUE','KEY'): continue
            field, kind = m.groups()
            if field == 'id': columns.append('id INTEGER PRIMARY KEY AUTOINCREMENT'); continue
            kind = 'DATETIME' if kind == 'DATETIME' else 'INTEGER' if kind in ('INT','BIGINT','TINYINT') else 'TEXT'
            default = " DEFAULT 0" if field in ('is_deleted','all_sites','consecutive_err','point_count') else ' DEFAULT 1' if field == 'is_active' else ''
            columns.append(f'{field} {kind}{default}')
        c.raw.execute(f'CREATE TABLE {name} ({",".join(columns)})')
    extras = {
        'dash_source': ['last_checked_at DATETIME','last_full_sync_at DATETIME'],
        'dash_site': ['lng REAL','lat REAL','district TEXT','geo_source TEXT','cur_version TEXT','reported_at DATETIME'],
        'dash_point': ['err_log TEXT','err_at DATETIME'],
        'dash_order_record': ['rec_source_id INTEGER'],
        'dash_order': ['has_order_feedback INTEGER','has_ai_feedback INTEGER'],
        'dash_record': ['source_alarm_minutes REAL'],
        'dash_user': ['open_id TEXT','source TEXT'],
        'dash_site_owner': [f'{x}_ids TEXT' for x in ('owner','reviewer','manager','director','proj_head','func_head')],
    }
    for table, columns in extras.items():
        for column in columns: c.raw.execute(f'ALTER TABLE {table} ADD COLUMN {column}')
    c.raw.executescript('''
        CREATE UNIQUE INDEX record_key ON dash_record(source_id, record_id);
        CREATE UNIQUE INDEX order_key ON dash_order(source_id, record_id);
        CREATE UNIQUE INDEX link_key ON dash_order_record(source_id, order_rec_id, insp_rec_id);
        CREATE UNIQUE INDEX point_key ON dash_point(record_id);
        CREATE UNIQUE INDEX owner_key ON dash_site_owner(source_id, scene);
        CREATE UNIQUE INDEX site_key ON dash_site(std_site, sub_site);
        CREATE UNIQUE INDEX source_key ON dash_source(app_token, table_id);
        CREATE UNIQUE INDEX source_site_key ON dash_source_site(source_id, site_id);
        CREATE TABLE dash_grant (id INTEGER PRIMARY KEY, user_id INTEGER, site_id INTEGER,
            scene TEXT, origin TEXT, role_label TEXT);
        CREATE UNIQUE INDEX grant_key ON dash_grant(user_id,site_id,scene,origin);
        CREATE TABLE dash_whitelist (id INTEGER PRIMARY KEY, open_id TEXT, site_id INTEGER,
            scene TEXT, role_label TEXT, is_active INTEGER);
        CREATE TABLE dash_admin_group_member (chat_id TEXT, open_id TEXT, name TEXT,
            synced_at DATETIME, PRIMARY KEY(chat_id,open_id));
    ''')
    yield c
    c.raw.close()

@pytest.fixture
def seed(conn):
    from app import db
    def insert(table, **row):
        cols = ','.join(row)
        db.execute(conn, f'INSERT INTO {table} ({cols}) VALUES ({",".join(["%s"]*len(row))})', list(row.values()))
        return conn.raw.execute('SELECT last_insert_rowid()').fetchone()[0]
    return insert

@pytest.fixture
def dataset(conn, seed):
    from app.api.auth import CurrentUser
    now = dt.datetime.now().replace(microsecond=0)
    for sid, project in [(1,'A'), (2,'B')]:
        seed('dash_site', id=sid, project=project, std_site=project, sub_site='同名地块',
             reported_at=now, lng=102.7+sid/10, lat=25)
        for offset, kind in [(0,'record'),(10,'order')]:
            source = sid + offset
            seed('dash_source', id=source, app_token=f'base{sid}', table_id=str(source), table_kind=kind,
                 last_revision=10, watermark=now, last_sync_at=now, last_checked_at=now, last_full_sync_at=now)
            seed('dash_source_site', source_id=source, site_id=sid, is_primary=1)
        for scene, suffix in [('环境类','env'),('秩序类','security')]:
            seed('dash_point', record_id=f'p{sid}{suffix}', point_code=f'P{sid}{suffix}', site_id=sid,
                 point_name=suffix, scene=scene, is_active=1)
            seed('dash_record', source_id=sid, record_id=f'r{sid}{suffix}', site_id=sid,
                 point_code=f'P{sid}{suffix}', std_scene=scene, std_status='auto_cleared',
                 std_review='escalated', escalation_lv=4, src_created_at=now,
                 photo_tokens='["test-token"]')
    seed('dash_grant', user_id=1, site_id=1, scene='环境类', origin='owner')
    seed('dash_grant', user_id=2, site_id=None, scene=None, origin='manual')
    return (CurrentUser(1,'limited','viewer',False,[1],grant_count=1),
            CurrentUser(2,'admin','admin',True,[],grant_count=1))
