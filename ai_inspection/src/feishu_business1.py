"""飞书业务封装方法（继承自 FeishuAPI）

WHY: 业务封装集中放在这里，避免 feishu_api.py 超过 300 行限制。
     这些方法都依赖 FieldIds / 业务常量，所以放在同一包。
"""
from __future__ import annotations

from src.feishu_api import FeishuAPI, FeishuError
from src.feishu_constants import (
    FIELDS,
    POINT_STATUS_ACTIVE,
    RECORD_TYPE_SCREENSHOT,
)
from src.utils import get_logger

log = get_logger("feishu.business")


# ─── 业务方法（直接绑定到 FeishuAPI 类）─────────────────────


def get_active_points_for_units(api: FeishuAPI, unit_names: list[str]) -> list[dict]:
    """按单位名称 + 状态=有效 查点位

    飞书 list 接口不返回 link 字段内容（只返回 id），所以在 list 阶段
    用飞书 filter 公式（CurrentValue.[巡检单位]="单位名"）过滤，比在
    Python 里后过滤可靠。状态字段未设时默认视为有效。

    飞书 filter 公式语法：CurrentValue.[字段名]="值"
    """
    if not unit_names:
        return []
    # Step 1: 查单位记录
    if len(unit_names) == 1:
        unit_filter = f'CurrentValue.[单位名称]="{unit_names[0]}"'
    else:
        name_conds = ",".join([f'CurrentValue.[单位名称]="{n}"' for n in unit_names])
        unit_filter = f"OR({name_conds})"
    unit_records = api.list_records(
        api._cfg.tables.units, filter_expr=unit_filter,
    )
    if not unit_records:
        log.warning("按名称 %s 未找到任何单位", unit_names)
        return []

    # Step 2: 拉点位（飞书 filter 公式：录制类型=截图 + 巡检单位=单位名）
    # 状态过滤在 Python 侧处理（飞书 filter 中 status 为空值可能匹配空记录）
    unit_name_conds = "OR(" + ",".join(
        [f'CurrentValue.[巡检单位]="{n}"' for n in unit_names]
    ) + ")"
    type_filter = f'CurrentValue.[录制类型]="截图"'
    points_filter = f"AND({unit_name_conds},{type_filter})"
    all_points = api.list_records(
        api._cfg.tables.points, filter_expr=points_filter, page_size=500,
    )
    results: list[dict] = []
    for p in all_points:
        # 状态过滤：未设或=有效 都算有效
        status = p.get("fields", {}).get(FIELDS.F_POINTS_STATUS)
        if status and status not in (POINT_STATUS_ACTIVE,):
            continue
        results.append(p)
    log.info("按单位 %s 查到 %d 个有效点位", unit_names, len(results))
    return results


def get_rules_by_ids(api: FeishuAPI, rule_ids: list[str]) -> dict[str, dict]:
    """批量查规则，返回 {rule_id: record}"""
    if not rule_ids:
        return {}
    all_rules = api.list_records(api._cfg.tables.rules, page_size=500)
    return {r["record_id"]: r for r in all_rules if r["record_id"] in rule_ids}


def get_latest_record_for_point_rule(
    api: FeishuAPI, point_id: str, rule_id: str,
) -> dict | None:
    """查同点位+同规则的最新一条记录

    飞书 filter 公式语法：AND(CurrentValue.[字段名]="值", ...)
    """
    record_filter = (
        f'AND(CurrentValue.[巡检点位]="{point_id}",'
        f'CurrentValue.[巡检规则]="{rule_id}")'
    )
    sort = [{"field_name": FIELDS.F_REC_AUTO, "desc": True}]
    records = api.list_records(
        api._cfg.tables.records, filter_expr=record_filter,
        sort=sort, page_size=1,
    )
    return records[0] if records else None


def get_existing_workorder_record_ids(api: FeishuAPI) -> set[str]:
    """查所有已建工单对应的 record_id 集合（用于工单去重）

    WHY: 同一 record_id 全局只建一次工单（架构 §4.3）。
    """
    all_orders = api.list_records(api._cfg.tables.orders, page_size=500)
    ids: set[str] = set()
    for o in all_orders:
        link = o.get("fields", {}).get(FIELDS.F_ORD_RECORD)
        if not link:
            continue
        for item in link:
            if isinstance(item, dict) and item.get("record_id"):
                ids.add(item["record_id"])
    return ids


def mark_point_inactive(api: FeishuAPI, point_id: str, reason: str) -> None:
    """标记点位为无效（连续 RTSP 失败时调用）"""
    try:
        api.update_record(api._cfg.tables.points, point_id, {
            FIELDS.F_POINTS_STATUS: "无效",
        })
        log.warning("点位 %s 已标记为无效，原因: %s", point_id, reason)
    except FeishuError as e:
        log.error("标记点位 %s 无效失败: %s", point_id, e)


def get_table_revision(api: FeishuAPI, table_id: str) -> int:
    """查表的 revision 字段（多维表版本号）

    WHY: 飞书表每次有变更（新增/删除/修改记录），revision 单调递增。
         inspector.py 监控这个字段可在数据变更时不重启进程地热重载。

    :param api: FeishuAPI 实例
    :param table_id: 表 ID（如 "tblAy24TaPvMEoNQ"）
    :return: 当前 revision（int）
    :raises FeishuError: API 调用失败
    """
    return api.get_table_revision(table_id)
