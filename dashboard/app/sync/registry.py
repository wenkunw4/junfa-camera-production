"""登记主数据：地块、数据源、点位、责任人。

共享表的处理：主 base 的模型配置表里，多个子地块可能指向同一个 app_token
（如滇池 ONE 的 5 个子地块）。dash_source 按 (app_token, table_id) 唯一，
dash_source_site 记录一对多，保证「采集一次、按记录内容归属」。
"""
from __future__ import annotations

import datetime as dt
import logging
from typing import Any

from .. import db
from ..feishu import Feishu
from ..mapping import Mapper, as_number, as_text

log = logging.getLogger(__name__)

# 业务表里我们关心的三张表
KINDS = {"巡检记录": "record", "工单": "order", "责任人": "owner"}


def _project_of(std_site: str) -> str:
    """标准地块 → 项目名。地块名普遍是「项目+编号」，取到第一个数字/字母前。"""
    import re
    m = re.match(r"^([一-龥]+?)(?:[A-Za-z0-9].*)?$", std_site or "")
    base = m.group(1) if m else (std_site or "")
    for suffix in ("地块", "一期", "二期", "三期"):
        if base.endswith(suffix) and len(base) > len(suffix):
            base = base[: -len(suffix)]
    return base or std_site


def sync_sites_and_sources(conn, fs: Feishu, cfg) -> dict[str, Any]:
    """从模型配置表读 (标准地块, 子地块) → 业务表 token，登记地块与数据源。"""
    now = dt.datetime.now()
    rows = list(fs.search_records(cfg.feishu.main_app_token, cfg.feishu.table_models,
                                 page_size=cfg.sync.page_size))
    log.info("模型配置表 %s 行", len(rows))

    sites: dict[tuple[str, str], dict] = {}
    token_map: dict[str, list[tuple[str, str]]] = {}   # app_token → [(std, sub)]
    no_token = []

    for it in rows:
        f = it["fields"]
        std = as_text(f.get("标准地块")) or ""
        sub = as_text(f.get("子地块")) or std
        tok = as_text(f.get("业务表token")) or ""
        # 模型配置.状态 实测只有「有效/无效」两个值，无效的不进看板
        if not std or as_text(f.get("状态")) == "无效":
            continue
        key = (std, sub)
        sites.setdefault(key, {
            "project": _project_of(std), "std_site": std, "sub_site": sub,
            "is_active": 1,
        })
        if tok:
            token_map.setdefault(tok, []).append(key)
        else:
            no_token.append(f"{std}/{sub}")

    # 地块入库
    db.upsert(conn, "dash_site", list(sites.values()),
              update_cols=["project", "is_active"])
    site_ids = {(r["std_site"], r["sub_site"]): r["id"]
                for r in db.query(conn, "SELECT id,std_site,sub_site FROM dash_site")}

    # 数据源入库：每个 token 拉一次表清单，登记 record/order/owner 三张
    src_rows, link_rows, skipped = [], [], []
    for tok, keys in sorted(token_map.items()):
        try:
            tables = fs.list_tables(tok)
        except Exception as e:                    # noqa: BLE001
            log.warning("读取 base %s 表清单失败：%s", tok, e)
            skipped.append((tok, str(e)[:120]))
            continue
        base_name = ""
        for t in tables:
            kind = KINDS.get(t["name"])
            if not kind:
                continue
            src_rows.append({
                "app_token": tok, "table_id": t["table_id"], "table_kind": kind,
                "base_name": base_name, "is_active": 1,
            })
    if src_rows:
        db.upsert(conn, "dash_source", src_rows, update_cols=["table_kind", "is_active"])

    src_ids = {(r["app_token"], r["table_id"]): r["id"]
               for r in db.query(conn, "SELECT id,app_token,table_id FROM dash_source")}
    for tok, keys in token_map.items():
        for (app_token, table_id), sid in src_ids.items():
            if app_token != tok:
                continue
            for i, key in enumerate(keys):
                if key in site_ids:
                    link_rows.append({"source_id": sid, "site_id": site_ids[key],
                                      "is_primary": 1 if i == 0 else 0})
    if link_rows:
        db.upsert(conn, "dash_source_site", link_rows, update_cols=["is_primary"])

    # 模型配置里已经没有的 token，停用对应数据源。
    # 飞书那边会重组业务表（删旧建新），不停用的话这些源每轮都失败，
    # 作业永远是 partial，真正的故障会被噪声淹没。
    # 只在模型配置表完整读成功时才执行——读失败会抛异常走不到这里，
    # 不会误判「源表已清空」。
    deactivated = 0
    if token_map and not skipped:
        live = set(token_map)
        for r in db.query(conn, "SELECT id, app_token FROM dash_source WHERE is_active=1"):
            if r["app_token"] not in live:
                db.execute(conn, "UPDATE dash_source SET is_active=0, "
                                 "last_error='模型配置表已移除该业务表' WHERE id=%s", (r["id"],))
                deactivated += 1
        if deactivated:
            log.warning("停用 %s 个数据源：模型配置表里已无对应业务表", deactivated)

    shared = {t: k for t, k in token_map.items() if len(k) > 1}
    log.info("地块 %s 个，数据源 %s 个，共享表 %s 个，无 token %s 个，停用 %s 个",
             len(sites), len(src_rows), len(shared), len(no_token), deactivated)
    return {
        "sites": len(sites), "sources": len(src_rows), "deactivated": deactivated,
        "shared": {t: [f"{a}/{b}" for a, b in v] for t, v in shared.items()},
        "no_token": no_token, "skipped": skipped,
    }


def sync_points(conn, fs: Feishu, cfg) -> int:
    """点位主数据。只取展示需要的列，不碰 RTSP 地址与密码。"""
    now = dt.datetime.now()
    site_ids = {(r["std_site"], r["sub_site"]): r["id"]
                for r in db.query(conn, "SELECT id,std_site,sub_site FROM dash_site")}
    rows = []
    for it in fs.search_records(cfg.feishu.main_app_token, cfg.feishu.table_points,
                                page_size=cfg.sync.page_size):
        f = it["fields"]
        std = as_text(f.get("标准地块")) or ""
        sub = as_text(f.get("子地块")) or std
        # 只取展示需要的列。点位表的 link 字段含 rtsp://账号:密码@ip，绝不入库。
        rows.append({
            "record_id": it["record_id"],
            "point_code": (as_text(f.get("自动编号")) or "")[:64],
            "point_name": (as_text(f.get("摄像头名称")) or "")[:128],
            "site_id": site_ids.get((std, sub)),
            "std_site": std[:64], "sub_site": sub[:64],
            "scene": (as_text(f.get("摄像头场景分类")) or None),
            "rule_codes": None,
            "is_active": 1 if as_text(f.get("状态")) == "有效" else 0,
            "synced_at": now,
        })
    n = db.upsert(conn, "dash_point", rows,
                  update_cols=["point_code", "point_name", "site_id", "std_site",
                               "sub_site", "scene", "rule_codes", "is_active", "synced_at"])
    db.execute(conn, """
        UPDATE dash_site s SET point_count = (
            SELECT COUNT(*) FROM dash_point p
            WHERE p.site_id = s.id AND p.is_active = 1)
    """)
    log.info("点位 %s 行", len(rows))
    return len(rows)


def sync_owners(conn, fs: Feishu, cfg) -> int:
    """责任人配置。缺口就是管理层要的可行动指标，所以统计填充数。"""
    from ..mapping import as_people
    now = dt.datetime.now()
    sources = db.query(conn, """
        SELECT s.id, s.app_token, s.table_id,
               (SELECT ss.site_id FROM dash_source_site ss
                 WHERE ss.source_id = s.id ORDER BY ss.is_primary DESC LIMIT 1) AS site_id
          FROM dash_source s WHERE s.table_kind='owner' AND s.is_active=1
    """)
    rows, failed = [], 0
    for s in sources:
        try:
            recs = list(fs.search_records(s["app_token"], s["table_id"], page_size=100))
        except Exception as e:                    # noqa: BLE001
            log.warning("责任人表 %s 读取失败：%s", s["app_token"], e)
            failed += 1
            continue
        for it in recs:
            f = it["fields"]
            people = {
                "owner": as_people(f.get("责任人")),
                "reviewer": as_people(f.get("审核人")),
                "manager": as_people(f.get("专业经理")),
                "director": as_people(f.get("地块主任")),
                "proj_head": as_people(f.get("项目总")),
                "func_head": as_people(f.get("职能责任人")),
            }
            import json as _json
            chat = f.get("推送群组")
            rows.append({
                "source_id": s["id"], "site_id": s["site_id"],
                "scene": (as_text(f.get("场景分类")) or "未分类")[:32],
                **people,
                "chat_json": _json.dumps(chat, ensure_ascii=False) if chat else None,
                # 审核人不在升级链上，且实测全库从未填过，不计入
                "filled_cnt": sum(1 for k, v in people.items()
                                  if v and k != "reviewer"),
                "synced_at": now,
            })
    if rows:
        db.upsert(conn, "dash_site_owner", rows,
                  update_cols=["site_id", "owner", "reviewer", "manager", "director",
                               "proj_head", "func_head", "chat_json", "filled_cnt",
                               "synced_at"])
    log.info("责任人配置 %s 行，失败源 %s 个", len(rows), failed)
    return len(rows)


def sync_onboarding(conn, fs: Feishu, cfg) -> dict[str, Any]:
    """版本发布表 → 接入日期与在线状态。

    接入清单 = 版本发布表（机器已上报）∩ 模型配置表（有业务表 token）。
    只在版本发布表出现、模型配置里没有的，说明表还没建，要人工跟进。
    """
    rows = list(fs.search_records(cfg.feishu.main_app_token, cfg.feishu.table_releases,
                                 page_size=cfg.sync.page_size))
    reported: dict[tuple[str, str], dt.datetime | None] = {}
    for it in rows:
        f = it["fields"]
        std = as_text(f.get("标准地块")) or ""
        sub = as_text(f.get("子地块")) or std
        if not std:
            continue
        ms = as_number(f.get("上报时间"))
        when = dt.datetime.fromtimestamp(ms / 1000) if ms else None
        key = (std, sub)
        if key not in reported or (when and reported[key] and when < reported[key]):
            reported[key] = when

    known = {(r["std_site"], r["sub_site"]): r["id"]
             for r in db.query(conn, "SELECT id,std_site,sub_site FROM dash_site")}
    missing = [f"{a}/{b}" for (a, b) in reported if (a, b) not in known]

    # 版本发布表的「上报时间」是机器的持续心跳，不是接入日期，直接拿会把
    # 所有地块的接入日都填成今天，观察天数恒为 0。真正的接入日是该地块
    # 第一条巡检记录的日期；还没产生记录的，才退回用上报时间兜底。
    updated = db.execute(conn, """
        UPDATE dash_site s
          JOIN (SELECT site_id, DATE(MIN(src_created_at)) AS d
                  FROM dash_record WHERE site_id IS NOT NULL AND src_created_at IS NOT NULL
                 GROUP BY site_id) f ON f.site_id = s.id
           SET s.onboard_date = f.d
         WHERE s.onboard_date IS NULL OR s.onboard_date <> f.d
    """)
    for key, when in reported.items():
        sid = known.get(key)
        if sid and when:
            db.execute(conn,
                       "UPDATE dash_site SET onboard_date=%s WHERE id=%s "
                       "AND onboard_date IS NULL", (when.date(), sid))

    with_source = {r["site_id"] for r in db.query(
        conn, "SELECT DISTINCT site_id FROM dash_source_site")}
    reported_ids = {known[k] for k in reported if k in known}
    no_table = [f"{a}/{b}" for (a, b), i in known.items()
                if i in reported_ids and i not in with_source]

    log.info("已上报 %s 个地块，回填接入日期 %s 个，模型配置缺行 %s 个，缺业务表 %s 个",
             len(reported), updated, len(missing), len(no_table))
    return {"reported": len(reported), "onboard_filled": updated,
            "not_in_models": missing, "no_business_table": no_table}
