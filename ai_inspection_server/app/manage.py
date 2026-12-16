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
  python -m app.manage audit-once [--event-id <ID>]    手动审核 1 条事件（影子验证用）
  python -m app.manage audit-report [--days 7]         查看影子审核汇总与天问反馈对账
  python -m app.manage audit-daily-report [--date YYYY-MM-DD] [--send]  预览或补发昨日误判识别日报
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
    p = sub.add_parser("audit-once", help="手动对单条事件执行一次审核（不拦截）")
    p.add_argument("--event-id", default="", help="指定事件号（支持带 AIX- 前缀）；留空则取最新 1 条未审事件")
    p.add_argument("--force", action="store_true", help="已有审核记录时重新审核")
    p = sub.add_parser("audit-report", help="打印影子审核统计与天问反馈交叉对账")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--limit", type=int, default=10, help="展示最近几条判为误判的样本")
    p = sub.add_parser("audit-daily-report", help="预览或手工向运维群推送昨日误判识别日报")
    p.add_argument("--date", default="", help="目标日期 YYYY-MM-DD，默认昨天")
    p.add_argument("--send", action="store_true", help="将日报卡片入队并发送至运维群")
    p = sub.add_parser("audit-mode", help="查看或热切换二审运行模式（off / shadow / block）")
    p.add_argument("mode", nargs="?", choices=["off", "shadow", "block"], help="留空仅查看当前生效模式")
    p = sub.add_parser("audit-rescue", help="人工捞回一条已拦截事件并立即触发派单")
    p.add_argument("event_id")
    p.add_argument("--note", default="", help="捞回说明")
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
            from .cutover_sync import sync_dash_cutover
            sync_dash_cutover(conn, args.plot, args.sub_plot)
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
        elif args.cmd == "audit-once":
            from . import ai_audit, images
            ctx = runtime.build(cfg, with_feishu=False, with_tianwen=False, with_auditor=False)
            ctx.auditor = ai_audit.AuditClient(cfg.audit, on_call=ctx.log_call)
            store = images.make_store(cfg)
            eid = args.event_id.strip().lower().removeprefix("aix-")
            if not eid:
                row = db.one(
                    conn,
                    "SELECT e.event_id FROM ai_inspection_event e "
                    "JOIN ai_inspection_event_image i ON i.event_id=e.event_id AND i.kind='first' AND i.state='ready' "
                    "LEFT JOIN ai_inspection_audit a ON a.event_id=e.event_id "
                    "WHERE a.id IS NULL ORDER BY e.id DESC LIMIT 1",
                )
                if not row:
                    print("没有待审核且首图就绪的事件")
                    return 0
                eid = row["event_id"]
            res = ai_audit.audit_event(conn, ctx, store, eid, force=args.force)
            if res is None:
                print("没有找到事件：%s" % eid)
                return 1
            print(json.dumps({
                "event_id": res["event_id"], "status": res["status"], "verdict": res["verdict"],
                "what_seen": res["what_seen"], "reason": res["reason"], "image_count": res["image_count"],
                "cost_ms": res["cost_ms"], "model": res["model"], "last_error": res["last_error"],
            }, ensure_ascii=False, indent=2))
        elif args.cmd == "audit-report":
            from . import ai_audit
            st = ai_audit.summary(conn, days=args.days)
            print("影子审核汇总（近 %d 天，水位 %s）：" % (st["days"], st["since"] or "未启动"))
            print("  配置：enabled=%s mode=%s provider=%s model=%s" % (
                cfg.audit.enabled, cfg.audit.mode, cfg.audit.provider, cfg.audit.model))
            print("  总计：%d  状态=%s  结论=%s  拟拦截率=%.1f%%" % (
                st["total"], st["by_status"], st["by_verdict"], st["reject_rate"] * 100))
            print("  性能：均耗时 %dms（最大 %dms）  均Token %d/%d" % (
                st["avg_cost_ms"], st["max_cost_ms"], st["avg_prompt_tokens"], st["avg_eval_tokens"]))
            vf = st["vs_feedback"]
            mj = vf["confirmed_misjudge"]
            cp = vf["completed_order"]
            print("  对账-一线确认误判(%d)：审核判误判=%d  存疑=%d  漏过(确认)=%d" % (
                mj["total"], mj["reject"], mj["uncertain"], mj["confirm"]))
            print("  对账-正常办结工单(%d)：审核确认=%d  存疑=%d  潜在误杀(误判)=%d" % (
                cp["total"], cp["confirm"], cp["uncertain"], cp["reject"]))
            if args.limit > 0:
                samples = ai_audit.list_audits(conn, verdict="误判", status="done", days=args.days, limit=args.limit)
                if samples:
                    print("  最近拟拦截样本（%d 条）：" % len(samples))
                    for s in samples:
                        print("    %s  %s·%s [%s]  看到：%s | 理由：%s" % (
                            s["event_id"][:8], s.get("plot") or "-", s.get("point_name") or "-",
                            s.get("category") or "-", (s.get("what_seen") or "")[:24], (s.get("reason") or "")[:40]))
        elif args.cmd == "audit-daily-report":
            import datetime as dt
            from . import ai_audit
            target = None
            if args.date:
                try:
                    target = dt.date.fromisoformat(args.date)
                except ValueError:
                    print("日期格式须为 YYYY-MM-DD")
                    return 2
            stats = ai_audit.daily_stats(conn, target)
            print("【昨日误判识别与影子审核日报（%s）】" % stats["date"])
            for line in ai_audit.format_daily_lines(stats):
                print(line.replace("**", ""))
            if args.send:
                ctx = runtime.build(cfg, with_feishu=True, with_tianwen=False)
                print("推送结果：" + ai_audit.enqueue_daily_report(conn, ctx, target_date=target, force=True))
        elif args.cmd == "audit-mode":
            from . import ai_audit
            if not args.mode:
                eff = ai_audit.effective_config(conn, cfg.audit)
                print("当前生效二审配置：enabled=%s mode=%s model=%s auditor_alive=%s heartbeat=%s" % (
                    eff.enabled, eff.mode, eff.model,
                    ai_audit.auditor_alive(conn, eff.auditor_stale_sec),
                    ai_audit.heartbeat_at(conn) or "无"))
            else:
                cur = ai_audit.read_settings(conn)
                cur["mode"] = args.mode
                ai_audit.save_settings(conn, cur)
                released = 0
                if args.mode != "block":
                    released = ai_audit.release_all_pending(conn, reason="CLI 切换模式自动放行")
                print("已切换二审模式为 %s（自动放行 pending=%d 条）" % (args.mode, released))
        elif args.cmd == "audit-rescue":
            from .images import make_store
            store = make_store(cfg)
            ev = events.rescue_blocked(conn, args.event_id.lower(), store=store, actor="cli", note=args.note)
            print("已捞回并触发派单：%s status=%s audit_state=%s" % (ev["event_id"], ev["status"], ev["audit_state"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
