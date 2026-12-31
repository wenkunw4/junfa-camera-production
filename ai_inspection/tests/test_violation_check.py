"""违规二次复核（v2.9.2）：按标签选问题、解析回答、裁图、框的去留"""
import io
import json
from pathlib import Path

import pytest
from PIL import Image

from src.ai_provider import AIResult
from src.event_tracker import Box
from src.violation_check import (MAX_CALLS, MAX_CHECKS, check, crop_jpeg, parse_verdict, question_for,
                                 whole_question_for)


@pytest.mark.parametrize(("label", "word"), [
    ("违停车", "车位线以外"), ("违停", "车位线以外"), (" 违停车 ", "车位线以外"),
    ("垃圾", "散落废弃物"),
    ("垃圾桶满溢", "超出桶口"),
    ("淹水", "液态积水"), ("积水", "液态积水"),
])
def test_question_by_label(label, word) -> None:
    q = question_for(label)
    assert word in q and q.endswith('{"违规": "是|否", "理由": ""}')


@pytest.mark.parametrize("label", [
    # 没在真实图片上测过的标签：原样放行（火情宁可多报；人员类一个人的局部看不出「聚集」）
    "明火", "浓烟", "火灾", "火情", "电动车违停", "座椅睡岗", "趴桌睡岗", "抽烟", "人员聚集",
    "占道经营", "人", "车", "保安在岗人员", "",
    # 关键字相近的未来标签不能套错问题
    "自行车违停", "防火门未关", "垃圾桶未盖",
    # 模型把模板原样抄回来
    "违停车 | 垃圾 | 火灾 | 淹水",
])
def test_labels_outside_scope_are_not_checked(label) -> None:
    assert question_for(label) is None


@pytest.mark.parametrize(("raw", "want"), [
    ('{"违规": "是", "理由": "地上有塑料袋"}', (True, "地上有塑料袋")),
    ('{"违规": "否", "理由": "车在车位里"}', (False, "车在车位里")),
    ('{"违规": "不是"}', (False, "")), ('{"违规": "没有"}', (False, "")),
    ('{"违规": false}', (False, "")), ('{"违规": true, "理由": "x"}', (True, "x")),
    ('<think>先看看{"违规":"是"}</think>{"违规": "否", "理由": ""}', (False, "")),
    ('<think>想想 {"违规": "是"} 还没想完', (None, "")),               # 没闭合的思考不能当答案
    ('```json\n{"违规": "否"}\n```', (False, "")),
    ('{"违规": "是|否", "理由": ""}', (None, "")),                       # 抄模板
    ('{"上次问题": "在"}', (None, "")),
    ('{"违规": "看不清"}', (False, "")), ('{"违规": "不确定"}', (False, "")),   # 问题要求看不清答否
    ("看不清", (None, "")), ("", (None, "")), (None, (None, "")),
])
def test_parse_verdict(raw, want) -> None:
    assert parse_verdict(raw) == want


# ─── check ────────────────────────────────────────────────

class ScriptedAI:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.prompts: list[str] = []
        self.crops: list[bytes] = []

    def ask(self, image_bytes, prompt, point_id=""):
        self.prompts.append(prompt)
        self.crops.append(image_bytes)
        if not self.answers:   # pytest.fail 不会被 check() 的 except Exception 吞掉
            pytest.fail(f"多调用了一次模型：{prompt[:30]}")
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a if a.startswith("{") or not a else json.dumps({"违规": a, "理由": ""}, ensure_ascii=False)


@pytest.fixture
def frame(tmp_path: Path) -> str:
    p = tmp_path / "frame.jpg"
    Image.new("RGB", (1920, 1080), (120, 120, 120)).save(p, "JPEG")
    return str(p)


TRASH = {"label": "垃圾", "box_2d": [100, 600, 200, 700]}
CAN = {"label": "垃圾桶满溢", "box_2d": [300, 200, 400, 400]}
FIRE = {"label": "明火", "box_2d": [600, 100, 700, 300]}
BAD = {"label": "垃圾", "box_2d": [500, 500, 500, 500]}           # 面积为零，定位不了


def viol(*boxes, reason="草坪区域有散落垃圾，垃圾桶满溢"):
    return AIResult("违规", reason, "{}", list(boxes))


def test_all_rejected_becomes_normal(frame) -> None:
    ai = ScriptedAI("否", "否", "否", "否")          # 先问完局部（垃圾、满溢），再各问一次整图
    got = check(ai, frame, viol(TRASH, CAN), point_id="p1")
    assert got.status == "正常" and got.bboxes == []
    assert got.reason == "复核否定：草坪区域有散落垃圾，垃圾桶满溢"
    assert "散落废弃物" in ai.prompts[0] and "超出桶口" in ai.prompts[1]
    assert ai.prompts[2:] == [whole_question_for("垃圾"), whole_question_for("垃圾桶满溢")]
    assert ai.answers == []


def test_partly_rejected_keeps_confirmed_and_notes_exclusion(frame) -> None:
    ai = ScriptedAI("否", "是", "否")                # 局部：垃圾否、满溢是；整图：垃圾否
    got = check(ai, frame, viol(TRASH, CAN))
    assert got.status == "违规" and got.bboxes == [CAN]
    assert got.reason == "草坪区域有散落垃圾，垃圾桶满溢（复核排除：垃圾）"
    assert ai.answers == []


def test_all_confirmed_keeps_everything(frame) -> None:
    r = viol(TRASH, CAN)
    got = check(ScriptedAI("是", "是"), frame, r)
    assert got.status == "违规" and got.bboxes == [TRASH, CAN] and got.reason == r.reason


@pytest.mark.parametrize("answer", ['{"违规": "是|否"}', "说不清"])
def test_unparseable_keeps_the_box(frame, answer) -> None:
    got = check(ScriptedAI(answer), frame, viol(TRASH))
    assert got.status == "违规" and got.bboxes == [TRASH]


def test_call_failure_keeps_rest_without_asking(frame) -> None:
    """网关出错一次，本轮其余框不再问（每次都要走完整重试，会拖住这个点位）"""
    ai = ScriptedAI(RuntimeError("网关 502"))
    got = check(ai, frame, viol(TRASH, CAN))
    assert got.bboxes == [TRASH, CAN] and len(ai.prompts) == 1


def test_at_most_max_checks_boxes_asked(frame) -> None:
    boxes = [{"label": "垃圾", "box_2d": [i * 100, 100, i * 100 + 50, 150]} for i in range(MAX_CHECKS + 2)]
    ai = ScriptedAI(*["否"] * (MAX_CHECKS + 1))
    got = check(ai, frame, viol(*boxes))
    assert len(ai.prompts) == MAX_CHECKS + 1                            # 局部 4 次 + 同一类别整图只问 1 次
    assert got.status == "违规" and got.bboxes == boxes[MAX_CHECKS:]     # 没问的保留


def test_out_of_scope_label_untouched(frame) -> None:
    """火情等没测过的标签：不问、原样返回同一个对象"""
    ai = ScriptedAI()
    r = viol(FIRE)
    assert check(ai, frame, r) is r and ai.prompts == []


def test_out_of_scope_box_survives_rejection_of_others(frame) -> None:
    got = check(ScriptedAI("否", "否"), frame, viol(TRASH, FIRE))
    assert got.status == "违规" and got.bboxes == [FIRE]


def test_unlocatable_box_does_not_keep_round_violation(frame) -> None:
    """定位不了的框 + 能定位的框被否定 → 正常（否则会被当成「违规没给框」累加到别的记录上）"""
    got = check(ScriptedAI("否", "否"), frame, viol(BAD, TRASH))
    assert got.status == "正常" and got.bboxes == []


@pytest.mark.parametrize("bad", [
    {"label": "垃圾", "box_2d": [float("nan"), 1, 2, 3]},
    {"label": "垃圾", "box_2d": [10 ** 400, 1, 2, 3]},
    {"label": "垃圾", "box_2d": [1, 2, 3]},
    "不是字典",
])
def test_only_unlocatable_boxes_untouched(frame, bad) -> None:
    ai = ScriptedAI()
    r = viol(bad)
    assert check(ai, frame, r) is r and ai.prompts == []


def test_not_violation_or_no_boxes_untouched(frame) -> None:
    ai = ScriptedAI()
    normal = AIResult("正常", "整洁", "{}")
    no_box = viol()
    assert check(ai, frame, normal) is normal
    assert check(ai, frame, no_box) is no_box
    assert ai.prompts == []


def test_unreadable_image_untouched(tmp_path) -> None:
    r = viol(TRASH)
    assert check(ScriptedAI("否"), str(tmp_path / "missing.jpg"), r) is r


def test_pixel_coordinates_and_crop_size(frame) -> None:
    """坐标 >1000 按像素算（与画框一致）；送去复核的是放大到 960×720 的一块"""
    ai = ScriptedAI("否", "否")
    check(ai, frame, viol({"label": "垃圾", "box_2d": [1500, 800, 1600, 900]}))
    assert Image.open(io.BytesIO(ai.crops[0])).size == (960, 720)


def _dark_centroid(jpeg: bytes) -> tuple[float, float, int]:
    im = Image.open(io.BytesIO(jpeg)).convert("L")
    pts = [(i % im.width, i // im.width) for i, p in enumerate(im.getdata()) if p < 40]
    return sum(x for x, _ in pts) / len(pts), sum(y for _, y in pts) / len(pts), len(pts)


def _plain_crop(img, box) -> bytes:
    from src.crop_compare import crop_region, fit_panel
    buf = io.BytesIO()
    fit_panel(img.crop(crop_region([box], img.width, img.height))).save(buf, "JPEG")
    return buf.getvalue()


def _box_image(box: Box) -> tuple[Image.Image, tuple[int, int, int, int]]:
    W, H = 1920, 1080
    img = Image.new("RGB", (W, H), (255, 255, 255))
    px = (int(box.x1 * W / 1000), int(box.y1 * H / 1000), int(box.x2 * W / 1000), int(box.y2 * H / 1000))
    img.paste((0, 0, 0), px)
    return img, px


def test_inner_box_is_centered_and_enlarged() -> None:
    """问题说的是「画面中间」：画面内部的框在裁图正中，并且被放大"""
    img, px = _box_image(Box(100, 600, 200, 700))
    cx, cy, n = _dark_centroid(crop_jpeg(img, Box(100, 600, 200, 700)))
    assert abs(cx - 480) < 15 and abs(cy - 360) < 15
    assert n > (px[2] - px[0]) * (px[3] - px[1])


@pytest.mark.parametrize("box", [Box(0, 400, 80, 700), Box(920, 0, 1000, 120), Box(0, 880, 60, 1000)])
def test_edge_box_pulled_toward_center(box) -> None:
    """贴边的框：补灰把它拉回中间（每侧补得有上限，不要求正中），比直接往里收的裁法更靠中"""
    img, _ = _box_image(box)
    cx, cy, _ = _dark_centroid(crop_jpeg(img, box))
    px_, py_, _ = _dark_centroid(_plain_crop(img, box))
    assert abs(cx - 480) < 0.15 * 960 and abs(cy - 360) < 0.15 * 720
    assert abs(cx - 480) + abs(cy - 360) < abs(px_ - 480) + abs(py_ - 360) - 30


def test_big_box_near_edge_not_shrunk_to_a_corner() -> None:
    """大框靠边（J184 积水 380,580-990,990）：补灰有上限，画面在送去的图里至少占一半以上"""
    img = Image.new("RGB", (1920, 1080), (0, 0, 0))
    crop = Image.open(io.BytesIO(crop_jpeg(img, Box(380, 580, 990, 990)))).convert("L")
    dark = sum(1 for p in crop.getdata() if p < 40)
    assert dark > crop.width * crop.height * 0.5


def test_unlocatable_out_of_scope_box_survives(frame) -> None:
    """火情框坐标坏了、同轮的垃圾框被否定：火情照旧报（不在复核范围的标签不受影响）"""
    bad_fire = {"label": "明火", "box_2d": [1, 2, 3]}
    got = check(ScriptedAI("否", "否"), frame, viol(bad_fire, TRASH, reason="有明火，有垃圾"))
    assert got.status == "违规" and got.bboxes == [bad_fire]


def test_exclusion_note_survives_long_reason(frame) -> None:
    got = check(ScriptedAI("否", "是", "否"), frame, viol(TRASH, CAN, reason="很长" * 300))
    assert got.reason.endswith("（复核排除：垃圾）")



# ─── 框画偏了的整图兜底（10-14 空港「监控室门口」框整体画偏）───────────────

def test_whole_image_rescues_drifted_box_without_position(frame) -> None:
    """局部否、整图是：报警成立，但这个框的坐标已知是错的，不带坐标（走「违规没给框」）"""
    ai = ScriptedAI("否", "是")
    got = check(ai, frame, viol(CAN))
    assert got.status == "违规" and got.bboxes == [] and got.unplaced
    assert got.reason.endswith("（框位置不准，未画框）")
    assert ai.prompts[1] == whole_question_for("垃圾桶满溢")
    assert ai.crops[1] == Path(frame).read_bytes()                      # 整图送的是原图
    assert Image.open(io.BytesIO(ai.crops[0])).size == (960, 720)       # 局部送的是放大的一块
    assert ai.answers == []


def test_same_category_confirmed_box_skips_whole(frame) -> None:
    """同一类里一个真框、一个误报框：真框局部确认了 → 框没漂，误报框直接删，不问整图
    （整图问的是「画面里有没有」，那个真框会让它答「有」，把误报框也救回来）"""
    fake = {"label": "垃圾", "box_2d": [600, 100, 700, 200]}
    ai = ScriptedAI("是", "否")
    got = check(ai, frame, viol(TRASH, fake))
    assert got.status == "违规" and got.bboxes == [TRASH]
    assert len(ai.prompts) == 2 and ai.answers == []


def test_rescued_category_does_not_drop_other_boxes(frame) -> None:
    """满溢局部是、垃圾局部否 + 整图是：满溢照常带框，垃圾不带坐标（不新增框）"""
    ai = ScriptedAI("否", "是", "是")
    got = check(ai, frame, viol(TRASH, CAN))
    assert got.status == "违规" and got.bboxes == [CAN]
    assert ai.answers == []


def test_confirmed_crop_does_not_ask_whole(frame) -> None:
    ai = ScriptedAI("是")
    check(ai, frame, viol(TRASH))
    assert len(ai.prompts) == 1


def test_whole_asked_once_per_question(frame) -> None:
    """同一问题（含同义标签「垃圾」「乱扔垃圾」）几个框都被局部否定：整图只问一次"""
    trash2 = {"label": "乱扔垃圾", "box_2d": [600, 600, 700, 700]}
    ai = ScriptedAI("否", "否", "否")
    got = check(ai, frame, viol(TRASH, trash2))
    assert got.status == "正常" and len(ai.prompts) == 3
    assert ai.prompts.count(whole_question_for("垃圾")) == 1 and ai.answers == []


@pytest.mark.parametrize("whole_answer", [RuntimeError("429"), "说不清", '{"违规": "是|否"}'])
def test_whole_unsure_falls_back_to_crop_no(frame, whole_answer) -> None:
    """整图没问成（限流 / 解析不出）：回到局部明确的「否」—— 整图只用来救框，救不成不能把误报放回来"""
    ai = ScriptedAI("否", whole_answer)
    got = check(ai, frame, viol(TRASH))
    assert got.status == "正常" and not got.unplaced and len(ai.prompts) == 2


def test_whole_call_failure_stops_further_asking(frame) -> None:
    """整图调用失败后，其余类别不再问整图，按局部的「否」删"""
    ai = ScriptedAI("否", "否", RuntimeError("429"))
    got = check(ai, frame, viol(TRASH, CAN))
    assert got.status == "正常" and len(ai.prompts) == 3


def test_whole_image_read_failure_falls_back_to_crop_no(tmp_path) -> None:
    """整图读不了（文件被删 / 被占用）：不当网关故障、不抛异常，按局部的「否」处理"""
    p = tmp_path / "frame.jpg"
    Image.new("RGB", (1920, 1080), (120, 120, 120)).save(p, "JPEG")

    class DeletingAI(ScriptedAI):
        def ask(self, image_bytes, prompt, point_id=""):
            out = super().ask(image_bytes, prompt, point_id)
            if len(self.prompts) == 2:
                p.unlink()                                  # 局部都问完后原图没了
            return out
    ai = DeletingAI("否", "是")
    got = check(ai, str(p), viol(TRASH, CAN))
    assert got.status == "违规" and got.bboxes == [CAN] and len(ai.prompts) == 2


def test_total_calls_capped(frame) -> None:
    """4 类各一个框、局部全否：局部 4 次 + 整图到上限为止，没问成的按局部的「否」"""
    boxes = [{"label": lab, "box_2d": [i * 200, 100, i * 200 + 50, 150]}
             for i, lab in enumerate(["垃圾", "垃圾桶满溢", "违停车", "淹水"])]
    ai = ScriptedAI(*["否"] * MAX_CALLS)
    got = check(ai, frame, viol(*boxes))
    assert len(ai.prompts) == MAX_CALLS and ai.answers == []
    assert got.status == "正常"                                          # 没问成整图的类别按局部的「否」


@pytest.mark.parametrize("label", ["违停车", "垃圾", "垃圾桶满溢", "淹水"])
def test_whole_question_wording(label) -> None:
    q = whole_question_for(label)
    assert q.startswith("这是一张监控画面。") and "局部" not in q and "画面中间" not in q
    assert q.endswith('{"违规": "是|否", "理由": ""}')


def test_whole_question_out_of_scope() -> None:
    assert whole_question_for("明火") is None


def test_long_reason_keeps_both_notes(frame) -> None:
    """满溢局部否 + 整图是（不带坐标）、垃圾局部否 + 整图否：两个注明都要在"""
    ai = ScriptedAI("否", "否", "否", "是")
    got = check(ai, frame, viol(TRASH, CAN, reason="很长" * 300))
    assert got.unplaced and "（复核排除：垃圾）" in got.reason and got.reason.endswith("（框位置不准，未画框）")


@pytest.mark.parametrize("label", ["垃圾", "废弃物", "散落垃圾", "乱扔垃圾"])
def test_parking_lock_exclusion_applies_to_crop_and_whole(label):
    for prompt in (question_for(label), whole_question_for(label)):
        assert "车位锁" in prompt and "另有可辨认的散落垃圾" in prompt
    assert "车位锁" not in question_for("垃圾桶满溢")
