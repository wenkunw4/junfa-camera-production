"""违规二次复核：模型判违规后，逐个框裁局部放大，按标签只问一个具体问题

试点观云海 2.9.1 上线后首批记录全是误报（框在树冠上判「垃圾桶满溢」、车停在车位里判违停、
远处盖着盖的垃圾桶判满溢……）：Qwen3.5-4B 整图一次判多类时不守豁免条件，还会照抄提示词示例。
同一批图裁出框所在的一块、只问一个问题，10 张照片里 7 张误报全部挡掉、真积水保留，
另有 4 条旧的真问题也都保留。

- 框画偏了的兜底（2026-10-14 空港「监控室门口」：GLM 偶尔把框整体画偏约 290 像素落在树上，
  偏得比外扩范围还远时局部看不到问题，会把真问题删掉）：
  - 先逐个框问局部；同一类里有框被局部确认 → 说明框没漂，被否定的直接删（整图「有」可能只是那个真框）
  - 同一类的框全被局部否定 → 拿整张原图按这一类问一次（同一问题一轮只问一次）：
    整图说有 → 报警成立但不带坐标（unplaced，坐标已知画错）；整图说没有、或没问成（限流 / 解析不出），
    按局部的「否」删（整图只是用来救框的，救不成不能把误报放回来）
  - 只在 GLM 上验证过（真问题漂移保留、观云海 5 条误报仍全挡），换 Qwen 要重测
- 能定位的框全被否定 → 本轮按「正常」处理（不建记录，已有记录照常比对）
- 部分否定 → 只留没被否定的框，结论后注明排除了什么
- 调用失败 / 解析不出 → 保留这个框（宁可多报，不能因为网关抖一下漏报）；失败一次后本轮不再问
- 只复核在真实图片上测过的标签（违停车 / 垃圾 / 垃圾桶满溢 / 淹水）；火情、电动车、睡岗、
  人员聚集等其余标签原样放行，测过之后再加。按标签全文匹配，「自行车违停」「垃圾桶未盖」不会套错问题
- 判违规却没给框、框都定位不了：没法复核，原样放行

只用 Pillow：远程升级沿用现场已装的库，现场没有 numpy / OpenCV。
"""
from __future__ import annotations

import io
import json
import re
import time
from dataclasses import replace
from typing import Any

from src.crop_compare import MARGIN_MIN, PAD_GRAY, crop_region, fit_panel
from src.event_tracker import Box, boxes_from_ai
from src.feishu_constants import AI_NORMAL, AI_VIOLATION
from src.utils import get_logger

log = get_logger("violation_check")

#: 靠边的框每侧最多补这么多像素的灰，把框拉回裁图中间
PAD_MAX = 2 * MARGIN_MIN

#: 一轮最多复核几个框；多出来的不问、保留（每次复核要走完整的限流和重试，框多时会拖住这个点位）
MAX_CHECKS = 4
#: 一轮局部 + 整图合计最多调用几次模型；超了没问成的整图按局部的「否」处理
MAX_CALLS = 6

_TAIL = '看不清就答「否」。严格输出 JSON，不要输出其他内容：{"违规": "是|否", "理由": ""}'

_Q_BIN = ("这是监控画面的局部放大。请判断画面中间是否能看到垃圾桶，并且垃圾或垃圾袋明显超出桶口外漏、堆在桶盖上，"
          "或者桶旁地面堆着垃圾。桶盖盖着、桶内垃圾没超出桶口、离得太远看不清，都答「否」。")
_Q_CAR = ("这是监控画面的局部放大。请看画面中间的车辆，判断它是否违停。只有同时满足：四轮汽车、车身在车位线以外"
          "（停在通道 / 主干道中间 / 消防通道 / 出入口，或明显压线占道）、车门全关、车灯全灭、车内外无人，才算违停。"
          "停在车位线以内（含柱子旁的车位、充电车位）、车门开着、有人、车灯亮，都不算。")
_Q_WATER = ("这是监控画面的局部放大。请判断画面中间的地面是否有真实的液态积水：能看到水面、水洼边缘、倒影扭曲或水流，"
            "且成片面积较大。只是地面反光、发亮、颜色变深、陈旧污渍、湿印，都答「否」。")
_Q_TRASH = ("这是监控画面的局部放大。请判断画面中间区域的地面、草坪或花台上，是否有清晰可见的散落废弃物"
            "（塑料袋、包装纸、纸箱、果皮、饮料瓶、餐盒、垃圾袋）。垃圾桶里的、整齐堆放的、落叶、树枝、树冠、"
            "阴影、污渍、反光、绿植、私人物品都不算。"
            "车位锁、倒伏地锁、挡车器和固定底座不算。车位上的孤立黄色扁块即使像包装袋，不能排除设施时答「否」。"
            "设施旁另有可辨认的散落垃圾仍答「是」。")

#: 框的标签（去掉空白后全文匹配）→ 复核问题
_QUESTIONS: dict[str, str] = {
    "违停车": _Q_CAR, "违停": _Q_CAR, "违规停车": _Q_CAR,
    "垃圾": _Q_TRASH, "乱扔垃圾": _Q_TRASH, "废弃物": _Q_TRASH, "散落垃圾": _Q_TRASH,
    "垃圾桶满溢": _Q_BIN, "满溢": _Q_BIN,
    "淹水": _Q_WATER, "积水": _Q_WATER,
}


def question_for(label: str) -> str | None:
    """框的标签 → 复核问题；不在复核范围内的标签返回 None（原样放行）"""
    q = _QUESTIONS.get(re.sub(r"\s+", "", label or ""))
    return q + _TAIL if q else None


def whole_question_for(label: str) -> str | None:
    """局部问题改成问整张图（措辞与 10-14 测试时一致）；不在复核范围返回 None"""
    q = question_for(label)
    if q is None:
        return None
    for old, new in (("这是监控画面的局部放大。", "这是一张监控画面。"),
                     ("画面中间区域的", "画面中的"), ("画面中间的", "画面中的"), ("画面中间", "画面中")):
        q = q.replace(old, new)
    return q


def parse_verdict(raw: str | None) -> tuple[bool | None, str]:
    """模型输出 → (是否确有违规, 理由)；解析不出返回 (None, "")

    思考模型会带 <think> 或 <|begin_of_box|> 包裹，取最后一个能解析出答案的 JSON；
    没闭合的 <think> 一直删到结尾（思考里的 JSON 片段不能当答案）。
    答案里带「|」说明模型把模板原样抄回来了，不算。
    """
    s = re.sub(r"<think>.*?(</think>|$)", "", raw or "", flags=re.S)
    s = s.replace("<|begin_of_box|>", "").replace("<|end_of_box|>", "")
    for chunk in reversed(re.findall(r"\{[^{}]*\}", s, flags=re.S)):
        try:
            obj = json.loads(chunk)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict) or "违规" not in obj:
            continue
        v, why = obj["违规"], str(obj.get("理由", "")).strip()
        if isinstance(v, bool):
            return v, why
        v = str(v).strip()
        if not v or "|" in v:
            continue
        if v.startswith("是"):
            return True, why
        if v.startswith(("否", "不", "没有", "无")) or "看不清" in v:
            return False, why         # 问题里要求「看不清就答否」，答成不确定 / 看不清也按否
    return None, ""


def crop_region_centered(box: Box, width: int, height: int) -> tuple[int, int, int, int]:
    """要裁的像素区域，可以超出画面（超出部分补灰）

    基础是裁局部比对的 crop_region（10-10 复核测试用的就是它）。问题里说的是「画面中间」，
    靠画面边缘的框被 crop_region 往里收之后不在正中，中间可能是旁边那辆正常停着的车 ——
    这里把框两侧补成一样宽，框回到正中；每侧最多补 PAD_MAX 像素：小框贴边时补这么多已基本居中，
    大框（如整片积水）靠边时补多了画面会缩到一角。
    """
    left, top, right, bottom = crop_region([box], width, height)
    cx, cy = (box.x1 + box.x2) / 2 * width / 1000, (box.y1 + box.y2) / 2 * height / 1000
    half_w, half_h = max(cx - left, right - cx), max(cy - top, bottom - cy)
    return (int(max(cx - half_w, left - PAD_MAX)), int(max(cy - half_h, top - PAD_MAX)),
            int(min(cx + half_w, right + PAD_MAX)), int(min(cy + half_h, bottom + PAD_MAX)))


def crop_jpeg(img: Any, box: Box) -> bytes:
    """框所在的一块（框尽量在正中，出界部分补灰），放大进 960×720，返回 JPEG"""
    from PIL import Image
    left, top, right, bottom = crop_region_centered(box, img.width, img.height)
    canvas = Image.new("RGB", (right - left, bottom - top), PAD_GRAY)
    inside = (max(0, left), max(0, top), min(img.width, right), min(img.height, bottom))
    canvas.paste(img.crop(inside), (inside[0] - left, inside[1] - top))
    buf = io.BytesIO()
    fit_panel(canvas).save(buf, "JPEG", quality=90)
    return buf.getvalue()


def _mark(v: bool | None) -> str:
    return "是" if v else "否" if v is False else "?"


def check(ai: Any, image_path: str, result: Any, point_id: str = "", *,
          rejected_boxes: list | None = None) -> Any:
    """复核一轮的识别结果；没有可复核的框时原样返回（同一个对象）

    :param ai: 有 ask(image_bytes, prompt, point_id=) 的模型客户端
    :param image_path: 本轮原图（不带框）
    :param result: AIResult
    :param rejected_boxes: 多标签分析时收集明确否定的原始框，供归并各规则的最终结论
    :return: 复核后的 AIResult —— 全被否定时改成「正常」；部分否定时只留没被否定的框；
             只靠整图确认的报警照常成立但不带坐标
    """
    if result.status != AI_VIOLATION or not result.bboxes:
        return result
    if not any(isinstance(b, dict) and question_for(str(b.get("label") or "")) for b in result.bboxes):
        return result                 # 没有在复核范围内的标签，不读图
    from PIL import Image
    try:
        with Image.open(image_path) as im:
            img = im.convert("RGB")
    except Exception as e:  # noqa: BLE001 - 读不了图就不复核，按原判断走
        log.warning("点位 %s 违规复核读图失败，按原判断: %s", point_id, e)
        return result

    t0 = time.monotonic()
    calls = 0
    gateway_failed = False
    keep: list = []                   # 确认的 + 没问的（不在范围 / 超出上限 / 网关出错之后）+ 解析不出的
    checked: dict[str, list] = {}     # 局部问题 → [(框, 标签, 局部回答, 理由)]，第二遍按类别决定去留
    notes: list[str] = []

    # 第一遍：逐个框问局部
    for raw in result.bboxes:
        label = str(raw.get("label") or "").strip() if isinstance(raw, dict) else ""
        try:
            boxes = boxes_from_ai([raw], img.width, img.height)
        except Exception:  # noqa: BLE001 - 模型给的坐标千奇百怪（NaN / 超长整数），当定位不了
            boxes = []
        question = question_for(label)
        if not boxes:
            if question is None:
                keep.append(raw)      # 不在复核范围的标签（如火情）照旧，不因同轮别的框被否定而丢掉
            continue                  # 在范围内但定位不了：画不出、也比不了位置，不参与去留
        if question is None or calls >= MAX_CHECKS or gateway_failed:
            keep.append(raw)
            continue
        calls += 1
        try:
            answer = ai.ask(crop_jpeg(img, boxes[0]), question, point_id=point_id)
            verdict, why = parse_verdict(answer)
            if verdict is None:
                log.warning("点位 %s 违规复核回答解析不出，保留这个框: %r", point_id, (answer or "")[:200])
        except Exception as e:  # noqa: BLE001
            log.warning("点位 %s 违规复核调用失败，本轮其余框不再问、全部保留: %s", point_id, e)
            verdict, why, gateway_failed = None, "", True
        checked.setdefault(question, []).append((raw, label, verdict, why))
        notes.append(f"{label}→{_mark(verdict)}" + (f"（{why[:40]}）" if why else ""))
        if verdict is not False:
            keep.append(raw)

    if calls == 0:
        return result                 # 一个都没问成（框都定位不了）：原样放行

    # 第二遍：被局部否定的框按类别决定去留
    rejected: list[str] = []
    no_position: list[str] = []       # 只靠整图确认（或没法确认）的类别：报警成立、不带坐标
    image_bytes: bytes | None = None
    for question, entries in checked.items():
        denied = [e for e in entries if e[2] is False]
        if not denied:
            continue
        label = denied[0][1]
        if any(e[2] is True for e in entries):
            if rejected_boxes is not None:
                rejected_boxes.extend(e[0] for e in denied)
            rejected += [e[1] for e in denied]     # 同类里有框确认了：框没漂，否定的就是误报
            continue
        if gateway_failed or calls >= MAX_CALLS:
            verdict, why = None, "没法再问"
        else:
            if image_bytes is None:
                try:
                    with open(image_path, "rb") as fp:
                        image_bytes = fp.read()
                except OSError as e:
                    log.warning("点位 %s 违规复核读整图失败，按没法确认处理: %s", point_id, e)
                    image_bytes = b""
            if not image_bytes:
                verdict, why = None, "读不了整图"
            else:
                calls += 1
                try:
                    answer = ai.ask(image_bytes, whole_question_for(label), point_id=point_id)
                    verdict, why = parse_verdict(answer)
                    if verdict is None:
                        log.warning("点位 %s 违规复核整图回答解析不出: %r", point_id, (answer or "")[:200])
                except Exception as e:  # noqa: BLE001
                    log.warning("点位 %s 违规复核整图调用失败，本轮其余不再问: %s", point_id, e)
                    verdict, why, gateway_failed = None, "", True
        notes.append(f"{label} 整图→{_mark(verdict)}" + (f"（{why[:40]}）" if why else ""))
        if verdict is True:
            no_position.append(label)              # 框画偏了：报警成立，坐标不要
        else:
            # 整图也说没有，或者没问成（限流 / 解析不出 / 读不了图 / 次数用完）：整图只是用来救框的，
            # 救不成就回到局部明确的「否」—— 否则 GLM 一限流，树冠这类误报又会建记录派单
            if rejected_boxes is not None:
                rejected_boxes.extend(e[0] for e in denied)
            rejected += [e[1] for e in denied]

    log.info("点位 %s 违规复核 %dms %d 次调用: %d 个框 → 保留 %d%s: %s", point_id,
             int((time.monotonic() - t0) * 1000), calls, len(result.bboxes), len(keep),
             f"，不带坐标成立 {'、'.join(no_position)}" if no_position else "", "；".join(notes))
    excluded = f"（复核排除：{'、'.join(dict.fromkeys(rejected))}）" if rejected else ""
    if keep:
        return replace(result, bboxes=keep, reason=result.reason[:450] + excluded if excluded else result.reason)
    if no_position:
        return replace(result, bboxes=[], unplaced=True,
                       reason=result.reason[:420] + excluded + "（框位置不准，未画框）")
    return replace(result, status=AI_NORMAL, bboxes=[], reason=f"复核否定：{result.reason}"[:500])
