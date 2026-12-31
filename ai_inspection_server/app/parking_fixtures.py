"""车位设施误报。只有现场明确纠正且同一小目标图像未变时才复用反馈。"""
from __future__ import annotations

import datetime as dt
import io
import json
import re

from PIL import Image, ImageChops, ImageStat

from . import clock, db, inspection_tags

CRITERIA = (
    "【车位设施排除】先看车位线、编号和车辆，再看目标。车位锁、地锁、挡车器、限位器、反光条和固定底座不算垃圾。"
    "地锁放倒或压扁时可能只剩黄色、黄黑色的短条、三角或扁块。车位内或边缘的孤立色块，"
    "即使像纸盒或包装袋、看不清支架，也不能据此认定丢弃。不能排除固定设施时不报该目标、不画框。"
    "旁边另有清晰可辨的散落废弃物或垃圾桶满溢，仍独立判定，只框真实违规物。"
)

AUDIT = (
    "【仅复核环境卫生】先从全景定位车位，再核对局部。不要把前序所称“包装物”当成证据。"
    "车位内孤立的黄色扁块可能是放倒的车位锁。若只有这类设施或无法排除设施且没有独立垃圾证据，"
    "排除此项；没有其他违规时判「误判」。若确认有垃圾，说明能区别于设施的可见细节，如袋口、破损包装或散落内容物。"
    "不要连带排除附近真实垃圾、满溢或其他标签。"
)

# 要求反馈明确指认设施，不能把“不是车位锁”等否定或存疑描述当作豁免。
_FIXTURE = re.compile(r"(?:确认为|实为|是|为)(?:业主|住户|车主)?(?:自行|自己)?(?:安装|设置|放置)?的?"
                      r"(?:黄色|黄黑色)?(?:车位锁|车位地锁|地锁|挡车器|限位器|阻车器)[。！!.\s]*$")
_LABELS = {"垃圾", "乱扔垃圾", "废弃物", "散落垃圾", "包装物", "废弃包装物", "环境卫生"}


def _positive_note(note):
    return bool(_FIXTURE.search(note) and not re.search(r"不|非|未|否|疑|可能|或许|[?？]", note))


def _single_box(boxes):
    if not isinstance(boxes, list) or len(boxes) != 1 or not isinstance(boxes[0], dict):
        return None
    box = boxes[0]
    coords = box.get("box_2d")
    if str(box.get("label")) not in _LABELS or not isinstance(coords, list) or len(coords) != 4:
        return None
    if not all(type(v) in (int, float) and 0 <= v <= 1000 for v in coords):
        return None
    x, y, r, b = coords
    return coords if 6 <= r-x <= 140 and 6 <= b-y <= 140 else None


def unchanged(raw, previous, a, b):
    """比较两框并集及周边。允许轻微压缩噪声，明显色差、局部新增物体或镜头变化均重新送审。"""
    with Image.open(io.BytesIO(raw)) as cur, Image.open(io.BytesIO(previous)) as old:
        if cur.size != old.size:
            return False
        w, h = cur.size
        region = (max(0, int((min(a[0], b[0])-20)*w/1000)),
                  max(0, int((min(a[1], b[1])-20)*h/1000)),
                  min(w, int((max(a[2], b[2])+20)*w/1000)),
                  min(h, int((max(a[3], b[3])+20)*h/1000)))
        left, right = (im.crop(region).convert("RGB") for im in (cur, old))
        if min(left.size) < 24 or min(ImageStat.Stat(im.convert("L")).stddev[0] for im in (left, right)) < 10:
            return False
        diff = ImageChops.difference(left, right)
        return (max(ImageStat.Stat(diff).mean) <= 12
                and all(high < 55 and sum(ch.histogram()[40:]) <= 4
                        for ch, (_, high) in zip(diff.split(), diff.getextrema())))


def feedback_match(conn, store, ev, boxes, first):
    code = inspection_tags.ENVIRONMENT_CODE
    if ev.get("rule_code") != code or not first or not ev.get("point_record_id"):
        return None
    matches = ev.get("matched_rule_codes_json")
    if matches is not None and inspection_tags.decode_codes(matches) != [code]:
        return None
    current = _single_box(boxes)
    reason = ev.get("ai_reason") or ""
    if not current or not re.search("车位|地锁", reason):
        return None
    if re.search("满溢|桶|多处|多件|成堆|另有|瓶|餐盒|果皮|杯|烟头|纸巾|袋口|破损包装", reason):
        return None
    # 只取同点位的真实天问误判工单，不用模型判断或去重结果续期。
    rows = db.query(conn, """
        SELECT e.event_id, o.ai_misjudge_note, a.boxes_json
        FROM ai_inspection_event e JOIN ai_inspection_order o ON o.event_id=e.event_id
        JOIN ai_inspection_audit a ON a.event_id=e.event_id
        WHERE e.plot=%s AND e.sub_plot=%s AND e.point_record_id=%s AND e.rule_code=%s
        AND e.event_id<>%s AND e.created_at>=%s AND e.created_at<%s
        AND (e.matched_rule_codes_json IS NULL OR e.matched_rule_codes_json=%s)
        AND o.channel='tianwen' AND o.state='created' AND o.handling_status=2
        AND COALESCE(a.manual_override,'')='' ORDER BY e.id DESC LIMIT 5
    """, (ev["plot"], ev.get("sub_plot") or "", ev["point_record_id"], code, ev["event_id"],
          clock.now()-dt.timedelta(days=7), ev["created_at"], json.dumps([code])))
    for row in rows:
        if not _positive_note(row["ai_misjudge_note"] or ""):
            continue
        try:
            old = _single_box(json.loads(row["boxes_json"] or "[]"))
            # 坐标归一到千分制，限制中心偏移，允许模型重复框选时的小幅漂移。
            if not old or any(abs((current[i]+current[i+2]-old[i]-old[i+2])/2) > 35 for i in (0, 1)):
                continue
            prior = store.get_row(conn, row["event_id"], "first")
            if prior and unchanged(store.read(first), store.read(prior), current, old):
                return dict(event_id=row["event_id"], what_seen="现场确认的车位固定设施",
                            reason="天问反馈为车位固定设施，同点位单框及周边画面与原图一致")
        except (OSError, ValueError, Image.DecompressionBombError):
            continue  # 缺图或无法比较时按正常流程重新审核
    return None
