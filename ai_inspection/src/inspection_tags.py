"""多标签巡检。单次请求按编码逐项判断，合并为一个点位结论后沿用原事件跟踪。"""
from __future__ import annotations

from typing import Callable

from src.scene_format import scene_prompt, tag_name

from src.ai_provider.base import (AIResult, STATUS_NORMAL, STATUS_NO_IMAGE,
                                  STATUS_UNCERTAIN, STATUS_VIOLATION, normalize_category)
from src.feishu_business import extract_rule_code
from src.feishu_constants import FIELDS
from src.utils import AIJSONError


class IncompleteScenes(AIJSONError):
    """点位无法给出整体结论，已返回的单项结论仍用于场景统计。"""

    def __init__(self, outcomes: dict[str, str]):
        super().__init__("多标签返回缺少规则，不能判为正常")
        self.scene_outcomes = outcomes


def point_rules(point: dict) -> list[str]:
    if "rule_codes" not in point:
        code = extract_rule_code(point.get("fields", {}).get(FIELDS.F_POINTS_RULE))
        return [code] if code else []
    codes = point["rule_codes"]
    if not isinstance(codes, list) or not all(isinstance(code, str) and code.strip() for code in codes):
        return []
    return list(dict.fromkeys(code.strip() for code in codes))


def merge_scenes(result: AIResult, codes: list[str], rules: dict,
                 verify: Callable[[AIResult, list], AIResult]) -> AIResult:
    """校验编码，统一复核所有异常框。某一场景被否定不能抹去其他场景的异常。"""
    by_code = {}
    for scene in result.scenes or []:
        if not isinstance(scene, dict):
            raise AIJSONError("多标签返回格式错误")
        code = str(scene.get("code") or "").strip()
        if code not in codes or code in by_code:
            raise AIJSONError("多标签返回了未知或重复的规则编码")
        status = str(scene.get("status") or "").strip()
        if status not in (STATUS_NORMAL, STATUS_VIOLATION, STATUS_UNCERTAIN, STATUS_NO_IMAGE):
            raise AIJSONError("多标签返回了无效状态")
        boxes = scene.get("bboxes")
        by_code[code] = AIResult(
            status=status, reason=str(scene.get("reason") or "").strip(), raw="",
            bboxes=[b for b in boxes if isinstance(b, dict)] if isinstance(boxes, list) else [],
            category=normalize_category(scene.get("category")),
        )
    # 部分标签漏答不能导致另一个已明确的违规丢失，也绝不能被当成全正常。
    missing = [code for code in codes if code not in by_code]
    outcomes = {code: by_code[code].status if code in by_code else "分析失败" for code in codes}
    hits = [code for code in codes if outcomes[code] == STATUS_VIOLATION]
    boxes = [box for code in hits for box in by_code[code].bboxes]
    checked = AIResult(status=STATUS_VIOLATION, reason="", raw=result.raw, bboxes=boxes)
    if boxes:
        rejected = []
        checked = verify(checked, rejected)
        if rejected:
            denied = {id(box) for box in rejected}
            for code in hits:
                scene_boxes = by_code[code].bboxes
                if scene_boxes and all(id(box) in denied for box in scene_boxes):
                    outcomes[code] = STATUS_NORMAL
            hits = [code for code in hits if outcomes[code] == STATUS_VIOLATION]

    if hits:
        # 让首个命中场景负责事件分类，所有命中场景共用同一条事件。
        checked.status = STATUS_VIOLATION
        checked.matched_rule_codes = hits
        checked.scene_outcomes = outcomes
        checked.category = by_code[hits[0]].category
        checked.reason = "；".join(
            f"【{tag_name(code, rules[code])}】{by_code[code].reason[:max(24, 400 // len(hits))]}"
            for code in hits
        )
        if missing:
            checked.reason += "（未返回：" + "、".join(tag_name(c, rules[c]) for c in missing) + "）"
        return checked
    if missing:
        raise IncompleteScenes(outcomes)
    uncertain = [code for code in codes if by_code[code].status in (STATUS_UNCERTAIN, STATUS_NO_IMAGE)]
    if uncertain:
        reason = "、".join(tag_name(code, rules[code]) for code in uncertain) + "无法判断"
        return AIResult(STATUS_UNCERTAIN, reason, result.raw, scene_outcomes=outcomes)
    return AIResult(STATUS_NORMAL, "复核后均正常" if boxes else "全部巡检标签正常", result.raw,
                    scene_outcomes=outcomes)
