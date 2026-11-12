"""飞书业务封装方法（继承自 FeishuAPI）

WHY: 业务封装集中放在这里，避免 feishu_api.py 超过 300 行限制。
     这些方法都依赖 FieldIds / 业务常量，所以放在同一包。
"""
from __future__ import annotations

import json
import re
import time
from typing import Any

from src.feishu_api import FeishuAPI, FeishuError
from src.feishu_constants import (
    FIELDS,
    MODEL_STATUS_ACTIVE,
    POINT_STATUS_ACTIVE,
    POINT_STATUS_INACTIVE,
    RECORD_TYPE_SCREENSHOT,
    RELEASE_ENABLED_YES,
    REVIEW_TRACKING,
    RULE_STATUS_INACTIVE,
)
from src.utils import get_logger

log = get_logger("feishu.business")


def _quote(value: str) -> str:
    """把值嵌进飞书 filter 公式的双引号里，不安全则返回空串

    飞书没有文档化的公式转义语法，含 " 或 \\ 的值没法安全内联。
    这类值一律返回 ""，调用方据此**放弃服务端 filter、降级为全表 + Python 侧过滤**。

    这不是 SQL 注入那种静默风险：公式畸形时飞书直接回非零 code，
    list_records 抛错，点位加载整体失败 —— 响亮但致命，所以必须挡住。
    """
    v = str(value)
    if '"' in v or "\\" in v:
        return ""
    return f'"{v}"'


# ─── 业务方法（直接绑定到 FeishuAPI 类）─────────────────────


def get_active_points_for_site(
    api: FeishuAPI, site_name: str, sub_plot: str = "",
) -> list[dict]:
    """按（标准地块, 子地块）拉本机要巡检的点位，包括无效点位。

    函数名保留以兼容现有调用方。「状态」表示取图结果，不再是调度开关；
    无效点位仍按原频率截图，取图成功后自动恢复有效。

    v2.7 换表 + 换匹配方式（原 get_active_points_for_units）：
    旧版拿 f"{地块}秩序,{地块}环境" 去点位表的「巡检单位」link 字段做等值匹配，
    还要先查一遍单位表当存在性闸门（查完结果直接丢掉）。新点位表把
    「标准地块」「子地块」做成两个单选，单位表就此彻底退出查询链路。

    **子地块严格精确相等，空只配空。**
    逸天峰拆成「逸天峰2地块」「逸天峰3地块」两台机器，模糊匹配会让一台
    抢走另一台的摄像头 —— 宁可拉空（有响亮的 ERROR 日志）也不要串地块。

    子地块**不进飞书公式**：飞书 filter 里 CurrentValue.[子地块]="" 对空单选
    的行为不可靠，而"空对空成立"正是这里的核心语义。标准地块已经把 137 个
    地块收敛到一个，回来的行数很小，Python 侧再比一次代价可以忽略。

    录制类型在 Python 侧比，沿用既有的"空值 = 通过"约定。
    """
    site_name = str(site_name or "").strip()
    sub_plot = str(sub_plot or "").strip()
    if not site_name:
        log.error("未配置 site_name（标准地块），无法拉取点位")
        return []

    quoted = _quote(site_name)
    if quoted:
        filter_expr = f"CurrentValue.[{FIELDS.F_POINTS_PLOT}]={quoted}"
    else:
        # 地块名含引号（理论上不该出现，137 个单选值都是正常中文），
        # 降级为全表扫 + Python 侧过滤，行为一致只是慢。
        log.warning("标准地块 %r 含引号，无法构造 filter 公式，降级全表扫描", site_name)
        filter_expr = None

    raw = api.list_records(
        api._cfg.tables.points, filter_expr=filter_expr, page_size=500,
    )
    if filter_expr is None:
        raw = [
            r for r in raw
            if _cell_text(r.get("fields", {}), FIELDS.F_POINTS_PLOT) == site_name
        ]

    results: list[dict] = []
    for p in raw:
        f = p.get("fields", {})
        # 子地块：严格相等，"" == "" 成立
        if _cell_text(f, FIELDS.F_POINTS_SUBPLOT) != sub_plot:
            continue
        # 录制类型：未设视为通过（新表里该字段可能整列没填）
        rec_type = _cell_text(f, FIELDS.F_POINTS_RECORD_TYPE)
        if rec_type and rec_type != RECORD_TYPE_SCREENSHOT:
            continue
        # ⭐ 在装载处就把公式字段拍平成字符串。
        # 飞书把 link 从文本改成公式(20) 之后，它回的是
        # [{"type":"text","text":"rtsp://..."}]。下游有两条消费路径
        # （老的 _inspect_point_locked 和流水线 capture worker），v2.7 只在其中
        # 一条加了 _link_text，另一条继续裸取 —— 结果生产上 ffmpeg 收到个 list，
        # 报 "expected str, bytes or os.PathLike object, not list"，
        # 而报错信息完全指不到根因。
        # 与其指望每个消费点都记得转换，不如让它们**永远拿不到 list**。
        if FIELDS.F_POINTS_LINK in f:
            f[FIELDS.F_POINTS_LINK] = _cell_text(f, FIELDS.F_POINTS_LINK)
        results.append(p)

    # 0 命中是"严格匹配"最常见的表现形式，日志必须直说是哪一环空的，
    # 否则现场只会看到"程序起来了但什么都不干"。
    if not raw:
        log.error(
            "标准地块 %r 在点位表 %s 里 0 行 —— 检查 feishu.tables.points 是否已指向"
            "新表，以及 site_name 是否与「标准地块」单选值完全一致",
            site_name, api._cfg.tables.points,
        )
    elif not results:
        log.error(
            "标准地块 %r 有 %d 行，但按 子地块=%r / 录制类型 过滤后 0 个可巡检点位"
            " —— 最常见的原因是 config.yaml 的 sub_plot 没配或配错",
            site_name, len(raw), sub_plot,
        )
    else:
        log.info(
            "地块 (%s, %s) 命中 %d/%d 个可巡检点位（含无效点位）",
            site_name, sub_plot or "无子地块", len(results), len(raw),
        )
    return results


def extract_rule_code(cell: Any) -> str:
    """把点位表「巡检规则」(查找引用 19) 单元格抹平成规则编码字符串

    v2.7 起点位表用查找引用直接产出**规则编码文本**（如 "20260624003"），
    不再是 link(18) 的 record_id。已知单元格形态：
      [{"number": "20260624003", "sequence": "3"}]   ← 最常见
      [{"text": "20260624003", "type": "text"}]
      {"value": [ ...上面两种... ]}
      "20260624003" / 20260624003 / 20260624003.0
      None / []

    规则表自己的「规则编码」是自动编号(1005)，**也走这个函数**归一化 ——
    两边口径必须一致，否则 "20260624003" 和 20260624003 会匹配不上。
    """
    if cell is None:
        return ""
    if isinstance(cell, dict):
        cell = cell.get("value", cell)
    items = cell if isinstance(cell, list) else [cell]
    for item in items:
        val: Any = None
        if isinstance(item, dict):
            val = item.get("number") or item.get("text")
            if val is None:
                arr = item.get("text_arr")
                if isinstance(arr, list) and arr:
                    val = arr[0]
        else:
            val = item
        if val is None:
            continue
        if isinstance(val, float) and val.is_integer():
            val = int(val)
        text = str(val).strip()
        # 飞书偶尔把自动编号回成 "20260624003.0"
        if text.endswith(".0") and text[:-2].isdigit():
            text = text[:-2]
        if text:
            return text
    return ""


def get_rules_by_codes(api: FeishuAPI, codes: set[str]) -> dict[str, dict]:
    """按「规则编码」文本批量取规则，返回 {规则编码: record}

    v2.7 换键（原 get_rules_by_ids 按 record_id）：点位表的「巡检规则」现在
    是文本编码，不再有 record_id 可用。

    规则表只有十来行，继续全表扫。

    **尊重规则表「状态」**：只有显式 "无效" 才停用，空值和其他值一律放行。
    今天的代码完全无视这个字段，等于停用一条规则的唯一办法是删行。
    不做"非有效即停用"是因为该字段的选项里混进了 "仅记录违规" 这类脏值，
    从严会把线上正在用的规则误杀。
    """
    if not codes:
        return {}
    all_rules = api.list_records(api._cfg.tables.rules, page_size=500)
    out: dict[str, dict] = {}
    for r in all_rules:
        f = r.get("fields", {})
        code = extract_rule_code(f.get(FIELDS.F_RULES_AUTO))
        if not code or code not in codes:
            continue
        status = _cell_text(f, FIELDS.F_RULES_STATUS)
        if status == RULE_STATUS_INACTIVE:
            log.warning(
                "规则 %s(%s) 状态=无效，已停用，关联点位本轮将被跳过",
                code, _cell_text(f, FIELDS.F_RULES_SCENE),
            )
            continue
        out[code] = r
    missing = codes - out.keys()
    if missing:
        log.warning(
            "规则编码 %s 在规则表里查不到或已停用（规则表共 %d 行）",
            sorted(missing), len(all_rules),
        )
    return out


# ─── v2.6 大模型配置远端化 ──────────────────────────────────

#: API KEY 单元格的分隔符。运营粘贴时逗号/中文逗号/分号/换行混用都能拆。
_KEY_SPLIT_RE = re.compile(r"[,，;；\r\n]+")


def _split_api_keys(raw: Any) -> list[str]:
    """把 API KEY 单元格拆成 KEY 池：去空白、去重、保序

    WHY 放在这一层：分隔符是"表格录入约定"，属于飞书侧的事；
    config.with_overrides() 只接归一化后的 list，不关心单元格长什么样。
    """
    out: list[str] = []
    seen: set[str] = set()
    for part in _KEY_SPLIT_RE.split(str(raw or "")):
        key = part.strip()
        if key and key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _cell_text(fields: dict, name: str) -> str:
    """取文本/单选单元格的字符串值

    飞书单选返回 str；文本字段在部分 API 版本下会返回
    [{"type":"text","text":"..."}] 形式，这里一并抹平。
    """
    val = fields.get(name)
    if val is None:
        return ""
    if isinstance(val, list):
        parts = []
        for item in val:
            if isinstance(item, dict):
                parts.append(str(item.get("text", "")))
            else:
                parts.append(str(item))
        return "".join(parts).strip()
    return str(val).strip()


def get_ai_provider_override(
    api: FeishuAPI, site_name: str, sub_plot: str = "",
) -> dict[str, Any] | None:
    """按（标准地块, 子地块）读本机的大模型配置；无可用配置返回 None

    :param site_name: 本机标准地块（来自 AppConfig.plot_key）
    :param sub_plot:  本机子地块，空串表示"无子地块"
    :return: 归一化 dict（英文键），或 None 表示应回落本地配置

    匹配规则（方案定稿 §4，v2.7 扩成二元组）：
    - **精确相等**，不做前缀匹配。137 个地块中「俊发城芙蓉苑」是
      「俊发城芙蓉苑公寓」的前缀，前缀匹配会让后者同时命中两行。
    - v2.7: 子地块一并参与匹配，且同样精确相等（空只配空），
      口径与 get_active_points_for_site 保持一致 —— 两处不一致就会出现
      "拉到了点位却拿不到模型配置"这种最难查的半瘫状态。
    - 没有"全局默认行"：表里没有本地块 = 本机不受远端管，用本地值。
    - 状态=无效 → 该地块单独退出远端配置（就地回滚的开关，不影响其他地块）。

    本函数只负责"读表 + 归一化"，不做合法性校验 ——
    身份字段齐全、https、数值范围等由 AIProviderConfig.with_overrides() 判定。
    """
    table = api._cfg.tables.models
    if not table:
        return None                       # 未配置该表 → 特性关闭
    if not site_name:
        log.warning("v2.6: 未能确定本机地块名，跳过远端大模型配置")
        return None
    sub_plot = str(sub_plot or "").strip()

    rows = api.list_records(table, page_size=500)
    hits = [
        r for r in rows
        if _cell_text(r.get("fields", {}), FIELDS.F_MODEL_PLOT) == site_name
        and _cell_text(r.get("fields", {}), FIELDS.F_MODEL_SUBPLOT) == sub_plot
    ]
    if not hits:
        log.warning(
            "v2.6: 模型配置表中没有地块 (%s, %s) 的行（共 %d 行），回落本地配置。"
            "新装小区需先在表里建行，否则不受远端管理。",
            site_name, sub_plot or "无子地块", len(rows),
        )
        return None
    if len(hits) > 1:
        log.warning(
            "v2.6: 地块 (%s, %s) 命中 %d 行（应唯一），取第一行",
            site_name, sub_plot or "无子地块", len(hits),
        )
    fields = hits[0].get("fields", {})
    return override_from_fields(fields, site_name)


def override_from_fields(fields: dict, site_name: str) -> dict[str, Any] | None:
    """把模型配置的一行归一成 with_overrides 要的字典。中台配置包走同一条。"""
    status = _cell_text(fields, FIELDS.F_MODEL_STATUS) or MODEL_STATUS_ACTIVE
    if status != MODEL_STATUS_ACTIVE:
        log.warning(
            "v2.6: 地块 %r 的模型配置状态=%r，远端配置对本地块关闭，回落本地",
            site_name, status,
        )
        return None

    provider_type = _cell_text(fields, FIELDS.F_MODEL_TYPE)
    base_url = _cell_text(fields, FIELDS.F_MODEL_BASE_URL)
    model = _cell_text(fields, FIELDS.F_MODEL_MODEL)
    keys = _split_api_keys(fields.get(FIELDS.F_MODEL_API_KEY))

    # 身份字段整体为空 = 该地块的行还没填写（134 行是预建的地块花名册，
    # 多数行在接入前都是空的）。这与"填了但填错"是两回事，
    # 分开处理才能让日志区分「尚未接入」和「配置有误」。
    if not any((provider_type, base_url, model, keys)):
        log.info(
            "v2.6: 地块 %r 的模型配置尚未填写，使用本地配置", site_name,
        )
        return None

    return {
        "type": provider_type,
        "base_url": base_url,
        "model": model,
        "keys": keys,
        # v2.8 业务表下发。两者都填了才算数 —— 只填一半会写到"新 base 的旧表"
        # 或反过来，那种半配状态比完全没配更难查。
        "_biz_app_token": _cell_text(fields, FIELDS.F_MODEL_BIZ_TOKEN),
        "_biz_records_table": _cell_text(fields, FIELDS.F_MODEL_BIZ_TABLE),
        "request_timeout_sec": fields.get(FIELDS.F_MODEL_TIMEOUT),
        "qpm_limit": fields.get(FIELDS.F_MODEL_QPM),
        "max_concurrency": fields.get(FIELDS.F_MODEL_CONCURRENCY),
        "_note": _cell_text(fields, FIELDS.F_MODEL_NOTE),
        "_plot": site_name,
    }


#: 报错日志字段的长度上限。飞书文本字段本身能存更多，但一条错误原因写到
#: 几百字就没人看了，而且 update_record 的 body 越大越容易撞超时。
_ERR_LOG_MAX_CHARS = 500


def mark_point_inactive(
    api: FeishuAPI, point_id: str, reason: str,
    *, fail_count: int = 0, when: float | None = None,
) -> bool:
    """标记点位为无效 + 写报错日志/最后检测时间；**写入成功才返回 True**

    v2.7 两处关键变化：

    1) 一次写三个字段。原来只写「状态=无效」，失败原因只进本地 log，
       飞书上完全看不出点位为什么坏 —— 运维得上机器翻日志。

    2) **不再吞异常**。原实现 catch 掉 FeishuError 后正常返回 None，
       调用方（rtsp_capture._maybe_mark_inactive）据此以为标记成功，
       走 else 分支把失败计数清零 —— 飞书根本没写进去，计数却归零了，
       点位继续留在轮转里，下一轮从头再来，永远标不成无效。
       返回 bool 让调用方能区分"标记成功"和"没写进去"。

    :param fail_count: 连续失败次数，写进报错日志正文
    :param when: 检测时间戳（秒），默认取当前时间
    """
    raw = getattr(api, "__dict__", None)
    hub = raw.get("hub") if isinstance(raw, dict) else None
    if hub is not None:
        return hub.report_point(point_id, POINT_STATUS_INACTIVE, reason, fail_count, when)
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(when or time.time()))
    err_log = f"[{ts}] 连续{fail_count}次截图失败: {reason}"[:_ERR_LOG_MAX_CHARS]
    try:
        # 无效点位现在会一直重试截图。先查当前状态，避免每到失败阈值
        # 就重复写无效、覆盖首次故障信息并触发表 revision 变化。
        record = api.get_record(api._cfg.tables.points, point_id)
        if _cell_text(record.get("fields", {}), FIELDS.F_POINTS_STATUS) == POINT_STATUS_INACTIVE:
            return True
        api.update_record(api._cfg.tables.points, point_id, {
            FIELDS.F_POINTS_STATUS: POINT_STATUS_INACTIVE,
            FIELDS.F_POINTS_ERR_LOG: err_log,
            # 飞书日期字段收 epoch 毫秒 int
            FIELDS.F_POINTS_LAST_CHECK: int((when or time.time()) * 1000),
        })
    except FeishuError as e:
        log.error("标记点位 %s 无效失败（计数保留，下轮重试）: %s", point_id, e)
        return False
    log.warning("点位 %s 已标记为无效: %s", point_id, err_log)
    return True


def mark_point_active(api: FeishuAPI, point_id: str) -> bool:
    """截图恢复成功后将无效点位改为有效；失败返回 False，供下轮重试。

    本地点位缓存可能仍是无效，写前读取远端可避免重复恢复写入。
    保留报错日志作为最近一次故障记录，最后检测时间更新为恢复时间。
    """
    raw = getattr(api, "__dict__", None)
    hub = raw.get("hub") if isinstance(raw, dict) else None
    if hub is not None:
        return hub.report_point(point_id, POINT_STATUS_ACTIVE)
    try:
        record = api.get_record(api._cfg.tables.points, point_id)
        if _cell_text(record.get("fields", {}), FIELDS.F_POINTS_STATUS) != POINT_STATUS_INACTIVE:
            return True
        api.update_record(api._cfg.tables.points, point_id, {
            FIELDS.F_POINTS_STATUS: POINT_STATUS_ACTIVE,
            FIELDS.F_POINTS_LAST_CHECK: int(time.time() * 1000),
        })
    except FeishuError as e:
        log.error("点位 %s 截图已恢复，但有效状态写入失败，下次成功截图重试: %s", point_id, e)
        return False
    log.info("点位 %s 截图恢复成功，已由无效改为有效", point_id)
    return True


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


# ─── v2.7 远程升级：版本发布表 ──────────────────────────────

#: SHA256 必须是 64 位 hex，别的一律拒收
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def get_release_row(api: FeishuAPI, site_name: str, sub_plot: str = "") -> dict | None:
    """版本发布表里本地块那一行（原样），没有返回 None。升级和接入中台共用。"""
    table = api._cfg.tables.releases
    if not table:
        return None                       # 未配置该表 → 自动升级关闭
    if not site_name:
        log.warning("v2.7: 未能确定本机地块名，跳过升级检查")
        return None
    sub_plot = str(sub_plot or "").strip()

    rows = api.list_records(table, page_size=500)
    hits = [
        r for r in rows
        if _cell_text(r.get("fields", {}), FIELDS.F_REL_PLOT) == site_name
        and _cell_text(r.get("fields", {}), FIELDS.F_REL_SUBPLOT) == sub_plot
    ]
    if not hits:
        # 这里用 info 不用 warning：多数地块本来就没有待发布的版本，
        # 用 warning 会把日志刷满，真出事时反而看不见。
        log.info(
            "v2.7: 版本发布表中没有地块 (%s, %s) 的行，跳过升级检查",
            site_name, sub_plot or "无子地块",
        )
        return None
    if len(hits) > 1:
        log.warning(
            "v2.7: 地块 (%s, %s) 在版本发布表命中 %d 行（应唯一），取第一行",
            site_name, sub_plot or "无子地块", len(hits),
        )
    return hits[0]


def get_release_for_site(
    api: FeishuAPI, site_name: str, sub_plot: str = "",
) -> dict[str, Any] | None:
    """按（标准地块, 子地块）读本机的升级指令；没有可执行的发布返回 None

    结构刻意照抄 get_ai_provider_override —— 同一套"按地块下发运维配置"的模式，
    同样的精确相等（不做前缀匹配，理由见那边的 134 地块前缀碰撞），
    同样的"表里没有本地块 = 本机不受管"。

    与模型配置表的区别只有一个：开关字段叫「是否升级」而不是「状态」，
    **默认「否」**，运维显式改成「是」才会触发。客户端只读不写这个字段。

    这里把所有"格式不对"的情况挡在下载之前 —— 下载一个 URL 是本机上
    最危险的动作，能编辑这张表的人等于能让机器执行任意二进制。
    """
    row = get_release_row(api, site_name, sub_plot)
    if row is None:
        return None
    return release_from_fields(
        row.get("fields", {}), row.get("record_id", ""), site_name, str(sub_plot or "").strip(),
    )


def release_from_fields(
    fields: dict, record_id: str, site_name: str, sub_plot: str,
) -> dict[str, Any] | None:
    """版本发布的一行 → 升级要用的版本/地址/校验；「是否升级」不是「是」就返回 None。"""
    enabled = _cell_text(fields, FIELDS.F_REL_ENABLED)
    if enabled != RELEASE_ENABLED_YES:
        log.debug(
            "v2.7: 地块 (%s, %s) 的「是否升级」=%r，不升级",
            site_name, sub_plot or "无子地块", enabled or "（空）",
        )
        return None

    version = _cell_text(fields, FIELDS.F_REL_VERSION)
    url = _cell_text(fields, FIELDS.F_REL_URL)
    sha256 = _cell_text(fields, FIELDS.F_REL_SHA256).lower()
    if not all((version, url, sha256)):
        log.warning(
            "v2.7: 地块 (%s, %s) 的「是否升级」=是，但 目标版本/安装包URL/SHA256 "
            "有空项（%r / %r / %r），本轮不升级",
            site_name, sub_plot or "无子地块", version, url, sha256,
        )
        return None
    if not _SHA256_RE.match(sha256):
        log.error("v2.7: SHA256 格式非法（应为 64 位 hex）: %r，拒绝升级", sha256)
        return None
    if not url.startswith(("http://", "https://")):
        log.error("v2.7: 安装包URL 协议不支持（只接受 http/https）: %r，拒绝升级", url)
        return None
    if url.startswith("http://"):
        log.warning(
            "v2.7: 安装包URL 是明文 http，包体可被中途替换。SHA256 校验能挡住"
            "篡改，但建议换成 https: %s", url,
        )

    effective_at = fields.get(FIELDS.F_REL_EFFECTIVE_AT)
    if effective_at:
        try:
            # 飞书日期字段是 epoch 毫秒
            if float(effective_at) / 1000.0 > time.time():
                log.info(
                    "v2.7: 地块 (%s, %s) 的发布 %s 生效时间未到，本轮不升级",
                    site_name, sub_plot or "无子地块", version,
                )
                return None
        except (TypeError, ValueError):
            log.warning("v2.7: 生效时间 %r 解析失败，按「立即生效」处理", effective_at)

    return {
        "version": version,
        "url": url,
        "sha256": sha256,
        "note": _cell_text(fields, FIELDS.F_REL_NOTE),
        "record_id": record_id,
        "_plot": site_name,
        "_sub_plot": sub_plot,
    }


def report_current_version(
    api: FeishuAPI, site_name: str, sub_plot: str, version: str,
    *, min_interval_sec: int = 300,
) -> bool:
    """把本机版本 + 心跳上报到版本发布表；真的写了才返回 True

    进程启动时调一次，运行期再按 TTL 周期性调（见 main._maybe_report_heartbeat）。
    升级完新版本起来，同一条路径自然会把新版本号刷上去 ——
    不需要更新器额外做什么（它正在替换 src 树，也够不到飞书）。

    **本地块没有行就新建一行**，所以机器是自己注册进这张表的：
    v2.7 铺开之后，表里会自然长出"每个已部署地块一行、带当前版本"的现状看板，
    不用谁去预先把 198 个组合填一遍。要升级时运维在那一行把「是否升级」改成
    「是」再填目标版本即可。

    **绝不写「是否升级」**：那是运维的开关，新建行时留空（空值 = 否）。
    客户端碰它就会和人抢方向盘。

    :param min_interval_sec: 版本没变时，距上次上报不足这么久就跳过。
        防的是 NSSM 崩溃自启 —— 服务起来就崩、5 秒后再起，进程内的 TTL
        每次都是新的挡不住，只有看表里的时间戳才拦得下。
        版本变了则立即写，不受这个限制。
    """
    table = api._cfg.tables.releases
    if not table:
        # 明确告警而不是静默 return：这个特性关掉的唯一表现就是"什么都没发生"，
        # 不说一声的话，现场根本不知道它没在跑。装机漏写 releases 那个 bug
        # 就是这么藏了两个版本的。
        log.warning(
            "版本上报与自动升级已关闭：config.yaml 的 feishu.tables.releases 为空。"
            "若非有意关闭，检查安装器是否漏写了该字段"
        )
        return False
    if not site_name:
        log.warning("v2.7: 未能确定本机地块名，跳过版本上报")
        return False
    sub_plot = str(sub_plot or "").strip()
    version = str(version or "").strip()
    if not version:
        return False

    log.info(
        "版本上报检查: table=%s 地块=(%s, %s) 当前版本=%s",
        table, site_name, sub_plot or "无子地块", version,
    )
    try:
        rows = api.list_records(table, page_size=500)
    except FeishuError as e:
        log.warning("v2.7: 读版本发布表失败 table=%s，跳过版本上报（不影响巡检）: %s",
                    table, e)
        return False

    hits = [
        r for r in rows
        if _cell_text(r.get("fields", {}), FIELDS.F_REL_PLOT) == site_name
        and _cell_text(r.get("fields", {}), FIELDS.F_REL_SUBPLOT) == sub_plot
    ]
    try:
        if hits:
            row = hits[0]
            if len(hits) > 1:
                log.warning(
                    "v2.7: 地块 (%s, %s) 在版本发布表命中 %d 行（应唯一），上报到第一行",
                    site_name, sub_plot or "无子地块", len(hits),
                )
            row_fields = row.get("fields", {})
            now_ms = int(time.time() * 1000)
            same_version = _cell_text(row_fields, FIELDS.F_REL_CURRENT) == version
            if same_version and min_interval_sec > 0:
                try:
                    last_ms = float(row_fields.get(FIELDS.F_REL_REPORTED_AT) or 0)
                except (TypeError, ValueError):
                    last_ms = 0
                if last_ms and (now_ms - last_ms) < min_interval_sec * 1000:
                    log.debug("v2.7: 距上次上报不足 %ds，跳过", min_interval_sec)
                    return False
            api.update_record(table, row["record_id"], {
                FIELDS.F_REL_CURRENT: version,
                FIELDS.F_REL_REPORTED_AT: now_ms,
            })
            log.info("v2.7: 已上报当前版本 %s（心跳）", version)
        else:
            api.create_record(table, {
                FIELDS.F_REL_PLOT: site_name,
                FIELDS.F_REL_SUBPLOT: sub_plot,
                FIELDS.F_REL_CURRENT: version,
                FIELDS.F_REL_REPORTED_AT: int(time.time() * 1000),
                # 是否升级 留空 —— 新建行不该自带升级意图
            })
            log.info(
                "v2.7: 版本发布表里没有地块 (%s, %s) 的行，已新建并登记当前版本 %s",
                site_name, sub_plot or "无子地块", version,
            )
    except FeishuError as e:
        log.warning("v2.7: 版本上报失败 table=%s 地块=(%s, %s)（不影响巡检）: %s",
                    table, site_name, sub_plot or "无子地块", e)
        return False
    return True


def report_upgrade_result(
    api: FeishuAPI, record_id: str, result: str, err_log: str = "",
) -> bool:
    """把升级结果回写版本发布表的同一行

    由**新版本启动时**调用（见 main._report_pending_upgrade）：更新器够不到飞书，
    它正在替换的就是 src 树，而且解 .env 要的凭证链在它手上是断的。

    **不写「是否升级」** —— 那是运维的开关，客户端碰它就会和人抢方向盘。
    留在「是」也不会重复触发：轮询里的版本比较已经短路（目标版本不再大于当前）。
    """
    if not api._cfg.tables.releases or not record_id:
        return False
    # 成功时也要写「报错日志」（清空）：否则上一次失败的原因留在那一格，
    # 和「升级结果：成功」并排着，看表的人会以为还有问题（2026-10-09 观云海就是这样）
    payload: dict[str, Any] = {
        FIELDS.F_REL_RESULT: result[:_ERR_LOG_MAX_CHARS],
        FIELDS.F_REL_ERR_LOG: err_log[:_ERR_LOG_MAX_CHARS] if err_log else None,
    }
    try:
        api.update_record(api._cfg.tables.releases, record_id, payload)
    except FeishuError as e:
        log.error("v2.7: 升级结果回写失败（不影响运行）: %s", e)
        return False
    log.info("v2.7: 升级结果已回写飞书: %s", result)
    return True


# ─── v2.9 报警事件化 ─────────────────────────────────────────

def list_open_records(api: FeishuAPI, point_key: str) -> list[dict]:
    """点位的未关闭记录：巡检点位 = 本点位 且 复核员判定结果 = AI跟踪中（方案 3.1）

    带 created_time（automatic_fields）。查询失败直接抛 —— 调用方这一轮不写：
    宁可晚一轮，也不能把老事件当新问题重复派单。

    :param point_key: 写进记录「巡检点位」的值（点位自动编号，没有时是摄像头名称）
    """
    table = api._cfg.tables.records
    q = _quote(point_key)
    if q:
        flt = (f"AND(CurrentValue.[{FIELDS.F_REC_POINT}]={q},"
               f'CurrentValue.[{FIELDS.F_REC_REVIEW}]="{REVIEW_TRACKING}")')
        rows = api.list_records(table, filter_expr=flt, page_size=100, with_automatic=True)
    else:
        # 编号里含引号，公式没法安全内联 → 全表扫，下面 Python 侧同样能筛对
        rows = api.list_records(table, page_size=500, with_automatic=True)
    # Python 侧再筛一遍：全表扫时必须，filter 正常时也不多花什么
    return [
        r for r in rows
        if _cell_text(r.get("fields", {}), FIELDS.F_REC_POINT) == point_key
        and _cell_text(r.get("fields", {}), FIELDS.F_REC_REVIEW) == REVIEW_TRACKING
    ]


def get_roster_rows(api: FeishuAPI) -> dict[str, dict]:
    """花名册整表 → {标准地块: fields}

    **读整表、不按视图**：唯一的视图被人筛成只剩 1 行（2026-09-30 实测）。
    """
    rows = api.list_records(api._cfg.tables.roster, page_size=500)
    out: dict[str, dict] = {}
    for r in rows:
        fields = r.get("fields", {})
        plot = _cell_text(fields, FIELDS.F_ROSTER_PLOT)
        if plot and plot not in out:
            out[plot] = fields
    return out


def get_site_push_group(api: FeishuAPI, site_name: str, sub_plot: str = "") -> Any:
    """模型配置表本地块那一行的「推送群」原值；没有这一行 / 没配置返回 None"""
    table = api._cfg.tables.models
    if not table or not site_name:
        return None
    sub_plot = str(sub_plot or "").strip()
    for r in api.list_records(table, page_size=500):
        fields = r.get("fields", {})
        if (_cell_text(fields, FIELDS.F_MODEL_PLOT) == site_name
                and _cell_text(fields, FIELDS.F_MODEL_SUBPLOT) == sub_plot):
            return fields.get(FIELDS.F_MODEL_PUSH_GROUP)
    return None

