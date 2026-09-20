"""执行 migrations/ 下的 SQL，按文件名顺序，可重复执行。"""
from __future__ import annotations

import logging
import re
import sys
from pathlib import Path

from . import db
from .config import ROOT, load

log = logging.getLogger(__name__)


def split_statements(sql: str) -> list[str]:
    """按分号切分，跳过注释行。DDL 里没有存储过程，不必处理 DELIMITER。"""
    lines = []
    for line in sql.splitlines():
        s = line.strip()
        if s.startswith("--") or not s:
            continue
        lines.append(line)
    body = "\n".join(lines)
    return [s.strip() for s in body.split(";") if s.strip()]


def run(cfg=None) -> int:
    cfg = cfg or load()
    files = sorted((ROOT / "migrations").glob("*.sql"))
    if not files:
        log.error("没有找到迁移文件")
        return 0
    total = 0
    with db.session(cfg.db, autocommit=True) as conn:
        for f in files:
            stmts = split_statements(f.read_text(encoding="utf-8"))
            for st in stmts:
                db.execute(conn, st)
                total += 1
            log.info("%s  %s 条语句", f.name, len(stmts))
        tables = [next(iter(r.values())) for r in db.query(conn, "SHOW TABLES")]
        log.info("当前 %s 张表: %s", len(tables), ", ".join(sorted(tables)))
    return total


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(0 if run() else 1)
