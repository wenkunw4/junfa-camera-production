"""离线测试底座：把建表脚本和 SQL 翻成 SQLite，飞书和天问用假的。不读环境配置，不连网，不碰生产库。

SQLite 只能验证逻辑；MySQL 5.7 上的建表和语法，上线前还要在真库上跑一遍迁移。
"""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import io
import re
import sqlite3
import sys
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import clock, config, configpkg, images, runtime  # noqa: E402
from app.channels import tianwen as tw  # noqa: E402
from app.crypto import Vault, new_data_key  # noqa: E402

sqlite3.register_converter("DATETIME", lambda b: dt.datetime.fromisoformat(b.decode()))
sqlite3.register_adapter(dt.datetime, lambda d: d.isoformat(" "))


class Cursor:
    def __init__(self, connection):
        self.cursor = connection.raw.cursor()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.cursor.close()

    def execute(self, sql, args=()):
        sql = sql.replace("%s", "?").replace("INSERT IGNORE", "INSERT OR IGNORE")
        sql = sql.removesuffix(" FOR UPDATE")
        m = re.match(r"DELETE FROM (\w+) WHERE (.*) LIMIT \?$", sql, re.S)
        if m:
            sql = "DELETE FROM %s WHERE rowid IN (SELECT rowid FROM %s WHERE %s LIMIT ?)" % (m[1], m[1], m[2])
        self.cursor.execute(sql, list(args or ()))
        return max(0, self.cursor.rowcount)

    def executemany(self, sql, rows):
        return sum(self.execute(sql, row) for row in rows)

    def fetchall(self):
        return [dict(row) for row in self.cursor.fetchall()]


class Connection:
    def __init__(self):
        self.raw = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False,
                                   detect_types=sqlite3.PARSE_DECLTYPES)
        self.raw.row_factory = sqlite3.Row
        self.raw.create_function("SHA2", 2, lambda value, bits: hashlib.sha256(value.encode("ascii")).hexdigest() if value is not None else None)

    def cursor(self):
        return Cursor(self)

    def begin(self):
        self.raw.execute("BEGIN")

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()


def to_sqlite(ddl: str) -> list:
    out = []
    for name, body in re.findall(r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\) ENGINE", ddl, re.S):
        cols = []
        for line in body.splitlines():
            line = re.sub(r"\s+COMMENT '.*?'", "", line.strip().rstrip(","))
            line = re.sub(r"\s+CHARACTER SET \w+(\s+COLLATE \w+)?", "", line)
            if not line or line.startswith("--") or line.startswith("KEY "):
                continue
            if line == "PRIMARY KEY (id)":
                continue
            if "AUTO_INCREMENT" in line:
                cols.append("id INTEGER PRIMARY KEY AUTOINCREMENT")
            elif line.startswith("UNIQUE KEY"):
                cols.append("UNIQUE " + line[line.index("("):])
            else:
                cols.append(line)
        out.append("CREATE TABLE %s (%s)" % (name, ", ".join(cols)))
    for name, col in re.findall(r"ALTER TABLE (\w+)\s+ADD COLUMN (.*?);", ddl, re.S):
        col = re.sub(r"\s+COMMENT '.*?'", "", col.strip())
        col = re.sub(r"\s+AFTER \w+$", "", col)
        out.append("ALTER TABLE %s ADD COLUMN %s" % (name, col))
    out.extend(re.findall(r"CREATE UNIQUE INDEX [^;]+", ddl))
    return out


class Clock:
    def __init__(self):
        self.t = dt.datetime(2026, 11, 10, 10, 0, 0)

    def now(self):
        return self.t

    def tick(self, **kw):
        self.t += dt.timedelta(**kw)
        return self.t


@pytest.fixture
def now(monkeypatch):
    c = Clock()
    monkeypatch.setattr(clock, "now", c.now)
    return c


def _mysql_conn():
    """AI_INSPECTION_TEST_MYSQL=1 时改用真实 MySQL 跑同一套用例（连接信息取 AI_INSPECTION_DB_* 环境变量）。

    每个用例开始前清空 ai_inspection_ 开头的表（建表记录除外），别的表一概不碰。
    只能指向还没有上线数据的库。
    """
    from app import db
    c = db.connect(config.load().db, autocommit=True)
    tables = [r["t"] for r in db.query(c, "SELECT table_name AS t FROM information_schema.tables "
                                          "WHERE table_schema=DATABASE() AND table_name LIKE 'ai\\_inspection\\_%%'")]
    for t in tables:
        assert t.startswith("ai_inspection_")
        if t != "ai_inspection_migration":
            db.execute(c, "DELETE FROM `%s`" % t)
    return c


@pytest.fixture
def conn():
    import os
    if os.environ.get("AI_INSPECTION_TEST_MYSQL") == "1":
        configpkg.clear_cache()
        c = _mysql_conn()
        yield c
        c.close()
        return
    c = Connection()
    for path in sorted((ROOT / "migrations").glob("*.sql")):
        for stmt in to_sqlite(path.read_text(encoding="utf-8")):
            c.raw.execute(stmt)
    configpkg.clear_cache()
    yield c


class FakeFeishu:
    """记下所有调用；表数据放在 tables[(app_token, table_id)] = {record_id: fields}"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.tables: dict = {}
        self.revisions: dict = {}
        self.calls: list = []
        self.fail: dict = {}          # 方法名 → 异常，用来模拟飞书出错
        self.sent: list = []
        self.media: dict = {}
        self.forbidden: set = set()   # 没权限读的记录：既读不到，也不算「已删除」
        self._n = 0

    def _hit(self, name, *detail):
        self.calls.append((name,) + detail)
        if name in self.fail:
            raise self.fail[name]

    def count(self, name):
        return sum(1 for c in self.calls if c[0] == name)

    def table(self, app, table_id):
        return self.tables.setdefault((app, table_id), {})

    def main(self, key):
        return self.table(self.cfg.main_app_token, getattr(self.cfg, "table_" + key))

    def table_revisions(self, app_token):
        self._hit("table_revisions")
        return dict(self.revisions)

    def touch(self, key):
        tid = getattr(self.cfg, "table_" + key)
        self.revisions[tid] = self.revisions.get(tid, 0) + 1

    def search_records(self, app_token, table_id, *, body=None, page_size=500):
        self._hit("search", table_id)
        rows = self.table(app_token, table_id)
        conds = ((body or {}).get("filter") or {}).get("conditions") or []
        hidden = getattr(self, "search_hidden", set())    # 模拟飞书检索延迟：刚建的记录还搜不到
        for rid, fields in list(rows.items()):
            if rid in hidden:
                continue
            if all(fields.get(c["field_name"]) == c["value"][0] for c in conds):
                yield {"record_id": rid, "fields": dict(fields)}

    def download_media(self, file_token, **kwargs):
        self._hit("download_media", file_token, kwargs)
        if file_token not in self.media:
            raise RuntimeError("没有这个文件 " + file_token)
        return self.media[file_token]

    def batch_get(self, app_token, table_id, record_ids):
        self._hit("batch_get", table_id)
        rows = self.table(app_token, table_id)
        return ({r: dict(rows[r]) for r in record_ids if r in rows},
                {r for r in record_ids if r not in rows and r not in self.forbidden})

    def create_record(self, app_token, table_id, fields, client_token=""):
        self._hit("create_record", table_id, client_token)
        rows = self.table(app_token, table_id)
        if client_token:
            for rid, f in rows.items():
                if f.get("__client_token") == client_token:
                    return rid
        self._n += 1
        rid = "rec%04d" % self._n
        rows[rid] = dict(fields, __client_token=client_token)
        return rid

    def update_record(self, app_token, table_id, record_id, fields):
        self._hit("update_record", table_id, record_id)
        self.table(app_token, table_id)[record_id].update(fields)

    def batch_update(self, app_token, table_id, rows):
        self._hit("batch_update", table_id, len(rows))
        for r in rows:
            self.table(app_token, table_id)[r["record_id"]].update(r["fields"])

    def upload_bitable_file(self, app_token, name, content):
        self._hit("upload_file", name)
        self._n += 1
        return "file%04d" % self._n

    def upload_image(self, content):
        self._hit("upload_image")
        self._n += 1
        return "img%04d" % self._n

    def send_card(self, chat_id, card, uuid=""):
        self._hit("send_card", chat_id)
        self.sent.append({"chat": chat_id, "card": card, "uuid": uuid})
        return "om_x"

    def send_text(self, chat_id, text, uuid=""):
        self._hit("send_text", chat_id)
        self.sent.append({"chat": chat_id, "text": text, "uuid": uuid})
        return "om_x"


class FakeTianwen:
    def __init__(self, cfg):
        self.cfg = cfg
        self.orders: list = []        # 天问那边实际存在的工单
        self.created: list = []
        self.next_error = None        # 下一次建单抛这个异常
        self.accept_on_error = False  # 抛异常的同时，天问其实已经收下了
        self.too_many_pages = False   # 整项目查询翻不完
        self.queries: list = []
        self._n = 0

    def valid_image_url(self, url):
        return isinstance(url, str) and url.startswith("https://twhr.wy-jf.com/crm/common/download?")

    def upload_image(self, raw, filename):
        self.uploaded = getattr(self, "uploaded", []) + [(raw, filename)]
        return "https://twhr.wy-jf.com/crm/common/download?fileName=/" + filename + "&delete=false"

    def create_order(self, **kw):
        self.created.append(kw)
        err, self.next_error = self.next_error, None
        if err is None or self.accept_on_error:
            self._n += 1
            self.orders.append({"workOrderID": "W%04d" % self._n, "workOrderContent": kw["content"],
                                "workOrderState": "未分派", "ownerID": kw["comm_id"], "detailUrl": "http://tw/d"})
        if err is not None:
            raise err
        return self.orders[-1]["workOrderID"]

    def query(self, owner_id, start, end, *, content_like="", phone="", **_):
        self.queries.append({"content_like": content_like, "phone": phone})
        if self.too_many_pages and not content_like:
            raise tw.TooManyPages("查询页数超过上限")
        return [dict(o) for o in self.orders
                if o["ownerID"] == owner_id and content_like in o["workOrderContent"]]

    def type_tree(self):
        return []

    login_error = None                # 登录失败时抛这个

    def token(self, force=False):
        if self.login_error is not None:
            raise self.login_error
        return "tok"


@pytest.fixture
def cfg(tmp_path):
    c = config.Config()
    c.api.data_key = new_data_key()
    c.api.url_secret = "url-secret"
    c.api.admin_token = "admin-token"
    c.image.root = str(tmp_path / "images")
    c.tianwen.password = "tw-password"
    c.feishu.ops_chat_id = "oc_ops"
    return c


@pytest.fixture(autouse=True)
def legacy_release_source(monkeypatch):
    """Legacy sync and writeback tests exercise the explicit compatibility mode."""
    monkeypatch.setenv("AI_INSPECTION_RELEASE_SOURCE", "feishu")


@pytest.fixture
def ctx(cfg):
    c = runtime.Ctx(cfg=cfg, vault=Vault(cfg.api.data_key))
    c.feishu = FakeFeishu(cfg.feishu)
    c.tianwen = FakeTianwen(cfg.tianwen)
    return c


@pytest.fixture
def store(cfg):
    return images.make_store(cfg)


@pytest.fixture
def client(cfg, ctx, store, conn, now):
    from fastapi.testclient import TestClient
    from app.api import create_app

    @contextlib.contextmanager
    def connect():
        yield conn

    return TestClient(create_app(cfg, ctx, store, connect))


def jpeg(width=1920, height=1080, color=(90, 120, 90)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, "JPEG", quality=90)
    return buf.getvalue()


# ── 一套最小的飞书主表数据：两个地块，其中一个带子地块 ──

PLOT_A, PLOT_B = "观云海云中苑", "逸天峰"
BIZ_APP, BIZ_TABLE = "bizAppToken0001", "tblBizRecords01"


def seed_feishu(fs: FakeFeishu) -> None:
    fs.main("rules").update({
        "recRule1": {"规则编码": "20260624001", "场景": "垃圾满溢", "Prompts": "看垃圾桶", "状态": "有效",
                     "职能负责人": [{"id": "ou_func", "name": "职能"}]},
        "recRule2": {"规则编码": "20260624002", "场景": "车库积水", "Prompts": "看地面", "状态": "无效"},
    })
    fs.main("models").update({
        "recModelA": {"标准地块": PLOT_A, "状态": "有效", "厂商": "qwen", "API KEY": "sk-secret-A",
                      "业务表token": BIZ_APP, "业务表id": BIZ_TABLE, "推送群": [{"id": "oc_groupA"}]},
        "recModelB": {"标准地块": PLOT_B, "子地块": "逸天峰2地块", "API KEY": "sk-secret-B"},
    })
    fs.main("releases").update({
        "recRelA": {"标准地块": PLOT_A, "是否升级": "否", "当前版本": "2.9.3", "上报时间": 1},
    })
    fs.main("roster").update({
        "recRosterA": {"标准地块": PLOT_A, "地块环境主管姓名 (人员 )": [{"id": "ou_env"}],
                       "地块秩序主管": [{"id": "ou_order"}], "地块主任姓名 (人员 )": [{"id": "ou_director"}],
                       "项目总姓名 (人员 )": [{"id": "ou_head"}]},
    })
    fs.main("points").update({
        "recP1": {"摄像头名称": "1 栋垃圾房", "标准地块": PLOT_A, "自动编号": "P0001",
                  "巡检规则": [{"number": "20260624001"}], "摄像头场景分类": "环境类",
                  "link": [{"type": "text", "text": "rtsp://admin:Cam-Pass-1@10.0.0.1/1"}],
                  "摄像头密码": "Cam-Pass-1", "状态": "有效", "录制类型": "截图"},
        "recP2": {"摄像头名称": "东门岗", "标准地块": PLOT_A, "自动编号": "P0002",
                  "巡检规则": [{"number": "20260624002"}], "摄像头场景分类": "门岗类", "状态": ""},
        "recP3": {"摄像头名称": "2 地块车库", "标准地块": PLOT_B, "子地块": "逸天峰2地块", "自动编号": "P0003",
                  "巡检规则": [{"number": "20260624001"}], "状态": "有效"},
    })
    for key in ("rules", "models", "releases", "roster", "points"):
        fs.touch(key)


@pytest.fixture
def synced(conn, ctx, now):
    """飞书数据已经同步进库"""
    from app import sync
    seed_feishu(ctx.feishu)
    summary = sync.run_once(conn, ctx)
    assert all(v.startswith("ok") for v in summary.values()), summary
    return ctx.feishu


@pytest.fixture
def machine(client, synced):
    """观云海云中苑的一台机器，返回带令牌的请求头"""
    r = client.post("/ai_inspection/v1/admin/machines", json={"machine_id": "gyh-01", "plot": PLOT_A},
                    headers={"Authorization": "Bearer admin-token"})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


ADMIN = {"Authorization": "Bearer admin-token"}
API = "/ai_inspection/v1"
