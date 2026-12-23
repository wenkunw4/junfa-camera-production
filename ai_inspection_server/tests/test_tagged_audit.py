"""二审和恢复复核只能使用命中标签的业务标准。"""
import json

from app import ai_audit


def test_missing_tag_criteria_do_not_inject_unrelated_scenes(conn):
    event = {"plot": "示例", "rule_code": "gone", "rule_name": "禁烟"}
    assert ai_audit._rule_criteria_for_event(conn, event) == ai_audit.FALLBACK_GENERIC_CRITERIA
    event["matched_rule_codes_json"] = json.dumps(["gone"])
    for prompt in (ai_audit.build_prompt(event, [], 1, conn=conn),
                   ai_audit.build_recovery_prompt(event, has_orig=True, has_crops=False, conn=conn)):
        assert "缺少判定标准" in prompt and "违停车" not in prompt and "火灾" not in prompt
