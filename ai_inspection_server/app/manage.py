"""运维命令行。

  python -m app.manage gen-keys                         生成数据密钥、链接签名密钥、运维令牌
  python -m app.manage migrate                          建表 / 升级表结构
  python -m app.manage sync-once [--allow-shrink]       立刻同步一次飞书配置
  python -m app.manage add-machine <机器ID> <标准地块> [子地块]   登记机器并打印令牌
  python -m app.manage revoke-machine <机器ID>
  python -m app.manage machines
  python -m app.manage set-site <标准地块> [子地块] --channel feishu|tianwen|none
  python -m app.manage overview
  python -m app.manage import-tracking <标准地块> [子地块] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import logging
import secrets
import sys

from . import clock, config, crypto, db, migrate, runtime, sync


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(prog="python -m app.manage")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("gen-keys")
    sub.add_parser("migrate")
    p = sub.add_parser("sync-once")
    p.add_argument("--allow-shrink", action="store_true", help="确认飞书里确实删了大量行时用")
    p = sub.add_parser("add-machine")
    p.add_argument("machine_id")
    p.add_argument("plot")
    p.add_argument("sub_plot", nargs="?", default="")
    p = sub.add_parser("revoke-machine")
    p.add_argument("machine_id")
    sub.add_parser("machines")
    p = sub.add_parser("set-site")
    p.add_argument("plot")
    p.add_argument("sub_plot", nargs="?", default="")
    p.add_argument("--channel", choices=("feishu", "tianwen", "none"), required=True)
    sub.add_parser("overview")
    p = sub.add_parser("import-tracking")
    p.add_argument("plot")
    p.add_argument("sub_plot", nargs="?", default="")
    p.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    if args.cmd == "gen-keys":
        print("AI_INSPECTION_DATA_KEY=%s" % crypto.new_data_key())
        print("AI_INSPECTION_URL_SECRET=%s" % secrets.token_urlsafe(32))
        print("AI_INSPECTION_ADMIN_TOKEN=%s" % secrets.token_urlsafe(32))
        print("# 写进服务器的环境变量文件。数据密钥丢了，库里的点位和模型配置副本要重新同步一遍。", file=sys.stderr)
        return 0
    cfg = config.load()
    if args.cmd == "migrate":
        migrate.run(cfg)
        return 0
    with db.session(cfg.db, autocommit=True) as conn:
        if args.cmd == "sync-once":
            ctx = runtime.build(cfg)
            print(json.dumps(sync.run_once(conn, ctx, force=True, allow_shrink=args.allow_shrink),
                             ensure_ascii=False, indent=2))
        elif args.cmd == "add-machine":
            from .api import register_machine
            token = register_machine(conn, args.machine_id, args.plot, args.sub_plot)
            print("机器 %s（%s%s）令牌，只显示这一次：\n%s" % (args.machine_id, args.plot, args.sub_plot, token))
        elif args.cmd == "revoke-machine":
            n = db.update(conn, "ai_inspection_machine", {"is_enabled": 0, "revoked_at": clock.now()},
                          "machine_id=%s", (args.machine_id,))
            print("已吊销" if n else "没有这台机器")
        elif args.cmd == "machines":
            for m in db.query(conn, "SELECT machine_id, plot, sub_plot, is_enabled, cur_version, last_heartbeat_at "
                                    "FROM ai_inspection_machine ORDER BY plot, sub_plot"):
                print("%-24s %s%s  版本 %s  心跳 %s  %s" % (
                    m["machine_id"], m["plot"], m["sub_plot"], m["cur_version"] or "-",
                    m["last_heartbeat_at"] or "-", "" if m["is_enabled"] else "（已吊销）"))
        elif args.cmd == "set-site":
            n = db.update(conn, "ai_inspection_site", {"channel": args.channel, "updated_at": clock.now()},
                          "plot=%s AND sub_plot=%s", (args.plot, args.sub_plot))
            sync.bump_site(conn, args.plot, args.sub_plot)
            print("已切到 %s" % args.channel if n else "没有这个地块，或渠道本来就是这个")
        elif args.cmd == "import-tracking":
            from . import images
            from .import_tracking import fetch_open, import_records
            ctx = runtime.build(cfg)
            site = db.one(conn, "SELECT * FROM ai_inspection_site WHERE plot=%s AND sub_plot=%s",
                          (args.plot, args.sub_plot))
            if site is None or not site["biz_app_token"] or not site["biz_table_id"]:
                print("这个地块还没有同步到业务表 token / id，先 sync-once")
                return 2
            rows = fetch_open(ctx, site["biz_app_token"], site["biz_table_id"])
            store = images.make_store(cfg)
            stats = import_records(conn, ctx, store, args.plot, args.sub_plot, rows,
                                   ctx.feishu.download_media, dry_run=args.dry_run)
            print(json.dumps(stats, ensure_ascii=False))
            return 0
        elif args.cmd == "overview":
            for r in db.query(conn, "SELECT * FROM ai_inspection_sync_state ORDER BY table_key"):
                print("同步 %-9s %5s 行  最近成功 %s  %s" % (r["table_key"], r["row_count"], r["last_ok_at"], r["last_err"]))
            print("未关闭事件：%s" % db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_event WHERE status='open'"))
            print("待执行任务：%s" % db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_outbox WHERE state='pending'"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
