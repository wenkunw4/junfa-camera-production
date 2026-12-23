"""执行 migrations/ 下的 SQL，按文件名顺序，已执行过的跳过。

为什么要记录而不是靠幂等：CREATE TABLE IF NOT EXISTS 重跑无害，但
ALTER TABLE ADD COLUMN 不是——重跑直接报 1060 Duplicate column，
整个迁移就断在那里。所以用一张 ai_inspection_migration 记账。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import logging
import sys

from . import db
from .config import ROOT, load

log = logging.getLogger(__name__)

LEDGER = """
CREATE TABLE IF NOT EXISTS ai_inspection_migration (
  filename    VARCHAR(128) NOT NULL,
  checksum    CHAR(32)     NOT NULL COMMENT '文件内容哈希，改动已执行的文件会告警',
  applied_at  DATETIME     NOT NULL,
  PRIMARY KEY (filename)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='迁移执行记录'
"""


def split_statements(sql: str) -> list[str]:
    """按分号切分，跳过注释行。DDL 里没有存储过程，不必处理 DELIMITER。"""
    lines = [ln for ln in sql.splitlines()
             if ln.strip() and not ln.strip().startswith("--")]
    return [s.strip() for s in "\n".join(lines).split(";") if s.strip()]


_TAG_COLUMNS = {
    "022_rule_tags.sql": ("ai_inspection_rule", "tag", "varchar(128)"),
    "023_point_rule_codes.sql": ("ai_inspection_point", "rule_codes_json", "text"),
    "024_matched_rule_codes.sql": ("ai_inspection_event", "matched_rule_codes_json", "text"),
}


def _tag_ddl_applied(conn, filename: str, statement: str) -> bool:
    """MySQL 5.7 的 DDL 自动提交。迁移中断再运行时，仅跳过结构完全相符的已建对象。"""
    if filename not in _TAG_COLUMNS:
        return False
    table, column, expected_type = _TAG_COLUMNS[filename]
    if statement.startswith("ALTER TABLE"):
        row = db.one(conn, "SELECT COLUMN_TYPE AS col_type, IS_NULLABLE AS nullable FROM information_schema.COLUMNS "
                           "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s", (table, column))
        if not row:
            return False
        if row["col_type"].lower() != expected_type or row["nullable"] != "YES":
            raise RuntimeError(f"{filename} 无法继续，已有的 {table}.{column} 类型或空值约束不符")
        return True
    if statement.startswith("CREATE UNIQUE INDEX uk_inspection_rule_tag "):
        rows = db.query(conn, "SELECT COLUMN_NAME AS col, NON_UNIQUE AS non_unique, SUB_PART AS prefix_len "
                              "FROM information_schema.STATISTICS WHERE TABLE_SCHEMA=DATABASE() "
                              "AND TABLE_NAME=%s AND INDEX_NAME='uk_inspection_rule_tag'", (table,))
        if not rows:
            return False
        if rows != [{"col": column, "non_unique": 0, "prefix_len": None}]:
            raise RuntimeError(f"{filename} 无法继续，已有的 uk_inspection_rule_tag 索引结构不符")
        return True
    return False


def run(cfg=None, force: str | None = None) -> int:
    cfg = cfg or load()
    files = sorted((ROOT / "migrations").glob("*.sql"))
    if not files:
        log.error("没有找到迁移文件")
        return 0
    applied_now = 0
    with db.session(cfg.db, autocommit=True) as conn:
        db.execute(conn, LEDGER)
        done = {r["filename"]: r["checksum"]
                for r in db.query(conn, "SELECT filename, checksum FROM ai_inspection_migration")}
        for f in files:
            body = f.read_text(encoding="utf-8")
            digest = hashlib.md5(body.encode("utf-8")).hexdigest()
            if f.name in done and f.name != force:
                if done[f.name] != digest:
                    log.warning("%s 已执行过但内容变了，跳过。改动请新建迁移文件。", f.name)
                else:
                    log.info("%s  已执行，跳过", f.name)
                continue
            stmts = split_statements(body)
            for st in stmts:
                if not _tag_ddl_applied(conn, f.name, st):
                    db.execute(conn, st)
            db.execute(conn,
                       "INSERT INTO ai_inspection_migration (filename, checksum, applied_at) "
                       "VALUES (%s,%s,%s) ON DUPLICATE KEY UPDATE "
                       "checksum=VALUES(checksum), applied_at=VALUES(applied_at)",
                       (f.name, digest, dt.datetime.now()))
            log.info("%s  执行 %s 条语句 ✅", f.name, len(stmts))
            applied_now += 1
        if (ROOT / "migrations" / "022_rule_tags.sql").is_file():
            # DDL 单独记账，补数据可安全重试（包括部署中断后再次运行）。
            from . import inspection_tags, sync
            from .crypto import Vault
            with db.transaction(conn):
                changed = inspection_tags.backfill(conn, Vault(cfg.api.data_key))
                if changed:
                    sync.bump_site(conn, "*", "*")
                    log.info("初始化巡检标签与独立场景规则 %d 条", changed)
        tables = [next(iter(r.values())) for r in db.query(conn, "SHOW TABLES")]
        log.info("本次执行 %s 个迁移，当前 %s 张表", applied_now, len(tables))
    return applied_now


def mark_applied(names: list[str], cfg=None) -> None:
    """把已经手工执行过的迁移标记为完成，用于接入记账机制的那一次。"""
    cfg = cfg or load()
    with db.session(cfg.db, autocommit=True) as conn:
        db.execute(conn, LEDGER)
        for n in names:
            f = ROOT / "migrations" / n
            if not f.exists():
                log.warning("没有这个迁移文件：%s", n)
                continue
            digest = hashlib.md5(f.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
            db.execute(conn, "INSERT IGNORE INTO ai_inspection_migration "
                             "(filename, checksum, applied_at) VALUES (%s,%s,%s)",
                       (n, digest, dt.datetime.now()))
            log.info("标记为已执行：%s", n)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if len(sys.argv) > 2 and sys.argv[1] == "--mark":
        mark_applied(sys.argv[2:])
        sys.exit(0)
    run()
    sys.exit(0)
