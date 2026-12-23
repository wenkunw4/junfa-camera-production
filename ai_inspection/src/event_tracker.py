"""报警事件化：一条巡检记录 = 一个事件（《报警事件化改造方案》第 3 节）

纯函数，不碰飞书、不调模型：输入「本轮识别结果 + 点位的未关闭记录 + 比对回答 + 恢复计数」，
输出要执行的动作。编排和写飞书在 src/event_writer.py。

坐标一律用 0~1000 的相对坐标（与模型输出、draw_bboxes 一致），和图片分辨率无关。
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from enum import Enum

from src.feishu_constants import AI_NORMAL, AI_VIOLATION

#: 比对连续答「不在」这么多轮才关闭
RECOVER_ROUNDS = 2
#: 取不到上次位置的记录，退回单图判断：连续这么多轮「正常」才关闭
BLIND_RECOVER_ROUNDS = 3

_SCALE = 1000


# ─── 框 ──────────────────────────────────────────────────────

@dataclass(frozen=True)
class Box:
    """0~1000 相对坐标的框"""

    x1: int
    y1: int
    x2: int
    y2: int
    label: str = field(default="", compare=False)

    @property
    def w(self) -> int:
        return self.x2 - self.x1

    @property
    def h(self) -> int:
        return self.y2 - self.y1

    @property
    def center(self) -> tuple[float, float]:
        return (self.x1 + self.x2) / 2, (self.y1 + self.y2) / 2

    def is_near(self, prev: "Box") -> bool:
        """本框中心落在上次框外扩一个框宽（高）的范围内 = 同一问题

        外扩留余量是因为模型给的框只是大致准确（方案 4.3）。
        """
        cx, cy = self.center
        return (prev.x1 - prev.w <= cx <= prev.x2 + prev.w
                and prev.y1 - prev.h <= cy <= prev.y2 + prev.h)

    def distance(self, prev: "Box") -> float:
        (ax, ay), (bx, by) = self.center, prev.center
        return ((ax - bx) ** 2 + (ay - by) ** 2) ** 0.5

    def to_bbox(self) -> dict:
        """转回 draw_bboxes 认的格式"""
        return {"label": self.label, "box_2d": [self.x1, self.y1, self.x2, self.y2]}


def _clamp(v: float) -> int:
    return int(round(min(max(v, 0), _SCALE)))


def boxes_from_ai(bboxes: list, img_w: int, img_h: int) -> list[Box]:
    """模型返回的 bboxes → Box 列表

    模型给的是 0~1000 相对坐标；任一值 >1000 时按像素坐标处理（与 draw_bboxes 的判断一致）。
    格式不对、面积为零的框丢掉。
    """
    out: list[Box] = []
    for b in bboxes or []:
        if not isinstance(b, dict):
            continue
        raw = b.get("box_2d")
        if not isinstance(raw, (list, tuple)) or len(raw) != 4:
            continue
        try:
            x1, y1, x2, y2 = (float(v) for v in raw)
        except (TypeError, ValueError, OverflowError):   # 超长整数转 float 会溢出
            continue
        if not all(math.isfinite(v) for v in (x1, y1, x2, y2)):
            continue                                       # json 认 NaN / Infinity，取整会抛异常
        if max(x1, y1, x2, y2) > _SCALE:
            if img_w <= 0 or img_h <= 0:
                continue
            x1, x2 = x1 / img_w * _SCALE, x2 / img_w * _SCALE
            y1, y2 = y1 / img_h * _SCALE, y2 / img_h * _SCALE
        x1, x2 = sorted((x1, x2))
        y1, y2 = sorted((y1, y2))
        box = Box(_clamp(x1), _clamp(y1), _clamp(x2), _clamp(y2), str(b.get("label") or ""))
        if box.w > 0 and box.h > 0:
            out.append(box)
    return out


# ─── 坐标写进照片文件名（方案 3.2 第 2 步）──────────────────────
#
# 格式：`…__box_<每个框 8 个字符>.jpg`，x1 y1 x2 y2 各两位 36 进制（0~1000 → 00~rs）。
# 不用十进制的「680-280-990-650」是为了省长度：一个框 8 个字符，文件名里能记 18 个框。

_NAME_RE = re.compile(r"__box_([0-9a-z]+)")
_B36 = "0123456789abcdefghijklmnopqrstuvwxyz"

#: 文件名里最多记这么多个框（名字总长控制在 200 字符内，飞书上限约 250）
MAX_NAME_BOXES = 18
#: 框多过上限时，只合并挨得近的框：合并后宽、高都不超过这个值（0~1000 坐标，即画面的 25%）。
#: 不设上限的话，散落一地的垃圾会被合成占半个画面的大框，之后这片区域出的新问题全被
#: 当成同一个事件累加，不再派单。
MERGE_SIDE_CAP = 250


def _union(a: Box, b: Box) -> Box:
    return Box(min(a.x1, b.x1), min(a.y1, b.y1), max(a.x2, b.x2), max(a.y2, b.y2))


def _area(b: Box) -> int:
    return b.w * b.h


def merge_boxes(*groups: list[Box] | None) -> list[Box]:
    """几组框合成一组，去掉重复的（位置相同即重复）"""
    out: list[Box] = []
    for group in groups:
        for b in group or []:
            if b not in out:
                out.append(b)
    return out


def compact_boxes(boxes: list[Box], limit: int = MAX_NAME_BOXES) -> list[Box]:
    """框多过 limit 时减到 limit 个：先合并挨得近的两个（合并后不超过 MERGE_SIDE_CAP、
    面积增加最少），没有能合的就丢掉面积最小的那个

    减掉的框只是位置记得粗一点，不影响照片上画的框。
    """
    out = merge_boxes(boxes)
    while len(out) > limit:
        best: tuple[int, int, int] | None = None
        for i in range(len(out)):
            for j in range(i + 1, len(out)):
                u = _union(out[i], out[j])
                if u.w > MERGE_SIDE_CAP or u.h > MERGE_SIDE_CAP:
                    continue
                cost = _area(u) - _area(out[i]) - _area(out[j])
                if best is None or cost < best[0]:
                    best = (cost, i, j)
        if best is None:
            out.pop(min(range(len(out)), key=lambda k: _area(out[k])))
            continue
        _, i, j = best
        merged = _union(out[i], out[j])
        out = [b for k, b in enumerate(out) if k not in (i, j)] + [merged]
    return out


def _b36(v: int) -> str:
    return _B36[v // 36] + _B36[v % 36]


def boxes_to_name_suffix(boxes: list[Box]) -> str:
    """`__box_` + 每个框 8 个字符；没有框返回空串。最多记 MAX_NAME_BOXES 个"""
    if not boxes:
        return ""
    return "__box_" + "".join(_b36(b.x1) + _b36(b.y1) + _b36(b.x2) + _b36(b.y2)
                              for b in compact_boxes(boxes))


def boxes_from_name(name: str) -> list[Box] | None:
    """从附件文件名取回框坐标；文件名里没有坐标（或格式不对）返回 None"""
    m = _NAME_RE.search(name or "")
    if not m or len(m.group(1)) % 8:
        return None
    raw = m.group(1)
    out: list[Box] = []
    for i in range(0, len(raw), 8):
        x1, y1, x2, y2 = (int(raw[i + k:i + k + 2], 36) for k in (0, 2, 4, 6))
        if x2 > x1 and y2 > y1 and max(x2, y2) <= _SCALE:
            out.append(Box(x1, y1, x2, y2))
    return out or None


# ─── 事件与动作 ──────────────────────────────────────────────

@dataclass
class OpenEvent:
    """点位上一条未关闭记录（复核员判定结果 = AI跟踪中）"""

    record_id: str
    count: int                      # 持续报警次数
    boxes: list[Box] | None         # 上次的位置；None = 取不到
    created_ms: int = 0


class Verdict(str, Enum):
    """裁局部比对的回答"""

    PRESENT = "在"
    GONE = "不在"
    UNCLEAR = "看不清"


class Kind(str, Enum):
    CREATE = "新建"           # 新问题：新建记录 → 飞书派单
    BUMP = "累加"             # 本轮的框落在它附近：次数 +1，照片第 1 张换成本轮图
    CONFIRM = "补漏判"         # 本轮没框到它，比对答「在」/本轮违规但没框：次数 +1，照片不换
    CLOSE = "关闭"            # 连续不在 → AI判断正常 + 恢复照片


@dataclass
class EventAction:
    kind: Kind
    record_id: str = ""             # CREATE 时为空
    boxes: list[Box] = field(default_factory=list)   # CREATE / BUMP：本轮要画在照片上的框
    count: int = 1                  # 写入后的持续报警次数
    compare_only: bool = False      # 比对旧图确认仍在，不是本轮主分析命中


@dataclass
class RoundPlan:
    """位置判断的结果：决定哪些记录要做裁局部比对"""

    matched: dict[str, list[Box]] = field(default_factory=dict)  # 记录 → 本轮落在它附近的框
    compare: list[str] = field(default_factory=list)             # 本轮没框到、要比对的记录
    new_boxes: list[Box] = field(default_factory=list)           # 落不到任何记录附近的框


def plan_round(status: str, boxes: list[Box], events: list[OpenEvent]) -> RoundPlan:
    """位置判断（方案 3.2 第 3~5 步）

    只有「违规」「正常」两种结论会进来比；无法判断 / 无相关图像什么都不做（方案 3.3）。
    一个框落在多条记录附近时，归给中心最近的那条。
    """
    plan = RoundPlan()
    if status not in (AI_VIOLATION, AI_NORMAL):
        return plan
    if status == AI_VIOLATION and not boxes:
        return plan            # 违规却没给框：算到最近一条记录上（resolve_round），不用比对
    known = [e for e in events if e.boxes]
    if status == AI_VIOLATION:
        for b in boxes:
            hits = [(b.distance(pb), e.record_id)
                    for e in known for pb in e.boxes if b.is_near(pb)]
            if hits:
                plan.matched.setdefault(min(hits)[1], []).append(b)
            else:
                plan.new_boxes.append(b)
    plan.compare = [e.record_id for e in known if e.record_id not in plan.matched]
    return plan


def resolve_round(
    status: str,
    boxes: list[Box],
    events: list[OpenEvent],
    plan: RoundPlan,
    verdicts: dict[str, Verdict | None],
    recovery: dict[str, int],
    *, merge_matches: bool = False,
) -> tuple[list[EventAction], dict[str, int]]:
    """方案 3.3 / 3.4：本轮要写的动作 + 更新后的恢复计数

    :param verdicts: plan.compare 里每条记录的比对回答；None = 比对失败（当看不清）
    :param recovery: 每条记录已连续判「不在」（取不到位置的记录：单图「正常」）的轮数
    :return: (动作列表, 新的恢复计数 —— 只含仍未关闭的记录)
    """
    rec = {e.record_id: recovery.get(e.record_id, 0) for e in events}
    if status not in (AI_VIOLATION, AI_NORMAL):
        return [], rec
    by_id = {e.record_id: e for e in events}
    blind = [e for e in events if not e.boxes]
    actions: list[EventAction] = []

    if status == AI_VIOLATION:
        if not events:
            return [EventAction(Kind.CREATE, boxes=list(boxes))], rec
        if not boxes:
            # 模型判违规却没给框：没法比位置，算到最近一条未关闭记录上（方案 3.4 第 1 条）
            latest = max(events, key=lambda e: e.created_ms)
            rec[latest.record_id] = 0
            for e in blind:
                rec[e.record_id] = 0      # 单图仍判违规，取不到位置的记录不算恢复
            return [EventAction(Kind.CONFIRM, latest.record_id, count=latest.count + 1)], rec
        # 多个标签同时命中时，将新位置一并并入匹配框最多的旧事件。
        # 其他已匹配的历史事件仍清零恢复计数，不重复写入本轮的合并结论。
        primary = None
        if merge_matches and plan.matched:
            primary = max(plan.matched, key=lambda rid: len(plan.matched[rid]))
        for rid, matched in plan.matched.items():
            rec[rid] = 0
            if primary is None or rid == primary:
                drawn = list(matched if primary is None else boxes)
                actions.append(EventAction(Kind.BUMP, rid, drawn, by_id[rid].count + 1))
        if plan.new_boxes and primary is None:
            if blind:
                # 有取不到位置的记录时不新建，累加到其中最近的一条；
                # 照片换成带坐标的本轮图后，它下一轮就有位置了
                latest = max(blind, key=lambda e: e.created_ms)
                rec[latest.record_id] = 0
                actions.append(EventAction(Kind.BUMP, latest.record_id,
                                           list(plan.new_boxes), latest.count + 1))
            else:
                actions.append(EventAction(Kind.CREATE, boxes=list(plan.new_boxes)))
        for e in blind:
            rec[e.record_id] = 0      # 单图仍判违规，取不到位置的记录不算恢复
    else:
        for e in blind:
            rec[e.record_id] += 1
            if rec[e.record_id] >= BLIND_RECOVER_ROUNDS:
                actions.append(EventAction(Kind.CLOSE, e.record_id, count=e.count))

    for rid in plan.compare:
        v = verdicts.get(rid)
        if v == Verdict.PRESENT:
            rec[rid] = 0
            actions.append(EventAction(Kind.CONFIRM, rid, count=by_id[rid].count + 1, compare_only=True))
        elif v == Verdict.GONE:
            rec[rid] += 1
            if rec[rid] >= RECOVER_ROUNDS:
                actions.append(EventAction(Kind.CLOSE, rid, count=by_id[rid].count))
        # 看不清 / 比对失败：不动

    closed = {a.record_id for a in actions if a.kind == Kind.CLOSE}
    return actions, {k: v for k, v in rec.items() if k not in closed}


def resolve_unplaced(
    events: list[OpenEvent],
    plan: RoundPlan,
    verdicts: dict[str, Verdict | None],
    recovery: dict[str, int],
) -> tuple[list[EventAction], dict[str, int]]:
    """违规成立、但位置不可信（v2.9.3：框画偏了，整图确认确有问题）

    - 点位没有未关闭记录 → 新建一条不带位置的记录（下一轮框对了再补上位置）
    - 有 → 有位置的记录照常比对（plan 按「正常」排出来的比对；答「在」的累加），不新建、
      不往某条记录上硬算（以前「违规没给框」是算到最新一条上，那条可能是别的问题，还会让其他记录这一轮不比对）；
      取不到位置的记录这一轮不算恢复（确实有问题，只是不知道在哪）
    """
    if not events:
        return [EventAction(Kind.CREATE, boxes=[])], {}
    actions, rec = resolve_round(AI_NORMAL, [], events, plan, verdicts, recovery)
    blind = {e.record_id for e in events if not e.boxes}
    actions = [a for a in actions if not (a.kind == Kind.CLOSE and a.record_id in blind)]
    for rid in blind:
        rec[rid] = 0
    return actions, rec
