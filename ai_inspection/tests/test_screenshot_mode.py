"""screenshot 模式测试（mock mss，验证 RTSPCapture 的桌面截屏能力）

WHY: v2 新增 source="screenshot" 用于开发/调试（不依赖真实摄像头）。
     单测覆盖：初始化、截全屏、截指定区域、失败处理。
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.config import ScreenshotConfig
from src.rtsp_capture import CaptureResult, RTSPCapture


# ─── Fixture ────────────────────────────────────────────────


@pytest.fixture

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
def screenshot_cfg(tmp_output_dir: str) -> ScreenshotConfig:
    """screenshot 模式配置"""
    return ScreenshotConfig(
        source="screenshot",
        output_dir=tmp_output_dir,
        screenshot_region=None,  # 全屏
    )


@pytest.fixture
def screenshot_cfg_region(tmp_output_dir: str) -> ScreenshotConfig:
    """screenshot 模式 + 指定区域"""
    return ScreenshotConfig(
        source="screenshot",
        output_dir=tmp_output_dir,
        screenshot_region=(100, 200, 800, 600),  # x, y, w, h
    )


def _make_mss_mock() -> MagicMock:
    """构造 mss.mss() 的 mock"""
    mss_instance = MagicMock()
    # 全屏 monitor[1]（mss.monitors[0] 是所有屏幕的虚拟 monitor，[1] 是第一个屏幕）
    mss_instance.monitors = [
        {"left": 0, "top": 0, "width": 1920, "height": 1080},
        {"left": 0, "top": 0, "width": 1920, "height": 1080},
    ]
    # grab 返回的对象有 .rgb (bytes) 和 .size (tuple)
    fake_rgb = b"\xff" * (1920 * 1080 * 3)  # RGB 1920x1080
    grab_result = MagicMock()
    grab_result.rgb = fake_rgb
    grab_result.size = (1920, 1080)
    mss_instance.grab.return_value = grab_result
    return mss_instance


# ─── 初始化 ──────────────────────────────────────────────


def test_screenshot_mode_init_creates_mss(screenshot_cfg: ScreenshotConfig) -> None:
    """screenshot 模式初始化时创建 mss 实例"""
    mock_mss_instance = _make_mss_mock()
    with patch.dict(sys.modules, {"mss": MagicMock(mss=lambda: mock_mss_instance)}):
        # 重新 import rtsp_capture（触发 mss 初始化）
        import src.rtsp_capture as rtsp_module
        importlib.reload(rtsp_module)
        cap = rtsp_module.RTSPCapture(screenshot_cfg)
        try:
            assert cap._mss_instance is mock_mss_instance
        finally:
            importlib.reload(rtsp_module)  # 还原


def test_camera_mode_does_not_init_mss(tmp_output_dir: str) -> None:
    """camera 模式不创建 mss 实例（节省资源）"""
    cfg = ScreenshotConfig(source="camera", output_dir=tmp_output_dir)
    cap = RTSPCapture(cfg)
    assert cap._mss_instance is None


# ─── 截全屏 ──────────────────────────────────────────────


def test_screenshot_full_screen(screenshot_cfg: ScreenshotConfig) -> None:
    """screenshot 模式：截全屏（screenshot_region=None）"""
    mock_mss_instance = _make_mss_mock()
    with patch.dict(sys.modules, {"mss": MagicMock(mss=lambda: mock_mss_instance)}):
        import src.rtsp_capture as rtsp_module
        importlib.reload(rtsp_module)
        cap = rtsp_module.RTSPCapture(screenshot_cfg)
        try:
            # 模拟 PIL.Image.frombytes + .save 写文件
            with patch("PIL.Image.frombytes") as mock_frombytes:
                mock_img = MagicMock()
                mock_frombytes.return_value = mock_img
                with patch.object(Path, "exists", return_value=True):
                    r = cap.capture_frame("p1")  # screenshot 模式忽略 rtsp_url
            # 验证
            assert r.success is True
            assert r.error is None
            assert r.file_path is not None
            # mss.grab 用全屏 monitor[1]
            grab_call = mock_mss_instance.grab.call_args
            monitor = grab_call[0][0]
            assert monitor == {"left": 0, "top": 0, "width": 1920, "height": 1080}
            # PIL 写文件被调用
            mock_img.save.assert_called_once()
        finally:
            importlib.reload(rtsp_module)


# ─── 截指定区域 ──────────────────────────────────────────


def test_screenshot_with_region(screenshot_cfg_region: ScreenshotConfig) -> None:
    """screenshot 模式：截指定区域 (x, y, w, h)"""
    mock_mss_instance = _make_mss_mock()
    with patch.dict(sys.modules, {"mss": MagicMock(mss=lambda: mock_mss_instance)}):
        import src.rtsp_capture as rtsp_module
        importlib.reload(rtsp_module)
        cap = rtsp_module.RTSPCapture(screenshot_cfg_region)
        try:
            with patch("PIL.Image.frombytes") as mock_frombytes:
                mock_img = MagicMock()
                mock_frombytes.return_value = mock_img
                with patch.object(Path, "exists", return_value=True):
                    r = cap.capture_frame("p1")
            assert r.success is True
            grab_call = mock_mss_instance.grab.call_args
            monitor = grab_call[0][0]
            # 验证 monitor 用的是配置的区域，不是全屏
            assert monitor == {"left": 100, "top": 200, "width": 800, "height": 600}
        finally:
            importlib.reload(rtsp_module)


# ─── 失败处理 ──────────────────────────────────────────────


def test_screenshot_failure_returns_error(tmp_output_dir: str) -> None:
    """screenshot 模式：mss.grab 抛异常 → 返回失败结果"""
    mock_mss_instance = MagicMock()
    # 需要 2 个 monitor：0 = 所有屏幕，1 = 主屏
    mock_mss_instance.monitors = [
        {"left": 0, "top": 0, "width": 1920, "height": 1080},
        {"left": 0, "top": 0, "width": 1920, "height": 1080},
    ]
    mock_mss_instance.grab.side_effect = RuntimeError("mss 不可用")

    cfg = ScreenshotConfig(source="screenshot", output_dir=tmp_output_dir)
    with patch.dict(sys.modules, {"mss": MagicMock(mss=lambda: mock_mss_instance)}):
        import src.rtsp_capture as rtsp_module
        importlib.reload(rtsp_module)
        cap = rtsp_module.RTSPCapture(cfg)
        try:
            r = cap.capture_frame("p1")
            assert r.success is False
            assert "screenshot" in (r.error or "")
            assert "mss" in (r.error or "")
            # 失败计数 +1
            assert cap.get_failure_count("p1") == 1
        finally:
            importlib.reload(rtsp_module)


def test_screenshot_no_mss_returns_error(tmp_output_dir: str) -> None:
    """screenshot 模式但 mss 未安装 → 返回失败"""
    # 强制让 mss 导入失败
    cfg = ScreenshotConfig(source="screenshot", output_dir=tmp_output_dir)
    with patch.dict(sys.modules, {"mss": None}):
        import src.rtsp_capture as rtsp_module
        importlib.reload(rtsp_module)
        cap = rtsp_module.RTSPCapture(cfg)
        try:
            assert cap._mss_instance is None
            r = cap.capture_frame("p1")
            assert r.success is False
            assert "mss" in (r.error or "")
        finally:
            importlib.reload(rtsp_module)


# ─── rtsp_url 参数在 screenshot 模式被忽略 ─────────────────


def test_screenshot_ignores_rtsp_url(screenshot_cfg: ScreenshotConfig) -> None:
    """screenshot 模式：rtsp_url 参数被忽略（不报错）"""
    mock_mss_instance = _make_mss_mock()
    with patch.dict(sys.modules, {"mss": MagicMock(mss=lambda: mock_mss_instance)}):
        import src.rtsp_capture as rtsp_module
        importlib.reload(rtsp_module)
        cap = rtsp_module.RTSPCapture(screenshot_cfg)
        try:
            with patch("PIL.Image.frombytes") as mock_frombytes:
                mock_frombytes.return_value = MagicMock()
                with patch.object(Path, "exists", return_value=True):
                    # 传 rtsp_url 也无所谓，screenshot 模式忽略
                    r = cap.capture_frame("p1", "rtsp://should-be-ignored")
            assert r.success is True
        finally:
            importlib.reload(rtsp_module)
