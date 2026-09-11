"""检测点位（Detect Region）测试（v2.3 任务 2：ffmpeg crop + 区域送 AI）

WHY: 王大人运维场景：点位表中"检测点位"字段存了双数组多边形坐标，
     表示只需要关注图片中的某个区域。v2.3 改为 ffmpeg crop filter
     在源头上裁出 ROI 区域，避免传给 AI 整张图。

覆盖：
- parse_detect_region 各种格式（双数组/字符串/空/非法）
- RTSPCapture.capture_frame 带 detect_regions
- ffmpeg crop filter 拼接正确
- Inspector 传 detect_regions 给 rtsp
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.config import ScreenshotConfig
from src.rtsp_capture import CaptureResult, RTSPCapture
from src.utils import parse_detect_region


# ─── Fixture ────────────────────────────────────────────


def _ffmpeg_writes_file(returncode: int = 0, size: int = 4096):
    """给 mock 的 subprocess.run 用：让它像真 ffmpeg 一样把输出文件写出来

    v2.7 的成功判据是 `rc==0 且 文件存在 且 >= 1KB`（0 字节 JPEG 以前会被
    当成成功送进大模型）。所以测试不能再只 patch Path.exists —— 输出文件名
    带时间戳，没法预先创建，只能让这个 mock 在被调用时写出来。
    """
    from unittest.mock import MagicMock as _MM

    def _run(cmd, *a, **kw):
        out = Path(cmd[-1])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"\xff\xd8" + b"x" * size)
        res = _MM()
        res.returncode = returncode
        res.stderr = b""
        return res
    return _run


@pytest.fixture
def tmp_output_dir(tmp_path: Path) -> str:
    d = tmp_path / "screenshots"
    d.mkdir()
    return str(d)


@pytest.fixture
def cfg(tmp_output_dir: str) -> ScreenshotConfig:
    return ScreenshotConfig(
        output_dir=tmp_output_dir,
        quality=2,
        timeout_sec=2.0,
        max_consecutive_failures=3,
    )


@pytest.fixture
def capture(cfg: ScreenshotConfig) -> RTSPCapture:
    return RTSPCapture(cfg, feishu=None)


# ─── 任务 2.1: parse_detect_region 双数组格式 ──────────────────────


def test_parse_detect_region_double_array() -> None:
    """标准双数组 [[(x, y), ...]]"""
    raw = [[(338, 330), (266, 1002), (586, 1008), (503, 319), (338, 330)]]
    rects = parse_detect_region(raw)
    assert rects is not None
    assert len(rects) == 1
    x, y, w, h = rects[0]
    # x_min=266, x_max=586, w=320
    # y_min=319, y_max=1008, h=689
    assert x == 266
    assert y == 319
    assert w == 586 - 266
    assert h == 1008 - 319


def test_parse_detect_region_multiple_polygons() -> None:
    """多边形列表 [[(x, y), ...], [(x, y), ...]] → 多个矩形"""
    raw = [
        [(10, 20), (50, 20), (50, 80), (10, 80)],  # 矩形 1: (10, 20, 40, 60)
        [(100, 200), (300, 200), (300, 500), (100, 500)],  # 矩形 2: (100, 200, 200, 300)
    ]
    rects = parse_detect_region(raw)
    assert rects is not None
    assert len(rects) == 2
    assert rects[0] == (10, 20, 40, 60)
    assert rects[1] == (100, 200, 200, 300)


# ─── 任务 2.2: parse_detect_region 字符串格式 ──────────────────────


def test_parse_detect_region_string_format() -> None:
    """字符串 '[[(338, 330), ...]]' → ast.literal_eval → 矩形"""
    raw = "[[(338, 330), (266, 1002), (586, 1008), (503, 319), (338, 330)]]"
    rects = parse_detect_region(raw)
    assert rects is not None
    assert len(rects) == 1
    x, y, w, h = rects[0]
    assert x == 266
    assert y == 319
    assert w == 586 - 266
    assert h == 1008 - 319


def test_parse_detect_region_string_single_polygon() -> None:
    """字符串 '[(x, y), ...]' 单数组 → 单个矩形"""
    raw = "[(10, 20), (50, 20), (50, 80), (10, 80)]"
    rects = parse_detect_region(raw)
    assert rects is not None
    assert len(rects) == 1
    assert rects[0] == (10, 20, 40, 60)


# ─── 任务 2.3: parse_detect_region 空值 ──────────────────────


def test_parse_detect_region_empty_none() -> None:
    """None / [] / '' / '[]' → None（向后兼容）"""
    assert parse_detect_region(None) is None
    assert parse_detect_region([]) is None
    assert parse_detect_region("") is None
    assert parse_detect_region("[]") is None
    assert parse_detect_region("   ") is None


# ─── 任务 2.4: parse_detect_region 非法输入 ──────────────────────


def test_parse_detect_region_invalid_garbage() -> None:
    """非法字符串 → None + 警告日志"""
    # Python 解析失败
    assert parse_detect_region("not a list") is None
    # 不是 list 类型
    assert parse_detect_region(12345) is None
    # 结构不对（外层是 dict）
    assert parse_detect_region({"x": 1}) is None


def test_parse_detect_region_zero_area_polygon() -> None:
    """零面积多边形（所有点同 x 或同 y）→ 跳过"""
    raw = [[(10, 20), (10, 20)]]  # 单点 → 零面积
    rects = parse_detect_region(raw)
    # 零面积矩形被过滤（w<=0 or h<=0）
    assert rects is None


# ─── 任务 2.5: ffmpeg crop filter 拼接 ──────────────────────


def test_capture_with_crop_uses_ffmpeg_crop_filter(
    capture: RTSPCapture, tmp_output_dir: str,
) -> None:
    """capture_frame 带 detect_regions → ffmpeg 使用 -vf crop=..."""
    detect_regions = [(100, 200, 320, 240)]
    mock_result = MagicMock()
    mock_result.returncode = 0
    mock_result.stderr = b""

    with patch.object(subprocess, "run", side_effect=_ffmpeg_writes_file()) as mock_run:
        if True:
            result = capture.capture_frame(
                "p1", "rtsp://test", detect_regions=detect_regions,
            )

    assert result.success is True
    # 验证 ffmpeg 命令包含 -vf crop=320:240:100:200
    cmd = mock_run.call_args[0][0]
    assert "-vf" in cmd
    idx = cmd.index("-vf")
    assert cmd[idx + 1] == "crop=320:240:100:200"


def test_capture_without_detect_regions_no_crop(
    capture: RTSPCapture, tmp_output_dir: str,
) -> None:
    """capture_frame 无 detect_regions → ffmpeg 不带 -vf"""
    mock_result = MagicMock()
    mock_result.returncode = 0
    mock_result.stderr = b""

    with patch.object(subprocess, "run", side_effect=_ffmpeg_writes_file()) as mock_run:
        if True:
            result = capture.capture_frame("p1", "rtsp://test")

    assert result.success is True
    cmd = mock_run.call_args[0][0]
    assert "-vf" not in cmd


def test_capture_with_empty_detect_regions_no_crop(
    capture: RTSPCapture, tmp_output_dir: str,
) -> None:
    """detect_regions 为空列表 → 走无 crop 路径"""
    mock_result = MagicMock()
    mock_result.returncode = 0
    mock_result.stderr = b""

    with patch.object(subprocess, "run", side_effect=_ffmpeg_writes_file()) as mock_run:
        if True:
            result = capture.capture_frame("p1", "rtsp://test", detect_regions=[])

    assert result.success is True
    cmd = mock_run.call_args[0][0]
    assert "-vf" not in cmd


def test_capture_with_crop_failure_returns_error(
    capture: RTSPCapture, tmp_output_dir: str,
) -> None:
    """ffmpeg crop 失败 → 返回失败 + 错误信息"""
    detect_regions = [(100, 200, 320, 240)]
    mock_result = MagicMock()
    mock_result.returncode = 1
    mock_result.stderr = b"crop failed"

    with patch.object(subprocess, "run", return_value=mock_result):
        result = capture.capture_frame(
            "p1", "rtsp://test", detect_regions=detect_regions,
        )
    assert result.success is False
    assert result.error is not None
    # 失败计数 +1
    assert capture.get_failure_count("p1") == 1


# ─── 任务 2.6: Inspector 传 detect_regions 给 rtsp ──────────────────────


def test_inspector_passes_detect_regions_to_rtsp(tmp_path) -> None:
    """Inspector 读 F_POINTS_DETECT → 解析 → 传给 rtsp.capture_frame"""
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
    from src.inspector import Inspector

    cfg = AppConfig(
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
            output_dir=str(tmp_path),
            timeout_sec=2.0,
        ),
        schedule=ScheduleConfig(interval_minutes=10, cycle_window_sec=30),
        notifier=NotifierConfig(enabled=False),
        logging=LoggingConfig(level="INFO"),
    )
    feishu = MagicMock()
    feishu._cfg = cfg.feishu
    ai = MagicMock()
    rtsp = MagicMock()
    rtsp.capture_frame.return_value = CaptureResult(
        success=False, file_path=None, error="mock", duration_ms=0,
    )

    inspector = Inspector(cfg, feishu, ai, rtsp)

    # 构造点位（带检测点位）
    detect_raw = [[(338, 330), (266, 1002), (586, 1008), (503, 319), (338, 330)]]
    point = {
        "record_id": "rec_p1",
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
            "检测点位": detect_raw,  # F_POINTS_DETECT
        },
    }
    rules = {
        "20260624003": {
            "record_id": "20260624003",
            "fields": {"Prompts": "测试 prompt"},
        },
    }

    inspector._inspect_point_locked(
        point=point,
        point_id="rec_p1",
        point_name="点位1",
        fields=point["fields"],
        rules=rules,
    )

    # 验证：rtsp.capture_frame 被调用时传了 detect_regions
    call_args = rtsp.capture_frame.call_args
    assert call_args.kwargs.get("detect_regions") is not None
    # 第一个矩形应该是 (266, 319, 320, 689)
    regions = call_args.kwargs["detect_regions"]
    assert len(regions) == 1
    assert regions[0] == (266, 319, 320, 689)


def test_inspector_no_detect_regions_passes_none(tmp_path) -> None:
    """Inspector 无 F_POINTS_DETECT → detect_regions=None（向后兼容）"""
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
    from src.inspector import Inspector

    cfg = AppConfig(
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
            output_dir=str(tmp_path),
            timeout_sec=2.0,
        ),
        schedule=ScheduleConfig(interval_minutes=10, cycle_window_sec=30),
        notifier=NotifierConfig(enabled=False),
        logging=LoggingConfig(level="INFO"),
    )
    feishu = MagicMock()
    feishu._cfg = cfg.feishu
    ai = MagicMock()
    rtsp = MagicMock()
    rtsp.capture_frame.return_value = CaptureResult(
        success=False, file_path=None, error="mock", duration_ms=0,
    )

    inspector = Inspector(cfg, feishu, ai, rtsp)

    point = {
        "record_id": "rec_p1",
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
            # 没有 检测集
        },
    }
    rules = {
        "20260624003": {
            "record_id": "20260624003",
            "fields": {"Prompts": "测试 prompt"},
        },
    }

    inspector._inspect_point_locked(
        point=point,
        point_id="rec_p1",
        point_name="点位1",
        fields=point["fields"],
        rules=rules,
    )

    # 验证：detect_regions=None（向后兼容）
    call_args = rtsp.capture_frame.call_args
    assert call_args.kwargs.get("detect_regions") is None
