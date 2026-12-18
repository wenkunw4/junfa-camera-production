from types import SimpleNamespace as NS
from contextlib import closing
import pytest

from app import central_frames as frames
from app.capture_status import NO_RETURN, UNCLAIMED, round_view
from app.execution import Window, summarize


@pytest.mark.parametrize("claimed,expected", [(False, UNCLAIMED), (True, NO_RETURN), (None, "unknown")])
def test_wait_timeout(tmp_path, monkeypatch, claimed, expected):
    queue = frames.FleetFrameQueue(tmp_path)
    def sleep(_):
        if claimed:
            assert len(queue.claim(1)) == 1
        elif claimed is None:
            with closing(queue.connect()) as conn:
                conn.execute("DELETE FROM jobs")
    times = iter([0,1,21])
    monkeypatch.setattr(frames, "time", NS(monotonic=lambda: next(times), sleep=sleep, time=lambda: 100))
    with pytest.raises(frames.FrameWaitError if claimed is not None else RuntimeError) as error:
        queue.capture(1, "p", lambda *_: RuntimeError("unknown"))
    assert str(error.value) == expected
    assert not queue.claim(1)


@pytest.mark.parametrize("reason,state,cause", [
    ("RTSP 连接失败","离线","网络不通"),
    ("RTSP 鉴权失败","离线","鉴权失败"),
    ("RTSP 取流超时","连接待确认","现场取流超时"),
    ("现场取帧失败","连接待确认","现场原因待确认"),
    ("已连接摄像头，现场取帧失败","截图失败","现场已连接未取帧"),
    ("中台视频帧解码或写入失败","截图失败","中台处理失败"),
    ("中台未收到终端视频帧","连接待确认","回帧状态待确认"),
    (NO_RETURN,"连接待确认","已领取未回帧"),
    (UNCLAIMED,"连接待确认","终端未领取"),
])
def test_round_diagnosis(reason,state,cause):
    result = round_view(dict(outcome="截图失败", reason=reason))
    assert result["cause"] == cause and result["outcome"] == state
    assert "cause" not in round_view(dict(outcome="正常",reason=reason))


def test_recovery_and_expiry():
    window = Window()
    report = NS(ai_total=0, ai_success=0, screenshot_total=1, screenshot_success=0,
                capture_cause="网络不通")
    window.finish(10, report, False)
    assert len(window.events) == window.read(11)["capture"] == 1
    assert window.read(11)["cause"] == "网络不通"
    window.finish(20, NS(ai_success=0, ai_total=1, screenshot_success=1), False)
    item = window.read(21)
    assert "cause" not in item and item["causes"] == {"网络不通":1}
    assert summarize([dict(item,busy=0,delay=0)])["causes"] == {"网络不通":1}
    assert "causes" not in window.read(3610)
