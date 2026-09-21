"""源值 → 标准值的归类，规则从 dash_status_map 读，不硬编码。

为什么不用 Python 字典：单选选项已被 AI 自由文本写脏（见字段字典），
规则要能在不发版的情况下调整，未知值要能被发现而不是静默归到 other。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
from typing import Any

from . import db

log = logging.getLogger(__name__)

# 升级机制：2次→地块责任人 3次→项目责任人 4次→地块主任 5次→项目总 6次→职能
ESCALATION = [
    (6, 5, "职能负责人"),
    (5, 4, "项目总"),
    (4, 3, "地块主任"),
    (3, 2, "项目责任人"),
    (2, 1, "地块责任人"),
]


def escalation_level(alarm_times: int | None) -> int:
    if not alarm_times:
        return 0
    for threshold, level, _ in ESCALATION:
        if alarm_times >= threshold:
            return level
    return 0


def escalation_label(level: int) -> str:
    for _, lv, name in ESCALATION:
        if lv == level:
            return name
    return "未升级"


class Mapper:
    """加载一次映射规则，供整轮同步复用。"""

    def __init__(self, rules: list[dict]):
        self._by_field: dict[str, list[dict]] = {}
        for r in sorted(rules, key=lambda x: (x["field"], x["priority"], x["id"])):
            self._by_field.setdefault(r["field"], []).append(r)
        self.unknowns: dict[tuple[str, str], int] = {}

    @classmethod
    def load(cls, conn) -> "Mapper":
        return cls(db.query(conn, "SELECT * FROM dash_status_map"))

    def map(self, field: str, raw: Any, default: str = "unknown") -> str:
        if raw is None or raw == "":
            return "none" if field in ("review",) else default
        text = raw if isinstance(raw, str) else str(raw)
        text = text.strip()
        for rule in self._by_field.get(field, ()):
            if rule["match_type"] == "exact":
                if text == rule["pattern"]:
                    return rule["std_value"]
            elif rule["pattern"] in text:
                return rule["std_value"]
        key = (field, text[:500])
        self.unknowns[key] = self.unknowns.get(key, 0) + 1
        return default

    def flush_unknowns(self, conn) -> int:
        """未知值落库告警。同一个值重复出现只累加计数。"""
        if not self.unknowns:
            return 0
        now = dt.datetime.now()
        rows = [(f, v, n, now, now) for (f, v), n in self.unknowns.items()]
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO dash_unknown_value "
                "(field, raw_value, hit_count, first_seen, last_seen) "
                "VALUES (%s,%s,%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE hit_count=hit_count+VALUES(hit_count), "
                "last_seen=VALUES(last_seen)",
                rows)
        n = len(self.unknowns)
        for (field, value), cnt in sorted(self.unknowns.items(), key=lambda x: -x[1])[:10]:
            log.warning("未知枚举值 %s = %r ×%s", field, value[:80], cnt)
        self.unknowns.clear()
        return n


# ───────────────────── 飞书字段值解析 ─────────────────────

def as_text(v: Any) -> str | None:
    """飞书文本字段可能是 str，也可能是 [{'text':...,'type':'text'}]。"""
    if v is None:
        return None
    if isinstance(v, str):
        return v.strip() or None
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        parts = []
        for x in v:
            if isinstance(x, dict):
                parts.append(x.get("text") or x.get("name") or "")
            else:
                parts.append(str(x))
        s = "".join(parts).strip()
        return s or None
    if isinstance(v, dict):
        # 公式/查找引用包一层 {'type':1,'value':[...]}
        if "value" in v:
            return as_text(v["value"])
        return as_text(v.get("text"))
    return str(v)


def as_number(v: Any) -> int | None:
    if v is None:
        return None
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, dict) and "value" in v:
        return as_number(v["value"])
    if isinstance(v, list) and v:
        return as_number(v[0])
    try:
        return int(float(str(v).strip()))
    except (TypeError, ValueError):
        return None


def as_dt(v: Any) -> dt.datetime | None:
    """1001/1002 是毫秒时间戳。"""
    ms = as_number(v)
    if not ms:
        return None
    try:
        return dt.datetime.fromtimestamp(ms / 1000)
    except (OverflowError, OSError, ValueError):
        return None


def as_file_tokens(v: Any) -> str | None:
    """附件字段 → file_token JSON 数组字符串。只存 token，不落图片。"""
    if not v:
        return None
    toks = []
    items = v if isinstance(v, list) else [v]
    for x in items:
        if isinstance(x, dict):
            t = x.get("file_token") or x.get("token")
            if t:
                toks.append(t)
    return json.dumps(toks, ensure_ascii=False) if toks else None


def as_people(v: Any) -> str | None:
    """人员字段 → 「张三,李四」。存名字而不是 open_id，看板要展示的是人名。"""
    if not v:
        return None
    names = []
    items = v if isinstance(v, list) else [v]
    for x in items:
        if isinstance(x, dict):
            n = x.get("name") or x.get("en_name") or x.get("id")
            if n:
                names.append(n)
    return ",".join(names) or None


def as_open_ids(v: Any) -> str | None:
    """人员字段 → 「ou_xxx,ou_yyy」。飞书免登返回的就是 open_id，
    姓名会重名也会改，对不上人。"""
    if not v:
        return None
    items = v.get("value") if isinstance(v, dict) else v
    if not isinstance(items, list):
        return None
    ids = [x["id"] for x in items if isinstance(x, dict) and x.get("id")]
    return ",".join(ids) or None


def link_ids(v: Any) -> list[str]:
    """关联字段 → record_id 列表。"""
    if not v:
        return []
    if isinstance(v, dict):
        return list(v.get("link_record_ids") or v.get("record_ids") or [])
    if isinstance(v, list):
        out = []
        for x in v:
            if isinstance(x, dict):
                out.extend(x.get("record_ids") or ([x["record_id"]] if x.get("record_id") else []))
            elif isinstance(x, str):
                out.append(x)
        return out
    return []


def content_hash(payload: dict) -> str:
    """稳定哈希，用于跳过无变化写入。排除同步时间等易变字段。"""
    skip = {"synced_at", "content_hash", "id"}
    data = {k: v for k, v in sorted(payload.items()) if k not in skip}
    blob = json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.md5(blob.encode("utf-8")).hexdigest()
