"""点位状态表示取图结果：无效也巡检，成功恢复，状态写入失败可重试。"""
from copy import deepcopy
from unittest.mock import MagicMock, patch

import pytest
from apscheduler.schedulers.blocking import BlockingScheduler
from PIL import Image

import main
from src.ai_provider.base import AIResult
from src.feishu_business import get_active_points_for_site, mark_point_active
from src.feishu_constants import FIELDS
from src.inspector import Inspector
from src.rtsp_capture import RTSPCapture
from src.utils import FeishuError
from tests.conftest import make_config, make_point, make_rule


@pytest.fixture
def site(tmp_path):
    cfg = make_config(output_dir=str(tmp_path / "screenshots"))
    record = make_point(status="无效")
    api = MagicMock()
    api._cfg = cfg.feishu
    api.get_record.side_effect = lambda *args: deepcopy(record)
    api.list_records.side_effect = lambda *args, **kwargs: [deepcopy(record)]
    api.update_record.side_effect = lambda table, rid, fields: record["fields"].update(fields)
    api.upload_file.return_value = "image-token"
    api.create_record.return_value = "inspection-record"
    cap = RTSPCapture(cfg.screenshot, api)
    ai = MagicMock()
    ai.analyze.return_value = AIResult(status="违规", reason="test", raw="{}")
    inspector = Inspector(cfg, api, ai, cap)
    inspector._enable_hot_reload = False
    return cfg, record, api, cap, ai, inspector


def capture(cap, status="无效", regions=None):
    return cap.capture_frame(
        "rec_point_1", "rtsp://test", detect_regions=regions, point_status=status,
    )


def ffmpeg_success(cmd, **kwargs):
    # 经过真实图片校验，保留 subprocess 这个外部边界的 mock。
    Image.new("RGB", (640, 480)).save(cmd[-1], format="JPEG")
    return MagicMock(returncode=0, stderr=b"")


@pytest.mark.parametrize("regions", [None, [(0, 0, 640, 480)]])
def test_initially_inactive_recovers_from_valid_image(site, regions):
    _, record, api, cap, _, _ = site
    record["fields"][FIELDS.F_POINTS_ERR_LOG] = "上次断流"
    with patch("src.rtsp_capture.subprocess.run", side_effect=ffmpeg_success):
        result = capture(cap, regions=regions)
    assert result.success
    assert record["fields"][FIELDS.F_POINTS_STATUS] == "有效"
    assert record["fields"][FIELDS.F_POINTS_ERR_LOG] == "上次断流"
    assert record["fields"][FIELDS.F_POINTS_LAST_CHECK] > 0
    api.update_record.assert_called_once()


def test_recovery_on_same_image_continues_ai_inspection(site):
    cfg, record, api, _, ai, inspector = site
    points = get_active_points_for_site(api, *cfg.plot_key())
    with patch("src.rtsp_capture.subprocess.run", side_effect=ffmpeg_success):
        assert inspector._inspect_point_phased(points, {"20260624003": make_rule()}) == 1
    assert record["fields"][FIELDS.F_POINTS_STATUS] == "有效"
    # AI 判断违规不妨碍点位恢复有效，截图不需要重新获取。
    ai.analyze.assert_called_once()
    api.create_record.assert_called_once()
    assert api.create_record.call_args.args[1][FIELDS.F_REC_AI_RESULT] == "违规"


def test_once_path_also_passes_inactive_status_and_recovers(site):
    """--once（run_cycle）与常驻调度走同一条流水线"""
    cfg, record, api, _, ai, inspector = site
    inspector._points_cache = get_active_points_for_site(api, *cfg.plot_key())
    inspector._rules_cache = {"20260624003": make_rule()}
    with patch("src.rtsp_capture.subprocess.run", side_effect=ffmpeg_success):
        report = inspector.run_cycle()
    assert report.failed == 0 and report.first_alarm == 1
    assert record["fields"][FIELDS.F_POINTS_STATUS] == "有效"
    ai.analyze.assert_called_once()


def test_persistent_offline_keeps_inspecting_without_repeated_writes_or_ai(site):
    cfg, record, api, cap, ai, inspector = site
    with patch.object(cap, "_run_ffmpeg", return_value=(False, "RTSP 连接失败")) as ffmpeg:
        for _ in range(6):
            points = get_active_points_for_site(api, *cfg.plot_key())
            assert len(points) == 1
            assert inspector._inspect_point_phased(points, {"20260624003": make_rule()}) == 0
    assert ffmpeg.call_count == 6
    assert record["fields"][FIELDS.F_POINTS_STATUS] == "无效"
    api.update_record.assert_not_called()
    api.upload_file.assert_not_called()
    api.create_record.assert_not_called()
    ai.analyze.assert_not_called()


def test_failure_then_recovery_before_point_cache_refresh(site):
    _, record, api, cap, _, _ = site
    record["fields"][FIELDS.F_POINTS_STATUS] = "有效"
    with patch.object(cap, "_run_ffmpeg", return_value=(False, "RTSP 连接失败")):
        capture(cap, status="有效")
        capture(cap, status="有效")
        api.update_record.assert_not_called()
        for _ in range(7):
            capture(cap, status="有效")
    assert record["fields"][FIELDS.F_POINTS_STATUS] == "无效"
    api.update_record.assert_called_once()
    with patch("src.rtsp_capture.subprocess.run", side_effect=ffmpeg_success):
        # 本地点位缓存还为有效，也必须处理本进程刚标记的无效状态。
        assert capture(cap, status="有效").success
    assert record["fields"][FIELDS.F_POINTS_STATUS] == "有效"
    assert cap.get_failure_count(record["record_id"]) == 0
    assert api.update_record.call_count == 2


@pytest.mark.parametrize("failed_operation", ["get_record", "update_record"])
def test_recovery_write_failure_retries_and_stale_cache_does_not_repeat_write(site, failed_operation):
    _, record, api, cap, _, _ = site
    with patch("src.rtsp_capture.subprocess.run", side_effect=ffmpeg_success):
        with patch.object(api, failed_operation, side_effect=FeishuError("temporary failure")):
            assert capture(cap).success  # 写状态失败不影响当前截图供 AI 使用
        assert record["fields"][FIELDS.F_POINTS_STATUS] == "无效"
        # 恢复待办保留，不依赖下一轮传入状态仍是无效。
        assert capture(cap, status="有效").success
        assert record["fields"][FIELDS.F_POINTS_STATUS] == "有效"
        api.update_record.reset_mock()
        # 缓存尚未热刷新：远端已有效时不能重复写。
        assert capture(cap).success
        api.update_record.assert_not_called()


def test_healthy_capture_does_not_query_or_write_status(site):
    _, record, api, cap, _, _ = site
    record["fields"][FIELDS.F_POINTS_STATUS] = "有效"
    with patch("src.rtsp_capture.subprocess.run", side_effect=ffmpeg_success):
        assert capture(cap, status="有效").success
    api.get_record.assert_not_called()
    api.update_record.assert_not_called()


@pytest.mark.parametrize("regions", [None, [(0, 0, 640, 480)]])
def test_corrupt_image_never_recovers_point(site, regions):
    _, record, api, cap, _, _ = site
    def corrupt(cmd, **kwargs):
        from pathlib import Path
        Path(cmd[-1]).write_bytes(b"\xff\xd8" + b"x" * 4096)
        return MagicMock(returncode=0, stderr=b"")
    with patch("src.rtsp_capture.subprocess.run", side_effect=corrupt):
        result = capture(cap, regions=regions)
    assert not result.success
    assert "无法解码" in result.error
    assert record["fields"][FIELDS.F_POINTS_STATUS] == "无效"
    api.update_record.assert_not_called()


def test_local_fault_does_not_change_point_status(site):
    _, _, api, cap, _, _ = site
    with patch("src.rtsp_capture.subprocess.run", side_effect=FileNotFoundError("ffmpeg")):
        for _ in range(4):
            assert not capture(cap).success
    assert cap.get_failure_count("rec_point_1") == 0
    api.update_record.assert_not_called()


def test_recovery_after_restart_uses_remote_status(site):
    cfg, record, api, _, _, _ = site
    restarted = RTSPCapture(cfg.screenshot, api)
    point = get_active_points_for_site(api, *cfg.plot_key())[0]
    with patch("src.rtsp_capture.subprocess.run", side_effect=ffmpeg_success):
        assert capture(restarted, status=point["fields"][FIELDS.F_POINTS_STATUS]).success
    assert record["fields"][FIELDS.F_POINTS_STATUS] == "有效"


def test_mark_active_is_idempotent(site):
    _, _, api, _, _, _ = site
    assert mark_point_active(api, "rec_point_1")
    assert mark_point_active(api, "rec_point_1")
    api.update_record.assert_called_once()


def test_status_refresh_preserves_job_and_next_run_time(site):
    _, point, _, _, _, inspector = site
    scheduler = BlockingScheduler(timezone="Asia/Shanghai")
    main._add_per_point_jobs(scheduler, inspector, [point])
    job = scheduler.get_job("point_rec_point_1")
    next_run = job.next_run_time
    for status in ("有效", "无效", "有效"):
        changed = deepcopy(point)
        changed["fields"][FIELDS.F_POINTS_STATUS] = status
        changed["fields"][FIELDS.F_POINTS_LAST_CHECK] = 123456
        main._rebuild_scheduler_jobs(scheduler, inspector, [changed])
        assert scheduler.get_job(job.id) is job
        assert job.next_run_time == next_run


def test_frequency_change_still_updates_job(site):
    _, point, _, _, _, inspector = site
    scheduler = BlockingScheduler(timezone="Asia/Shanghai")
    main._add_per_point_jobs(scheduler, inspector, [point])
    changed = deepcopy(point)
    changed["fields"][FIELDS.F_POINTS_FREQ] = "600"
    main._rebuild_scheduler_jobs(scheduler, inspector, [changed])
    assert scheduler.get_job("point_rec_point_1").trigger.interval.total_seconds() == 600


def test_first_refresh_adds_inactive_point_and_keeps_existing_schedule(site, monkeypatch):
    _, point, _, _, _, inspector = site
    scheduler = BlockingScheduler(timezone="Asia/Shanghai")
    main._add_per_point_jobs(scheduler, inspector, [point])
    main._schedule_global_tick(scheduler, inspector)
    original = scheduler.get_job("point_rec_point_1")
    next_run = original.next_run_time
    global_job = scheduler.get_job("global_tick")
    new_point = make_point("p2", status="无效")
    monkeypatch.setattr(main, "_global_tick_first_run", True)
    monkeypatch.setattr(main, "get_active_points_for_site", lambda *args: [point, new_point])
    monkeypatch.setattr("src.inspector.get_table_revision", lambda *args: 123)
    main._safe_global_tick(inspector, scheduler)
    main._safe_global_tick(inspector, scheduler)
    assert scheduler.get_job("point_p2") is not None
    assert scheduler.get_job(original.id) is original
    assert original.next_run_time == next_run
    assert scheduler.get_job("global_tick") is global_job


def test_scheduled_inactive_point_recovers_without_rebuilding_job(site):
    _, point, _, _, ai, inspector = site
    inspector._points_cache = [deepcopy(point)]
    inspector._points_cache_by_id = {point["record_id"]: inspector._points_cache[0]}
    inspector._rules_cache = {"20260624003": make_rule()}
    with patch("src.rtsp_capture.subprocess.run", side_effect=ffmpeg_success):
        main._inspect_single_point(inspector, point["record_id"])
    assert point["fields"][FIELDS.F_POINTS_STATUS] == "有效"
    ai.analyze.assert_called_once()
