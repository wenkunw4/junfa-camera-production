"""状态机单元测试 (v2.4.54 适配 6 Action + 4 参数 decide)

王大人 2026-06-30 09:37 拍板的 6 Action 状态机:
- NOOP, CREATE_FIRST_ALARM, CREATE_NORMAL, CREATE_FOLLOWUP_ALARM, UPDATE_RECOVERED, UPDATE_ORDER

decide() 签名: decide(prev_status, prev_review, ai_status, record_mode)

王大人 10:18 规则: 写入/覆盖/更新逻辑不动 - 此测试只验证状态机决策, 不验证写入
"""
from __future__ import annotations

import pytest

from src.inspector import Action, InspectionStateMachine
from src.feishu_constants import (
    AI_NORMAL,
    AI_VIOLATION,
    RECORD_MODE_BOTH,
    RECORD_MODE_VIOLATION_ONLY,
    REC_STATUS_FIRST,
    REC_STATUS_MULTI,
    REC_STATUS_NORMAL,
)


# ─── 6 Action 枚举完整性 ────────────────────────────────


def test_action_enum_has_6_values():
    """v2.4.54 应该有 6 个 Action"""
    assert len(Action) == 6, f"Action 应该有 6 个, 实际 {len(Action)}"
    expected = {
        "NOOP", "CREATE_FIRST_ALARM", "CREATE_NORMAL",
        "CREATE_FOLLOWUP_ALARM", "UPDATE_RECOVERED", "UPDATE_ORDER",
    }
    actual = {a.name for a in Action}
    assert actual == expected, f"Action 集合不符: 缺 {expected - actual}"


# ─── 边界 1: prev=None (无历史) ────────────────────────────


def test_none_to_first_alarm_on_violation():
    """prev=None + AI 违规 → CREATE_FIRST_ALARM"""
    sm = InspectionStateMachine()
    assert sm.decide(None, None, AI_VIOLATION, RECORD_MODE_VIOLATION_ONLY) == Action.CREATE_FIRST_ALARM


def test_none_to_noop_on_normal():
    """prev=None + AI 正常 → NOOP (仅违规)"""
    sm = InspectionStateMachine()
    assert sm.decide(None, None, AI_NORMAL, RECORD_MODE_VIOLATION_ONLY) == Action.NOOP


def test_none_to_create_normal_in_both_mode():
    """prev=None + AI 正常 + 正常+违规模式 → CREATE_NORMAL"""
    sm = InspectionStateMachine()
    assert sm.decide(None, None, AI_NORMAL, RECORD_MODE_BOTH) == Action.CREATE_NORMAL


# ─── 边界 2: prev=首次报警+复核=空 (王大人 v2.4.53 规则) ──


def test_first_alarm_to_update_order_on_violation():
    """首次报警+复核=空+AI 违规 → UPDATE_ORDER"""
    sm = InspectionStateMachine()
    assert sm.decide(REC_STATUS_FIRST, None, AI_VIOLATION, RECORD_MODE_VIOLATION_ONLY) == Action.UPDATE_ORDER


def test_first_alarm_to_update_recovered_on_normal():
    """首次报警+复核=空+AI 正常 → UPDATE_RECOVERED"""
    sm = InspectionStateMachine()
    assert sm.decide(REC_STATUS_FIRST, None, AI_NORMAL, RECORD_MODE_VIOLATION_ONLY) == Action.UPDATE_RECOVERED


# ─── 边界 3: prev=多次报警+复核=空 (王大人 v2.4.53 新规则) ──


def test_multi_alarm_to_create_followup_on_violation():
    """多次报警+复核=空+AI 违规 → CREATE_FOLLOWUP_ALARM (v2.4.53 关键)"""
    sm = InspectionStateMachine()
    assert sm.decide(REC_STATUS_MULTI, None, AI_VIOLATION, RECORD_MODE_VIOLATION_ONLY) == Action.CREATE_FOLLOWUP_ALARM


def test_multi_alarm_to_update_recovered_on_normal():
    """多次报警+复核=空+AI 正常 → UPDATE_RECOVERED (覆盖, 状态保持)"""
    sm = InspectionStateMachine()
    assert sm.decide(REC_STATUS_MULTI, None, AI_NORMAL, RECORD_MODE_VIOLATION_ONLY) == Action.UPDATE_RECOVERED


# ─── 边界 4: prev=已复核过 ─────────────────────────────


def test_first_alarm_reviewed_to_create_first_on_violation():
    """首次报警+复核=工单+AI 违规 → CREATE_FIRST_ALARM (新一轮)"""
    sm = InspectionStateMachine()
    assert sm.decide(REC_STATUS_FIRST, "工单", AI_VIOLATION, RECORD_MODE_VIOLATION_ONLY) == Action.CREATE_FIRST_ALARM


def test_first_alarm_reviewed_to_noop_on_normal():
    """首次报警+复核=工单+AI 正常 → NOOP"""
    sm = InspectionStateMachine()
    assert sm.decide(REC_STATUS_FIRST, "工单", AI_NORMAL, RECORD_MODE_VIOLATION_ONLY) == Action.NOOP


# ─── 边界 5: prev=AI判断正常 (上一轮已结束) ──────────────


def test_normal_to_create_first_on_violation():
    """AI判断正常+AI 违规 → CREATE_FIRST_ALARM (新一轮)"""
    sm = InspectionStateMachine()
    assert sm.decide(REC_STATUS_NORMAL, None, AI_VIOLATION, RECORD_MODE_VIOLATION_ONLY) == Action.CREATE_FIRST_ALARM


def test_normal_to_noop_on_normal():
    """AI判断正常+AI 正常 → NOOP"""
    sm = InspectionStateMachine()
    assert sm.decide(REC_STATUS_NORMAL, None, AI_NORMAL, RECORD_MODE_VIOLATION_ONLY) == Action.NOOP


# ─── 边界 6: 正常+违规模式 (BOTH) 不查历史 ──────────────


@pytest.mark.parametrize("prev_status,prev_review,ai,expected", [
    (None, None, AI_VIOLATION, Action.CREATE_FIRST_ALARM),
    (None, None, AI_NORMAL, Action.CREATE_NORMAL),
    (REC_STATUS_FIRST, None, AI_VIOLATION, Action.CREATE_FIRST_ALARM),
    (REC_STATUS_FIRST, None, AI_NORMAL, Action.CREATE_NORMAL),
    (REC_STATUS_MULTI, None, AI_VIOLATION, Action.CREATE_FIRST_ALARM),
    (REC_STATUS_MULTI, None, AI_NORMAL, Action.CREATE_NORMAL),
])
def test_both_mode_ignores_history(prev_status, prev_review, ai, expected):
    """BOTH 模式: 不查历史, 违规→CREATE_FIRST_ALARM, 正常→CREATE_NORMAL"""
    sm = InspectionStateMachine()
    assert sm.decide(prev_status, prev_review, ai, RECORD_MODE_BOTH) == expected


# ─── 状态机纯函数特性 ───────────────────────────────────


def test_state_machine_is_pure():
    """状态机是纯函数, 多次调用结果一致"""
    sm = InspectionStateMachine()
    for _ in range(3):
        assert sm.decide(REC_STATUS_FIRST, None, AI_VIOLATION, RECORD_MODE_VIOLATION_ONLY) == Action.UPDATE_ORDER


def test_state_machine_no_side_effects():
    """状态机调用不修改传入参数"""
    sm = InspectionStateMachine()
    prev = REC_STATUS_FIRST
    review = None
    sm.decide(prev, review, AI_VIOLATION, RECORD_MODE_VIOLATION_ONLY)
    assert prev == REC_STATUS_FIRST
    assert review is None
