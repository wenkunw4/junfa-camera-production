"""v2.9 升级自检：报警事件化依赖的飞书表结构和大模型都到位，才允许切换

由 main.py --self-check 调用（更新器的第二道闸门）。任一项不满足 → 自检失败 →
更新器在停旧服务之前中止，旧版本继续跑，失败原因回写版本发布表（方案第 8 节）。

所以切换当晚只要先把飞书表改好、再让机器升级；顺序反了也不会出现半升级状态。

「没就绪」用单独的退出码 NOT_READY_EXIT：更新器见到它只中止这一次、**不拉黑版本**，
下一轮检查（30 分钟后）自动再试 —— 表改晚了、网关抖了一下，改好后会自己升上去。
其他失败（配置坏了、点位一个都拉不到）仍按原来的退出码 1，版本拉黑。
"""
from __future__ import annotations

import time
from typing import Any

from src.feishu_business import get_site_push_group
from src.feishu_constants import FIELDS, REVIEW_TRACKING
from src.owners import to_ids

#: 与 deploy/apply_update.SELF_CHECK_NOT_READY 一致（更新器是独立脚本，不 import src）
NOT_READY_EXIT = 3

T_NUMBER, T_PERSON, T_ATTACHMENT, T_GROUP = 2, 11, 17, 23
_TYPE_NAMES = {T_NUMBER: "数字", T_PERSON: "人员", T_ATTACHMENT: "附件", T_GROUP: "群组"}

#: 巡检记录表必须有的字段及类型（「责任人」「推送群组」要从查找引用原地改成人员 / 群组）
RECORD_FIELDS = {
    FIELDS.F_REC_ALARM_STREAK: T_NUMBER,
    FIELDS.F_REC_RECOVERY_PHOTO: T_ATTACHMENT,
    FIELDS.F_REC_OWNER: T_PERSON,
    FIELDS.F_REC_PUSH_GROUP: T_GROUP,
    FIELDS.F_REC_PROJECT_OWNER: T_PERSON,
    FIELDS.F_REC_PLOT_DIRECTOR: T_PERSON,
    FIELDS.F_REC_PROJECT_HEAD: T_PERSON,
    FIELDS.F_REC_FUNC_OWNER: T_PERSON,
}


#: 读表失败（飞书临时出错，如 1254607 Data not ready）的提示都以它开头：等一会儿可能就好，自检会重试；
#: 缺字段、缺选项、缺推送群这类结构问题等也没用，不重试
READ_FAILED = "读"


def is_transient(problem: str) -> bool:
    """这条问题是不是飞书临时读不到（等一会儿可能就好）"""
    return problem.startswith(READ_FAILED)


def _fields(feishu: Any, table: str) -> dict[str, dict]:
    return {f.get("field_name", ""): f for f in feishu.list_fields(table)}


def _check_type(problems: list[str], table_name: str, fields: dict, name: str, want: int) -> None:
    f = fields.get(name)
    if f is None:
        problems.append(f"{table_name}缺字段「{name}」")
    elif f.get("type") != want:
        problems.append(f"{table_name}「{name}」应为{_TYPE_NAMES[want]}字段，现在 type={f.get('type')}")


def check_feishu(feishu: Any, cfg: Any) -> list[str]:
    """飞书侧就绪检查；返回问题清单，空 = 通过"""
    problems: list[str] = []
    tables = cfg.feishu.tables

    try:
        rec = _fields(feishu, tables.records)
    except Exception as e:  # noqa: BLE001
        return [f"{READ_FAILED}巡检记录表字段失败: {e}"]
    for name, want in RECORD_FIELDS.items():
        _check_type(problems, "巡检记录表", rec, name, want)
    review = rec.get(FIELDS.F_REC_REVIEW) or {}
    options = [o.get("name") for o in (review.get("property") or {}).get("options", [])]
    if REVIEW_TRACKING not in options:
        problems.append(f"巡检记录表「{FIELDS.F_REC_REVIEW}」缺选项「{REVIEW_TRACKING}」")

    try:
        _check_type(problems, "巡检规则表", _fields(feishu, tables.rules),
                    FIELDS.F_RULES_FUNC_OWNER, T_PERSON)
    except Exception as e:  # noqa: BLE001
        problems.append(f"{READ_FAILED}巡检规则表字段失败: {e}")

    if not tables.models:
        # 正常不会走到这里：--self-check 先单独挡掉了这种情况（远程改不好，要按硬失败处理）
        problems.append("config.yaml 没有配置模型配置表，取不到推送群")
        return problems
    try:
        model_fields = _fields(feishu, tables.models)
        _check_type(problems, "模型配置表", model_fields, FIELDS.F_MODEL_PUSH_GROUP, T_GROUP)
        if FIELDS.F_MODEL_PUSH_GROUP in model_fields:
            site, sub_plot = cfg.plot_key()
            if not to_ids(get_site_push_group(feishu, site, sub_plot)):
                problems.append(
                    f"模型配置表本地块（{site} / {sub_plot or '无子地块'}）没有填「{FIELDS.F_MODEL_PUSH_GROUP}」")
    except Exception as e:  # noqa: BLE001
        problems.append(f"{READ_FAILED}模型配置表失败: {e}")
    return problems


def _rate_limited(e: Exception) -> bool:
    status = getattr(e, "status_code", None)
    return status == 429 or type(e).__name__ == "RateLimitError" or "Error code: 429" in str(e)


def check_model(ai_cfg: Any, attempts: int = 2, delay: float = 5.0) -> str:
    """大模型接口通不通（地址、KEY、模型名都对）；返回问题描述，空 = 通过

    发一条最短的文字请求 —— 只验证连得上、认得 KEY 和模型名，不看回答内容。
    运行时会在多个 KEY 间轮换，所以任一 KEY 通就算通；网关偶尔抖一下，失败了隔几秒再试一轮。
    最多 attempts × 3 个 KEY × 10 秒，留在更新器给自检的 300 秒以内。
    """
    keys = ai_cfg.get_all_keys()[:3]
    if not keys:
        return "大模型没有可用的 API KEY"
    from openai import OpenAI
    last = ""
    for attempt in range(attempts):
        for key in keys:
            try:
                # max_retries=0：SDK 默认自己再重试 2 次，时间会翻三倍，撑爆更新器给自检的 300 秒
                OpenAI(api_key=key, base_url=ai_cfg.base_url, max_retries=0).chat.completions.create(
                    model=ai_cfg.model,
                    messages=[{"role": "user", "content": "ping"}],
                    max_tokens=1,
                    timeout=min(10, ai_cfg.request_timeout_sec),
                )
                return ""
            except Exception as e:  # noqa: BLE001
                if _rate_limited(e):
                    # v3.0.2：429 = 地址、KEY、模型名都被认了，只是此刻请求太多（正在跑的巡检也用这几个 KEY）。
                    # 这不是包或配置的问题，不该挡升级（2026-11-12 金俊广场连续卡在这里）
                    return ""
                last = str(e)
        if attempt < attempts - 1:
            time.sleep(delay)
    return f"大模型接口不通（{ai_cfg.base_url} / {ai_cfg.model}）: {last}"
