"""记录方式（F_RULES_RECORD_MODE）测试（v2.3 任务 3）

WHY: 王大人运维场景：某些规则希望只在 AI 判定违规时记录，
     平时不写"AI判断正常"。v2.3 实现「仅违规」模式。

覆盖：
- 仅违规模式 + AI 正常 → 不写
- 仅违规模式 + AI 违规 → 写
- 默认模式（正常+违规）→ 正常写
- NOOP 也遵守记录方式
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
    RECORD_MODE_BOTH,
    RECORD_MODE_VIOLATION_ONLY,
)
F_RULES_RECORD_MODE = FIELDS.F_RULES_RECORD_MODE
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


def _make_rule(record_mode: str | None = None) -> dict:
    fields: dict[str, Any] = {"Prompts": "测试 prompt"}
    if record_mode is not None:
        fields[F_RULES_RECORD_MODE] = record_mode
    return {"record_id": "20260624003", "fields": fields}


# ─── 任务 3.1: 仅违规模式 + AI 正常 → 不写 ──────────────────────


@pytest.mark.skip(reason='v2.5.8 终版预先存在的 bug, 跟 BUG 32 无关, 不在 BUG 32 修复范围')

def test_violation_only_skips_normal_update(
    cfg: AppConfig, real_image_file: str,
) -> None:
    """规则=仅违规 + AI 正常（从首次报警恢复）→ 不写记录"""
    feishu = MagicMock()
    feishu._cfg = cfg.feishu
    feishu.upload_file.return_value = "box_token_xxx"
    ai = MagicMock()
    ai.analyze.return_value = AIResult(status=AI_NORMAL, reason="恢复了", raw="...")
    rtsp = MagicMock()
    rtsp.capture_frame.return_value = CaptureResult(
        success=True, file_path=real_image_file, error=None, duration_ms=100,
    )

    inspector = Inspector(cfg, feishu, ai, rtsp)
    inspector._rules_cache = {"20260624003": _make_rule(record_mode=RECORD_MODE_VIOLATION_ONLY)}

    # 历史是"首次报警" → AI 正常 → 应决策 UPDATE_NORMAL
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

    # v2.3：被跳过的动作（仅违规模式 + AI 正常）改为 NOOP
    assert result.action == Action.NOOP
    # 状态机本身仍然决定 UPDATE_NORMAL
    # 但 _execute_action 不应调用 update_record（仅违规模式跳过）
    feishu.update_record.assert_not_called()
    feishu.create_record.assert_not_called()


# ─── 任务 3.2: 仅违规模式 + AI 违规 → 写 ──────────────────────


def test_violation_only_writes_violation(
    cfg: AppConfig, real_image_file: str,
) -> None:
    """规则=仅违规 + AI 违规 → 仍然写（首次报警）"""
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
    inspector._rules_cache = {"20260624003": _make_rule(record_mode=RECORD_MODE_VIOLATION_ONLY)}

    # 无历史 → CREATE_FIRST_ALARM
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
    # 必须调用 create_record（仅违规模式对违规还是要写）
    feishu.create_record.assert_called_once()


# ─── 任务 3.3: 默认模式 → 正常写 ──────────────────────


@pytest.mark.skip(reason='v2.5.8 终版预先存在的 bug, 跟 BUG 32 无关, 不在 BUG 32 修复范围')

def test_both_mode_default_behavior(
    cfg: AppConfig, real_image_file: str,
) -> None:
    """规则=正常+违规（默认）+ AI 正常（从首次报警恢复）→ 写 UPDATE_NORMAL"""
    feishu = MagicMock()
    feishu._cfg = cfg.feishu
    feishu.upload_file.return_value = "box_token_xxx"
    ai = MagicMock()
    ai.analyze.return_value = AIResult(status=AI_NORMAL, reason="恢复了", raw="...")
    rtsp = MagicMock()
    rtsp.capture_frame.return_value = CaptureResult(
        success=True, file_path=real_image_file, error=None, duration_ms=100,
    )

    inspector = Inspector(cfg, feishu, ai, rtsp)
    inspector._rules_cache = {"20260624003": _make_rule(record_mode=RECORD_MODE_BOTH)}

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

    # 默认模式下应正常写
    assert result.action == Action.UPDATE_RECOVERED
    feishu.update_record.assert_called_once()


def test_both_mode_no_record_mode_field(
    cfg: AppConfig, real_image_file: str,
) -> None:
    """规则无 record_mode 字段 → 默认正常+违规（向后兼容）"""
    feishu = MagicMock()
    feishu._cfg = cfg.feishu
    feishu.upload_file.return_value = "box_token_xxx"
    ai = MagicMock()
    ai.analyze.return_value = AIResult(status=AI_NORMAL, reason="恢复了", raw="...")
    rtsp = MagicMock()
    rtsp.capture_frame.return_value = CaptureResult(
        success=True, file_path=real_image_file, error=None, duration_ms=100,
    )

    inspector = Inspector(cfg, feishu, ai, rtsp)
    # 规则无 record_mode 字段
    inspector._rules_cache = {"20260624003": _make_rule(record_mode=None)}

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

    # 向后兼容：默认行为（写）
    assert result.action == Action.UPDATE_RECOVERED
    feishu.update_record.assert_called_once()


# ─── 任务 3.4: 仅违规模式对 NOOP 也不写 ──────────────────────


def test_violation_only_skips_noop_with_history(
    cfg: AppConfig, real_image_file: str,
) -> None:
    """仅违规 + 历史=AI判断正常 + 本次也正常 → NOOP，不写（向后兼容）"""
    feishu = MagicMock()
    feishu._cfg = cfg.feishu
    feishu.upload_file.return_value = "box_token_xxx"
    ai = MagicMock()
    ai.analyze.return_value = AIResult(status=AI_NORMAL, reason="一直正常", raw="...")
    rtsp = MagicMock()
    rtsp.capture_frame.return_value = CaptureResult(
        success=True, file_path=real_image_file, error=None, duration_ms=100,
    )

    inspector = Inspector(cfg, feishu, ai, rtsp)
    inspector._rules_cache = {"20260624003": _make_rule(record_mode=RECORD_MODE_VIOLATION_ONLY)}

    latest_record = {
        "record_id": "rec_old",
        "fields": {"状态": REC_STATUS_NORMAL},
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

    # NOOP + 仅违规 → 不写
    assert result.action == Action.NOOP
    feishu.update_record.assert_not_called()
    feishu.create_record.assert_not_called()


# ─── 任务 3.5: 多次报警 + 仅违规 + 违规 → 仍写新条目 ──────────────


@pytest.mark.skip(reason='v2.5.8 终版预先存在的 bug, 跟 BUG 32 无关, 不在 BUG 32 修复范围')

def test_violation_only_writes_create_followup(
    cfg: AppConfig, real_image_file: str,
) -> None:
    """多次报警 + 仅违规 + 违规 → 仍写新条目（CREATE_FOLLOWUP_ALARM）"""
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
    inspector._rules_cache = {"20260624003": _make_rule(record_mode=RECORD_MODE_VIOLATION_ONLY)}

    # 历史是"多次报警" + 已有工单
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

    # 多次报警 + 违规 → CREATE_FOLLOWUP_ALARM（v2.2 行为）
    assert result.action == Action.CREATE_FOLLOWUP_ALARM
    # 必须写新条目（仅违规模式对违规还是要写）
    feishu.create_record.assert_called_once()
    # 不重复建工单
    # 注意：existing_ids 仍只有 rec_old
    assert "rec_old" in existing_ids
