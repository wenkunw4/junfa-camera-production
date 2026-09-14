"""v2.7 点位状态刷新：每条失败路径都要计数、都要能停用、都要写报错日志

这个文件盯的是四个真实存在过的 bug：

  #1 camera 的 except 分支直接 return，没走停用判定 —— 而 _run_ffmpeg
     确实会抛超时，摄像头离线（最常见的故障）永远标不成无效。
  #2 screenshot 模式三条失败返回一条都没调停用判定。
  #3 mark_point_inactive 吞掉 FeishuError 后正常返回 → 调用方以为写成功了，
     把失败计数清零 —— 飞书没写进去，点位却被当成已停用，下轮从头再数。
  #7 ffmpeg 缺失这类**本机故障**被算成点位故障，一次缺文件能把整个地块
     几十个点位全标无效。
"""
import subprocess
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.config import ScreenshotConfig
from src.feishu_business import mark_point_inactive
from src.feishu_constants import FIELDS, POINT_STATUS_INACTIVE
from src.rtsp_capture import RTSPCapture
from src.utils import FeishuError, RTSPTimeoutError

URL = "rtsp://admin:pwd@10.0.0.1:554/Streaming/Channels/101"


@pytest.fixture
def cap(tmp_path: Path) -> RTSPCapture:
    return RTSPCapture(
        ScreenshotConfig(source="camera", output_dir=str(tmp_path / "shots"),
                         max_consecutive_failures=3),
        feishu=MagicMock(),
    )


# ─── 每条失败路径都必须计数并走停用判定 ─────────────────────

def _fail_once(cap: RTSPCapture, kind: str) -> None:
    """按 kind 触发一次特定的失败路径"""
    if kind == "empty_link":
        cap.capture_frame("p1", "")
    elif kind == "empty_link_crop":
        cap.capture_frame("p1", "", detect_regions=[(0, 0, 10, 10)])
    elif kind == "timeout":
        with patch.object(cap, "_run_ffmpeg", side_effect=RTSPTimeoutError("ffmpeg 截图超时")):
            cap.capture_frame("p1", URL)
    elif kind == "timeout_crop":
        with patch.object(cap, "_run_ffmpeg_with_crop", side_effect=RTSPTimeoutError("超时")):
            cap.capture_frame("p1", URL, detect_regions=[(0, 0, 10, 10)])
    elif kind == "rc_nonzero":
        with patch.object(cap, "_run_ffmpeg", return_value=(False, "RTSP 连接失败 (rc=1)")):
            cap.capture_frame("p1", URL)
    elif kind == "rc_nonzero_crop":
        with patch.object(cap, "_run_ffmpeg_with_crop", return_value=(False, "RTSP 连接失败")):
            cap.capture_frame("p1", URL, detect_regions=[(0, 0, 10, 10)])
    else:
        raise AssertionError(f"未知路径 {kind}")


ALL_CAMERA_PATHS = [
    "empty_link", "empty_link_crop",
    "timeout", "timeout_crop",
    "rc_nonzero", "rc_nonzero_crop",
]


@pytest.mark.parametrize("kind", ALL_CAMERA_PATHS)
def test_every_failure_path_counts(cap: RTSPCapture, kind: str) -> None:
    _fail_once(cap, kind)
    assert cap.get_failure_count("p1") == 1, f"{kind} 这条路径没有计入失败"


@pytest.mark.parametrize("kind", ALL_CAMERA_PATHS)
def test_every_failure_path_can_disable_point(cap: RTSPCapture, kind: str) -> None:
    """⭐ bug #1：超时那条路径以前永远走不到停用判定"""
    with patch("src.feishu_business.mark_point_inactive", return_value=True) as mark:
        for _ in range(3):
            _fail_once(cap, kind)
    assert mark.called, f"{kind} 连续 3 次失败后没有标记点位无效"


def test_screenshot_mode_failure_can_disable_point(tmp_path: Path) -> None:
    """⭐ bug #2：screenshot 模式三条失败返回一条都没调停用判定"""
    cap = RTSPCapture(
        ScreenshotConfig(source="screenshot", output_dir=str(tmp_path / "s"),
                         max_consecutive_failures=2),
        feishu=MagicMock(),
    )
    cap._mss_instance = MagicMock()
    cap._mss_instance.grab.side_effect = RuntimeError("抓屏失败")
    with patch("src.feishu_business.mark_point_inactive", return_value=True) as mark:
        for _ in range(2):
            cap.capture_frame("p1")
    assert mark.called


# ─── 写飞书失败必须保留计数（bug #3）────────────────────────

def test_counter_kept_when_feishu_write_fails(cap: RTSPCapture) -> None:
    with patch("src.feishu_business.mark_point_inactive", return_value=False):
        for _ in range(3):
            _fail_once(cap, "rc_nonzero")
    assert cap.get_failure_count("p1") == 3, "飞书没写成功却把计数清零了"


def test_counter_cleared_only_on_success(cap: RTSPCapture) -> None:
    with patch("src.feishu_business.mark_point_inactive", return_value=True):
        for _ in range(3):
            _fail_once(cap, "rc_nonzero")
    assert cap.get_failure_count("p1") == 0


# ─── 本机故障不牵连点位（bug #7）────────────────────────────

def test_missing_ffmpeg_never_disables_points(cap: RTSPCapture) -> None:
    """ffmpeg 丢了会让**所有**点位同时失败。
    按老逻辑整个地块几十行会被挨个写成「无效」，修好之后还得人工改回来。"""
    with patch.object(subprocess, "run", side_effect=FileNotFoundError("ffmpeg")):
        with patch("src.feishu_business.mark_point_inactive") as mark:
            for _ in range(10):
                cap.capture_frame("p1", URL)
    assert not mark.called
    assert cap.get_failure_count("p1") == 0, "本机故障不该记在点位账上"


def test_missing_mss_is_local_fault(tmp_path: Path) -> None:
    cap = RTSPCapture(
        ScreenshotConfig(source="screenshot", output_dir=str(tmp_path / "s"),
                         max_consecutive_failures=1),
        feishu=MagicMock(),
    )
    cap._mss_instance = None
    with patch("src.feishu_business.mark_point_inactive") as mark:
        cap.capture_frame("p1")
    assert not mark.called
    assert cap.get_failure_count("p1") == 0


# ─── 失败计数的时间窗（bug #5）──────────────────────────────

def test_failure_window_resets_stale_count(tmp_path: Path) -> None:
    """"三天里各抖一次"和"15 分钟内连挂三次"不该判罚相同"""
    cap = RTSPCapture(
        ScreenshotConfig(source="camera", output_dir=str(tmp_path / "s"),
                         max_consecutive_failures=3, failure_window_sec=600),
        feishu=MagicMock(),
    )
    cap._record_failure("p1", "err")
    cap._record_failure("p1", "err")
    assert cap.get_failure_count("p1") == 2
    # 把首次失败时间推到窗口之外
    with cap._lock:
        count, _ = cap._failures["p1"]
        cap._failures["p1"] = (count, time.time() - 3600)
    cap._record_failure("p1", "err")
    assert cap.get_failure_count("p1") == 1, "超出时间窗后计数应重新起算"


def test_failures_within_window_accumulate(cap: RTSPCapture) -> None:
    for _ in range(3):
        cap._record_failure("p1", "err")
    assert cap.get_failure_count("p1") == 3


# ─── 0 字节图不算成功（bug #8）──────────────────────────────

def test_empty_output_file_is_failure(cap: RTSPCapture, tmp_path: Path) -> None:
    """rc=0 但产出 0 字节 JPEG，老判据算成功、重置计数，然后送进大模型"""
    out = tmp_path / "tiny.jpg"
    out.write_bytes(b"\xff\xd8")          # 2 字节
    proc = MagicMock(returncode=0, stderr=b"")
    with patch.object(subprocess, "run", return_value=proc):
        ok, err = cap._run_ffmpeg(URL, str(out))
    assert ok is False
    assert "空文件" in err


# ─── 写回飞书的三个字段 ─────────────────────────────────────

def _api() -> MagicMock:
    api = MagicMock()
    api._cfg.tables.points = "tbl_points"
    api.get_record.return_value = {"record_id": "rec_1", "fields": {FIELDS.F_POINTS_STATUS: "有效"}}
    return api


def test_mark_writes_status_errlog_and_timestamp() -> None:
    api = _api()
    assert mark_point_inactive(api, "rec_1", "RTSP 读取超时", fail_count=3,
                               when=1789000000.0) is True
    table, rec, fields = api.update_record.call_args[0]
    assert (table, rec) == ("tbl_points", "rec_1")
    assert fields[FIELDS.F_POINTS_STATUS] == POINT_STATUS_INACTIVE
    assert "RTSP 读取超时" in fields[FIELDS.F_POINTS_ERR_LOG]
    assert "连续3次" in fields[FIELDS.F_POINTS_ERR_LOG]
    # 飞书日期字段收 epoch 毫秒 int
    assert fields[FIELDS.F_POINTS_LAST_CHECK] == 1789000000000
    assert isinstance(fields[FIELDS.F_POINTS_LAST_CHECK], int)


def test_mark_returns_false_on_feishu_error() -> None:
    """真实契约：不抛异常，返回 False。调用方据此保留计数。"""
    api = _api()
    api.update_record.side_effect = FeishuError("飞书不可达")
    assert mark_point_inactive(api, "rec_1", "err", fail_count=3) is False


def test_error_log_is_truncated() -> None:
    api = _api()
    mark_point_inactive(api, "rec_1", "x" * 5000, fail_count=3)
    fields = api.update_record.call_args[0][2]
    assert len(fields[FIELDS.F_POINTS_ERR_LOG]) <= 500


def test_already_inactive_does_not_repeat_status_write() -> None:
    """无效点位继续截图，但持续失败不能反复覆盖故障日志。"""
    api = _api()
    api.get_record.return_value["fields"][FIELDS.F_POINTS_STATUS] = POINT_STATUS_INACTIVE
    assert mark_point_inactive(api, "rec_1", "still offline", fail_count=3) is True
    api.update_record.assert_not_called()
