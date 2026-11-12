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
from ..mapping import Mapper, as_dt, as_number, as_text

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

    # 与完整主数据/授权快照一同提交。移除的地块不再可见。
    db.execute(conn, "UPDATE dash_site SET is_active=0")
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
    if skipped:
        raise RuntimeError(f"主数据表清单读取失败：{len(skipped)} 个源，保留上次快照")
    if src_rows:
        db.upsert(conn, "dash_source", src_rows, update_cols=["table_kind", "is_active"])

    src_ids = {(r["app_token"], r["table_id"]): r["id"]
               for r in db.query(conn, "SELECT id,app_token,table_id FROM dash_source")}
    live_sources = {(r["app_token"], r["table_id"]) for r in src_rows}
    for tok, keys in token_map.items():
        for (app_token, table_id), sid in src_ids.items():
            if app_token != tok or (app_token, table_id) not in live_sources:
                continue
            for i, key in enumerate(keys):
                if key in site_ids:
                    link_rows.append({"source_id": sid, "site_id": site_ids[key],
                                      "is_primary": 1 if i == 0 else 0})
    db.execute(conn, "DELETE FROM dash_source_site")
    if link_rows:
        db.upsert(conn, "dash_source_site", link_rows, update_cols=["is_primary"])

    # 模型配置里已经没有的 token，停用对应数据源。
    # 飞书那边会重组业务表（删旧建新），不停用的话这些源每轮都失败，
    # 作业永远是 partial，真正的故障会被噪声淹没。
    # 只在模型配置表完整读成功时才执行——读失败会抛异常走不到这里，
    # 不会误判「源表已清空」。
    deactivated = 0
    if not skipped:
        from ..hub_records import should_deactivate_source
        for r in db.query(conn, "SELECT id, app_token, table_id FROM dash_source WHERE is_active=1"):
            if should_deactivate_source(r["app_token"], r["table_id"], live_sources):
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
            # 「报错日志」和「最后检测时间」只在巡检失败时写，是故障信号
            # 不是健康信号——有值说明这个点位最近连不上，没值不代表它好。
            "err_log": (as_text(f.get("报错日志")) or "")[:512] or None,
            "err_at": as_dt(f.get("最后检测时间")),
            "is_active": 1 if as_text(f.get("状态")) == "有效" else 0,
            "synced_at": now,
        })
    seen = {r["record_id"] for r in rows}
    missing = [(r["record_id"],) for r in db.query(conn, "SELECT record_id FROM dash_point")
               if r["record_id"] not in seen]
    db.executemany(conn, "DELETE FROM dash_point WHERE record_id=%s", missing)
    n = db.upsert(conn, "dash_point", rows,
                  update_cols=["point_code", "point_name", "site_id", "std_site",
                               "sub_site", "scene", "rule_codes", "err_log", "err_at",
                               "is_active", "synced_at"])
    db.execute(conn, """
        UPDATE dash_site s SET point_count = (
            SELECT COUNT(*) FROM dash_point p
            WHERE p.site_id = s.id AND p.is_active = 1)
    """)
    log.info("点位 %s 行", len(rows))
    return len(rows)


def sync_owners(conn, fs: Feishu, cfg) -> int:
    """责任人配置。缺口就是管理层要的可行动指标，所以统计填充数。"""
    from ..mapping import as_people, as_open_ids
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
            src = {
                "owner": f.get("责任人"), "reviewer": f.get("审核人"),
                "manager": f.get("专业经理"), "director": f.get("地块主任"),
                "proj_head": f.get("项目总"), "func_head": f.get("职能责任人"),
            }
            people = {k: as_people(v) for k, v in src.items()}
            # open_id 是飞书免登唯一能对上的标识，姓名会重名也会改
            ids = {f"{k}_ids": as_open_ids(v) for k, v in src.items()}
            import json as _json
            chat = f.get("推送群组")
            rows.append({
                "source_id": s["id"], "site_id": s["site_id"],
                "scene": (as_text(f.get("场景分类")) or "未分类")[:32],
                **people, **ids,
                "chat_json": _json.dumps(chat, ensure_ascii=False) if chat else None,
                # 审核人不在升级链上，且实测全库从未填过，不计入
                "filled_cnt": sum(1 for k, v in people.items()
                                  if v and k != "reviewer"),
                "synced_at": now,
            })
    if failed:
        raise RuntimeError(f"责任人读取失败：{failed} 个源，保留上次授权快照")
    # 当前完整快照替换，移除已经删除的场景/责任人；与授权重建同一事务。
    db.execute(conn, "DELETE FROM dash_site_owner")
    if rows:
        db.upsert(conn, "dash_site_owner", rows,
                  update_cols=["site_id", "owner", "reviewer", "manager", "director",
                               "proj_head", "func_head", "owner_ids", "reviewer_ids",
                               "manager_ids", "director_ids", "proj_head_ids",
                               "func_head_ids", "chat_json", "filled_cnt", "synced_at"])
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
    latest: dict[tuple[str, str], tuple[dt.datetime | None, str]] = {}
    for it in rows:
        f = it["fields"]
        std = as_text(f.get("标准地块")) or ""
        sub = as_text(f.get("子地块")) or std
        if not std:
            continue
        ms = as_number(f.get("上报时间"))
        when = dt.datetime.fromtimestamp(ms / 1000) if ms else None
        ver = (as_text(f.get("当前版本")) or "")[:32]
        key = (std, sub)
        if key not in reported or (when and reported[key] and when < reported[key]):
            reported[key] = when
        # 上线判定取最新一次上报，接入日期取最早一次，两个口径不同
        if key not in latest or (when and latest[key][0] and when > latest[key][0]):
            latest[key] = (when, ver)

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

    # 上线标记：版本发布表里有上报记录才算上线。
    # 先全部清空再写，机器下线撤表时标记要跟着消失。
    db.execute(conn, "UPDATE dash_site SET cur_version=NULL, reported_at=NULL")
    online = 0
    for key, (when, ver) in latest.items():
        sid = known.get(key)
        if not sid:
            continue
        db.execute(conn, "UPDATE dash_site SET cur_version=%s, reported_at=%s WHERE id=%s",
                   (ver or None, when, sid))
        online += 1

    with_source = {r["site_id"] for r in db.query(
        conn, "SELECT DISTINCT site_id FROM dash_source_site")}
    reported_ids = {known[k] for k in reported if k in known}
    no_table = [f"{a}/{b}" for (a, b), i in known.items()
                if i in reported_ids and i not in with_source]

    log.info("已上报 %s 个地块，标记上线 %s 个，回填接入日期 %s 个，"
             "模型配置缺行 %s 个，缺业务表 %s 个",
             len(reported), online, updated, len(missing), len(no_table))
    return {"reported": len(reported), "online": online, "onboard_filled": updated,
            "not_in_models": missing, "no_business_table": no_table}


# 升级链上的五个角色。审核人不在链上，且实测全库从未填过，不授权。
GRANT_ROLES = [("owner_ids", "地块责任人"), ("manager_ids", "专业经理"),
               ("director_ids", "地块主任"), ("proj_head_ids", "项目总"),
               ("func_head_ids", "职能负责人")]


# 五个业务责任角色均按管辖地块全场景授权。
SITE_WIDE_ROLES = {"owner_ids", "manager_ids", "director_ids", "proj_head_ids", "func_head_ids"}


def owner_grant_specs(conn) -> dict[str, list[dict]]:
    """按 open_id 汇总责任范围；共享责任人表展开到其关联的全部有效地块。"""
    rows = db.query(conn, """
        SELECT DISTINCT ss.site_id, ow.scene, ow.owner_ids, ow.manager_ids,
               ow.director_ids, ow.proj_head_ids, ow.func_head_ids
          FROM dash_site_owner ow
          JOIN dash_source src ON src.id=ow.source_id AND src.is_active=1
          JOIN dash_source_site ss ON ss.source_id=src.id
          JOIN dash_site s ON s.id=ss.site_id AND s.is_active=1
    """)
    people: dict[str, dict[tuple, set[str]]] = {}
    for row in rows:
        for col, label in GRANT_ROLES:
            scene = None if col in SITE_WIDE_ROLES else (row["scene"] or "未分类")
            for oid in (row[col] or "").split(","):
                oid = oid.strip()
                if oid:
                    people.setdefault(oid, {}).setdefault((row["site_id"], scene), set()).add(label)
    result = {}
    for oid, scopes in people.items():
        # 同一人兼任多个角色时，地块全场景授权覆盖其较窄的场景授权。
        for sid, scene in list(scopes):
            if scene is not None and (sid, None) in scopes:
                scopes[(sid, None)].update(scopes.pop((sid, scene)))
        result[oid] = [{"site_id": sid, "scene": scene, "origin": "owner",
                        "role_label": "/".join(sorted(labels))}
                       for (sid, scene), labels in sorted(scopes.items(), key=lambda item: (item[0][0], item[0][1] or ""))]
    return result


def rebuild_owner_grants(conn) -> dict[str, Any]:
    """在 registry 事务内重建 owner 授权，保留人工与白名单授权。"""
    known = {r["open_id"]: r["id"] for r in db.query(
        conn, "SELECT id, open_id FROM dash_user WHERE open_id IS NOT NULL")}
    specs = owner_grant_specs(conn)
    wanted = [{"user_id": known[oid], **grant}
              for oid, grants in specs.items() if oid in known for grant in grants]
    db.execute(conn, "DELETE FROM dash_grant WHERE origin='owner'")
    if wanted:
        db.upsert(conn, "dash_grant", wanted, update_cols=["role_label"])
    result = {"grants": len(wanted), "users": len({r["user_id"] for r in wanted}),
              "not_yet_logged_in": len(set(specs) - set(known))}
    log.info("责任人授权重建：%s", result)
    return result


def grants_for_open_id(conn, open_id: str, user_id: int) -> int:
    """首次登录即时授权，和每日同步使用同一规则；重复调用也不产生 NULL 重复行。"""
    rows = [{"user_id": user_id, **grant} for grant in owner_grant_specs(conn).get(open_id, [])]
    with db.transaction(conn):
        db.execute(conn, "DELETE FROM dash_grant WHERE user_id=%s AND origin='owner'", (user_id,))
        if rows:
            db.upsert(conn, "dash_grant", rows, update_cols=["role_label"])
    return len(rows)


def sync_admin_group(conn, fs: Feishu, cfg) -> dict[str, Any]:
    """在 registry 事务内替换完整群成员快照。人工管理员角色不在这里修改。"""
    chat_id = cfg.feishu.admin_chat_id
    members = fs.chat_members(chat_id) if chat_id else []
    now = dt.datetime.now()
    rows = [{"chat_id": chat_id, "open_id": m["member_id"],
             "name": (m.get("name") or "")[:64], "synced_at": now} for m in members]
    # 先完整读取成功再替换，接口失败不能当作全员退群。
    db.execute(conn, "DELETE FROM dash_admin_group_member")
    if rows:
        db.upsert(conn, "dash_admin_group_member", rows, update_cols=["name", "synced_at"])
    existing = db.scalar(conn, "SELECT COUNT(*) FROM dash_user u "
                        "WHERE u.is_active=1 AND EXISTS (SELECT 1 FROM dash_admin_group_member g "
                        "WHERE g.open_id=u.open_id)")
    result = {"enabled": bool(chat_id), "members": len(rows), "existing_accounts": existing}
    log.info("管理员群同步：%s", result)
    return result


def apply_whitelist(conn) -> int:
    """白名单展开成 allow 授权，保留 manual 本地人工授权。

    白名单按 open_id 记，人可能还没登录过看板（那时还没有 user_id），
    所以这里只处理已经有账号的；没账号的等他首次登录时一并补上。
    """
    rows = db.query(conn, """
        SELECT w.open_id, w.site_id, w.scene, w.role_label, u.id AS user_id
          FROM dash_whitelist w
          JOIN dash_user u ON u.open_id = w.open_id
         WHERE w.is_active = 1
    """)
    db.execute(conn, "DELETE FROM dash_grant WHERE origin='allow'")
    if rows:
        db.upsert(conn, "dash_grant",
                  [{"user_id": r["user_id"], "site_id": r["site_id"], "scene": r["scene"],
                    "origin": "allow", "role_label": r["role_label"]} for r in rows],
                  update_cols=["role_label"])
    log.info("白名单授权 %s 条", len(rows))
    return len(rows)


def whitelist_for_open_id(conn, open_id: str, user_id: int) -> int:
    """首次登录时把白名单里属于这个人的条目补成授权。"""
    rows = db.query(conn, "SELECT site_id, scene, role_label FROM dash_whitelist "
                          "WHERE open_id=%s AND is_active=1", (open_id,))
    if rows:
        db.upsert(conn, "dash_grant",
                  [{"user_id": user_id, "site_id": r["site_id"], "scene": r["scene"],
                    "origin": "allow", "role_label": r["role_label"]} for r in rows],
                  update_cols=["role_label"])
    return len(rows)


def sync_geo(conn, fs: Feishu, cfg) -> dict[str, Any]:
    """从「各项目、城市公司位置地图」表取地块坐标。

    这张表的「位置」是飞书地理位置字段（type 22），带 location 经纬度、
    行政区和地址，130 行 100% 覆盖。匹配键是「标准化名称」，实测和我们的
    子地块/标准地块名 47/47 精确命中，不需要模糊匹配。

    之前一度考虑地理编码，实测不可用：10 个楼盘名只有 1 个对，其余匹配到
    动车段、翠湖公园甚至大理祥云县。有这张权威表就不该猜。
    """
    rows = list(fs.search_records(cfg.feishu.geo_app_token, cfg.feishu.table_geo,
                                 page_size=cfg.sync.page_size))
    geo: dict[str, dict] = {}
    for it in rows:
        f = it["fields"]
        name = (as_text(f.get("标准化名称")) or "").strip()
        loc = f.get("位置") or {}
        if not name or not isinstance(loc, dict) or not loc.get("location"):
            continue
        try:
            lng, lat = (float(x) for x in loc["location"].split(","))
        except (ValueError, AttributeError):
            continue
        geo[name] = {"lng": lng, "lat": lat,
                     "district": (as_text(f.get("所属行政区")) or "")[:32] or None}

    sites = db.query(conn, "SELECT id, std_site, sub_site FROM dash_site")
    hit, miss = 0, []
    for s in sites:
        g = geo.get(s["sub_site"]) or geo.get(s["std_site"])
        if not g:
            miss.append(s["sub_site"])
            continue
        db.execute(conn, "UPDATE dash_site SET lng=%s, lat=%s, district=%s, "
                         "geo_source='feishu' WHERE id=%s "
                         "AND (geo_source IS NULL OR geo_source='feishu')",
                   (g["lng"], g["lat"], g["district"], s["id"]))
        hit += 1
    log.info("地块坐标：源表 %s 个名称，命中 %s 个地块，未命中 %s 个",
             len(geo), hit, len(miss))
    return {"source_names": len(geo), "matched": hit, "unmatched": len(miss),
            "unmatched_names": miss[:20]}


def sync_scene_map(conn, fs: Feishu, cfg) -> dict[str, Any]:
    """场景枚举从飞书单选字段自动同步。

    权威来源是巡检点位表「摄像头场景分类」的单选选项——飞书单选写入不存在
    的值会自动建选项，所以这个列表就是现实中在用的全集。巡检规则表的
    「摄像头位置分类」选项与它一致，互为印证。

    场景会增加：2026-09 商业地块接入时多了「商场外围车占道」「商场违停电动车」，
    硬编码四类就会把它们判成 unknown，场景分布里凭空出现一条 unknown。

    只增不删。选项从飞书删掉时，历史记录里那个值还在；删掉映射会让
    那批历史记录变成 unknown，比留着一条用不上的规则糟得多。
    """
    d = fs.call("GET", f"/bitable/v1/apps/{cfg.feishu.main_app_token}"
                       f"/tables/{cfg.feishu.table_points}/fields",
                params={"page_size": 200})
    opts: list[str] = []
    for f in d.get("items", []):
        if f["field_name"] == "摄像头场景分类":
            opts = [o["name"] for o in (f.get("property") or {}).get("options", [])
                    if o.get("name")]
            break
    if not opts:
        log.warning("没读到「摄像头场景分类」的选项，场景映射保持不动")
        return {"options": 0, "added": 0}

    known = {r["pattern"] for r in db.query(
        conn, "SELECT pattern FROM dash_status_map WHERE field='scene'")}
    new = [o for o in opts if o not in known]
    if new:
        db.upsert(conn, "dash_status_map",
                  [{"field": "scene", "match_type": "exact", "pattern": o,
                    "std_value": o, "priority": 10,
                    "note": "自动同步于点位表单选选项"} for o in new],
                  update_cols=["std_value", "note"])
        log.info("场景映射新增 %s 个：%s", len(new), "、".join(new))

    # 责任人配置缺口：新场景在业务表的责任人表里没有对应行，
    # 那个场景的告警就找不到接收人，升级机制也起不来。
    # 只看已上线且有业务表的地块。没上线的地块本来就还没配责任人，
    # 混进来会把真正要处理的缺口淹掉——实测不加这层过滤是 49 个，
    # 其中大部分是盛唐城 D1/E1 这类还没接入的。
    gaps = db.query(conn, """
        SELECT s.sub_site, p.scene, COUNT(*) AS points
          FROM dash_point p JOIN dash_site s ON s.id = p.site_id
         WHERE p.scene IS NOT NULL AND p.scene <> ''
           AND p.is_active = 1
           AND s.reported_at IS NOT NULL
           AND s.id IN (SELECT site_id FROM dash_source_site)
           AND NOT EXISTS (SELECT 1 FROM dash_site_owner o
                            WHERE o.site_id = p.site_id AND o.scene = p.scene)
         GROUP BY s.sub_site, p.scene ORDER BY points DESC
    """)
    if gaps:
        log.warning("责任人配置缺 %s 个「地块×场景」组合，这些场景的告警没有接收人：%s",
                    len(gaps),
                    "；".join(f"{g['sub_site']}/{g['scene']}({g['points']}点位)"
                              for g in gaps[:5]))
    return {"options": len(opts), "added": len(new),
            "owner_gaps": [{"site": g["sub_site"], "scene": g["scene"],
                            "points": g["points"]} for g in gaps]}


# 归类列与它们的原始值列、映射字段名
RECLASS = [
    ("dash_record", "scene", "std_scene", "scene"),
    ("dash_record", "ai_verdict", "std_ai_verdict", "ai_verdict"),
    ("dash_record", "review_verdict", "std_review", "review"),
    ("dash_record", "raw_status", "std_status", "status"),
    ("dash_order", "raw_status", "std_status", "order_status"),
]


def reclassify(conn) -> dict[str, int]:
    """按当前映射规则重算历史行的归类结果。

    归类结果是写死在行里的，映射规则变了不会自动追溯。场景新增时
    ——「商场外围车占道」那次——规则加上了，但已入库的 6 行还是 unknown，
    场景分布里凭空挂着一条 unknown。每轮同步跑一次，几百毫秒的事，
    省掉「改了规则记得手工刷一遍」这条没人会记住的约定。

    只改归类列，不碰原始值。原始值是飞书那边的事实，任何时候都不该改。
    """
    from ..mapping import Mapper
    m = Mapper.load(conn)
    out: dict[str, int] = {}
    for table, raw_col, std_col, field in RECLASS:
        rows = db.query(conn, f"SELECT id, {raw_col} AS r, {std_col} AS s "
                              f"FROM {table} WHERE {raw_col} IS NOT NULL")
        bad = []
        for x in rows:
            want = m.map(field, x["r"], default="unknown")
            if want != x["s"]:
                bad.append((want, x["id"]))
        if bad:
            for i in range(0, len(bad), 500):
                db.executemany(conn, f"UPDATE {table} SET {std_col}=%s WHERE id=%s",
                               bad[i:i + 500])
            out[f"{table}.{std_col}"] = len(bad)
            log.info("重算归类 %s.%s：%s 行", table, std_col, len(bad))
    # 重算过程中遇到的未知值也记下来，和同步时一个口径
    m.flush_unknowns(conn)
    return out
