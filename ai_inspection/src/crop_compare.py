"""裁局部比对：两张图裁上次框所在的同一块、放大后左右拼接，只问「上次的问题还在吗」

与比对准确率测试（tools/compare_eval 的 V4，Qwen3.5-4B 问题还在却答「不在」7.2%）
同一套裁法和提示词。改这里要同步改测试工具并重跑测试。

只用 Pillow：远程升级沿用现场已装的库，现场没有 numpy / OpenCV。
"""
from __future__ import annotations

import io
import json
import re

from src.event_tracker import Box, Verdict
from src.utils import get_logger

log = get_logger("crop_compare")

MARGIN_MIN = 120        # 框周围至少留这么多像素的上下文
LABEL_ROOM = 40         # 上方再多留标签的高度
PANEL_W, PANEL_H = 960, 720
GAP = 12
PAD_GRAY = (114, 114, 114)

PROMPT = (
    "这是同一个监控摄像头同一位置在两个时间的局部放大画面，左右拼在一起，中间有白色分隔条。\n"
    "左图：上次报警时的局部画面，彩色方框和方框上的文字标签是程序后加的标注，标出当时的问题，不是画面里的东西。\n"
    "上次的问题：{desc}\n"
    "右图：现在同一位置的局部画面，没有标注。\n"
    "请仔细对照左图方框里的物体，在右图相同位置找它：东西还在（哪怕挪动了一点、形状变了、被部分遮挡）就答「在」；"
    "那个位置已经空了、问题已经消失才答「不在」。只判断这一个问题，不管别的变化。\n"
    '严格输出 JSON，不要输出其他内容：{{"上次问题": "在|不在|看不清", "理由": ""}}'
)


def build_prompt(desc: str) -> str:
    return PROMPT.format(desc=(desc or "").strip()[:150] or "（无描述）")


def crop_region(boxes: list[Box], width: int, height: int) -> tuple[int, int, int, int]:
    """框（0~1000 相对坐标）→ 要裁的像素区域 (x0, y0, x1, y1)

    外扩 max(120 像素, 框的宽高) 留上下文，上方再多留标签高度（与测试工具 build_crops.region 一致）。
    """
    x0 = min(b.x1 for b in boxes) * width / 1000
    y0 = min(b.y1 for b in boxes) * height / 1000
    x1 = max(b.x2 for b in boxes) * width / 1000
    y1 = max(b.y2 for b in boxes) * height / 1000
    m = max(MARGIN_MIN, x1 - x0, y1 - y0)
    return (int(max(0, x0 - m)), int(max(0, y0 - m - LABEL_ROOM)),
            int(min(width, x1 + m)), int(min(height, y1 + m)))


def fit_panel(img, width: int = PANEL_W, height: int = PANEL_H):
    """等比缩放进 width×height，空白处灰色填充"""
    from PIL import Image
    w, h = img.size
    s = min(width / w, height / h)
    nw, nh = max(1, int(w * s)), max(1, int(h * s))
    resized = img.resize((nw, nh), Image.LANCZOS if s < 1 else Image.BILINEAR)
    canvas = Image.new("RGB", (width, height), PAD_GRAY)
    canvas.paste(resized, ((width - nw) // 2, (height - nh) // 2))
    return canvas


def build_pair(prev_bytes: bytes, now_bytes: bytes, boxes: list[Box]) -> bytes:
    """左：上次的图（带框）裁出的那一块；右：本轮原图的同一块。返回 JPEG

    两张图分辨率不同时（同一摄像头换过码流），按比例换算到右图上。
    """
    from PIL import Image
    prev = Image.open(io.BytesIO(prev_bytes)).convert("RGB")
    now = Image.open(io.BytesIO(now_bytes)).convert("RGB")
    W, H = prev.size
    x0, y0, x1, y1 = crop_region(boxes, W, H)
    sx, sy = now.width / W, now.height / H
    left = prev.crop((x0, y0, x1, y1))
    right = now.crop((int(x0 * sx), int(y0 * sy), int(x1 * sx), int(y1 * sy)))
    canvas = Image.new("RGB", (PANEL_W * 2 + GAP, PANEL_H), (255, 255, 255))
    canvas.paste(fit_panel(left), (0, 0))
    canvas.paste(fit_panel(right), (PANEL_W + GAP, 0))
    buf = io.BytesIO()
    canvas.save(buf, "JPEG", quality=90)
    return buf.getvalue()


_ANSWERS = ((Verdict.UNCLEAR, "看不清"), (Verdict.GONE, "不在"), (Verdict.PRESENT, "在"))


def parse_answer(raw: str) -> Verdict | None:
    """模型输出 → 在 / 不在 / 看不清；解析不出返回 None

    思考模型会带 <think> 或 <|begin_of_box|> 包裹，取最后一个能解析出合法答案的 JSON。
    答案里带「|」说明模型把模板原样抄回来了，不算。
    """
    s = re.sub(r"<think>.*?</think>", "", raw or "", flags=re.S)
    s = s.replace("<|begin_of_box|>", "").replace("<|end_of_box|>", "")
    for chunk in reversed(re.findall(r"\{[^{}]*\}", s, flags=re.S)):
        try:
            obj = json.loads(chunk)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        v = str(obj.get("上次问题", "")).strip()
        if not v or "|" in v:
            continue
        for verdict, word in _ANSWERS:
            if word in v:
                return verdict
    return None


def ask_still_there(
    ai, prev_bytes: bytes, now_bytes: bytes, boxes: list[Box], desc: str, point_id: str = "",
) -> Verdict | None:
    """裁图 + 调模型 + 解析；任一步失败返回 None（调用方当「看不清」：这一轮不动）"""
    try:
        pair = build_pair(prev_bytes, now_bytes, boxes)
    except Exception as e:  # noqa: BLE001 - 坏图不能拖垮一轮巡检
        log.warning("点位 %s 裁局部失败: %s", point_id, e)
        return None
    try:
        raw = ai.ask(pair, build_prompt(desc), point_id=point_id)
    except Exception as e:  # noqa: BLE001
        log.warning("点位 %s 比对调用失败: %s", point_id, e)
        return None
    verdict = parse_answer(raw)
    if verdict is None:
        log.warning("点位 %s 比对回答解析不出: %r", point_id, (raw or "")[:200])
    return verdict
