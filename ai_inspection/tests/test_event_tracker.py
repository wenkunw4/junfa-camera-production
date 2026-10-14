"""报警事件化纯函数：方案 3.3 每一行、3.4 每条兜底"""
import pytest

from src.event_tracker import (
    BLIND_RECOVER_ROUNDS,
    MAX_NAME_BOXES,
    RECOVER_ROUNDS,
    Box,
    Kind,
    OpenEvent,
    Verdict,
    boxes_from_ai,
    boxes_from_name,
    boxes_to_name_suffix,
    compact_boxes,
    merge_boxes,
    plan_round,
    resolve_round,
)
from src.feishu_constants import AI_NO_IMAGE, AI_NORMAL, AI_UNCERTAIN, AI_VIOLATION

TRASH = Box(100, 600, 200, 700)          # 左下角一堆垃圾
CAR = Box(700, 300, 900, 500)             # 右上一辆车


def _ev(rid: str, boxes, count: int = 1, created: int = 0) -> OpenEvent:
    return OpenEvent(rid, count, boxes, created)


def _round(status, boxes, events, verdicts=None, recovery=None):
    plan = plan_round(status, boxes, events)
    actions, rec = resolve_round(status, boxes, events, plan, verdicts or {}, recovery or {})
    return plan, actions, rec


# ─── 位置判断 ─────────────────────────────────────────────────

class TestNear:
    def test_same_box_is_near(self) -> None:
        assert TRASH.is_near(TRASH)

    def test_shifted_within_one_box_width_is_near(self) -> None:
        moved = Box(250, 600, 350, 700)            # 中心 x=300，上次框 100~200，外扩一个框宽到 300
        assert moved.is_near(TRASH)

    def test_beyond_one_box_width_is_not_near(self) -> None:
        far = Box(260, 600, 360, 700)              # 中心 x=310 > 300
        assert not far.is_near(TRASH)

    def test_vertical_uses_box_height(self) -> None:
        assert Box(100, 750, 200, 850).is_near(TRASH)       # 中心 y=800 = 700+100
        assert not Box(100, 760, 200, 860).is_near(TRASH)

    def test_box_at_image_edge(self) -> None:
        edge = Box(0, 900, 50, 1000)
        assert Box(0, 950, 30, 1000).is_near(edge)


class TestBoxesFromAI:
    def test_normalized_kept(self) -> None:
        got = boxes_from_ai([{"label": "垃圾", "box_2d": [100, 600, 200, 700]}], 1920, 1080)
        assert got == [TRASH] and got[0].label == "垃圾"

    def test_pixels_converted(self) -> None:
        """任一值 >1000 才按像素处理（与 draw_bboxes 同一个判断）"""
        got = boxes_from_ai([{"box_2d": [384, 1296, 768, 1512]}, {"box_2d": [0, 0, 3840, 2160]}], 3840, 2160)
        assert got[0] == TRASH
        assert got[1] == Box(0, 0, 1000, 1000)

    @pytest.mark.parametrize("bad", [
        {"box_2d": [1, 2, 3]}, {"box_2d": "x"}, {"label": "人"}, "not-a-dict",
        {"box_2d": [100, 100, 100, 200]},           # 零宽
        {"box_2d": ["a", 1, 2, 3]},
    ])
    def test_malformed_dropped(self, bad) -> None:
        assert boxes_from_ai([bad], 1920, 1080) == []

    def test_swapped_corners_fixed(self) -> None:
        assert boxes_from_ai([{"box_2d": [200, 700, 100, 600]}], 1, 1) == [TRASH]


class TestNameCoords:
    def test_roundtrip(self) -> None:
        name = "marked_rec123_20261009" + boxes_to_name_suffix([TRASH, CAR]) + ".jpg"
        assert boxes_from_name(name) == [TRASH, CAR]

    def test_fixed_width_base36(self) -> None:
        """每个框 8 个字符：x1 y1 x2 y2 各两位 36 进制"""
        assert boxes_to_name_suffix([Box(680, 280, 990, 650)]) == "__box_iw7srii2"
        assert boxes_from_name("x__box_iw7srii2.jpg") == [Box(680, 280, 990, 650)]
        assert boxes_from_name("x__box_0000rsrs.jpg") == [Box(0, 0, 1000, 1000)]

    @pytest.mark.parametrize("name", ["", "photo.jpg", "a__box_.jpg", "a__box_1-2-3.jpg"])
    def test_no_coords(self, name) -> None:
        assert boxes_from_name(name) is None

    def test_invalid_box_ignored(self) -> None:
        assert boxes_from_name("a__box_05050509.jpg") is None          # x2 不大于 x1
        assert boxes_from_name("a__box_0000rsrt.jpg") is None          # 超出 1000
        assert boxes_from_name("a__box_0000rsr.jpg") is None           # 长度不是 8 的倍数

    def test_no_boxes_no_suffix(self) -> None:
        assert boxes_to_name_suffix([]) == ""


# ─── 方案 3.3 每一行 ──────────────────────────────────────────

def test_violation_without_open_record_creates() -> None:
    _, actions, _ = _round(AI_VIOLATION, [TRASH], [])
    assert [(a.kind, a.boxes, a.count) for a in actions] == [(Kind.CREATE, [TRASH], 1)]


def test_box_near_previous_position_bumps_and_skips_compare() -> None:
    ev = _ev("r1", [TRASH], count=3)
    plan, actions, _ = _round(AI_VIOLATION, [Box(110, 610, 210, 710)], [ev])
    assert plan.compare == []
    assert [(a.kind, a.record_id, a.count) for a in actions] == [(Kind.BUMP, "r1", 4)]
    assert actions[0].boxes == [Box(110, 610, 210, 710)]      # 照片只画这条记录的框


def test_unmatched_record_compare_present_confirms() -> None:
    ev = _ev("r1", [TRASH], count=2)
    plan, actions, _ = _round(AI_NORMAL, [], [ev], {"r1": Verdict.PRESENT})
    assert plan.compare == ["r1"]
    assert [(a.kind, a.record_id, a.count, a.boxes) for a in actions] == [(Kind.CONFIRM, "r1", 3, [])]


def test_compare_gone_twice_closes() -> None:
    ev = _ev("r1", [TRASH], count=5)
    _, a1, rec = _round(AI_NORMAL, [], [ev], {"r1": Verdict.GONE})
    assert a1 == [] and rec == {"r1": 1}
    _, a2, rec = _round(AI_NORMAL, [], [ev], {"r1": Verdict.GONE}, rec)
    assert [(a.kind, a.record_id, a.count) for a in a2] == [(Kind.CLOSE, "r1", 5)]
    assert rec == {}                       # 关闭后不再计数
    assert RECOVER_ROUNDS == 2


def test_present_resets_recovery() -> None:
    ev = _ev("r1", [TRASH])
    _, _, rec = _round(AI_NORMAL, [], [ev], {"r1": Verdict.PRESENT}, {"r1": 1})
    assert rec == {"r1": 0}


def test_bump_resets_recovery() -> None:
    ev = _ev("r1", [TRASH])
    _, _, rec = _round(AI_VIOLATION, [TRASH], [ev], recovery={"r1": 1})
    assert rec == {"r1": 0}


@pytest.mark.parametrize("verdict", [Verdict.UNCLEAR, None])
def test_unclear_or_failed_compare_does_nothing(verdict) -> None:
    ev = _ev("r1", [TRASH])
    _, actions, rec = _round(AI_NORMAL, [], [ev], {"r1": verdict}, {"r1": 1})
    assert actions == [] and rec == {"r1": 1}


def test_box_far_from_any_record_creates_new() -> None:
    ev = _ev("r1", [TRASH])
    plan, actions, _ = _round(AI_VIOLATION, [CAR], [ev], {"r1": Verdict.PRESENT})
    assert plan.new_boxes == [CAR] and plan.compare == ["r1"]
    kinds = sorted((a.kind.value, a.record_id) for a in actions)
    assert kinds == sorted([(Kind.CREATE.value, ""), (Kind.CONFIRM.value, "r1")])


def test_multiple_new_boxes_merge_into_one_record() -> None:
    _, actions, _ = _round(AI_VIOLATION, [TRASH, CAR], [])
    assert len(actions) == 1 and actions[0].boxes == [TRASH, CAR]


@pytest.mark.parametrize("status", [AI_UNCERTAIN, AI_NO_IMAGE, "截图失败", ""])
def test_non_verdict_rounds_do_nothing(status) -> None:
    ev = _ev("r1", [TRASH])
    plan, actions, rec = _round(status, [TRASH], [ev], recovery={"r1": 1})
    assert plan.compare == [] and actions == [] and rec == {"r1": 1}


def test_normal_without_open_record_writes_nothing() -> None:
    _, actions, _ = _round(AI_NORMAL, [], [])
    assert actions == []


def test_second_problem_at_same_point_creates_new_record() -> None:
    ev = _ev("r1", [TRASH])
    _, actions, _ = _round(AI_VIOLATION, [TRASH, CAR], [ev])
    assert sorted(a.kind.value for a in actions) == sorted([Kind.BUMP.value, Kind.CREATE.value])
    create = next(a for a in actions if a.kind == Kind.CREATE)
    assert create.boxes == [CAR]


def test_box_near_two_records_goes_to_closest() -> None:
    a = _ev("a", [Box(100, 100, 200, 200)])
    b = _ev("b", [Box(260, 100, 360, 200)])
    plan, _, _ = _round(AI_VIOLATION, [Box(240, 100, 340, 200)], [a, b])
    assert list(plan.matched) == ["b"] and plan.compare == ["a"]


def test_record_with_several_boxes_matches_any() -> None:
    ev = _ev("r1", [TRASH, CAR])
    plan, actions, _ = _round(AI_VIOLATION, [CAR], [ev])
    assert plan.matched == {"r1": [CAR]} and actions[0].kind == Kind.BUMP


# ─── 方案 3.4 兜底 ───────────────────────────────────────────

def test_violation_without_boxes_counts_on_latest_record() -> None:
    old, new = _ev("old", [TRASH], created=1), _ev("new", [CAR], count=4, created=2)
    plan, actions, _ = _round(AI_VIOLATION, [], [old, new], {"old": Verdict.GONE, "new": Verdict.GONE})
    assert [(a.kind, a.record_id, a.count) for a in actions] == [(Kind.CONFIRM, "new", 5)]


def test_violation_without_boxes_and_no_record_creates() -> None:
    _, actions, _ = _round(AI_VIOLATION, [], [])
    assert [(a.kind, a.boxes) for a in actions] == [(Kind.CREATE, [])]


def test_blind_record_takes_new_boxes_instead_of_creating() -> None:
    blind = _ev("b", None, count=2)
    _, actions, _ = _round(AI_VIOLATION, [CAR], [blind])
    assert [(a.kind, a.record_id, a.boxes, a.count) for a in actions] == [(Kind.BUMP, "b", [CAR], 3)]


def test_blind_record_closes_after_three_normal_rounds() -> None:
    blind = _ev("b", None, count=2)
    rec: dict = {}
    for _ in range(BLIND_RECOVER_ROUNDS - 1):
        _, actions, rec = _round(AI_NORMAL, [], [blind], recovery=rec)
        assert actions == []
    _, actions, rec = _round(AI_NORMAL, [], [blind], recovery=rec)
    assert [(a.kind, a.record_id) for a in actions] == [(Kind.CLOSE, "b")]
    assert BLIND_RECOVER_ROUNDS == 3


def test_blind_record_recovery_reset_by_violation() -> None:
    blind, known = _ev("b", None, created=1), _ev("k", [TRASH], created=2)
    _, _, rec = _round(AI_VIOLATION, [TRASH], [blind, known], recovery={"b": 2})
    assert rec["b"] == 0


def test_blind_record_not_compared() -> None:
    plan, _, _ = _round(AI_NORMAL, [], [_ev("b", None)])
    assert plan.compare == []


# ─── 评审补充：文件名长度、违规没给框 ───────────────────────────

def test_many_boxes_are_compacted_in_name() -> None:
    """模型一次框二十多个（成排电动车）：文件名里最多记 MAX_NAME_BOXES 个，否则超过飞书文件名上限、整轮丢失"""
    boxes = [Box(i * 40, 400, i * 40 + 35, 500) for i in range(25)]
    suffix = boxes_to_name_suffix(boxes)
    parsed = boxes_from_name("marked_recvvbctpqwLfb_1760000000000" + suffix + ".jpg")
    assert len(parsed) <= MAX_NAME_BOXES
    assert len("marked_recvvbctpqwLfb_1760000000000" + suffix + ".jpg") < 250
    # 合并后的框仍覆盖原来每个框的位置
    for b in boxes:
        assert any(b.is_near(p) for p in parsed)


def test_compact_merges_nearest_first() -> None:
    near_a, near_b, far = Box(100, 100, 150, 150), Box(160, 100, 210, 150), Box(800, 800, 850, 850)
    assert compact_boxes([near_a, near_b, far], limit=2) == [far, Box(100, 100, 210, 150)]
    assert compact_boxes([near_a, far], limit=8) == [near_a, far]


def test_merge_boxes_dedupes() -> None:
    assert merge_boxes([TRASH, CAR], None, [TRASH]) == [TRASH, CAR]


def test_violation_without_boxes_does_not_compare() -> None:
    """没给框时不比对：比了也用不上，白花模型调用"""
    plan, _, _ = _round(AI_VIOLATION, [], [_ev("a", [TRASH]), _ev("b", [CAR])])
    assert plan.compare == []


def test_violation_without_boxes_resets_every_blind_record() -> None:
    a, b = _ev("a", None, created=1), _ev("b", None, created=2)
    _, actions, rec = _round(AI_VIOLATION, [], [a, b], recovery={"a": 2, "b": 2})
    assert [x.record_id for x in actions] == ["b"] and rec == {"a": 0, "b": 0}


def test_scattered_boxes_are_kept_as_is() -> None:
    """⭐ 散落的十几处垃圾不合并：合成大框会把整片区域之后的新问题都算成这一件、不再派单"""
    boxes = [Box(x, y, x + 40, y + 40) for x in (50, 300, 550, 800) for y in (50, 300, 550, 800)][:14]
    assert boxes_from_name("m" + boxes_to_name_suffix(boxes) + ".jpg") == boxes


def test_far_apart_boxes_are_dropped_not_merged() -> None:
    """超过上限又没有挨得近的：丢掉最小的，不合成横跨画面的大框"""
    # 间距 240：任意两个框合并后边长都超过 MERGE_SIDE_CAP（250），没有能合的
    boxes = [Box(x, y, x + 20 + (x + y) % 7, y + 20) for x in range(0, 1000, 240) for y in range(0, 1000, 240)]
    assert len(boxes) > MAX_NAME_BOXES
    got = compact_boxes(boxes)
    assert len(got) == MAX_NAME_BOXES and all(b in boxes for b in got)


@pytest.mark.parametrize("raw", [
    [float("nan"), 100, 200, 300], [100, float("inf"), 200, 300], [10 ** 400, 100, 200, 300],
])
def test_non_finite_or_huge_coordinates_dropped(raw) -> None:
    """json 认 NaN / Infinity，小模型偶尔吐出超长整数：丢掉这个框，不能抛异常"""
    assert boxes_from_ai([{"label": "垃圾", "box_2d": raw}, {"label": "垃圾", "box_2d": [1, 2, 30, 40]}],
                         1920, 1080) == [Box(1, 2, 30, 40, "垃圾")]



# ─── v2.9.3 位置不可信的违规（框画偏了、整图确认有问题）─────────────────────

from src.event_tracker import resolve_unplaced  # noqa: E402


def test_unplaced_without_open_records_creates_blind_record() -> None:
    actions, rec = resolve_unplaced([], plan_round(AI_NORMAL, [], []), {}, {})
    assert [(a.kind, a.boxes) for a in actions] == [(Kind.CREATE, [])] and rec == {}


def test_unplaced_compares_positioned_records_instead_of_guessing() -> None:
    """有位置的记录照常比对：答「在」的累加，不新建、不往最新那条上硬算"""
    park = OpenEvent("r_park", 3, [Box(700, 200, 900, 400)], created_ms=1)
    trash = OpenEvent("r_trash", 1, [Box(100, 600, 200, 700)], created_ms=2)
    plan = plan_round(AI_NORMAL, [], [park, trash])
    assert sorted(plan.compare) == ["r_park", "r_trash"]
    actions, rec = resolve_unplaced([park, trash], plan,
                                    {"r_park": Verdict.PRESENT, "r_trash": Verdict.GONE}, {})
    assert [(a.kind, a.record_id, a.count) for a in actions] == [(Kind.CONFIRM, "r_park", 4)]
    assert rec == {"r_park": 0, "r_trash": 1}                   # 不在的照常往恢复走


def test_unplaced_does_not_recover_blind_records() -> None:
    """取不到位置的记录：这一轮确实有问题（只是不知道在哪），不算恢复、不关"""
    blind = OpenEvent("r_blind", 2, None, created_ms=1)
    actions, rec = resolve_unplaced([blind], plan_round(AI_NORMAL, [], [blind]), {},
                                    {"r_blind": BLIND_RECOVER_ROUNDS - 1})
    assert actions == [] and rec == {"r_blind": 0}
