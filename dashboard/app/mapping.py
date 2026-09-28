"""源值 → 标准值的归类，规则从 dash_status_map 读，不硬编码。

为什么不用 Python 字典：单选选项已被 AI 自由文本写脏（见字段字典），
规则要能在不发版的情况下调整，未知值要能被发现而不是静默归到 other。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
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


def as_float(v: Any) -> float | None:
    """保留数值公式的小数；空值和非有限数值不充当 0。"""
    if isinstance(v, dict):
        return as_float(v.get("value"))
    if isinstance(v, list):
        return as_float(v[0]) if len(v) == 1 else None
    if v is None or isinstance(v, bool):
        return None
    try:
        number = float(v)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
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


# ───────────────────── 点位报错 → 修复建议 ─────────────────────

# 巡检程序写的报错是给开发看的（ffmpeg rc 码、RTSP URL），一线拿到没法行动。
# 这里翻译成能照着做的一句话。
#
# 顺带解决一个泄漏：报错原文里带着 RTSP 明文密码
# （rtsp://admin:jf123@10.x.x.x:554/...），594 条里 227 条含密码。
# 原来整段传给前端，等于把摄像头口令发到浏览器。现在只出建议，不出原文。
#
# rc 码是实测统计出来的（2026-09-22，594 条样本）：
#   3469724424  233 条  HTTP 401 等鉴权类
#   3221225785   98 条  ffmpeg 无输出，多为连不上
#   4294967291   19 条  I/O error
ERR_RULES = [
    ("鉴权失败",     "请确认摄像头账号密码，密码改过就要在点位表同步更新"),
    ("401",          "请确认摄像头账号密码，密码改过就要在点位表同步更新"),
    ("Unauthorized", "请确认摄像头账号密码，密码改过就要在点位表同步更新"),
    ("截图超时",     "摄像头取流超时。先确认这台在监控室能不能调出画面，"
                     "再查监控室电脑到摄像头的网络是否通"),
    ("I/O error",    "连不上摄像头。请确认 IP 没变、摄像头已通电、网线和交换机正常"),
    ("Invalid data", "取到的码流无法解析。请确认通道号和码流类型（主/子码流）填对了"),
    ("Connection refused", "摄像头拒绝连接。请确认 RTSP 端口（一般 554）已开、"
                           "并发路数没超上限"),
    ("timed out",    "网络超时。请确认监控室电脑到摄像头的网络是否通"),
    ("404",          "RTSP 地址不对。请确认通道号和地址格式与该品牌相符"),
]
ERR_RC = {
    "3469724424": "请确认摄像头账号密码，密码改过就要在点位表同步更新",
    "3221225785": "摄像头无响应。请确认这台在监控室能不能调出画面、IP 是否变过",
    "4294967291": "连不上摄像头。请确认 IP 没变、摄像头已通电、网线和交换机正常",
}


def err_advice(raw: str | None) -> str | None:
    """报错原文 → 修复建议。认不出来也不返回原文，原文里有密码。"""
    if not raw:
        return None
    for kw, advice in ERR_RULES:
        if kw.lower() in raw.lower():
            return advice
    import re as _re
    m = _re.search(r"rc=(-?\d+)", raw)
    if m and m.group(1) in ERR_RC:
        return ERR_RC[m.group(1)]
    return "取流失败，原因待确认。请把该点位反馈给智能化同事排查"


def err_kind(raw: str | None) -> str | None:
    """粗分类，用于统计和筛选。"""
    if not raw:
        return None
    low = raw.lower()
    if "鉴权" in raw or "401" in raw or "unauthorized" in low:
        return "auth"
    if "超时" in raw or "timed out" in low:
        return "timeout"
    if "i/o error" in low or "connection refused" in low:
        return "unreachable"
    if "invalid data" in low:
        return "stream"
    return "other"
