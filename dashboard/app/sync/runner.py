"""同步入口。

用法：
  python -m app.sync.runner registry     只登记主数据
  python -m app.sync.runner full         首次全量导入
  python -m app.sync.runner incr         增量（默认，systemd timer 调这个）
  python -m app.sync.runner reconcile    总数对账
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import sys

from .. import db
from ..config import load
from ..feishu import Feishu
from ..mapping import Mapper

log = logging.getLogger("sync")


def setup_logging(verbose: bool = False) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s  %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def start_job(conn, job_type: str) -> int:
    db.execute(conn, "INSERT INTO dash_sync_job (job_type, started_at) VALUES (%s,%s)",
               (job_type, dt.datetime.now()))
    return db.scalar(conn, "SELECT LAST_INSERT_ID()")


def finish_job(conn, job_id: int, status: str, stats: dict, error: str | None = None) -> None:
    db.execute(conn, """
        UPDATE dash_sync_job SET finished_at=%s, status=%s, src_total=%s,
               src_skipped=%s, src_ok=%s, src_failed=%s, rows_upsert=%s,
               api_calls=%s, detail=%s, error=%s
         WHERE id=%s
    """, (dt.datetime.now(), status, stats.get("src_total", 0),
          stats.get("src_skipped", 0), stats.get("src_ok", 0),
          stats.get("src_failed", 0), stats.get("rows_upsert", 0),
          stats.get("api_calls", 0),
          json.dumps(stats.get("detail"), ensure_ascii=False, default=str)[:16_000_000]
          if stats.get("detail") else None,
          (error or "")[:65000] or None, job_id))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", nargs="?", default="incr",
                    choices=["registry", "full", "incr", "reconcile", "cutover", "hub"])
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--source", help="只同步指定 app_token，用于排错")
    ap.add_argument("--plot", help="cutover：标准地块")
    ap.add_argument("--sub-plot", default="", help="cutover：子地块，没有就留空")
    ap.add_argument("--channel", default="feishu", choices=["feishu", "tianwen"])
    args = ap.parse_args(argv)
    setup_logging(args.verbose)

    cfg = load()
    points_only = os.getenv("AI_INSPECTION_CONFIG_SOURCE") == "feishu_points_only"
    if args.mode == "cutover":
        if not args.plot:
            log.error("cutover 需要 --plot")
            return 2
        from ..hub_records import mark_cutover
        with db.session(cfg.db, autocommit=True) as conn:
            stats = mark_cutover(conn, args.plot, args.sub_plot, args.channel)
        log.info("地块 %s/%s 已切到中台（%s）：%s", args.plot, args.sub_plot or "无子地块", args.channel, stats)
        return 0
    if args.mode == "hub" or (points_only and args.mode in ("incr", "full", "reconcile")):
        from ..hub_records import refresh
        with db.session(cfg.db, autocommit=True) as conn:
            if points_only:
                db.execute(conn, """
                    INSERT INTO dash_hub_cutover (plot, sub_plot, site_id, channel, cutover_at, created_at)
                    SELECT s.plot, s.sub_plot, MIN(d.id), IF(s.channel='tianwen','tianwen','feishu'), NOW(), NOW()
                      FROM ai_inspection_site s LEFT JOIN dash_site d
                        ON d.std_site=s.plot AND COALESCE(d.sub_site,'')=s.sub_plot
                     GROUP BY s.plot, s.sub_plot, s.channel
                    ON DUPLICATE KEY UPDATE site_id=COALESCE(VALUES(site_id),site_id), channel=VALUES(channel)
                """)
            stats = refresh(conn)
        log.info("中台投影：%s", stats)
        return 0 if not stats.get("error") else 1
    if not cfg.feishu.app_id or not cfg.feishu.app_secret:
        log.error("缺少飞书凭证，请设置 FEISHU_APP_ID / FEISHU_APP_SECRET")
        return 2
    fs = Feishu(cfg.feishu)
    started = dt.datetime.now()

    from . import registry, records as rec_sync

    with db.session(cfg.db, autocommit=True) as conn:
        job_id = start_job(conn, args.mode)
        stats: dict = {}
        try:
            if args.mode == "registry" and points_only:
                with db.transaction(conn):
                    stats["detail"] = {
                        "points": registry.sync_points(conn, fs, cfg),
                        "admin_group": registry.sync_admin_group(conn, fs, cfg),
                    }
            elif args.mode == "registry":
                with db.transaction(conn):
                    stats["detail"] = {
                        "sites": registry.sync_sites_and_sources(conn, fs, cfg),
                        "points": registry.sync_points(conn, fs, cfg),
                        # 场景映射要在点位之后：缺口检查依赖 dash_point 的数据
                        "scenes": registry.sync_scene_map(conn, fs, cfg),
                        "geo": registry.sync_geo(conn, fs, cfg),
                        "onboarding": registry.sync_onboarding(conn, fs, cfg),
                        "owners": registry.sync_owners(conn, fs, cfg),
                        "grants": registry.rebuild_owner_grants(conn),
                        "whitelist": registry.apply_whitelist(conn),
                        "admin_group": registry.sync_admin_group(conn, fs, cfg),
                        # 映射规则可能变了（场景自增），把历史行的归类追平
                        "reclassify": registry.reclassify(conn),
                    }
            elif args.mode == "reconcile":
                stats = rec_sync.reconcile(conn, fs, cfg)
            else:
                mapper = Mapper.load(conn)
                stats = rec_sync.sync_all(conn, fs, cfg, mapper,
                                          full=(args.mode == "full"),
                                          only_token=args.source)
                mapper.flush_unknowns(conn)
            stats["api_calls"] = fs.call_count
            status = "partial" if stats.get("src_failed") or stats.get("mismatch") else "success"
            finish_job(conn, job_id, status, stats)
            log.info("完成 %s，用时 %.1fs，飞书调用 %s 次",
                     args.mode, (dt.datetime.now() - started).total_seconds(), fs.call_count)
            log.info("结果 %s", json.dumps(
                {k: v for k, v in stats.items() if k != "detail"}, ensure_ascii=False))
            return 0 if status == "success" else 1
        except Exception as e:                    # noqa: BLE001
            log.exception("同步失败")
            stats["api_calls"] = fs.call_count
            finish_job(conn, job_id, "failed", stats, error=repr(e))
            return 3


if __name__ == "__main__":
    sys.exit(main())
