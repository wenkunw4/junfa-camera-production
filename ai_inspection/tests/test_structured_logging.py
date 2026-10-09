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

import pytest

from src.inspector import InspectionReport, _format_cycle_summary
from src.utils import (
    PointInspectionLog,
    StepLog,
    format_step_log,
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
