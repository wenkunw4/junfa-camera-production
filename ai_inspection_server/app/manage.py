"""运维命令行。

  python -m app.manage gen-keys                         生成数据密钥、链接签名密钥、运维令牌
  python -m app.manage migrate                          建表 / 升级表结构
  python -m app.manage sync-once [--allow-shrink]       立刻同步一次飞书配置
  python -m app.manage add-machine <机器ID> <标准地块> [子地块]   登记机器并打印令牌
  python -m app.manage revoke-machine <机器ID>
  python -m app.manage machines
  python -m app.manage set-site <标准地块> [子地块] --channel feishu|tianwen|none [--tw-comm <项目ID>]
  python -m app.manage tw-login                         立即登录天问并打印 token 到期时间
  python -m app.manage tw-link <事件号> <工单号>         把结果不明的单关联到天问工单号
  python -m app.manage tw-resend <事件号>                确认天问未落单后重新建单
  python -m app.manage overview
  python -m app.manage import-tracking <标准地块> [子地块] [--dry-run]
  python -m app.manage enroll <机器ID> <标准地块> [子地块] [--hours 24]   生成一次性接入码
  python -m app.manage enrolls                          最近的接入码和使用情况
  python -m app.manage auto-enroll [--dry-run]         把已经能进中台的地块接上
"""
from __future__ import annotations

import argparse
import json
import logging
import secrets
import sys

from . import cells, clock, config, crypto, db, events, migrate, runtime, sync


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
    p.add_argument("--channel", choices=("feishu", "tianwen", "none"))
    p.add_argument("--tw-comm", help="天问新系统项目 ID（建单的 commId）")
    sub.add_parser("tw-login", help="立即登录天问（自动识别验证码），打印 token 到期时间")
    p = sub.add_parser("tw-link", help="结果不明的单在天问里查到了：关联工单号")
    p.add_argument("event_id")
    p.add_argument("order_id")
    p = sub.add_parser("tw-resend", help="结果不明的单确认天问里没有：重新建单")
    p.add_argument("event_id")
    sub.add_parser("overview")
    p = sub.add_parser("import-tracking")
    p.add_argument("plot")
    p.add_argument("sub_plot", nargs="?", default="")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("enroll")
    p.add_argument("machine_id")
    p.add_argument("plot")
    p.add_argument("sub_plot", nargs="?", default="")
    p.add_argument("--hours", type=int, default=24)
    p.add_argument("--force", action="store_true", help="机器 ID 已属于别的地块或已吊销时仍然发码")
    sub.add_parser("enrolls")
    p = sub.add_parser("auto-enroll")
    p.add_argument("--dry-run", action="store_true", help="只打印决定，不生成接入码")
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
            print("机器 %s（%s）令牌，只显示这一次：\n%s" % (
                args.machine_id, cells.site_label(args.plot, args.sub_plot), token))
        elif args.cmd == "revoke-machine":
            n = db.update(conn, "ai_inspection_machine", {"is_enabled": 0, "revoked_at": clock.now()},
                          "machine_id=%s", (args.machine_id,))
            print("已吊销" if n else "没有这台机器")
        elif args.cmd == "machines":
            for m in db.query(conn, "SELECT machine_id, plot, sub_plot, is_enabled, cur_version, last_heartbeat_at "
                                    "FROM ai_inspection_machine ORDER BY plot, sub_plot"):
                print("%-24s %s  版本 %s  心跳 %s  %s" % (
                    m["machine_id"], cells.site_label(m["plot"], m["sub_plot"]), m["cur_version"] or "-",
                    m["last_heartbeat_at"] or "-", "" if m["is_enabled"] else "（已吊销）"))
        elif args.cmd == "set-site":
            now = clock.now()
            values = {"updated_at": now}
            if args.channel:
                values["channel"] = args.channel
            if args.tw_comm is not None:
                values["tw_owner_id"] = args.tw_comm.strip()
            if len(values) == 1:
                print("要改什么？--channel 或 --tw-comm")
                return 2
            site = db.one(conn, "SELECT id, channel FROM ai_inspection_site WHERE plot=%s AND sub_plot=%s",
                          (args.plot, args.sub_plot))
            if site is None:
                print("没有这个地块")
                return 0
            db.update(conn, "ai_inspection_site", values, "id=%s", (site["id"],))
            if args.channel == "tianwen" and site["channel"] != "tianwen":
                events.mark_tianwen_cutover(conn, site["id"], now)
            sync.bump_site(conn, args.plot, args.sub_plot)
            if args.tw_comm:
                from .channels import tianwen
                print("补齐映射后重新排队的工单：%s" % tianwen.requeue_pending_config(conn, plot=args.plot))
            print("已更新：%s" % ", ".join("%s=%s" % kv for kv in values.items() if kv[0] != "updated_at"))
        elif args.cmd in ("tw-link", "tw-resend"):
            from .channels import tianwen
            eid = args.event_id.strip().lower().removeprefix("aix-")
            ok = (tianwen.link_manual(conn, eid, args.order_id) if args.cmd == "tw-link"
                  else tianwen.resend_manual(conn, eid))
            print("已处理" if ok else "没找到可处理的工单（事件号不对，或工单不在待人工状态）")
            if not ok:
                return 1
        elif args.cmd == "tw-login":
            ctx = runtime.build(cfg, with_feishu=False, with_tianwen=True)
            from .channels.tianwen import token_expiry
            print("天问登录成功，token 到期：%s" % token_expiry(ctx.tianwen.login()))
        elif args.cmd == "import-tracking":
            from . import images
            from .import_tracking import run_for_site
            try:
                stats = run_for_site(conn, runtime.build(cfg), images.make_store(cfg),
                                     args.plot, args.sub_plot, dry_run=args.dry_run)
            except LookupError as e:
                print(e)
                return 2
            print(json.dumps(stats, ensure_ascii=False))
            return 0
        elif args.cmd == "enroll":
            from . import enroll
            try:
                code = enroll.create(conn, args.machine_id, args.plot, args.sub_plot, args.hours, force=args.force)
            except ValueError as e:
                print(e)
                return 2
            print("机器 %s（%s%s）接入码，%d 小时内有效，只能用一次：\n%s" % (
                args.machine_id, args.plot, args.sub_plot, args.hours, code))
            print("填进飞书版本发布表该地块那一行的「中台接入码」。现场程序 3.0.1 及以上最多 10 分钟内读到。",
                  file=sys.stderr)
        elif args.cmd == "auto-enroll":
            from . import auto_enroll
            from .config_source import database_owned
            if database_owned("releases"):
                print("客户端版本由管理后台维护，已停止向飞书写入接入码。")
                return
            rows = auto_enroll.scan(conn, runtime.build(cfg), dry_run=args.dry_run)
            for d in rows:
                if args.dry_run or d["action"] == "enroll":
                    print("%-6s %s  %s  %s" % (d["action"], d["label"], d["machine_id"] or "-", d["reason"]))
            if args.dry_run:
                n = sum(1 for d in rows if d["action"] == "enroll")
                print("会接入 %d 个" % n)
        elif args.cmd == "enrolls":
            from . import enroll
            for r in enroll.recent(conn):
                print("%-24s %s%s  生成 %s  过期 %s  使用 %s %s  导入 %s" % (
                    r["machine_id"], r["plot"], r["sub_plot"], r["created_at"], r["expire_at"],
                    r["used_at"] or "-", r["used_version"] or "", r["import_json"] or "-"))
        elif args.cmd == "overview":
            for r in db.query(conn, "SELECT * FROM ai_inspection_sync_state ORDER BY table_key"):
                print("同步 %-9s %5s 行  最近成功 %s  %s" % (r["table_key"], r["row_count"], r["last_ok_at"], r["last_err"]))
            print("未关闭事件：%s" % db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_event WHERE status='open'"))
            print("待执行任务：%s" % db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_outbox WHERE state='pending'"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
