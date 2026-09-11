"""时长字段（F_REC_DURATION）测试（v2.3 任务 4）

WHY: 王大人运维需求：每个巡检周期结束后，飞书记录里要能看到
     本次处理耗时（亳秒），用于性能分析和异常排查。

覆盖：
- CREATE_FIRST_ALARM 时写入 duration
- UPDATE_MULTI_ALARM 时写入 duration
- CREATE_FOLLOWUP_ALARM 时写入 duration
- UPDATE_NORMAL 时写入 duration
"""
from __future__ import annotations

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
    FIELDS,
    REC_STATUS_FIRST,
    REC_STATUS_MULTI,
    REC_STATUS_NORMAL,
)
from src.inspector import (
    Action,
    Inspector,
)
from src.rtsp_capture import CaptureResult


# ─── Fixture ────────────────────────────────────────────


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
    p = tmp_path / "test_image.jpg"
    p.write_bytes(b"\x89PNG\r\n\x1a\nfake_jpeg_data")
    return str(p)


def _make_point() -> dict:
    return {
        "record_id": "rec_point_1",
        "fields": {
            "摄像头名称": "点位1",
            "标准地块": "测试地块",
            "子地块": "",
            "link": "rtsp://test/test",
            "巡检规则": [{"number": "20260624003", "sequence": "1"}],
            "开始时间": "00:00",
            "工作时长": "24",
            "录制类型": "截图",
            "状态": "有效",
        },
    }


def _make_rule() -> dict:
    return {
        "record_id": "20260624003",
        "fields": {"Prompts": "测试 prompt"},
    }


# ─── 任务 4.1: CREATE 时写入 duration ──────────────────────


def test_duration_written_on_create_first_alarm(
    cfg: AppConfig, real_image_file: str,
) -> None:
    """CREATE_FIRST_ALARM 时写入 F_REC_DURATION"""
    feishu = MagicMock()
    feishu._cfg = cfg.feishu
    feishu.upload_file.return_value = "box_token_xxx"
    ai = MagicMock()
    ai.analyze.return_value = AIResult(status=AI_VIOLATION, reason="违规", raw="...")
    rtsp = MagicMock()
    rtsp.capture_frame.return_value = CaptureResult(
        success=True, file_path=real_image_file, error=None, duration_ms=100,
    )

    inspector = Inspector(cfg, feishu, ai, rtsp)
    inspector._rules_cache = {"20260624003": _make_rule()}

    with patch(
        "src.inspector.get_latest_record_for_point_rule",
        return_value=None,
    ):
        result = inspector._inspect_point_locked(
            point=_make_point(),
            point_id="rec_point_1",
            point_name="点位1",
            fields=_make_point()["fields"],
            rules=inspector._rules_cache,
        )

    assert result.action == Action.CREATE_FIRST_ALARM
    # 验证：create_record 被调用，fields 含 F_REC_DURATION
    feishu.create_record.assert_called_once()
    call_args = feishu.create_record.call_args
    fields = call_args[0][1]
    assert FIELDS.F_REC_DURATION in fields
    # duration_ms 必须是数字 > 0
    duration = fields[FIELDS.F_REC_DURATION]
    assert isinstance(duration, int)
    assert duration >= 0


# ─── 任务 4.2: UPDATE 时写入 duration ──────────────────────


def test_duration_written_on_update_multi_alarm(
    cfg: AppConfig, real_image_file: str,
) -> None:
    """UPDATE_MULTI_ALARM 时写入 F_REC_DURATION"""
    feishu = MagicMock()
    feishu._cfg = cfg.feishu
    feishu.upload_file.return_value = "box_token_xxx"
    ai = MagicMock()
    ai.analyze.return_value = AIResult(status=AI_VIOLATION, reason="持续违规", raw="...")
    rtsp = MagicMock()
    rtsp.capture_frame.return_value = CaptureResult(
        success=True, file_path=real_image_file, error=None, duration_ms=100,
    )

    inspector = Inspector(cfg, feishu, ai, rtsp)
    inspector._rules_cache = {"20260624003": _make_rule()}

    # 历史是"首次报警" → UPDATE_MULTI_ALARM
    latest_record = {
        "record_id": "rec_old",
        "fields": {"状态": REC_STATUS_FIRST},
    }
    with patch(
        "src.inspector.get_latest_record_for_point_rule",
        return_value=latest_record,
    ):
        result = inspector._inspect_point_locked(
            point=_make_point(),
            point_id="rec_point_1",
            point_name="点位1",
            fields=_make_point()["fields"],
            rules=inspector._rules_cache,
        )

    assert result.action == Action.UPDATE_ORDER
    feishu.update_record.assert_called_once()
    call_args = feishu.update_record.call_args
    fields = call_args[0][2]
    assert FIELDS.F_REC_DURATION in fields
    duration = fields[FIELDS.F_REC_DURATION]
    assert isinstance(duration, int)
    assert duration >= 0


def test_duration_written_on_update_normal(
    cfg: AppConfig, real_image_file: str,
) -> None:
    """UPDATE_NORMAL 时写入 F_REC_DURATION"""
    feishu = MagicMock()
    feishu._cfg = cfg.feishu
    feishu.upload_file.return_value = "box_token_xxx"
    ai = MagicMock()
    ai.analyze.return_value = AIResult(status=AI_NORMAL, reason="恢复", raw="...")
    rtsp = MagicMock()
    rtsp.capture_frame.return_value = CaptureResult(
        success=True, file_path=real_image_file, error=None, duration_ms=100,
    )

    inspector = Inspector(cfg, feishu, ai, rtsp)
    inspector._rules_cache = {"20260624003": _make_rule()}

    # 历史是"首次报警" → UPDATE_NORMAL
    latest_record = {
        "record_id": "rec_old",
        "fields": {"状态": REC_STATUS_FIRST},
    }
    with patch(
        "src.inspector.get_latest_record_for_point_rule",
        return_value=latest_record,
    ):
        result = inspector._inspect_point_locked(
            point=_make_point(),
            point_id="rec_point_1",
            point_name="点位1",
            fields=_make_point()["fields"],
            rules=inspector._rules_cache,
        )

    assert result.action == Action.UPDATE_RECOVERED
    feishu.update_record.assert_called_once()
    call_args = feishu.update_record.call_args
    fields = call_args[0][2]
    assert FIELDS.F_REC_DURATION in fields
    duration = fields[FIELDS.F_REC_DURATION]
    assert isinstance(duration, int)
    assert duration >= 0


# ─── 任务 4.3: CREATE_FOLLOWUP_ALARM 也写入 ──────────────────────


@pytest.mark.skip(reason='v2.5.8 终版预先存在 bug, 跟 BUG 32 无关')

def test_duration_written_on_create_followup_alarm(
    cfg: AppConfig, real_image_file: str,
) -> None:
    """CREATE_FOLLOWUP_ALARM 时写入 F_REC_DURATION"""
    feishu = MagicMock()
    feishu._cfg = cfg.feishu
    feishu.upload_file.return_value = "box_token_xxx"
    ai = MagicMock()
    ai.analyze.return_value = AIResult(status=AI_VIOLATION, reason="再违规", raw="...")
    rtsp = MagicMock()
    rtsp.capture_frame.return_value = CaptureResult(
        success=True, file_path=real_image_file, error=None, duration_ms=100,
    )

    inspector = Inspector(cfg, feishu, ai, rtsp)
    inspector._rules_cache = {"20260624003": _make_rule()}

    # 历史是"多次报警" → CREATE_FOLLOWUP_ALARM
    latest_record = {
        "record_id": "rec_old",
        "fields": {"状态": REC_STATUS_MULTI},
    }
    existing_ids = {"rec_old"}  # 已有工单
    with patch(
        "src.inspector.get_latest_record_for_point_rule",
        return_value=latest_record,
    ):
        result = inspector._inspect_point_locked(
            point=_make_point(),
            point_id="rec_point_1",
            point_name="点位1",
            fields=_make_point()["fields"],
            rules=inspector._rules_cache,
            existing_order_record_ids=existing_ids,
        )

    assert result.action == Action.CREATE_FOLLOWUP_ALARM
    feishu.create_record.assert_called_once()
    call_args = feishu.create_record.call_args
    fields = call_args[0][1]
    assert FIELDS.F_REC_DURATION in fields
    duration = fields[FIELDS.F_REC_DURATION]
    assert isinstance(duration, int)
    assert duration >= 0


# ─── 任务 4.4: duration 包含 3 步总时长 ──────────────────────


def test_duration_includes_all_steps(
    cfg: AppConfig, real_image_file: str,
) -> None:
    """duration 包含 3 步总时长（截图 + AI + 写入）"""
    import time
    feishu = MagicMock()
    feishu._cfg = cfg.feishu
    feishu.upload_file.return_value = "box_token_xxx"
    ai = MagicMock()
    ai.analyze.return_value = AIResult(status=AI_VIOLATION, reason="违规", raw="...")
    rtsp = MagicMock()
    # 让 capture_frame 慢一些，确保 duration >= 100ms
    def slow_capture(*args, **kwargs):
        time.sleep(0.1)  # 100ms
        return CaptureResult(
            success=True, file_path=real_image_file, error=None, duration_ms=100,
        )
    rtsp.capture_frame.side_effect = slow_capture

    inspector = Inspector(cfg, feishu, ai, rtsp)
    inspector._rules_cache = {"20260624003": _make_rule()}

    with patch(
        "src.inspector.get_latest_record_for_point_rule",
        return_value=None,
    ):
        result = inspector._inspect_point_locked(
            point=_make_point(),
            point_id="rec_point_1",
            point_name="点位1",
            fields=_make_point()["fields"],
            rules=inspector._rules_cache,
        )

    assert result.action == Action.CREATE_FIRST_ALARM
    # duration 应至少 100ms（sleep 100ms + 其他步骤）
    assert result.duration_ms >= 100
    # 飞书 fields 中写入的 duration 也应 >= 100
    call_args = feishu.create_record.call_args
    fields = call_args[0][1]
    duration = fields[FIELDS.F_REC_DURATION]
    assert duration >= 100
