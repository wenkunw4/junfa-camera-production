"""数据库连接与小工具。

要点：sql_mode 实测为空，必须每连接显式设置，否则超长字段静默截断。
"""
from __future__ import annotations

import contextlib
import decimal
import logging
import threading
from typing import Any, Iterable, Sequence

import pymysql
from pymysql.cursors import DictCursor

from .config import DBConfig

log = logging.getLogger(__name__)

SESSION_SQL = (
    "SET SESSION sql_mode='STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION', "
    "time_zone='+08:00'"
)


def connect(cfg: DBConfig, autocommit: bool = False) -> pymysql.connections.Connection:
    conn = pymysql.connect(
        host=cfg.host, port=cfg.port, user=cfg.user, password=cfg.password,
        database=cfg.database, charset=cfg.charset, cursorclass=DictCursor,
        autocommit=autocommit, connect_timeout=15, read_timeout=120, write_timeout=120,
        init_command=SESSION_SQL, binary_prefix=True,
    )
    return conn


class _Pool:
    """极简连接池。RDS 在异地，每次握手要 0.26s，API 每请求开两条连接就占掉
    一半响应时间。这里复用空闲连接，取出时 ping 一次确认还活着。"""

    def __init__(self, size: int = 8):
        self.size = size
        self._idle: list = []
        self._lock = threading.Lock()

    def get(self, cfg: DBConfig):
        with self._lock:
            while self._idle:
                conn = self._idle.pop()
                try:
                    conn.ping(reconnect=True)
                    return conn
                except Exception:                 # noqa: BLE001
                    with contextlib.suppress(Exception):
                        conn.close()
        return connect(cfg, autocommit=True)

    def put(self, conn) -> None:
        with self._lock:
            if len(self._idle) < self.size:
                self._idle.append(conn)
                return
        with contextlib.suppress(Exception):
            conn.close()

    def clear(self) -> None:
        with self._lock:
            pool, self._idle = self._idle, []
        for c in pool:
            with contextlib.suppress(Exception):
                c.close()


POOL = _Pool()


@contextlib.contextmanager
def transaction(conn):
    """在同步器的 autocommit 连接上原子发布一批数据；不嵌套使用。"""
    conn.begin()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


@contextlib.contextmanager
def session(cfg: DBConfig, autocommit: bool = False):
    """写操作走独立连接并显式提交；只读走池。"""
    if not autocommit:
        conn = connect(cfg, autocommit=False)
        try:
            yield conn
            conn.commit()
        except Exception:
            with contextlib.suppress(Exception):
                conn.rollback()
            raise
        finally:
            with contextlib.suppress(Exception):
                conn.close()
        return

    conn = POOL.get(cfg)
    ok = True
    try:
        yield conn
    except Exception:
        ok = False
        raise
    finally:
        if ok:
            POOL.put(conn)
        else:
            with contextlib.suppress(Exception):
                conn.close()


def _normalize(value: Any) -> Any:
    """SUM()/COUNT() 回来是 Decimal，JSON 序列化会变字符串，前端还得再解析一次。
    统计值本来就是整数，这里在数据库层就转掉。"""
    if isinstance(value, decimal.Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return value


def query(conn, sql: str, args: Sequence[Any] | None = None) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(sql, args or ())
        return [{k: _normalize(v) for k, v in row.items()} for row in cur.fetchall()]


def one(conn, sql: str, args: Sequence[Any] | None = None) -> dict | None:
    rows = query(conn, sql, args)
    return rows[0] if rows else None


def scalar(conn, sql: str, args: Sequence[Any] | None = None):
    row = one(conn, sql, args)
    return next(iter(row.values())) if row else None


def execute(conn, sql: str, args: Sequence[Any] | None = None) -> int:
    with conn.cursor() as cur:
        return cur.execute(sql, args or ())


def executemany(conn, sql: str, rows: Iterable[Sequence[Any]]) -> int:
    rows = list(rows)
    if not rows:
        return 0
    with conn.cursor() as cur:
        return cur.executemany(sql, rows)


def upsert(conn, table: str, rows: list[dict], update_cols: list[str],
           chunk: int = 200) -> int:
    """按列名批量 upsert。rows 必须同构。"""
    if not rows:
        return 0
    cols = list(rows[0].keys())
    placeholders = ", ".join(["%s"] * len(cols))
    collist = ", ".join(f"`{c}`" for c in cols)
    updates = ", ".join(f"`{c}`=VALUES(`{c}`)" for c in update_cols)
    sql = f"INSERT INTO `{table}` ({collist}) VALUES ({placeholders}) " \
          f"ON DUPLICATE KEY UPDATE {updates}"
    total = 0
    with conn.cursor() as cur:
        for i in range(0, len(rows), chunk):
            batch = [[r[c] for c in cols] for r in rows[i:i + chunk]]
            total += cur.executemany(sql, batch)
    return total


def insert(conn, table: str, row: dict, ignore: bool = False) -> int:
    """插一行，返回影响行数（ignore 且撞唯一键时是 0）。"""
    cols = list(row.keys())
    sql = "INSERT %sINTO `%s` (%s) VALUES (%s)" % (
        "IGNORE " if ignore else "", table,
        ", ".join(f"`{c}`" for c in cols), ", ".join(["%s"] * len(cols)))
    return execute(conn, sql, [row[c] for c in cols])


def update(conn, table: str, values: dict, where: str, args: Sequence[Any] = ()) -> int:
    cols = list(values.keys())
    sql = "UPDATE `%s` SET %s WHERE %s" % (table, ", ".join(f"`{c}`=%s" for c in cols), where)
    return execute(conn, sql, [values[c] for c in cols] + list(args))


def placeholders(n: int) -> str:
    return ", ".join(["%s"] * n)
