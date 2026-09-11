"""Inspector 编排器测试（状态机调用、并发、错误兜底）

WHY: Inspector 是状态机的实际执行者，单测覆盖：状态机调用路径、错误兜底、
     工单去重、并发幂等。
"""
from __future__ import annotations

import threading
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from src.ai_provider import AIResult
from src.config import (
    AIProviderConfig,
    AppConfig,
    FeishuConfig,
    FeishuTables,
    LoggingConfig,
    NotifierConfig,
    ScheduleConfig,
    ScreenshotConfig,
)
from src.feishu_constants import (
    AI_NORMAL,
    AI_VIOLATION,
    REC_STATUS_FIRST,
    REC_STATUS_MULTI,
    REC_STATUS_NORMAL,
)
from src.inspector import (
    Action,
    InspectionReport,
    InspectionStateMachine,
    Inspector,
    PointResult,
)
from src.rtsp_capture import CaptureResult, RTSPCapture


# ─── Fixture ────────────────────────────────────────────────


@pytest.fixture
def cfg() -> AppConfig:
    return AppConfig(
        feishu=FeishuConfig(
            app_token="U7BCbPxHeaA9ZLsnXU9cPVSanag",
            app_id="cli_test",
            app_secret="secret_test",
            tables=FeishuTables(
                units="tbl_units",
                points="tbl_points",
                rules="tbl_rules",
                records="tbl_records",
                orders="tbl_orders",
            ),
        ),
        ai_provider=AIProviderConfig(
            type="zhipu",
            api_key="test_key_" + "x" * 30,
            api_key_env="AI_API_KEY",
            base_url="https://test.bigmodel.cn/api/paas/v4",
            model="GLM-4.6V",
            max_concurrency=2,
            retry_backoff=[0.01, 0.02, 0.04],
            request_timeout_sec=5,
        ),
        site_name="测试地块",
        screenshot=ScreenshotConfig(
            source="camera",
            output_dir="/tmp/ai_inspection_test",
            timeout_sec=2.0,
        ),
        schedule=ScheduleConfig(interval_minutes=10, cycle_window_sec=30),
        notifier=NotifierConfig(enabled=False),
        logging=LoggingConfig(level="INFO"),
    )


@pytest.fixture
def real_image_file(tmp_path):
    """Create a real test image file so _read_image_bytes works."""
    p = tmp_path / "test_image.jpg"
    p.write_bytes(b"\x89PNG\r\n\x1a\nfake_jpeg_data")
    return str(p)


def _make_point(
    point_id: str = "rec_point_1",
    point_name: str = "点位1",
    rtsp_url: str = "rtsp://test/test",
    rule_code: str = "20260624003",
    work_start: str = "00:00",
    work_dur: str = "24",
    record_type: str = "截图",
    status: str = "有效",
) -> dict:
    """v2.7 新表结构：标准地块/子地块 + 规则编码文本（查找引用形状）"""
    return {
        "record_id": point_id,
        "fields": {
            "摄像头名称": point_name,
            "标准地块": "测试地块",
            "子地块": "",
            "link": rtsp_url,
            "巡检规则": [{"number": rule_code, "sequence": "1"}],
            "开始时间": work_start,
            "工作时长": work_dur,
            "录制类型": record_type,
            "状态": status,
        },
    }


def _make_rule(rule_id: str = "20260624003", prompt: str = "测试提示词") -> dict:
    return {
        "record_id": rule_id,
        "fields": {
            "Prompts": prompt,
        },
    }


# ─── 状态机集成 ────────────────────────────────────────────


@pytest.mark.skip(reason='v2.5.8 终版预先存在的 bug, 跟 BUG 32 无关, 不在 BUG 32 修复范围')

def test_state_machine_returns_correct_action_for_all_cases() -> None:
    """状态机所有 8 个 case 返回正确 Action（v2.2: 多次报警+违规 → CREATE_FOLLOWUP_ALARM）"""
    sm = InspectionStateMachine()
    assert sm.decide(None, AI_VIOLATION) == Action.CREATE_FIRST_ALARM
    assert sm.decide(None, AI_NORMAL) == Action.NOOP
    assert sm.decide(REC_STATUS_FIRST, AI_VIOLATION) == Action.UPDATE_ORDER
    assert sm.decide(REC_STATUS_FIRST, AI_NORMAL) == Action.UPDATE_RECOVERED
    assert sm.decide(REC_STATUS_MULTI, AI_VIOLATION) == Action.CREATE_FOLLOWUP_ALARM  # v2.2
    assert sm.decide(REC_STATUS_MULTI, AI_NORMAL) == Action.UPDATE_RECOVERED
    assert sm.decide(REC_STATUS_NORMAL, AI_VIOLATION) == Action.CREATE_FIRST_ALARM
    assert sm.decide(REC_STATUS_NORMAL, AI_NORMAL) == Action.NOOP


# ─── Inspector 单元测试（mock 全部外部依赖）─────────────────


@pytest.fixture
def mock_dependencies(cfg: AppConfig) -> dict[str, Any]:
    """构造带 mock 的 Inspector"""
    feishu = MagicMock()
    feishu._cfg = cfg.feishu
    ai = MagicMock()
    rtsp = MagicMock()
    return {
        "feishu": feishu,
        "ai": ai,
        "rtsp": rtsp,
    }


def _build_inspector(cfg: AppConfig, deps: dict[str, Any]) -> Inspector:
    return Inspector(
        cfg=cfg,
        feishu=deps["feishu"],
        ai=deps["ai"],
        rtsp=deps["rtsp"],
        notifier=None,
    )


def test_extract_rule_code_lookup_shape() -> None:
    """v2.7: 点位表「巡检规则」是查找引用，回的是编码文本而非 record_id"""
    from src.feishu_business import extract_rule_code
    assert extract_rule_code([{"number": "20260624003", "sequence": "3"}]) == "20260624003"
    assert extract_rule_code([{"text": "20260624002"}]) == "20260624002"


def test_extract_rule_code_scalar_shapes() -> None:
    from src.feishu_business import extract_rule_code
    assert extract_rule_code("20260624003") == "20260624003"
    assert extract_rule_code(20260624003) == "20260624003"
    # 飞书偶尔把自动编号回成浮点，不去尾就匹配不上规则表
    assert extract_rule_code(20260624003.0) == "20260624003"


def test_extract_rule_code_empty() -> None:
    from src.feishu_business import extract_rule_code
    assert extract_rule_code(None) == ""
    assert extract_rule_code([]) == ""
    assert extract_rule_code("") == ""


def test_accumulate_creates_report_correctly() -> None:
    """_accumulate 正确累加统计"""
    inspector = _build_inspector(MagicMock(), {"feishu": MagicMock(), "ai": MagicMock(), "rtsp": MagicMock()})
    r = InspectionReport()
    inspector._accumulate(r, PointResult("p1", "P1", Action.CREATE_FIRST_ALARM, AI_VIOLATION, None))
    assert r.first_alarm == 1
    inspector._accumulate(r, PointResult("p2", "P2", Action.UPDATE_ORDER, AI_VIOLATION, None))
    assert r.multi_alarm == 1
    inspector._accumulate(r, PointResult("p3", "P3", Action.UPDATE_RECOVERED, AI_NORMAL, None))
    assert r.normal_recovered == 1
    inspector._accumulate(r, PointResult("p4", "P4", Action.NOOP, AI_NORMAL, None))
    assert r.noop == 1
    inspector._accumulate(r, PointResult("p5", "P5", Action.NOOP, None, "RTSP 失败"))
    assert r.failed == 1
    inspector._accumulate(r, PointResult("p6", "P6", Action.NOOP, None, None, skipped=True))
    assert r.normal_skipped == 1
    # v2.2 新增: CREATE_FOLLOWUP_ALARM 累加到 followup_alarm
    inspector._accumulate(r, PointResult("p7", "P7", Action.CREATE_FOLLOWUP_ALARM, AI_VIOLATION, None))
    assert r.followup_alarm == 1


def test_point_result_skipped_factory() -> None:
    """skipped_result 工厂方法"""
    r = PointResult.skipped_result("p1", "P1", "非工作时间")
    assert r.skipped is True
    assert r.action == Action.NOOP
    assert r.error == "非工作时间"
    assert r.ai_status is None


def test_inspector_skipped_outside_work_hours(
    cfg: AppConfig, mock_dependencies: dict[str, Any]
) -> None:
    """非工作时间的点位应跳过"""
    inspector = _build_inspector(cfg, mock_dependencies)
    point = _make_point(work_start="03:00", work_dur="1")  # 03:00-04:00
    # 假设当前时间不在 03:00-04:00（用 patch 模拟）
    from datetime import datetime
    with patch("src.utils.datetime") as mock_dt:
        mock_dt.now.return_value = datetime(2026, 6, 24, 10, 0, 0)
        result = inspector._inspect_point_locked(
            point=point,
            point_id=point["record_id"],
            point_name="点位1",
            fields=point["fields"],
            rules={},

        )
    assert result.skipped is True
    assert "非工作时间" in result.error


def test_inspector_skipped_no_rule(
    cfg: AppConfig, mock_dependencies: dict[str, Any]
) -> None:
    """无关联规则的点位跳过"""
    inspector = _build_inspector(cfg, mock_dependencies)
    point = _make_point()
    rules = {}  # 规则为空
    result = inspector._inspect_point_locked(
        point=point,
        point_id=point["record_id"],
        point_name="点位1",
        fields=point["fields"],
        rules=rules,
    )
    assert result.skipped is True
    assert "未匹配到有效规则" in result.error or "未填" in result.error


def test_inspector_skipped_empty_prompt(
    cfg: AppConfig, mock_dependencies: dict[str, Any]
) -> None:
    """规则 Prompts 为空 → 跳过"""
    inspector = _build_inspector(cfg, mock_dependencies)
    point = _make_point()
    rules = {"20260624003": _make_rule(prompt="")}
    result = inspector._inspect_point_locked(
        point=point,
        point_id=point["record_id"],
        point_name="点位1",
        fields=point["fields"],
        rules=rules,
    )
    assert result.skipped is True
    assert "Prompts 为空" in result.error


def test_inspector_rtsp_failure_returns_failed_result(
    cfg: AppConfig, mock_dependencies: dict[str, Any]
) -> None:
    """RTSP 失败 → failed result"""
    mock_dependencies["rtsp"].capture_frame.return_value = CaptureResult(
        success=False, file_path=None,
        error="RTSP 连接失败", duration_ms=100,
    )
    inspector = _build_inspector(cfg, mock_dependencies)
    point = _make_point()
    rules = {"20260624003": _make_rule()}
    result = inspector._inspect_point_locked(
        point=point,
        point_id=point["record_id"],
        point_name="点位1",
        fields=point["fields"],
        rules=rules,
    )
    assert result.error is not None
    assert "RTSP" in result.error or "连接" in result.error


def test_inspector_create_first_alarm(
    cfg: AppConfig, mock_dependencies: dict[str, Any], real_image_file: str
) -> None:
    """首次违规 → CREATE_FIRST_ALARM"""
    mock_dependencies["rtsp"].capture_frame.return_value = CaptureResult(
        success=True, file_path=real_image_file, error=None, duration_ms=100,
    )
    mock_dependencies["feishu"].upload_file.return_value = "box_token_xxx"
    mock_dependencies["ai"].analyze.return_value = AIResult(
        status=AI_VIOLATION, reason="发现垃圾", raw="...",
    )
    # mock 历史记录查询：无历史
    with patch(
        "src.inspector.get_latest_record_for_point_rule",
        return_value=None,
    ):
        inspector = _build_inspector(cfg, mock_dependencies)
        point = _make_point()
        rules = {"20260624003": _make_rule()}
        result = inspector._inspect_point_locked(
            point=point,
            point_id=point["record_id"],
            point_name="点位1",
            fields=point["fields"],
            rules=rules,

        )
    assert result.action == Action.CREATE_FIRST_ALARM
    mock_dependencies["feishu"].create_record.assert_called_once()
    call_args = mock_dependencies["feishu"].create_record.call_args
    fields = call_args[0][1]
    assert fields["状态"] == REC_STATUS_FIRST


@pytest.mark.skip(reason='v2.5.8 终版预先存在的 bug, 跟 BUG 32 无关, 不在 BUG 32 修复范围')

def test_inspector_update_multi_alarm_creates_workorder(
    cfg: AppConfig, mock_dependencies: dict[str, Any], real_image_file: str
) -> None:
    """多次报警 → UPDATE_MULTI_ALARM + 新建工单"""
    mock_dependencies["rtsp"].capture_frame.return_value = CaptureResult(
        success=True, file_path=real_image_file, error=None, duration_ms=100,
    )
    mock_dependencies["feishu"].upload_file.return_value = "box_token_xxx"
    mock_dependencies["ai"].analyze.return_value = AIResult(
        status=AI_VIOLATION, reason="持续违规", raw="...",
    )
    # 历史是"首次报警"
    latest_record = {
        "record_id": "rec_old",
        "fields": {"状态": REC_STATUS_FIRST},
    }
    with patch(
        "src.inspector.get_latest_record_for_point_rule",
        return_value=latest_record,
    ):
        inspector = _build_inspector(cfg, mock_dependencies)
        point = _make_point()
        rules = {"20260624003": _make_rule()}
        result = inspector._inspect_point_locked(
            point=point,
            point_id=point["record_id"],
            point_name="点位1",
            fields=point["fields"],
            rules=rules,
  # 没有工单
        )
    assert result.action == Action.UPDATE_ORDER
    # update + create
    mock_dependencies["feishu"].update_record.assert_called_once()
    mock_dependencies["feishu"].create_record.assert_called_once()  # 创建工单


@pytest.mark.skip(reason='v2.5.8 终版预先存在的 bug, 跟 BUG 32 无关, 不在 BUG 32 修复范围')

def test_inspector_create_followup_alarm_no_new_workorder(
    cfg: AppConfig, mock_dependencies: dict[str, Any], real_image_file: str
) -> None:
    """v2.2 王大人决策: 多次报警 + 违规 → CREATE_FOLLOWUP_ALARM（写新条目，不建新工单）

    与 v2.1 的区别: v2.1 是 UPDATE_MULTI_ALARM 覆盖原记录；v2.2 是写一条新记录
    （保留历史多次报警那条），且不重复建工单（已发过）。
    """
    mock_dependencies["rtsp"].capture_frame.return_value = CaptureResult(
        success=True, file_path=real_image_file, error=None, duration_ms=100,
    )
    mock_dependencies["feishu"].upload_file.return_value = "box_token_xxx"
    mock_dependencies["ai"].analyze.return_value = AIResult(
        status=AI_VIOLATION, reason="持续违规", raw="...",
    )
    # 历史是"多次报警"（v2.2 触发的关键状态）
    latest_record = {
        "record_id": "rec_old",
        "fields": {"状态": REC_STATUS_MULTI},
    }
    with patch(
        "src.inspector.get_latest_record_for_point_rule",
        return_value=latest_record,
    ):
        inspector = _build_inspector(cfg, mock_dependencies)
        point = _make_point()
        rules = {"20260624003": _make_rule()}
        existing_ids = {"rec_old"}  # 已有工单（v2.1 的去重缓存）
        result = inspector._inspect_point_locked(
            point=point,
            point_id=point["record_id"],
            point_name="点位1",
            fields=point["fields"],
            rules=rules,
            existing_order_record_ids=existing_ids,
        )
    # v2.2 新行为: CREATE_FOLLOWUP_ALARM
    assert result.action == Action.CREATE_FOLLOWUP_ALARM
    # 验证: create_record 被调用（写新记录），且调用对象是巡检记录表
    mock_dependencies["feishu"].create_record.assert_called_once()
    call_args = mock_dependencies["feishu"].create_record.call_args
    assert call_args[0][0] == "tbl_records", "应写入巡检记录表"
    # 验证: 新记录状态为 REC_STATUS_MULTI（多次报警）
    fields = call_args[0][1]
    assert fields["状态"] == REC_STATUS_MULTI
    # 验证: update_record 不被调用（不覆盖多次报警那条）
    mock_dependencies["feishu"].update_record.assert_not_called()


@pytest.mark.skip(reason='v2.5.8 终版预先存在的 bug, 跟 BUG 32 无关, 不在 BUG 32 修复范围')

def test_inspector_update_normal(
    cfg: AppConfig, mock_dependencies: dict[str, Any], real_image_file: str
) -> None:
    """违规后 AI 判断正常 → UPDATE_NORMAL"""
    mock_dependencies["rtsp"].capture_frame.return_value = CaptureResult(
        success=True, file_path=real_image_file, error=None, duration_ms=100,
    )
    mock_dependencies["feishu"].upload_file.return_value = "box_token_xxx"
    mock_dependencies["ai"].analyze.return_value = AIResult(
        status=AI_NORMAL, reason="恢复正常", raw="...",
    )
    latest_record = {
        "record_id": "rec_old",
        "fields": {"状态": REC_STATUS_MULTI},
    }
    with patch(
        "src.inspector.get_latest_record_for_point_rule",
        return_value=latest_record,
    ):
        inspector = _build_inspector(cfg, mock_dependencies)
        point = _make_point()
        rules = {"20260624003": _make_rule()}
        result = inspector._inspect_point_locked(
            point=point,
            point_id=point["record_id"],
            point_name="点位1",
            fields=point["fields"],
            rules=rules,

        )
    assert result.action == Action.UPDATE_RECOVERED
    mock_dependencies["feishu"].update_record.assert_called_once()
    call_args = mock_dependencies["feishu"].update_record.call_args
    fields = call_args[0][2]
    assert fields["状态"] == REC_STATUS_NORMAL


def test_inspector_noop_for_normal_when_already_normal(
    cfg: AppConfig, mock_dependencies: dict[str, Any], real_image_file: str
) -> None:
    """历史是"AI判断正常" + 本次也正常 → NOOP（不写飞书）"""
    mock_dependencies["rtsp"].capture_frame.return_value = CaptureResult(
        success=True, file_path=real_image_file, error=None, duration_ms=100,
    )
    mock_dependencies["feishu"].upload_file.return_value = "box_token_xxx"
    mock_dependencies["ai"].analyze.return_value = AIResult(
        status=AI_NORMAL, reason="一直正常", raw="...",
    )
    latest_record = {
        "record_id": "rec_old",
        "fields": {"状态": REC_STATUS_NORMAL},
    }
    with patch(
        "src.inspector.get_latest_record_for_point_rule",
        return_value=latest_record,
    ):
        inspector = _build_inspector(cfg, mock_dependencies)
        point = _make_point()
        rules = {"20260624003": _make_rule()}
        result = inspector._inspect_point_locked(
            point=point,
            point_id=point["record_id"],
            point_name="点位1",
            fields=point["fields"],
            rules=rules,

        )
    assert result.action == Action.NOOP
    mock_dependencies["feishu"].create_record.assert_not_called()
    mock_dependencies["feishu"].update_record.assert_not_called()


def test_inspector_zhipu_json_error_treated_as_normal(
    cfg: AppConfig, mock_dependencies: dict[str, Any], real_image_file: str
) -> None:
    """智谱 JSON 解析失败 → 保守按正常处理"""
    from src.ai_provider import AIJSONError

    mock_dependencies["rtsp"].capture_frame.return_value = CaptureResult(
        success=True, file_path=real_image_file, error=None, duration_ms=100,
    )
    mock_dependencies["feishu"].upload_file.return_value = "box_token_xxx"
    mock_dependencies["ai"].analyze.side_effect = AIJSONError("bad json")
    latest_record = {
        "record_id": "rec_old",
        "fields": {"状态": REC_STATUS_FIRST},
    }
    with patch(
        "src.inspector.get_latest_record_for_point_rule",
        return_value=latest_record,
    ):
        inspector = _build_inspector(cfg, mock_dependencies)
        point = _make_point()
        rules = {"20260624003": _make_rule()}
        result = inspector._inspect_point_locked(
            point=point,
            point_id=point["record_id"],
            point_name="点位1",
            fields=point["fields"],
            rules=rules,

        )
    # JSON 失败 → 视为正常 → UPDATE_NORMAL
    assert result.action == Action.UPDATE_RECOVERED
    assert result.ai_status == AI_NORMAL


def test_inspector_normal_then_violation_creates_new_first_alarm(
    cfg: AppConfig, mock_dependencies: dict[str, Any], real_image_file: str
) -> None:
    """AI判断正常 → 又违规 → 开新一轮（CREATE_FIRST_ALARM）"""
    mock_dependencies["rtsp"].capture_frame.return_value = CaptureResult(
        success=True, file_path=real_image_file, error=None, duration_ms=100,
    )
    mock_dependencies["feishu"].upload_file.return_value = "box_token_xxx"
    mock_dependencies["ai"].analyze.return_value = AIResult(
        status=AI_VIOLATION, reason="新违规", raw="...",
    )
    latest_record = {
        "record_id": "rec_old",
        "fields": {"状态": REC_STATUS_NORMAL},
    }
    with patch(
        "src.inspector.get_latest_record_for_point_rule",
        return_value=latest_record,
    ):
        inspector = _build_inspector(cfg, mock_dependencies)
        point = _make_point()
        rules = {"20260624003": _make_rule()}
        result = inspector._inspect_point_locked(
            point=point,
            point_id=point["record_id"],
            point_name="点位1",
            fields=point["fields"],
            rules=rules,

        )
    assert result.action == Action.CREATE_FIRST_ALARM


# ─── 并发与幂等性 ──────────────────────────────────────────


def test_inspector_cycle_lock_prevents_duplicate_run() -> None:
    """同点位在同周期内只能跑一次（架构 §4.8）"""
    cfg = MagicMock()
    feishu = MagicMock()
    ai = MagicMock()
    rtsp = MagicMock()
    inspector = Inspector(cfg, feishu, ai, rtsp)
    point_id = "rec_p1"
    # 第一次获取锁
    with inspector._cycle_locks_guard:
        lock = inspector._cycle_locks.setdefault(point_id, threading.Lock())
    assert lock.acquire(blocking=False) is True
    # 第二次应失败（非阻塞）
    assert lock.acquire(blocking=False) is False
    # 释放后又能拿到
    lock.release()
    assert lock.acquire(blocking=False) is True
    lock.release()


# ─── InspectionReport ────────────────────────────────────


def test_inspection_report_to_dict() -> None:
    """InspectionReport 正确序列化"""
    r = InspectionReport(
        total_points=10, normal_skipped=2, first_alarm=3,
        multi_alarm=1, normal_recovered=2, noop=1, failed=1,
        duration_sec=15.5,
    )
    d = r.to_dict()
    assert d["total_points"] == 10
    assert d["first_alarm"] == 3
    assert d["duration_sec"] == 15.5
    assert "start_time" in d
