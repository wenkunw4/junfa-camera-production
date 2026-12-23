"""规则与巡检标签的共同口径。覆盖值单独保存，飞书原始数据和历史工单不变。"""
from __future__ import annotations

import json
import unicodedata

from . import clock, db, rule_prompts

LEGACY_CODE = "20260624002"
ENVIRONMENT_CODE = "20260624003"  # 既有公区环境卫生规则
PARK, FIRE, FLOOD = (f"{LEGACY_CODE}-{suffix}" for suffix in ("PARK", "FIRE", "FLOOD"))
LEGACY_CODES = (PARK, ENVIRONMENT_CODE, FIRE, FLOOD)
SPLIT_RULES = {
    PARK: ("违停车", "违停车：仅四轮汽车，车身主体明显停在行车道/过道/消防通道并阻挡通行，且车门全关、车灯全灭、车旁无人。停在车位线内（含靠墙/靠柱车位）、看不清车位线无法确认占道、有人/开门/亮灯的均不算。"),
    FIRE: ("火灾", "火灾/浓烟：清晰可见明火或真实浓烟；光斑、灰尘、水汽不算。"),
    FLOOD: ("淹水", "淹水/积水：可见明显的真实液态积水层（清晰水洼边界、水面波纹或扭曲倒影，且成片面积>0.5㎡）。环氧地坪反光、灯光光斑、打磨亮痕、陈旧深色污渍、潮湿印记或保洁洗地均不算。"),
}
SHELL = ('只返回一个 JSON 对象，status 为「正常」「违规」「无法判断」之一，reason 写可见依据。'
         'bboxes 为违规位置数组，无框时返回 []。坐标依次为左、上、右、下，横纵轴归一到 0–1000。'
         '格式示例 {"status":"违规","reason":"可见证据","bboxes":[{"label":"场景名","box_2d":[50,60,400,500]}]}。')


def decode_codes(raw) -> list[str]:
    """显式覆盖值损坏时不恢复旧规则，避免误巡或重复分析。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    if not isinstance(raw, list):
        return []
    return list(dict.fromkeys(v.strip() for v in raw if isinstance(v, str) and 0 < len(v.strip()) <= 64))


def effective_codes(point: dict) -> list[str]:
    raw = point.get("rule_codes_json")
    code = str(point.get("rule_code") or "").strip()
    codes = decode_codes(raw) if raw is not None else ([code] if code else [])
    if LEGACY_CODE in codes:
        return list(dict.fromkeys(r for c in codes for r in (LEGACY_CODES if c == LEGACY_CODE else [c])))
    return codes


def normalize_tag(value: str) -> str:
    return unicodedata.normalize("NFKC", str(value or "")).strip()


def _claim_tag(rule: dict, used: set[str]) -> str:
    code = rule["rule_code"]
    label = normalize_tag(rule["scene"]) or code
    if code == ENVIRONMENT_CODE and label == "公区环境卫生":
        label = "环境卫生"
    tag = label[:128]
    i = 0
    while normalize_tag(tag).casefold() in used:
        suffix = f"（{code}）" if i == 0 else f"（{code}-{i}）"
        tag = label[:128-len(suffix)] + suffix
        i += 1
    used.add(normalize_tag(tag).casefold())
    return tag


def _split_id(code: str) -> str:
    return "split_" + code.replace("-", "_")


def _active_rules(rows):
    active = {}
    for row in rows:
        code = row["rule_code"]
        if not code or row["is_deleted"] or row["fs_status"] == "无效":
            continue
        if code in active:
            raise RuntimeError(f"有效巡检规则编码重复：{code}，请保留一条有效规则")
        active[code] = row
    return active


def _ensure_split_rules(conn, rows, vault, used, active):
    legacy = active.get(LEGACY_CODE)
    if not legacy:
        return 0
    # 旧版本同步进程可能在回滚后软删除拆分规则。只恢复本地生成的记录，保留修改。
    archived = {r["rule_code"]: r for r in rows if r["is_deleted"] and r["rule_code"] in SPLIT_RULES
                and r["record_id"] == _split_id(r["rule_code"])}
    existing = {r["rule_code"] for r in rows if not r["is_deleted"]}
    dispatch = {k: legacy[k] for k in ("tw_type_value", "tw_type_path", "order_threshold",
                                       "sla_minutes", "tw_enabled")}
    changed = 0
    for code in (ENVIRONMENT_CODE, *SPLIT_RULES):
        if code == ENVIRONMENT_CODE or code in existing or code in archived:
            rule = active.get(code) if code in existing else archived.get(code)
            if not rule or rule["fs_status"] == "无效" or not rule_prompts.extract_rule_parts(json.loads(rule["fields_json"]))[0]:
                name = "环境卫生" if code == ENVIRONMENT_CODE else SPLIT_RULES[code][0]
                raise RuntimeError(f"拆分 {LEGACY_CODE} 需要有效的{name}规则 {code}，请检查启用状态和业务判定标准")
            if rule["is_deleted"]:
                changed += db.update(conn, "ai_inspection_rule", {"is_deleted": 0}, "id=%s", (rule["id"],))
                rule["is_deleted"] = 0
            continue
        scene, criteria = SPLIT_RULES[code]
        fields = json.loads(legacy["fields_json"])
        fields.update({"规则编码": code, "场景": scene, "业务判定标准": criteria, "客户端输出要求": SHELL})
        fields = rule_prompts.sync_rule_fields(fields)
        db.insert(conn, "ai_inspection_rule", {
            **dispatch, "record_id": _split_id(code),
            "rule_code": code, "scene": scene, "fs_status": legacy["fs_status"],
            "tag": _claim_tag({"rule_code": code, "scene": scene}, used),
            "fields_json": json.dumps(fields, ensure_ascii=False), "content_hash": vault.digest(fields),
            "synced_at": clock.now(),
        })
        changed += 1
    return changed


def backfill(conn, vault) -> int:
    """迁移及飞书规则同步后在同一事务调用。只补空值，不重写后台维护过的标签与分类。"""
    rows = db.query(conn, "SELECT * FROM ai_inspection_rule ORDER BY id FOR UPDATE")
    used = {normalize_tag(r["tag"]).casefold() for r in rows if r["tag"]}
    changed = _ensure_split_rules(conn, rows, vault, used, _active_rules(rows))
    for row in rows:
        if row["tag"] or row["is_deleted"] or row["rule_code"] in ("", LEGACY_CODE):
            continue
        changed += db.update(conn, "ai_inspection_rule", {"tag": _claim_tag(row, used)},
                             "id=%s AND (tag IS NULL OR tag='')", (row["id"],))
    return changed
