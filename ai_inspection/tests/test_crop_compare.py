"""裁局部比对：与比对测试（tools/compare_eval V4）同一套裁法、提示词和解析"""
import io
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PIL import Image

from src.crop_compare import (
    PANEL_H,
    PANEL_W,
    GAP,
    ask_still_there,
    build_pair,
    build_prompt,
    crop_region,
    parse_answer,
)
from src.event_tracker import Box, Verdict

TOOLS = Path(__file__).resolve().parent.parent / "tools" / "compare_eval"


def _jpeg(size, color, square=None, square_color=(255, 0, 0)) -> bytes:
    img = Image.new("RGB", size, color)
    if square:
        img.paste(Image.new("RGB", (square[2] - square[0], square[3] - square[1]), square_color),
                  square[:2])
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=95)
    return buf.getvalue()


def test_prompt_identical_to_tested_v4() -> None:
    """提示词改一个字，测出来的准确率就不作数了"""
    sys.path.insert(0, str(TOOLS))
    try:
        import prompts
    finally:
        sys.path.remove(str(TOOLS))
    for desc in ("左下角有一堆垃圾", "", "x" * 300):
        assert build_prompt(desc) == prompts.build("V4", desc, "")


def test_crop_region_matches_tool_geometry() -> None:
    # 框 (192,648)-(384,756) 像素，宽 192 高 108 → 外扩 max(120,192,108)=192，上方再多 40
    assert crop_region([Box(100, 600, 200, 700)], 1920, 1080) == (0, 416, 576, 948)


def test_crop_region_small_box_uses_min_margin() -> None:
    x0, y0, x1, y1 = crop_region([Box(500, 500, 510, 510)], 1000, 1000)
    assert (x0, y0, x1, y1) == (380, 340, 630, 630)


def test_crop_region_covers_all_boxes() -> None:
    x0, _, x1, _ = crop_region([Box(100, 100, 150, 150), Box(800, 100, 850, 150)], 1000, 1000)
    assert x0 == 0 and x1 == 1000


def test_build_pair_layout_and_content() -> None:
    box = Box(400, 400, 600, 600)
    prev = _jpeg((1000, 1000), (0, 0, 255), square=(400, 400, 600, 600))          # 蓝底红块
    now = _jpeg((1000, 1000), (0, 0, 255))                                          # 红块没了
    img = Image.open(io.BytesIO(build_pair(prev, now, [box])))
    assert img.size == (PANEL_W * 2 + GAP, PANEL_H)
    lr, lg, lb = img.getpixel((PANEL_W // 2, PANEL_H // 2))
    rr, rg, rb = img.getpixel((PANEL_W + GAP + PANEL_W // 2, PANEL_H // 2))
    assert lr > 200 and lb < 60            # 左边中心是上次的红块
    assert rb > 200 and rr < 60            # 右边同一位置已经空了
    assert img.getpixel((PANEL_W + GAP // 2, 10)) > (240, 240, 240)   # 中间白色分隔条


def test_build_pair_scales_when_resolution_differs() -> None:
    """同一摄像头换过码流：右图按比例换算到同一块"""
    box = Box(400, 400, 600, 600)
    prev = _jpeg((1000, 1000), (0, 0, 255), square=(400, 400, 600, 600))
    now = _jpeg((2000, 2000), (0, 0, 255), square=(800, 800, 1200, 1200))
    img = Image.open(io.BytesIO(build_pair(prev, now, [box])))
    rr, _, rb = img.getpixel((PANEL_W + GAP + PANEL_W // 2, PANEL_H // 2))
    assert rr > 200 and rb < 60


@pytest.mark.parametrize(("raw", "want"), [
    ('{"上次问题": "在", "理由": "垃圾还在"}', Verdict.PRESENT),
    ('{"上次问题": "不在", "理由": "已清理"}', Verdict.GONE),
    ('{"上次问题": "看不清", "理由": "太暗"}', Verdict.UNCLEAR),
    ('<think>先看左图……{"上次问题": "在"}</think>{"上次问题": "不在", "理由": ""}', Verdict.GONE),
    ('<|begin_of_box|>{"上次问题": "在"}<|end_of_box|>', Verdict.PRESENT),
    ('{"上次问题": "在"} 改一下 {"上次问题": "不在"}', Verdict.GONE),
    ('{"上次问题": "不在了，已经清走"}', Verdict.GONE),
    ('{"上次问题": "在|不在|看不清", "理由": ""}', None),       # 模板原样抄回
    ('{"上次问题": ""}', None),
    ("垃圾还在", None),
    ("", None),
    (None, None),
    ('{"status": "正常"}', None),
])
def test_parse_answer(raw, want) -> None:
    assert parse_answer(raw) == want


def test_parse_answer_skips_echo_and_takes_valid_one() -> None:
    raw = '{"上次问题": "在", "理由": "x"} {"上次问题": "在|不在|看不清"}'
    assert parse_answer(raw) == Verdict.PRESENT


def test_ask_still_there_happy_path() -> None:
    ai = MagicMock()
    ai.ask.return_value = '{"上次问题": "不在", "理由": "已清理"}'
    prev = _jpeg((640, 360), (10, 10, 10))
    v = ask_still_there(ai, prev, prev, [Box(100, 100, 200, 200)], "垃圾", point_id="p1")
    assert v == Verdict.GONE
    image_bytes, prompt = ai.ask.call_args.args[:2]
    assert Image.open(io.BytesIO(image_bytes)).size == (PANEL_W * 2 + GAP, PANEL_H)
    assert "上次的问题：垃圾" in prompt and ai.ask.call_args.kwargs["point_id"] == "p1"


def test_ask_still_there_model_error_returns_none() -> None:
    ai = MagicMock()
    ai.ask.side_effect = TimeoutError("网关超时")
    prev = _jpeg((640, 360), (10, 10, 10))
    assert ask_still_there(ai, prev, prev, [Box(100, 100, 200, 200)], "") is None


def test_ask_still_there_bad_image_returns_none() -> None:
    ai = MagicMock()
    assert ask_still_there(ai, b"not-a-jpeg", b"", [Box(100, 100, 200, 200)], "") is None
    ai.ask.assert_not_called()


def test_ask_still_there_unparsable_returns_none() -> None:
    ai = MagicMock()
    ai.ask.return_value = "我觉得还在"
    prev = _jpeg((640, 360), (10, 10, 10))
    assert ask_still_there(ai, prev, prev, [Box(100, 100, 200, 200)], "") is None
