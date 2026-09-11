"""结构化日志单测（v2.1 任务 2）

WHY: 王大人运维需求：一眼看出每个点位 3 步状态（截图 / AI / 写入）的
     成败、耗时、错误原因。StepLog / PointInspectionLog / format_step_log
     是整个结构化日志的"地基"，必须独立单测。

覆盖：
- StepLog 字段填充
- PointInspectionLog 汇总行格式
- 跳过的点位日志
- 失败步骤进汇总
- 周期汇总含全部步骤统计
"""
from __future__ import annotations

import logging
from io import StringIO
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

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
from src.inspector import (
    Action,
    InspectionReport,
    Inspector,
    PointResult,
    _format_cycle_summary,
)
from src.rtsp_capture import CaptureResult, RTSPCapture
from src.utils import (
    PointInspectionLog,
    StepLog,
    format_step_log,
)


@pytest.fixture
def real_image_file(tmp_path):
    """Create a real test image file so _read_image_bytes works."""
    p = tmp_path / "test_image.jpg"
    p.write_bytes(b"\x89PNG\r\n\x1a\nfake_jpeg_data")
    return str(p)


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


# ─── 任务 2.1：StepLog dataclass 基础测试 ──────────────────


def test_step_log_format() -> None:
    """StepLog 字段填充正确"""
    s = StepLog(step=1, name="截图", success=True, duration_ms=15, detail="file=a.jpg size=45KB")
    assert s.step == 1
    assert s.name == "截图"
    assert s.success is True
    assert s.duration_ms == 15
    assert s.detail == "file=a.jpg size=45KB"
    assert s.extra == {}  # default factory


def test_step_log_with_extra() -> None:
    """StepLog 接受 extra dict"""
    s = StepLog(
        step=2, name="AI 分析", success=False, duration_ms=300,
        detail="err=超时", extra={"retry_count": 3},
    )
    assert s.extra == {"retry_count": 3}


def test_format_step_log_with_steps() -> None:
    """format_step_log 输出 3 步 + 汇总行"""
    log = PointInspectionLog(point_id="P-001", point_name="地下车库入口")
    log.add_step(StepLog(1, "截图", True, 15, "file=a.jpg size=45KB"))
    log.add_step(StepLog(2, "AI 分析", True, 1234, "status=违规 reason=地面有垃圾"))
    log.add_step(StepLog(3, "写入", True, 89, "action=CREATE_FIRST_ALARM"))
    log.final_action = "create_first"
    log.final_status = "违规"
    out = format_step_log(log)
    # 验证 4 行：3 步 + 1 汇总
    lines = out.split("\n")
    assert len(lines) == 4
    # 验证 step=1/3 行
    assert "[step=1/3] 截图成功:" in lines[0]
    assert "point=P-001" in lines[0]
    assert "file=a.jpg size=45KB" in lines[0]
    assert "dur=15ms" in lines[0]
    # 验证 step=2/3 行
    assert "[step=2/3] AI 分析成功:" in lines[1]
    assert "status=违规" in lines[1]
    # 验证 step=3/3 行
    assert "[step=3/3] 写入成功:" in lines[2]
    assert "action=CREATE_FIRST_ALARM" in lines[2]
    # 验证 point-summary 行
    assert "[point-summary]" in lines[3]
    assert "P-001" in lines[3]


# ─── 任务 2.2：PointInspectionLog 汇总行 ──────────────────


def test_point_log_summary_line() -> None:
    """summary_line() 输出运维可读的汇总行"""
    log = PointInspectionLog(point_id="P-001", point_name="地下车库入口")
    log.add_step(StepLog(1, "截图", True, 15, "file=a.jpg size=45KB"))
    log.add_step(StepLog(2, "AI 分析", True, 1234, "status=违规 reason=地面有垃圾"))
    log.add_step(StepLog(3, "写入", True, 89, "action=CREATE_FIRST_ALARM"))
    log.final_action = "create_first"
    summary = log.summary_line()
    # 验证关键字段
    assert "[point-summary]" in summary
    assert "P-001" in summary
    assert "地下车库入口" in summary
    assert "截图=✓" in summary
    assert "AI=✓" in summary
    assert "写入=✓" in summary
    assert "CREATE_FIRST_ALARM" in summary
    assert "总=" in summary


def test_point_log_summary_line_with_only_step1() -> None:
    """只有 1 步成功（截图 OK，AI/写入跳过）的汇总行"""
    log = PointInspectionLog(point_id="P-002", point_name="公共走道")
    log.add_step(StepLog(1, "截图", True, 12, "file=b.jpg size=10KB"))
    summary = log.summary_line()
    assert "P-002" in summary
    assert "截图=✓" in summary
    # AI 和 写入 应显示"跳过"
    assert "AI=⏭ 跳过" in summary
    assert "写入=⏭ 跳过" in summary


# ─── 任务 2.3：跳过的点位日志 ──────────────────


def test_skipped_point_log() -> None:
    """skipped=True 的点位只输出汇总行（无 step）"""
    log = PointInspectionLog(point_id="P-003", point_name="非工作时间点位")
    log.skipped = True
    log.skip_reason = "非工作时间"
    out = format_step_log(log)
    lines = out.split("\n")
    # 只有 1 行汇总
    assert len(lines) == 1
    assert "P-003" in lines[0]
    assert "跳过" in lines[0]
    assert "非工作时间" in lines[0]
    # summary_line 直接返回 "跳过" 格式
    summary = log.summary_line()
    assert "跳过" in summary
    assert "非工作时间" in summary


# ─── 任务 2.4：失败步骤进汇总 ──────────────────


def test_failed_step_appears_in_summary() -> None:
    """失败步骤的详情出现在汇总行里"""
    log = PointInspectionLog(point_id="P-004", point_name="摄像头离线")
    log.add_step(StepLog(1, "截图", False, 10234, "err=RTSP 连接失败 (rc=-1)"))
    log.add_step(StepLog(2, "AI 分析", False, 0, "err=跳过（截图失败）"))
    log.add_step(StepLog(3, "写入", False, 0, "err=跳过（截图失败）"))
    summary = log.summary_line()
    # 失败步显示 ✗ + 详情
    assert "截图=✗" in summary
    assert "RTSP 连接失败" in summary
    # AI 步是"失败"也算 AI 步
    # （注意：当 detail 是 "err=跳过（截图失败）"时，✗ + err= 形式都显示）


def test_format_step_log_failure() -> None:
    """format_step_log 失败步骤也正确输出"""
    log = PointInspectionLog(point_id="P-005", point_name="err_test")
    log.add_step(StepLog(1, "截图", False, 50, "err=超时"))
    out = format_step_log(log)
    lines = out.split("\n")
    assert "[step=1/3] 截图失败:" in lines[0]
    assert "err=超时" in lines[0]


# ─── 任务 2.5：周期汇总含全部步骤统计 ──────────────────


def test_cycle_summary_includes_all_steps() -> None:
    """_format_cycle_summary 包含所有步骤统计"""
    report = InspectionReport(
        total_points=10, normal_skipped=1, first_alarm=1,
        multi_alarm=0, normal_recovered=0, noop=7, failed=1,
        duration_sec=12.3,
        screenshot_success=8, screenshot_total=9,
        ai_success=7, ai_total=8,
        write_success=6, write_total=7,
    )
    out = _format_cycle_summary(report)
    # 验证关键段
    assert "[cycle-summary]" in out
    assert "total=10" in out
    assert "success=8" in out  # 10 - 1 - 1
    assert "failed=1" in out
    assert "skipped=1" in out
    assert "dur=12.3s" in out
    # 状态机 4 个分类
    assert "首次报警=1" in out
    assert "多次报警=0" in out
    assert "恢复正常=0" in out
    assert "NOOP=7" in out
    # 3 步统计
    assert "截图: 成功 8/9" in out
    assert "AI 分析: 成功 7/8" in out
    assert "写入飞书: 成功 6/7" in out


def test_cycle_summary_includes_hot_reload() -> None:
    """_format_cycle_summary 包含热重载事件"""
    report = InspectionReport(total_points=5, duration_sec=2.0)
    report.hot_reload_events = ["点位表 revision 变化 (17 -> 18)，下次周期重载点位"]
    out = _format_cycle_summary(report)
    assert "热重载:" in out
    assert "点位表 revision 变化" in out


def test_cycle_summary_no_hot_reload() -> None:
    """无热重载时周期汇总不应出现 "热重载:" 行"""
    report = InspectionReport(total_points=5, duration_sec=2.0)
    out = _format_cycle_summary(report)
    assert "热重载:" not in out


# ─── 任务 2.6（额外）：end-to-end 集成测试 ──────────────────


def test_inspector_emits_step_logs_on_success(
    cfg: AppConfig, caplog: pytest.LogCaptureFixture, real_image_file: str,
) -> None:
    """end-to-end：成功点位打出 step 1/2/3 日志 + 汇总行"""
    mock_deps = {
        "feishu": MagicMock(),
        "ai": MagicMock(),
        "rtsp": MagicMock(),
    }
    from src.ai_provider import AIResult
    from src.feishu_constants import AI_VIOLATION, REC_STATUS_FIRST

    mock_deps["rtsp"].capture_frame.return_value = CaptureResult(
        success=True, file_path=real_image_file, error=None, duration_ms=15,
    )
    mock_deps["feishu"].upload_file.return_value = "box_xxx"
    mock_deps["ai"].analyze.return_value = AIResult(
        status=AI_VIOLATION, reason="发现垃圾", raw="...",
    )
    inspector = Inspector(cfg, mock_deps["feishu"], mock_deps["ai"], mock_deps["rtsp"])
    inspector._enable_hot_reload = False  # 跳过 revision 检查

    point = {
        "record_id": "P-100",
        "fields": {
            "摄像头名称": "测试点位",
            "开始时间": "00:00",
            "工作时长": "24",
            "录制类型": "截图",
            "状态": "有效",
            "巡检规则": [{"number": "20260624003", "sequence": "1"}],
            "标准地块": "测试地块",
            "子地块": "",
        },
    }
    rules = {
        "20260624003": {
            "record_id": "20260624003",
            "fields": {"Prompts": "测试 prompt"},
        },
    }

    with patch("src.inspector.get_latest_record_for_point_rule", return_value=None):
        with caplog.at_level(logging.INFO, logger="ai_inspection.inspector"):
            result = inspector._inspect_point_locked(
                point=point,
                point_id=point["record_id"],
                point_name=point["fields"]["摄像头名称"],
                fields=point["fields"],
                rules=rules,
            )

    assert result.action == Action.CREATE_FIRST_ALARM
    # 验证日志含 step=1/3, 2/3, 3/3
    log_text = "\n".join(rec.message for rec in caplog.records)
    assert "[step=1/3] 截图中" in log_text or "[step=1/3]" in log_text
    assert "[step=2/3] AI 分析中" in log_text or "[step=2/3]" in log_text
    assert "[step=3/3] 写入中" in log_text or "[step=3/3]" in log_text
    assert "[point-summary]" in log_text
    assert "P-100" in log_text


def test_inspector_point_log_attached_to_result(
    cfg: AppConfig, real_image_file: str,
) -> None:
    """PointResult 携带 PointInspectionLog（供 run_cycle 累加）"""
    mock_deps = {
        "feishu": MagicMock(),
        "ai": MagicMock(),
        "rtsp": MagicMock(),
    }
    from src.ai_provider import AIResult
    from src.feishu_constants import AI_VIOLATION

    mock_deps["rtsp"].capture_frame.return_value = CaptureResult(
        success=True, file_path=real_image_file, error=None, duration_ms=15,
    )
    mock_deps["feishu"].upload_file.return_value = "box_xxx"
    mock_deps["ai"].analyze.return_value = AIResult(
        status=AI_VIOLATION, reason="x", raw="...",
    )
    inspector = Inspector(cfg, mock_deps["feishu"], mock_deps["ai"], mock_deps["rtsp"])
    inspector._enable_hot_reload = False
    point = {
        "record_id": "P-200",
        "fields": {
            "摄像头名称": "P2",
            "开始时间": "00:00",
            "工作时长": "24",
            "录制类型": "截图",
            "状态": "有效",
            "巡检规则": [{"number": "20260624003", "sequence": "1"}],
            "标准地块": "测试地块",
            "子地块": "",
        },
    }
    rules = {"20260624003": {"record_id": "20260624003", "fields": {"Prompts": "p"}}}
    with patch("src.inspector.get_latest_record_for_point_rule", return_value=None):
        result = inspector._inspect_point_locked(
            point=point, point_id="P-200", point_name="P2",
            fields=point["fields"], rules=rules,
        )
    # 验证 PointResult 携带 PointInspectionLog
    assert result.point_log is not None
    assert len(result.point_log.steps) == 3
    assert result.point_log.steps[0].step == 1
    assert result.point_log.steps[0].name == "截图"
    assert result.point_log.steps[1].step == 2
    assert result.point_log.steps[1].name == "AI 分析"
    assert result.point_log.steps[2].step == 3
    assert result.point_log.steps[2].name == "写入"


def test_inspector_accumulate_step_stats(
    cfg: AppConfig, real_image_file: str,
) -> None:
    """_accumulate 把 PointInspectionLog 步骤进 InspectionReport"""
    mock_deps = {
        "feishu": MagicMock(),
        "ai": MagicMock(),
        "rtsp": MagicMock(),
    }
    from src.ai_provider import AIResult
    from src.feishu_constants import AI_VIOLATION

    mock_deps["rtsp"].capture_frame.return_value = CaptureResult(
        success=True, file_path=real_image_file, error=None, duration_ms=15,
    )
    mock_deps["feishu"].upload_file.return_value = "box_xxx"
    mock_deps["ai"].analyze.return_value = AIResult(
        status=AI_VIOLATION, reason="x", raw="...",
    )
    inspector = Inspector(cfg, mock_deps["feishu"], mock_deps["ai"], mock_deps["rtsp"])
    point = {
        "record_id": "P-300",
        "fields": {
            "摄像头名称": "P3",
            "开始时间": "00:00",
            "工作时长": "24",
            "录制类型": "截图",
            "状态": "有效",
            "巡检规则": [{"number": "20260624003", "sequence": "1"}],
            "标准地块": "测试地块",
            "子地块": "",
        },
    }
    rules = {"20260624003": {"record_id": "20260624003", "fields": {"Prompts": "p"}}}
    with patch("src.inspector.get_latest_record_for_point_rule", return_value=None):
        result = inspector._inspect_point_locked(
            point=point, point_id="P-300", point_name="P3",
            fields=point["fields"], rules=rules,
        )
    # 累加进 report
    report = InspectionReport()
    inspector._accumulate(report, result)
    assert report.screenshot_success == 1
    assert report.screenshot_total == 1
    assert report.ai_success == 1
    assert report.ai_total == 1
    assert report.write_success == 1
    assert report.write_total == 1
