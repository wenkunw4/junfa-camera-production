"""RTSP 地址体检与失败计数清零

现场装机连撞两次：
1. 表里填的是 rtsp://admin: jf+123456@192.168.76.14/:554/... ——
   用户名后多个空格、主机与端口间多个斜杠，ffmpeg 解析失败，
   而日志只给一句 "RTSP 路径不存在 (rc=3419392776)"，
   运维会先去查网络和摄像头，很久才想到是表格填错了。
2. 地址改对后点位仍被反复停用：失败计数在标记无效后不清零，
   运维在飞书把状态改回"有效"，下一次失败（count 已超阈值）
   立刻又被停用 —— 实测 3→4→5 连续三轮，每改一次只能试一次。
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from src.config import ScreenshotConfig
from src.rtsp_capture import RTSPCapture, _lint_rtsp_url, _mask_rtsp


# ─── 地址体检 ───────────────────────────────────────────────


def test_field_reported_url_is_flagged() -> None:
    """⭐ 现场那个地址必须能被指出问题（两处都要报）"""
    probs = _lint_rtsp_url(
        "rtsp://admin: jf+123456@192.168.76.14/:554/Streaming/Channels/101"
    )
    joined = "；".join(probs)
    assert "空格" in joined
    assert "'/'" in joined


def test_corrected_url_is_clean() -> None:
    """改对之后不该再有告警，否则告警会变成噪音被忽略"""
    assert _lint_rtsp_url(
        "rtsp://admin:jf+123456@192.168.76.14:554/Streaming/Channels/101"
    ) == []


@pytest.mark.parametrize("url, keyword", [
    ("rtsp://admin:pa@ss@1.2.3.4:554/live", "@"),
    ("rtsp://admin:pwd@1.2.3.4:abc/live", "端口"),
    ("192.168.1.9:554/live", "rtsp://"),
    ("rtsp://admin：pwd@1.2.3.4:554/live", "全角"),
])
def test_other_common_typos(url: str, keyword: str) -> None:
    assert any(keyword in p for p in _lint_rtsp_url(url)), url


@pytest.mark.parametrize("url", [
    "rtsp://1.2.3.4:554/live",                      # 无账号密码是合法的
    "rtsp://admin:pwd@1.2.3.4:554/Streaming/Channels/101",
    "",                                              # 空值由上层处理
])
def test_no_false_positives(url: str) -> None:
    assert _lint_rtsp_url(url) == []


# ─── 日志脱敏 ───────────────────────────────────────────────


def test_mask_hides_password_but_keeps_full_path() -> None:
    """⭐ 旧日志是 url[:50]，长地址会把通道路径截掉 —— 而那正是最易填错的一段"""
    u = "rtsp://admin:jf+123456@192.168.76.14:554/Streaming/Channels/101"
    masked = _mask_rtsp(u)
    assert "jf+123456" not in masked
    assert masked.endswith("/Streaming/Channels/101")
    assert "admin" in masked


def test_mask_handles_url_without_credentials() -> None:
    assert _mask_rtsp("rtsp://1.2.3.4:554/live") == "rtsp://1.2.3.4:554/live"


# ─── 失败计数清零 ───────────────────────────────────────────


def _cap(max_fail: int = 3) -> RTSPCapture:
    return RTSPCapture(
        ScreenshotConfig(source="camera", max_consecutive_failures=max_fail),
        feishu=MagicMock(),
    )


def test_counter_resets_after_marking_inactive() -> None:
    """⭐ 标记无效后必须清零，否则重新启用只能再试一次就又被停用"""
    cap = _cap(3)
    with patch("src.feishu_business.mark_point_inactive", return_value=True) as mark:
        for _ in range(3):
            cap._record_failure("p1", "err")
        cap._maybe_mark_invalid("p1", "err")
        assert mark.called
    assert cap.get_failure_count("p1") == 0, "计数未清零，重新启用后会立刻再被停用"


def test_reenabled_point_gets_full_budget_again() -> None:
    """复现现场的 3→4→5：清零后应重新获得完整次数，而不是一次就死"""
    cap = _cap(3)
    with patch("src.feishu_business.mark_point_inactive", return_value=True):
        for _ in range(3):
            cap._record_failure("p1", "err")
        cap._maybe_mark_invalid("p1", "err")

        # 运维在飞书改回"有效"，点位重新进入轮转
        cap._record_failure("p1", "err")          # 第 1 次
        cap._maybe_mark_invalid("p1", "err")
        assert cap.get_failure_count("p1") == 1, "不该在第 1 次失败就被停用"

        cap._record_failure("p1", "err")          # 第 2 次
        cap._maybe_mark_invalid("p1", "err")
        assert cap.get_failure_count("p1") == 2


def test_counter_kept_when_write_returns_false() -> None:
    """⭐ 飞书写失败时必须保留计数 —— 这条以前是假绿灯

    原用例用 side_effect=RuntimeError 打桩，但**真实的 mark_point_inactive
    从不抛异常**：它 catch 掉 FeishuError 后正常返回。于是线上走的是
    `else` 分支，把计数清零 —— 飞书根本没写进去，点位却被当成已停用，
    下一轮从头再数，永远标不成无效。用例测的是一条不存在的代码路径。

    v2.7 起 mark_point_inactive 返回 bool，这里按真实契约打桩。
    """
    cap = _cap(3)
    with patch("src.feishu_business.mark_point_inactive", return_value=False):
        for _ in range(3):
            cap._record_failure("p1", "err")
        cap._maybe_mark_invalid("p1", "err")
    assert cap.get_failure_count("p1") == 3, "写飞书失败却清零了计数"


def test_counter_kept_when_marking_raises() -> None:
    """防御路径：真抛异常时同样保留计数"""
    cap = _cap(3)
    with patch("src.feishu_business.mark_point_inactive",
               side_effect=RuntimeError("飞书不可达")):
        for _ in range(3):
            cap._record_failure("p1", "err")
        cap._maybe_mark_invalid("p1", "err")
    assert cap.get_failure_count("p1") == 3


def test_success_also_resets_counter() -> None:
    cap = _cap(3)
    cap._record_failure("p1", "err")
    cap._record_success("p1")
    assert cap.get_failure_count("p1") == 0
