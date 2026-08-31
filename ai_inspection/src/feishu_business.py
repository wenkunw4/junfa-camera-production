"""飞书业务封装方法（继承自 FeishuAPI）

WHY: 业务封装集中放在这里，避免 feishu_api.py 超过 300 行限制。
     这些方法都依赖 FieldIds / 业务常量，所以放在同一包。
"""
from __future__ import annotations

import json
import time
from typing import Any

from src.feishu_api import FeishuAPI, FeishuClientError, FeishuError
from src.feishu_constants import (
    FIELDS,
    POINT_STATUS_ACTIVE,
    RECORD_TYPE_SCREENSHOT,
    AI_VIOLATION,
)
from src.utils import get_logger

log = get_logger("feishu.business")


# ─── BUG 33 修法: get_latest 缓存层 + 飞书 filter 公式 ─────────
# 王大人 2026-07-08 10:20 拍板: 14 个点位 get_latest 60s 超时 → 拉整个 records 表
# 慢 (200-290s/单调用)。新策略:
#   1) 飞书 filter 公式精确过滤 (point_auto + rule_auto + AI判定结果=违规)
#   2) sort 倒序 + page_size=1 (只拿最新一条)
#   3) 5 分钟 TTL 跨周期缓存 (同点位短期内历史不变)
#   4) filter 失败 fallback 全表扫描 (降级, 不丢工单)
# 复现: 14 个点位 × 60s 超时 = 14 分钟 NOOP, 所有工单丢失
_HISTORY_CACHE_TTL_SEC = 300  # 5 分钟跨周期
_history_cache: dict[tuple[str, str], tuple[float, dict | None]] = {}
# sort 失败时的飞书错误码 (v1 API InvalidSort)
_SORT_INVALID_CODE = "1254016"


def _build_history_filter_expr(point_auto: str, rule_auto: str) -> str:
    """BUG 33 修法: 构造飞书 filter 公式精确过滤 records 表

    新 records 表 F_REC_POINT / F_REC_RULE 是文本字段 (存 points.自动编号 /
    rules.规则编码)。AI 判定结果=违规 是 v2.5.7 王大人拍板。
    """
    parts: list[str] = []
    if point_auto:
        parts.append(f'CurrentValue.[巡检点位]="{point_auto}"')
    if rule_auto:
        parts.append(f'CurrentValue.[巡检规则]="{rule_auto}"')
    parts.append('CurrentValue.[AI判定结果]="违规"')
    return f"AND({','.join(parts)})"


def invalidate_history_cache(point_id: str = "", rule_id: str = "") -> None:
    """BUG 33 修法: 显式失效缓存

    写入新 records 后调用, 让下一次 get_latest 重新查飞书。
    - point_id="" + rule_id="" → 失效全部
    - point_id="X" + rule_id="" → 失效该点位全部规则
    - point_id="X" + rule_id="Y" → 失效该点位+该规则

    注: 5 分钟 TTL 也会自然失效; 显式失效用于 "刚写完就查" 的场景。
    """
    if not point_id:
        _history_cache.clear()
        return
    if not rule_id:
        keys_to_del = [k for k in _history_cache if k[0] == point_id]
        for k in keys_to_del:
            _history_cache.pop(k, None)
        return
    _history_cache.pop((point_id, rule_id), None)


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
    point_auto: str = "",
    rule_auto: str = "",
) -> dict | None:
    """查同点位+同规则的最新一条历史记录

    v2.5.24+ 王大人 BUG 33 拍板 (2026-07-08 10:20):
    1) 飞书 filter 公式精确过滤 (point_auto + rule_auto + AI判定结果=违规)
       - 代替 v2.4.38 拉整个 records 表 (200-290s/单调用 → 60s 超时不够)
       - 精确过滤后单调用 200-500ms
    2) sort 倒序 + page_size=1 (只拿最新一条)
       - 代替 v2.4.38 page_sizes=[1,10,50,500] 4 次循环
       - 1254016 InvalidSort 时 fallback 不带 sort
    3) 5 分钟 TTL 跨周期缓存
       - 同点位短期内历史不变, 缓存避免重复查
       - key = (point_id, rule_id), value = (timestamp, history_dict)
    4) 降级保留
       - filter 失败时 fallback 全表扫描 (v2.4.38 老逻辑)
       - 保证不丢工单

    v2.5.5+ 王大人: 新小区 records 表 F_REC_POINT/F_REC_RULE 是文本字段,
    存的是 points.自动编号 / rules.规则编码, 不是 record_id.
    所以匹配时要兼容两种格式:
    - 老 records 表 (type=18 link 字段): 用 _extract_link_ids 拿 record_ids
    - 新 records 表 (type=1 文本): 直接用 point_auto / rule_auto 字符串匹配

    :param point_auto: points.自动编号 (新表匹配用)
    :param rule_auto:  rules.规则编码 (新表匹配用)
    """
    # BUG 33 修法: 缓存层 (5 分钟 TTL 跨周期)
    cache_key = (point_id, rule_id)
    cached = _history_cache.get(cache_key)
    if cached is not None and time.monotonic() - cached[0] < _HISTORY_CACHE_TTL_SEC:
        log.debug("BUG 33: get_latest 缓存命中 point=%s rule=%s", point_id, rule_id)
        return cached[1]

    records: list[dict] = []
    # BUG 33 修法: 飞书 filter 公式精确过滤
    filter_expr = _build_history_filter_expr(point_auto, rule_auto)
    sort_expr = '[{"field_name":"AI判定结果","desc":false}]'
    try:
        records = api.list_records(
            api._cfg.tables.records,
            filter_expr=filter_expr,
            sort=sort_expr,
            page_size=1,  # BUG 33: 倒序只拿最新一条
        )
    except FeishuClientError as e:
        # BUG 33 修法: 1254016 InvalidSort → fallback 不带 sort
        if _SORT_INVALID_CODE in str(e):
            log.debug("BUG 33: sort 1254016 不支持, fallback 无 sort")
            records = api.list_records(
                api._cfg.tables.records,
                filter_expr=filter_expr,
                page_size=1,
            )
        else:
            # 降级: filter 失败, fallback 全表扫描
            log.warning("BUG 33: get_latest filter 失败, fallback 全表扫描: %s", e)
            records = api.list_records(api._cfg.tables.records, page_size=500)
    except Exception as e:
        # 降级: filter 失败, fallback 全表扫描
        log.warning("BUG 33: get_latest filter 失败, fallback 全表扫描: %s", e)
        records = api.list_records(api._cfg.tables.records, page_size=500)

    # Python 侧兑底: 兼容老 records 表 (link 字段) + 过滤其他点位
    result: dict | None = None
    for r in reversed(records):
        fields = r.get("fields", {})
        # 老 records 表 (link 字段): 拿 record_ids 数组
        point_ids = _extract_link_ids(fields.get(FIELDS.F_REC_POINT))
        rule_ids = _extract_link_ids(fields.get(FIELDS.F_REC_RULE))

        # point 匹配: 老 link (record_id) 或 新文本 (point_auto) 任一命中
        point_match = point_id in point_ids
        if not point_match and point_auto:
            point_match = fields.get(FIELDS.F_REC_POINT, "") == point_auto
        # rule 匹配: 老 link (record_id) 或 新文本 (rule_auto) 任一命中
        rule_match = rule_id in rule_ids
        if not rule_match and rule_auto:
            rule_match = fields.get(FIELDS.F_REC_RULE, "") == rule_auto

        if point_match and rule_match:
            result = r
            break

    # BUG 33 修法: 写入缓存 (含 None 结果, 避免重复查不存在的历史)
    _history_cache[cache_key] = (time.monotonic(), result)
    if result is None:
        log.debug(
            "BUG 33: 点位 %s + 规则 %s 未找到违规历史 (point_auto=%s, rule_auto=%s)",
            point_id, rule_id, point_auto, rule_auto,
        )
    else:
        log.debug(
            "BUG 33: 点位 %s + 规则 %s 最新违规记录=%s (point_auto=%s, rule_auto=%s)",
            point_id, rule_id, result.get("record_id"), point_auto, rule_auto,
        )
    return result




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


def _extract_link_ids(link: Any) -> list[str]:
    """从飞书 link 字段中提取所有 record_id 列表

    飞书 list/get 接口的 link 字段返回结构:
    - [{'record_ids': ['xxx'], 'text_arr': ['name'], 'table_id': '...'}]
    """
    if not link:
        return []
    if isinstance(link, list):
        ids = []
        for item in link:
            if isinstance(item, dict):
                rids = item.get("record_ids")
                if isinstance(rids, list):
                    ids.extend(rids)
                elif item.get("record_id"):
                    ids.append(item["record_id"])
            elif isinstance(item, str):
                ids.append(item)
        return ids
    if isinstance(link, dict):
        rids = link.get("record_ids")
        if isinstance(rids, list):
            return rids
        if link.get("record_id"):
            return [link["record_id"]]
    if isinstance(link, str):
        return [link]
    return []
