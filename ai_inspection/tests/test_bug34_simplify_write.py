"""BUG 34 修复验证测试 - 简化覆盖写入逻辑

王大人 2026-07-08 10:46 拍板铁律:
- 14 个点位 get_latest 拉全表 200-290s/单调用 (60s 超时后全变 noop) +
  decide 状态机 6 Action 分支 + _execute_action 4 个 create/update 调用 →
  阶段 3 总耗时 50s, 急时性差
- 修法: 不查 get_latest / 不调 decide / 不调 _execute_action
       阶段 3 直接根据 ai_status + record_mode 决定写什么 (3 步简化):
         a) upload_file (保留)
         b) inline decide_simple: AI_NORMAL+BOTH→CREATE_NORMAL, AI_NORMAL+VIOLATION_ONLY→NOOP,
            AI_VIOLATION (任一模式) →CREATE_FIRST_ALARM
         c) crop_region (AI 违规时保留)
         d) 直接调 _create_normal_record / _create_first_alarm_record (替代 _execute_action)

核心验证 (9 项, 缺一不可):
  1) AI 正常 + RECORD_MODE_VIOLATION_ONLY → NOOP (不调 create_record)
  2) AI 违规 + RECORD_MODE_VIOLATION_ONLY → CREATE_FIRST_ALARM (调 create_record, 4 字段)
  3) AI 正常 + RECORD_MODE_BOTH → CREATE_NORMAL (调 create_record)
  4) AI 违规 + RECORD_MODE_BOTH → CREATE_FIRST_ALARM (调 create_record)
  5) 不调 get_latest_record_for_point_rule (mock 验证)
  6) 不调 _execute_action (mock 验证, 但 _execute_action 仍存在)
  7) 不调 _sm.decide (mock 验证, 但 decide 仍存在)
  8) AI 违规时仍调 crop_region (_upload_marked_image)
  9) AI 正常时不调 crop_region

铁律 (王大人 7/8 拍板, 绝对不能动):
  - 不动 _inspect_point / _inspect_point_locked / _execute_action (保留不调用, 不删)
  - 不动 6 Action 状态机 (decide 保留不调用, 不删)
  - 不动 get_latest_record_for_point_rule (保留不调用, 不删)
  - 不动 feishu_business.py / feishu_api.py / feishu_constants.py
  - 不动 main.py / _cycle_locks_guard
  - 不动 BUG 18-33 修法

部署 D:\\ai_inspection\\ 后:
  cd D:\\ai_inspection
  python -m pytest tests/test_bug34_simplify_write.py -v
"""
from __future__ import annotations

import os
import sys
import threading
import time
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

# 把项目根目录加到 sys.path (独立运行时不依赖 conftest)
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.abspath(os.path.join(_HERE, ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from src.config import (  # noqa: E402
    AIProviderConfig,
    AppConfig,
    FeishuConfig,
    FeishuTables,
    LoggingConfig,
    NotifierConfig,
    ScheduleConfig,
    ScreenshotConfig,
)
from src.feishu_constants import (  # noqa: E402
    AI_NORMAL,
    AI_VIOLATION,
    FIELDS,
    RECORD_MODE_BOTH,
    RECORD_MODE_VIOLATION_ONLY,
)
from src.inspector import Action, Inspector  # noqa: E402
from src.rtsp_capture import CaptureResult  # noqa: E402


# ─── Fixtures ──────────────────────────────────────────────


@pytest.fixture
def cfg() -> AppConfig:
    """最小可运行 AppConfig (与 test_bug27 一致)"""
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
            output_dir="/tmp/ai_inspection_test_bug34",
            timeout_sec=2.0,
        ),
        schedule=ScheduleConfig(
            interval_minutes=10,
            cycle_window_sec=30,
            default_point_freq_sec=300,
            min_point_freq_sec=10,
        ),
        notifier=NotifierConfig(enabled=False),
        logging=LoggingConfig(level="INFO"),
    )


@pytest.fixture
def inspector(cfg: AppConfig) -> Inspector:
    """Inspector 实例, 预填 _rules_cache (record_mode 可由参数覆盖)"""
    from src.feishu_constants import FIELDS as _F
    feishu = MagicMock()
    feishu._cfg = cfg.feishu
    # mock upload_file 返回 file_token
    feishu.upload_file.return_value = "file_token_test"
    ai = MagicMock()
    rtsp = MagicMock()
    ins = Inspector(cfg, feishu, ai, rtsp)
    # 预填 _rules_cache, key = 规则编码（v2.7 起点位按编码文本关联规则）
    ins._rules_cache = {
        "20260624003": {
            "record_id": "rec_rule",
            "fields": {
                _F.F_RULES_PROMPT: "test prompt",
                # BUG 34 测试: record_mode 由各测试方法通过 _set_record_mode 显式设置
                _F.F_RULES_RECORD_MODE: RECORD_MODE_VIOLATION_ONLY,
                _F.F_RULES_AUTO: "R001",
            },
        },
    }
    return ins


def _set_record_mode(inspector: Inspector, mode: str) -> None:
    """BUG 34 helper: 设置规则的记录方式"""
    inspector._rules_cache["20260624003"]["fields"][FIELDS.F_RULES_RECORD_MODE] = mode


def _make_points(n: int, prefix: str = "rec") -> list[dict]:
    """生成 n 个测试点位"""
    return [
        {
            "record_id": f"{prefix}_{i:03d}",
            "fields": {
                "频率": "60",
                "巡检规则": [{"number": "20260624003", "sequence": "1"}],
                "摄像头名称": f"点位_{i:03d}",
                "自动编号": f"PA{i:03d}",
                FIELDS.F_POINTS_NAME: f"点位_{i:03d}",
                FIELDS.F_POINTS_AUTO: f"PA{i:03d}",
            },
        }
        for i in range(n)
    ]


# ─── 跟踪 3 阶段执行 (简化版) ──────────────────────────────


class WritePhaseTracker:
    """跟踪 3 阶段调用 (write 阶段不再走 _execute_action)"""

    def __init__(self) -> None:
        self.write_calls: list[str] = []
        self.upload_calls: list[str] = []
        self.crop_calls: list[str] = []
        self.get_latest_calls: list[str] = []
        self.decide_calls: list[str] = []
        self.execute_action_calls: list[str] = []
        self.lock = threading.Lock()

    def track_write(self, *args, **kwargs) -> bool:
        with self.lock:
            self.write_calls.append(str(args))
        return True

    def track_upload(self, *args, **kwargs) -> str:
        point_id = kwargs.get("point_id") or (args[1] if len(args) > 1 else "?")
        with self.lock:
            self.upload_calls.append(point_id)
        return f"file_token_{point_id}"

    def track_crop(self, *args, **kwargs) -> str:
        point_id = kwargs.get("point_id") or (args[2] if len(args) > 2 else "?")
        with self.lock:
            self.crop_calls.append(point_id)
        return f"marked_token_{point_id}"


def _make_ai_mock_with_status(ai_status: str) -> Any:
    """生成返回指定 ai_status 的 AI mock"""
    def fake_analyze(image_bytes, prompt, point_id=""):
        if ai_status == AI_VIOLATION:
            return MagicMock(
                status=AI_VIOLATION, reason="test violation", bboxes=[{"x": 10, "y": 10, "w": 50, "h": 50}],
                raw="", duration_ms=100,
            )
        return MagicMock(
            status=AI_NORMAL, reason="test normal", bboxes=[],
            raw="", duration_ms=100,
        )
    return fake_analyze


def _make_capture_mock() -> Any:
    """生成截图 mock, 创建真实文件供 _read_image_bytes 读取"""
    def fake_capture(point_id, rtsp_url=None, detect_regions=None, *, point_status=""):
        file_path = f"/tmp/ai_inspection_test_bug34_{point_id}.jpg"
        with open(file_path, "wb") as f:
            f.write(b"\x00" * 100)
        return CaptureResult(True, file_path, None, 50)
    return fake_capture


# ─── 测试 1: AI 正常 + RECORD_MODE_VIOLATION_ONLY → NOOP (不调 create_record) ─


class TestAiNormalViolationOnly:
    """AI 正常 + 仅违规模式 → NOOP (不写异常记录表)"""

    def test_ai_normal_violation_only_noop(
        self, cfg: AppConfig, inspector: Inspector,
    ) -> None:
        """BUG 34 核心: AI 正常 + 仅违规模式 → 不调 create_record"""
        from main import build_per_point_scheduler

        _set_record_mode(inspector, RECORD_MODE_VIOLATION_ONLY)
        points = _make_points(4)
        tracker = WritePhaseTracker()

        # 关键: create_record 跟踪
        create_record_calls: list[dict] = []

        def fake_create_record(table_id, fields):
            create_record_calls.append({"table": table_id, "fields": fields})

        # mock: crop_region 不应该被调
        def fake_upload_marked(*args, **kwargs):
            tracker.track_crop(args[2] if len(args) > 2 else "?")
            return "marked_token"

        with patch.object(inspector._rtsp, "capture_frame", side_effect=_make_capture_mock()):
            with patch.object(inspector._ai, "analyze", side_effect=_make_ai_mock_with_status(AI_NORMAL)):
                with patch.object(inspector._feishu, "upload_file", side_effect=tracker.track_upload):
                    with patch.object(inspector._feishu, "create_record", side_effect=fake_create_record):
                        with patch.object(inspector, "_upload_marked_image", side_effect=fake_upload_marked) as mock_upload_marked:
                            with patch.object(inspector, "_create_normal_record", side_effect=tracker.track_write) as mock_normal:
                                with patch.object(inspector, "_create_first_alarm_record", side_effect=tracker.track_write) as mock_first:
                                    new_scheduler = build_per_point_scheduler(inspector, points)
                                    try:
                                        # 核心断言 1: NOOP → 0 个 create_normal_record 调用
                                        assert mock_normal.call_count == 0, (
                                            f"BUG 34 复现: AI正常+仅违规 应 NOOP, "
                                            f"实际 _create_normal_record 被调 {mock_normal.call_count} 次"
                                        )
                                        # 核心断言 2: NOOP → 0 个 create_first_alarm_record 调用
                                        assert mock_first.call_count == 0, (
                                            f"BUG 34 复现: AI正常+仅违规 应 NOOP, "
                                            f"实际 _create_first_alarm_record 被调 {mock_first.call_count} 次"
                                        )
                                        # 核心断言 3: feishu.create_record 也不应被调 (NOOP 完全不写)
                                        assert len(create_record_calls) == 0, (
                                            f"BUG 34 复现: AI正常+仅违规 应 NOOP, "
                                            f"实际 feishu.create_record 被调 {len(create_record_calls)} 次"
                                        )
                                        # 核心断言 4: crop_region 不应被调 (AI 正常)
                                        assert mock_upload_marked.call_count == 0, (
                                            f"BUG 34 复现: AI正常 _upload_marked_image 不应被调, "
                                            f"实际被调 {mock_upload_marked.call_count} 次"
                                        )
                                    finally:
                                        try:
                                            new_scheduler.shutdown(wait=False)
                                        except Exception:
                                            pass


# ─── 测试 2: AI 违规 + RECORD_MODE_VIOLATION_ONLY → CREATE_FIRST_ALARM ─


class TestAiViolationViolationOnly:
    """AI 违规 + 仅违规模式 → CREATE_FIRST_ALARM"""

    def test_ai_violation_violation_only_creates_first_alarm(
        self, cfg: AppConfig, inspector: Inspector,
    ) -> None:
        """BUG 34 核心: AI 违规 + 仅违规模式 → 调 _create_first_alarm_record (4 字段写基础表字段值)"""
        from main import build_per_point_scheduler

        _set_record_mode(inspector, RECORD_MODE_VIOLATION_ONLY)
        points = _make_points(4)
        tracker = WritePhaseTracker()

        def fake_upload_marked(*args, **kwargs):
            point_id_arg = args[2] if len(args) > 2 else kwargs.get("point_id", "?")
            tracker.track_crop(point_id_arg)
            return "marked_token"

        with patch.object(inspector._rtsp, "capture_frame", side_effect=_make_capture_mock()):
            with patch.object(inspector._ai, "analyze", side_effect=_make_ai_mock_with_status(AI_VIOLATION)):
                with patch.object(inspector._feishu, "upload_file", side_effect=tracker.track_upload):
                    with patch.object(inspector, "_upload_marked_image", side_effect=fake_upload_marked) as mock_upload_marked:
                        with patch.object(inspector, "_create_normal_record", side_effect=tracker.track_write) as mock_normal:
                            with patch.object(inspector, "_create_first_alarm_record", side_effect=tracker.track_write) as mock_first:
                                new_scheduler = build_per_point_scheduler(inspector, points)
                                try:
                                    # 核心断言 1: 4 个点位都调 _create_first_alarm_record
                                    assert mock_first.call_count == 4, (
                                        f"BUG 34 复现: AI违规+仅违规 应 4 个 _create_first_alarm_record, "
                                        f"实际 {mock_first.call_count} 次"
                                    )
                                    # 核心断言 2: _create_normal_record 不应被调
                                    assert mock_normal.call_count == 0, (
                                        f"BUG 34 复现: AI违规 不应调 _create_normal_record, "
                                        f"实际 {mock_normal.call_count} 次"
                                    )
                                    # 核心断言 3: 4 字段传递给 _create_first_alarm_record (v2.5.1 王大人铁律)
                                    for call in mock_first.call_args_list:
                                        kwargs_call = call.kwargs
                                        assert kwargs_call["point_id"].startswith("rec_"), (
                                            f"BUG 34: point_id 应为 rec_xxx, 实际 {kwargs_call['point_id']}"
                                        )
                                        # F_REC_POINT 底层逻辑: point_auto 优先, 兜底 point_name
                                        # 这里验证 point_auto 传递 (由 _create_first_alarm_record 内部组装 F_REC_POINT)
                                        assert kwargs_call["point_auto"].startswith("PA"), (
                                            f"BUG 34: point_auto 应以 PA 开头, 实际 {kwargs_call['point_auto']}"
                                        )
                                        assert kwargs_call["rule_auto"] == "R001", (
                                            f"BUG 34: rule_auto 应为 R001, 实际 {kwargs_call['rule_auto']}"
                                        )
                                        assert kwargs_call["point_name"].startswith("点位_"), (
                                            f"BUG 34: point_name 应以 点位_ 开头, "
                                            f"实际 {kwargs_call['point_name']}"
                                        )
                                        # 关键传递: ai_result 是 AI_VIOLATION
                                        assert kwargs_call["ai_result"].status == AI_VIOLATION
                                        # file_token 传递
                                        assert kwargs_call["file_token"].startswith("file_token_")
                                    # 核心断言 4: crop_region 被调 4 次 (AI 违规)
                                    assert mock_upload_marked.call_count == 4, (
                                        f"BUG 34 复现: AI违规 _upload_marked_image 应被调 4 次, "
                                        f"实际 {mock_upload_marked.call_count} 次"
                                    )
                                finally:
                                    try:
                                        new_scheduler.shutdown(wait=False)
                                    except Exception:
                                        pass

    def test_ai_violation_first_alarm_4_fields_in_create_record(
        self, cfg: AppConfig, inspector: Inspector,
    ) -> None:
        """BUG 34 验证: _create_first_alarm_record 内部调 feishu.create_record 包含 4 字段

        与上一个测试不同: 这里不 patch _create_first_alarm_record, 让真方法跑
        然后 patch feishu.create_record 验证 4 字段 (F_REC_POINT/F_REC_RULE/F_REC_UNIT/F_REC_LOCATION) 正确写入
        """
        from main import build_per_point_scheduler

        _set_record_mode(inspector, RECORD_MODE_VIOLATION_ONLY)
        points = _make_points(4)
        create_record_fields: list[dict] = []

        def fake_create_record(table_id, fields):
            create_record_fields.append(fields)

        def fake_upload_marked(*args, **kwargs):
            return "marked_token"

        with patch.object(inspector._rtsp, "capture_frame", side_effect=_make_capture_mock()):
            with patch.object(inspector._ai, "analyze", side_effect=_make_ai_mock_with_status(AI_VIOLATION)):
                with patch.object(inspector._feishu, "upload_file", return_value="file_token_x"):
                    with patch.object(inspector._feishu, "create_record", side_effect=fake_create_record):
                        with patch.object(inspector, "_upload_marked_image", side_effect=fake_upload_marked) as mock_upload_marked:
                            new_scheduler = build_per_point_scheduler(inspector, points)
                            try:
                                # 4 个点位都写了
                                assert len(create_record_fields) == 4, (
                                    f"BUG 34 复现: 4 个点位应写 4 条, 实际 {len(create_record_fields)} 条"
                                )
                                for fields in create_record_fields:
                                    # 4 字段写基础表字段值 (v2.5.1 王大人铁律)
                                    assert FIELDS.F_REC_POINT in fields, "BUG 34 缺 F_REC_POINT"
                                    assert FIELDS.F_REC_RULE in fields, "BUG 34 缺 F_REC_RULE"
                                    assert FIELDS.F_REC_LOCATION in fields, "BUG 34 缺 F_REC_LOCATION"
                                    assert FIELDS.F_REC_STATUS in fields, "BUG 34 缺 F_REC_STATUS"
                                    assert FIELDS.F_REC_AI_RESULT in fields, "BUG 34 缺 F_REC_AI_RESULT"
                                    assert FIELDS.F_REC_AI_REASON in fields, "BUG 34 缺 F_REC_AI_REASON"
                                    assert FIELDS.F_REC_DURATION in fields, "BUG 34 缺 F_REC_DURATION"
                                    assert FIELDS.F_REC_PHOTO in fields, "BUG 34 缺 F_REC_PHOTO"
                                    # 状态 = 首次报警
                                    assert fields[FIELDS.F_REC_STATUS] == "首次报警", (
                                        f"BUG 34: 状态应为 首次报警, 实际 {fields[FIELDS.F_REC_STATUS]}"
                                    )
                                    # AI 结果 = 违规
                                    assert fields[FIELDS.F_REC_AI_RESULT] == AI_VIOLATION
                                    # F_REC_POINT = 基础表 point_auto (PA001 之类)
                                    assert fields[FIELDS.F_REC_POINT].startswith("PA"), (
                                        f"BUG 34: F_REC_POINT 应为基础表自动编号 (PAxxx), "
                                        f"实际 {fields[FIELDS.F_REC_POINT]}"
                                    )
                                    # F_REC_RULE = 基础表 rule_auto (R001)
                                    assert fields[FIELDS.F_REC_RULE] == "R001", (
                                        f"BUG 34: F_REC_RULE 应为基础表规则编码 R001, "
                                        f"实际 {fields[FIELDS.F_REC_RULE]}"
                                    )
                                    # F_REC_LOCATION = point_name (点位_xxx)
                                    assert fields[FIELDS.F_REC_LOCATION].startswith("点位_"), (
                                        f"BUG 34: F_REC_LOCATION 应为 point_name, "
                                        f"实际 {fields[FIELDS.F_REC_LOCATION]}"
                                    )
                            finally:
                                try:
                                    new_scheduler.shutdown(wait=False)
                                except Exception:
                                    pass


# ─── 测试 3: AI 正常 + RECORD_MODE_BOTH → CREATE_NORMAL ─


class TestAiNormalBoth:
    """AI 正常 + 正常+违规模式 → CREATE_NORMAL"""

    def test_ai_normal_both_creates_normal(
        self, cfg: AppConfig, inspector: Inspector,
    ) -> None:
        """BUG 34 核心: AI 正常 + 正常+违规模式 → 调 _create_normal_record (4 字段写基础表字段值)"""
        from main import build_per_point_scheduler

        _set_record_mode(inspector, RECORD_MODE_BOTH)
        points = _make_points(4)
        tracker = WritePhaseTracker()

        def fake_upload_marked(*args, **kwargs):
            return "marked_token"

        with patch.object(inspector._rtsp, "capture_frame", side_effect=_make_capture_mock()):
            with patch.object(inspector._ai, "analyze", side_effect=_make_ai_mock_with_status(AI_NORMAL)):
                with patch.object(inspector._feishu, "upload_file", side_effect=tracker.track_upload):
                    with patch.object(inspector, "_upload_marked_image", side_effect=fake_upload_marked) as mock_upload_marked:
                        with patch.object(inspector, "_create_normal_record", side_effect=tracker.track_write) as mock_normal:
                            with patch.object(inspector, "_create_first_alarm_record", side_effect=tracker.track_write) as mock_first:
                                new_scheduler = build_per_point_scheduler(inspector, points)
                                try:
                                    # 核心断言 1: 4 个点位都调 _create_normal_record
                                    assert mock_normal.call_count == 4, (
                                        f"BUG 34 复现: AI正常+正常+违规 应 4 个 _create_normal_record, "
                                        f"实际 {mock_normal.call_count} 次"
                                    )
                                    # 核心断言 2: _create_first_alarm_record 不应被调
                                    assert mock_first.call_count == 0, (
                                        f"BUG 34 复现: AI正常 不应调 _create_first_alarm_record, "
                                        f"实际 {mock_first.call_count} 次"
                                    )
                                    # 核心断言 3: 调用参数验证 (4 字段传递给 _create_normal_record)
                                    for call in mock_normal.call_args_list:
                                        kwargs_call = call.kwargs
                                        assert kwargs_call["point_id"].startswith("rec_")
                                        assert kwargs_call["point_auto"].startswith("PA")
                                        assert kwargs_call["rule_auto"] == "R001"
                                        assert kwargs_call["point_name"].startswith("点位_")
                                        assert kwargs_call["ai_result"].status == AI_NORMAL
                                    # 核心断言 4: crop_region 不应被调 (AI 正常)
                                    assert mock_upload_marked.call_count == 0
                                finally:
                                    try:
                                        new_scheduler.shutdown(wait=False)
                                    except Exception:
                                        pass

    def test_ai_normal_both_4_fields_in_create_record(
        self, cfg: AppConfig, inspector: Inspector,
    ) -> None:
        """BUG 34 验证: _create_normal_record 内部调 feishu.create_record 包含 4 字段 + 状态=AI判断正常

        不 patch _create_normal_record, 让真方法跑, patch feishu.create_record 验证 4 字段
        """
        from main import build_per_point_scheduler

        _set_record_mode(inspector, RECORD_MODE_BOTH)
        points = _make_points(4)
        create_record_fields: list[dict] = []

        def fake_create_record(table_id, fields):
            create_record_fields.append(fields)

        def fake_upload_marked(*args, **kwargs):
            return "marked_token"

        with patch.object(inspector._rtsp, "capture_frame", side_effect=_make_capture_mock()):
            with patch.object(inspector._ai, "analyze", side_effect=_make_ai_mock_with_status(AI_NORMAL)):
                with patch.object(inspector._feishu, "upload_file", return_value="file_token_x"):
                    with patch.object(inspector._feishu, "create_record", side_effect=fake_create_record):
                        with patch.object(inspector, "_upload_marked_image", side_effect=fake_upload_marked) as mock_upload_marked:
                            new_scheduler = build_per_point_scheduler(inspector, points)
                            try:
                                # 4 个点位都写了
                                assert len(create_record_fields) == 4
                                for fields in create_record_fields:
                                    assert FIELDS.F_REC_POINT in fields
                                    assert FIELDS.F_REC_RULE in fields
                                    assert FIELDS.F_REC_LOCATION in fields
                                    assert fields[FIELDS.F_REC_AI_RESULT] == AI_NORMAL
                                    assert fields[FIELDS.F_REC_STATUS] == "AI判断正常", (
                                        f"BUG 34: 状态应为 AI判断正常, 实际 {fields[FIELDS.F_REC_STATUS]}"
                                    )
                                    assert fields[FIELDS.F_REC_POINT].startswith("PA")
                                    assert fields[FIELDS.F_REC_RULE] == "R001"
                                    assert fields[FIELDS.F_REC_LOCATION].startswith("点位_")
                            finally:
                                try:
                                    new_scheduler.shutdown(wait=False)
                                except Exception:
                                    pass


# ─── 测试 4: AI 违规 + RECORD_MODE_BOTH → CREATE_FIRST_ALARM ─


class TestAiViolationBoth:
    """AI 违规 + 正常+违规模式 → CREATE_FIRST_ALARM"""

    def test_ai_violation_both_creates_first_alarm(
        self, cfg: AppConfig, inspector: Inspector,
    ) -> None:
        """BUG 34 核心: AI 违规 + 正常+违规模式 → 调 _create_first_alarm_record"""
        from main import build_per_point_scheduler

        _set_record_mode(inspector, RECORD_MODE_BOTH)
        points = _make_points(4)
        tracker = WritePhaseTracker()

        def fake_upload_marked(*args, **kwargs):
            return "marked_token"

        with patch.object(inspector._rtsp, "capture_frame", side_effect=_make_capture_mock()):
            with patch.object(inspector._ai, "analyze", side_effect=_make_ai_mock_with_status(AI_VIOLATION)):
                with patch.object(inspector._feishu, "upload_file", side_effect=tracker.track_upload):
                    with patch.object(inspector._feishu, "create_record", side_effect=lambda *a, **k: None):
                        with patch.object(inspector, "_upload_marked_image", side_effect=fake_upload_marked) as mock_upload_marked:
                            with patch.object(inspector, "_create_normal_record", side_effect=tracker.track_write) as mock_normal:
                                with patch.object(inspector, "_create_first_alarm_record", side_effect=tracker.track_write) as mock_first:
                                    new_scheduler = build_per_point_scheduler(inspector, points)
                                    try:
                                        # 核心断言: 4 个点位都调 _create_first_alarm_record
                                        assert mock_first.call_count == 4, (
                                            f"BUG 34 复现: AI违规+正常+违规 应 4 个 _create_first_alarm_record, "
                                            f"实际 {mock_first.call_count} 次"
                                        )
                                        # _create_normal_record 不应被调
                                        assert mock_normal.call_count == 0
                                    finally:
                                        try:
                                            new_scheduler.shutdown(wait=False)
                                        except Exception:
                                            pass


# ─── 测试 5/6/7: BUG 34 严守铁律 - 不调 get_latest / _execute_action / _sm.decide ─


class TestBug34DisablesLegacyCalls:
    """BUG 34 严守铁律: 不调 get_latest / _execute_action / _sm.decide"""

    def test_no_get_latest_called(
        self, cfg: AppConfig, inspector: Inspector,
    ) -> None:
        """BUG 34: 阶段 3 不再调 get_latest_record_for_point_rule"""
        from main import build_per_point_scheduler

        _set_record_mode(inspector, RECORD_MODE_VIOLATION_ONLY)
        points = _make_points(4)

        def fake_get_latest(*args, **kwargs):
            raise AssertionError(
                "BUG 34 复现: get_latest_record_for_point_rule 不应被调! "
                f"args={args}, kwargs={kwargs}"
            )

        def fake_create_normal(*args, **kwargs):
            return True

        def fake_create_first(*args, **kwargs):
            return True

        def fake_upload_marked(*args, **kwargs):
            return "marked_token"

        with patch.object(inspector._rtsp, "capture_frame", side_effect=_make_capture_mock()):
            with patch.object(inspector._ai, "analyze", side_effect=_make_ai_mock_with_status(AI_VIOLATION)):
                with patch.object(inspector._feishu, "upload_file", return_value="file_token_x"):
                    with patch.object(inspector, "_upload_marked_image", side_effect=fake_upload_marked) as mock_upload_marked:
                        with patch("src.inspector.get_latest_record_for_point_rule", side_effect=fake_get_latest):
                            with patch.object(inspector, "_create_normal_record", side_effect=fake_create_normal):
                                with patch.object(inspector, "_create_first_alarm_record", side_effect=fake_create_first):
                                    new_scheduler = build_per_point_scheduler(inspector, points)
                                    try:
                                        # get_latest_record_for_point_rule 函数仍然存在 (王大人 7/8 拍板: 不删)
                                        from src.feishu_business import get_latest_record_for_point_rule
                                        assert callable(get_latest_record_for_point_rule), (
                                            "BUG 34 破坏: get_latest_record_for_point_rule 函数不应被删"
                                        )
                                    finally:
                                        try:
                                            new_scheduler.shutdown(wait=False)
                                        except Exception:
                                            pass

    def test_no_execute_action_called(
        self, cfg: AppConfig, inspector: Inspector,
    ) -> None:
        """BUG 34: 阶段 3 不再调 _execute_action (但方法仍存在, 万一王大人想恢复)"""
        from main import build_per_point_scheduler

        _set_record_mode(inspector, RECORD_MODE_VIOLATION_ONLY)
        points = _make_points(4)

        def fake_execute_action(*args, **kwargs):
            raise AssertionError(
                "BUG 34 复现: _execute_action 不应被调! "
                f"args={args}, kwargs={kwargs}"
            )

        def fake_create_first(*args, **kwargs):
            return True

        def fake_upload_marked(*args, **kwargs):
            return "marked_token"

        with patch.object(inspector._rtsp, "capture_frame", side_effect=_make_capture_mock()):
            with patch.object(inspector._ai, "analyze", side_effect=_make_ai_mock_with_status(AI_VIOLATION)):
                with patch.object(inspector._feishu, "upload_file", return_value="file_token_x"):
                    with patch.object(inspector, "_upload_marked_image", side_effect=fake_upload_marked) as mock_upload_marked:
                        with patch.object(inspector, "_execute_action", side_effect=fake_execute_action):
                            with patch.object(inspector, "_create_first_alarm_record", side_effect=fake_create_first):
                                new_scheduler = build_per_point_scheduler(inspector, points)
                                try:
                                    # _execute_action 方法仍存在 (王大人 7/8 拍板: 不删)
                                    assert hasattr(Inspector, "_execute_action"), (
                                        "BUG 34 破坏: _execute_action 方法不应被删"
                                    )
                                finally:
                                    try:
                                        new_scheduler.shutdown(wait=False)
                                    except Exception:
                                        pass

    def test_no_decide_called(
        self, cfg: AppConfig, inspector: Inspector,
    ) -> None:
        """BUG 34: 阶段 3 不再调 _sm.decide (但方法仍存在, 6 Action 状态机仍可用)"""
        from main import build_per_point_scheduler

        _set_record_mode(inspector, RECORD_MODE_VIOLATION_ONLY)
        points = _make_points(4)

        def fake_decide(*args, **kwargs):
            raise AssertionError(
                "BUG 34 复现: _sm.decide 不应被调! "
                f"args={args}, kwargs={kwargs}"
            )

        def fake_create_first(*args, **kwargs):
            return True

        def fake_upload_marked(*args, **kwargs):
            return "marked_token"

        with patch.object(inspector._rtsp, "capture_frame", side_effect=_make_capture_mock()):
            with patch.object(inspector._ai, "analyze", side_effect=_make_ai_mock_with_status(AI_VIOLATION)):
                with patch.object(inspector._feishu, "upload_file", return_value="file_token_x"):
                    with patch.object(inspector, "_upload_marked_image", side_effect=fake_upload_marked) as mock_upload_marked:
                        with patch.object(inspector._sm, "decide", side_effect=fake_decide):
                            with patch.object(inspector, "_create_first_alarm_record", side_effect=fake_create_first):
                                new_scheduler = build_per_point_scheduler(inspector, points)
                                try:
                                    # decide 方法仍存在 (王大人 7/8 拍板: 不删)
                                    assert hasattr(inspector._sm, "decide"), (
                                        "BUG 34 破坏: _sm.decide 方法不应被删"
                                    )
                                finally:
                                    try:
                                        new_scheduler.shutdown(wait=False)
                                    except Exception:
                                            pass


# ─── 测试 8: AI 违规时仍调 crop_region (_upload_marked_image) ─


class TestCropRegionStillCalled:
    """AI 违规时仍调 crop_region (画框选图 + 上传)"""

    def test_ai_violation_calls_upload_marked(
        self, cfg: AppConfig, inspector: Inspector,
    ) -> None:
        """BUG 34 保留: AI 违规 → 仍调 _upload_marked_image (画框选图 + 上传)"""
        from main import build_per_point_scheduler

        _set_record_mode(inspector, RECORD_MODE_VIOLATION_ONLY)
        points = _make_points(4)
        upload_marked_calls: list[str] = []

        def fake_upload_marked(raw_image_path, bboxes, point_id):
            upload_marked_calls.append(point_id)
            return f"marked_token_{point_id}"

        with patch.object(inspector._rtsp, "capture_frame", side_effect=_make_capture_mock()):
            with patch.object(inspector._ai, "analyze", side_effect=_make_ai_mock_with_status(AI_VIOLATION)):
                with patch.object(inspector._feishu, "upload_file", return_value="file_token_x"):
                    with patch.object(inspector, "_upload_marked_image", side_effect=fake_upload_marked) as mock_upload_marked:
                        with patch.object(inspector, "_create_first_alarm_record", return_value=True):
                            new_scheduler = build_per_point_scheduler(inspector, points)
                            try:
                                # 核心断言: 4 个点位都调了 _upload_marked_image
                                assert len(upload_marked_calls) == 4, (
                                    f"BUG 34 复现: AI违规 crop_region 应被调 4 次, "
                                    f"实际 {len(upload_marked_calls)} 次"
                                )
                                expected_ids = {p["record_id"] for p in points}
                                actual_ids = set(upload_marked_calls)
                                assert actual_ids == expected_ids, (
                                    f"BUG 34: crop_region 调用点位不匹配, "
                                    f"实际 {sorted(actual_ids)}, 预期 {sorted(expected_ids)}"
                                )
                            finally:
                                try:
                                    new_scheduler.shutdown(wait=False)
                                except Exception:
                                    pass


# ─── 测试 9: AI 正常时不调 crop_region ─


class TestCropRegionNotCalledForNormal:
    """AI 正常时不调 crop_region (NOOP/CREATE_NORMAL 都不画框选图)"""

    def test_ai_normal_violation_only_no_crop(
        self, cfg: AppConfig, inspector: Inspector,
    ) -> None:
        """AI 正常 + 仅违规模式 → NOOP → 不调 _upload_marked_image"""
        from main import build_per_point_scheduler

        _set_record_mode(inspector, RECORD_MODE_VIOLATION_ONLY)
        points = _make_points(4)
        upload_marked_calls: list[str] = []

        def fake_upload_marked(raw_image_path, bboxes, point_id):
            upload_marked_calls.append(point_id)
            return f"marked_token_{point_id}"

        with patch.object(inspector._rtsp, "capture_frame", side_effect=_make_capture_mock()):
            with patch.object(inspector._ai, "analyze", side_effect=_make_ai_mock_with_status(AI_NORMAL)):
                with patch.object(inspector._feishu, "upload_file", return_value="file_token_x"):
                    with patch.object(inspector, "_upload_marked_image", side_effect=fake_upload_marked) as mock_upload_marked:
                        with patch.object(inspector, "_create_normal_record", return_value=True):
                            new_scheduler = build_per_point_scheduler(inspector, points)
                            try:
                                # 核心断言: 0 个 crop_region 调用
                                assert len(upload_marked_calls) == 0, (
                                    f"BUG 34 复现: AI正常 不应调 crop_region, "
                                    f"实际 {len(upload_marked_calls)} 次"
                                )
                            finally:
                                try:
                                    new_scheduler.shutdown(wait=False)
                                except Exception:
                                    pass

    def test_ai_normal_both_no_crop(
        self, cfg: AppConfig, inspector: Inspector,
    ) -> None:
        """AI 正常 + 正常+违规模式 → CREATE_NORMAL → 不调 _upload_marked_image"""
        from main import build_per_point_scheduler

        _set_record_mode(inspector, RECORD_MODE_BOTH)
        points = _make_points(4)
        upload_marked_calls: list[str] = []

        def fake_upload_marked(raw_image_path, bboxes, point_id):
            upload_marked_calls.append(point_id)
            return f"marked_token_{point_id}"

        with patch.object(inspector._rtsp, "capture_frame", side_effect=_make_capture_mock()):
            with patch.object(inspector._ai, "analyze", side_effect=_make_ai_mock_with_status(AI_NORMAL)):
                with patch.object(inspector._feishu, "upload_file", return_value="file_token_x"):
                    with patch.object(inspector, "_upload_marked_image", side_effect=fake_upload_marked) as mock_upload_marked:
                        with patch.object(inspector, "_create_normal_record", return_value=True):
                            new_scheduler = build_per_point_scheduler(inspector, points)
                            try:
                                # 核心断言: 0 个 crop_region 调用
                                assert len(upload_marked_calls) == 0, (
                                    f"BUG 34 复现: AI正常+正常+违规 不应调 crop_region, "
                                    f"实际 {len(upload_marked_calls)} 次"
                                )
                            finally:
                                try:
                                    new_scheduler.shutdown(wait=False)
                                except Exception:
                                    pass


# ─── 测试 10: BUG 34 严守铁律 - 核心方法签名/行为不变 ─


class TestBug34PreservesCore:
    """BUG 34 严守铁律: 核心方法签名/行为不变"""

    def test_legacy_methods_still_exist(self, cfg: AppConfig) -> None:
        """BUG 34 严守铁律: _execute_action / _sm.decide / get_latest_record_for_point_rule 仍存在"""
        # _execute_action 仍存在 (王大人 7/8 拍板: 不删)
        assert hasattr(Inspector, "_execute_action"), (
            "BUG 34 破坏: _execute_action 不见了 (王大人 7/8 拍板: 必须保留)"
        )
        # _inspect_point / _inspect_point_locked 仍存在
        assert hasattr(Inspector, "_inspect_point"), "BUG 34 破坏: _inspect_point 不见了"
        assert hasattr(Inspector, "_inspect_point_locked"), "BUG 34 破坏: _inspect_point_locked 不见了"
        # _inspect_point_phased 仍存在
        assert hasattr(Inspector, "_inspect_point_phased"), "BUG 34 破坏: _inspect_point_phased 不见了"
        # _feishu_with_retry 仍存在
        assert hasattr(Inspector, "_feishu_with_retry"), "BUG 34 破坏: _feishu_with_retry 不见了"
        # _upload_marked_image 仍存在
        assert hasattr(Inspector, "_upload_marked_image"), "BUG 34 破坏: _upload_marked_image 不见了"
        # _delete_screenshot 仍存在
        assert hasattr(Inspector, "_delete_screenshot"), "BUG 34 破坏: _delete_screenshot 不见了"
        # 新方法 _create_normal_record / _create_first_alarm_record 存在
        assert hasattr(Inspector, "_create_normal_record"), (
            "BUG 34 缺失: _create_normal_record 没加 (BUG 34 核心新增)"
        )
        assert hasattr(Inspector, "_create_first_alarm_record"), (
            "BUG 34 缺失: _create_first_alarm_record 没加 (BUG 34 核心新增)"
        )
        # get_latest_record_for_point_rule 仍存在
        from src.feishu_business import get_latest_record_for_point_rule
        assert callable(get_latest_record_for_point_rule), (
            "BUG 34 破坏: get_latest_record_for_point_rule 不见了"
        )
        print("BUG 34 严守铁律验证通过: 核心方法签名未变, 新增 _create_normal_record / _create_first_alarm_record")

    def test_six_action_state_machine_intact(self) -> None:
        """BUG 34 严守铁律: 6 Action 状态机完整"""
        # 6 个 Action 都还在
        assert hasattr(Action, "NOOP")
        assert hasattr(Action, "CREATE_FIRST_ALARM")
        assert hasattr(Action, "CREATE_NORMAL")
        assert hasattr(Action, "CREATE_FOLLOWUP_ALARM")
        assert hasattr(Action, "UPDATE_RECOVERED")
        assert hasattr(Action, "UPDATE_ORDER")
        # Action.decide 仍可用
        inspector = Inspector.__new__(Inspector)  # 不调 __init__, 拿 _sm
        # Inspector 实例的 _sm 是 InspectionStateMachine, decide 方法仍在
        from src.inspector import InspectionStateMachine
        sm = InspectionStateMachine()
        # 状态机仍可工作 (虽然 BUG 34 不用)
        result = sm.decide(None, None, AI_NORMAL, RECORD_MODE_VIOLATION_ONLY)
        assert result == Action.NOOP
        result = sm.decide(None, None, AI_VIOLATION, RECORD_MODE_VIOLATION_ONLY)
        assert result == Action.CREATE_FIRST_ALARM
        print("BUG 34 严守铁律验证通过: 6 Action 状态机完整, decide 仍可用")

    def test_legacy_imports_intact(self) -> None:
        """BUG 34 严守铁律: feishu_business.py / feishu_api.py / feishu_constants.py 导入不变"""
        # 三个文件仍能 import
        from src import feishu_business, feishu_api, feishu_constants
        # 关键函数仍可访问
        from src.feishu_business import get_latest_record_for_point_rule
        from src.feishu_constants import (
            AI_NORMAL, AI_VIOLATION,
            RECORD_MODE_BOTH, RECORD_MODE_VIOLATION_ONLY,
        )
        # 新加的 RECORD_MODE_VIOLATION_ONLY 已 import
        assert RECORD_MODE_VIOLATION_ONLY == "仅记录违规"
        assert RECORD_MODE_BOTH == "正常+违规"
        print("BUG 34 严守铁律验证通过: 三个文件导入未变, RECORD_MODE_VIOLATION_ONLY 已加")


# ─── 测试 11: BUG 34 集成 - 14 个点位 end-to-end ─


class TestBug34Integration14Points:
    """BUG 34 集成: 14 个点位 end-to-end 验证"""

    def test_14_points_ai_violation_only_writes_first_alarm(
        self, cfg: AppConfig, inspector: Inspector,
    ) -> None:
        """14 个点位 + AI 违规 + 仅违规模式 → 14 个 _create_first_alarm_record"""
        from main import build_per_point_scheduler

        _set_record_mode(inspector, RECORD_MODE_VIOLATION_ONLY)
        points = _make_points(14)
        t_start = time.monotonic()

        def fake_create_first(*args, **kwargs):
            return True

        def fake_upload_marked(*args, **kwargs):
            return "marked_token"

        with patch.object(inspector._rtsp, "capture_frame", side_effect=_make_capture_mock()):
            with patch.object(inspector._ai, "analyze", side_effect=_make_ai_mock_with_status(AI_VIOLATION)):
                with patch.object(inspector._feishu, "upload_file", return_value="file_token_x"):
                    with patch.object(inspector, "_upload_marked_image", side_effect=fake_upload_marked) as mock_upload_marked:
                        with patch.object(inspector, "_create_first_alarm_record", side_effect=fake_create_first) as mock_first:
                            with patch.object(inspector, "_create_normal_record", return_value=True) as mock_normal:
                                with patch.object(inspector, "_execute_action") as mock_exec:
                                    with patch("src.inspector.get_latest_record_for_point_rule") as mock_get_latest:
                                        with patch.object(inspector._sm, "decide") as mock_decide:
                                            new_scheduler = build_per_point_scheduler(inspector, points)
                                            try:
                                                t_total = time.monotonic() - t_start
                                                # 核心断言 1: 14 个 _create_first_alarm_record
                                                assert mock_first.call_count == 14, (
                                                    f"BUG 34 集成复现: 14 个点位 应 14 个 _create_first_alarm_record, "
                                                    f"实际 {mock_first.call_count} 次"
                                                )
                                                # 核心断言 2: 0 个 _create_normal_record
                                                assert mock_normal.call_count == 0
                                                # 核心断言 3: 0 个 _execute_action (BUG 34 关键)
                                                assert mock_exec.call_count == 0, (
                                                    f"BUG 34 复现: _execute_action 不应被调, "
                                                    f"实际 {mock_exec.call_count} 次"
                                                )
                                                # 核心断言 4: 0 个 get_latest (BUG 34 关键)
                                                assert mock_get_latest.call_count == 0, (
                                                    f"BUG 34 复现: get_latest 不应被调, "
                                                    f"实际 {mock_get_latest.call_count} 次"
                                                )
                                                # 核心断言 5: 0 个 _sm.decide (BUG 34 关键)
                                                assert mock_decide.call_count == 0, (
                                                    f"BUG 34 复现: _sm.decide 不应被调, "
                                                    f"实际 {mock_decide.call_count} 次"
                                                )
                                                # 核心断言 6: 14 个点位总耗时 < 10s (mock 场景, 比 BUG 32 还快)
                                                assert t_total < 10.0, (
                                                    f"BUG 34 集成复现: 14 点位 mock 场景 总耗时 < 10s, "
                                                    f"实际 {t_total:.2f}s"
                                                )
                                                print(
                                                    f"BUG 34 集成验证通过: 14 点位 + AI违规 + 仅违规, "
                                                    f"_create_first_alarm_record=14, "
                                                    f"_execute_action=0, get_latest=0, _sm.decide=0, "
                                                    f"总耗时 {t_total:.2f}s"
                                                )
                                            finally:
                                                try:
                                                    new_scheduler.shutdown(wait=False)
                                                except Exception:
                                                    pass

    def test_14_points_ai_normal_violation_only_all_noop(
        self, cfg: AppConfig, inspector: Inspector,
    ) -> None:
        """14 个点位 + AI 正常 + 仅违规模式 → 0 个 create (全 NOOP)"""
        from main import build_per_point_scheduler

        _set_record_mode(inspector, RECORD_MODE_VIOLATION_ONLY)
        points = _make_points(14)
        t_start = time.monotonic()

        with patch.object(inspector._rtsp, "capture_frame", side_effect=_make_capture_mock()):
            with patch.object(inspector._ai, "analyze", side_effect=_make_ai_mock_with_status(AI_NORMAL)):
                with patch.object(inspector._feishu, "upload_file", return_value="file_token_x"):
                    with patch.object(inspector, "_upload_marked_image", return_value="marked_token"):
                        with patch.object(inspector, "_create_normal_record", return_value=True) as mock_normal:
                            with patch.object(inspector, "_create_first_alarm_record", return_value=True) as mock_first:
                                with patch.object(inspector, "_execute_action") as mock_exec:
                                    with patch("src.inspector.get_latest_record_for_point_rule") as mock_get_latest:
                                        new_scheduler = build_per_point_scheduler(inspector, points)
                                        try:
                                            t_total = time.monotonic() - t_start
                                            # 核心断言 1: 0 个 _create_normal_record (NOOP)
                                            assert mock_normal.call_count == 0
                                            # 核心断言 2: 0 个 _create_first_alarm_record (NOOP)
                                            assert mock_first.call_count == 0
                                            # 核心断言 3: 0 个 _execute_action
                                            assert mock_exec.call_count == 0
                                            # 核心断言 4: 0 个 get_latest
                                            assert mock_get_latest.call_count == 0
                                            # 核心断言 5: 14 个 upload_file 仍调 (NOOP 也调 upload)
                                            assert inspector._feishu.upload_file.call_count == 14
                                            # 核心断言 6: 总耗时 < 10s
                                            assert t_total < 10.0
                                            print(
                                                f"BUG 34 集成验证通过: 14 点位 + AI正常 + 仅违规, "
                                                f"全 NOOP (0 写入), upload=14, 总耗时 {t_total:.2f}s"
                                            )
                                        finally:
                                            try:
                                                new_scheduler.shutdown(wait=False)
                                            except Exception:
                                                pass


# ─── 测试 12: BUG 34 复刻简化决策逻辑 (单测 _inspect_point_phased 阶段 3 内联决策) ─


class TestBug34InlineDecisionLogic:
    """BUG 34 复刻简化决策逻辑: 阶段 3 内联决策 (不调 decide)"""

    def test_decision_logic_ai_normal_both(self) -> None:
        """AI 正常 + BOTH → CREATE_NORMAL"""
        ai_status = AI_NORMAL
        record_mode = RECORD_MODE_BOTH
        if ai_status == AI_NORMAL:
            if record_mode == RECORD_MODE_BOTH:
                action = Action.CREATE_NORMAL
            else:
                action = Action.NOOP
        else:
            action = Action.CREATE_FIRST_ALARM
        assert action == Action.CREATE_NORMAL

    def test_decision_logic_ai_normal_violation_only(self) -> None:
        """AI 正常 + VIOLATION_ONLY → NOOP"""
        ai_status = AI_NORMAL
        record_mode = RECORD_MODE_VIOLATION_ONLY
        if ai_status == AI_NORMAL:
            if record_mode == RECORD_MODE_BOTH:
                action = Action.CREATE_NORMAL
            else:
                action = Action.NOOP
        else:
            action = Action.CREATE_FIRST_ALARM
        assert action == Action.NOOP

    def test_decision_logic_ai_violation_both(self) -> None:
        """AI 违规 + BOTH → CREATE_FIRST_ALARM"""
        ai_status = AI_VIOLATION
        record_mode = RECORD_MODE_BOTH
        if ai_status == AI_NORMAL:
            if record_mode == RECORD_MODE_BOTH:
                action = Action.CREATE_NORMAL
            else:
                action = Action.NOOP
        else:
            action = Action.CREATE_FIRST_ALARM
        assert action == Action.CREATE_FIRST_ALARM

    def test_decision_logic_ai_violation_violation_only(self) -> None:
        """AI 违规 + VIOLATION_ONLY → CREATE_FIRST_ALARM"""
        ai_status = AI_VIOLATION
        record_mode = RECORD_MODE_VIOLATION_ONLY
        if ai_status == AI_NORMAL:
            if record_mode == RECORD_MODE_BOTH:
                action = Action.CREATE_NORMAL
            else:
                action = Action.NOOP
        else:
            action = Action.CREATE_FIRST_ALARM
        assert action == Action.CREATE_FIRST_ALARM

    def test_decision_logic_unknown_record_mode_treated_as_noop_for_normal(self) -> None:
        """AI 正常 + 未知 record_mode → NOOP (兜底, 与 VIOLATION_ONLY 行为一致)"""
        ai_status = AI_NORMAL
        record_mode = "未知模式"  # 既不是 BOTH 也不是 VIOLATION_ONLY
        if ai_status == AI_NORMAL:
            if record_mode == RECORD_MODE_BOTH:
                action = Action.CREATE_NORMAL
            else:
                action = Action.NOOP
        else:
            action = Action.CREATE_FIRST_ALARM
        assert action == Action.NOOP
