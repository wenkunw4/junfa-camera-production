from types import SimpleNamespace
import pytest
from tests.test_event_pipeline import site, NORMAL, violation, TRASH
from src.ai_provider import AIJSONError, AIResult
from src.rtsp_capture import CaptureResult
from src.utils import ZhipuRateLimitError, ZhipuTimeoutError


@pytest.mark.parametrize('result', [NORMAL, violation(TRASH), AIResult('无法判断','太暗','{}')])
def test_ai_completion_reported_even_without_new_order(site,result):
    _,_,_,ins,round_=site
    samples=[]
    ins._hub=SimpleNamespace(record_runtime=lambda *args,**kwargs:samples.append(args+(kwargs,) if kwargs else args))
    round_(result)
    assert samples[0][1]=='checking'
    assert samples[0][-1]['heartbeat_at']>0
    assert samples[-1][1:3]==('online','')
    assert samples[-1][3]>0


@pytest.mark.parametrize('failure,code',[(RuntimeError('failed'),'ai_error'),(AIJSONError('bad json'),'ai_parse_error'),
    (ZhipuRateLimitError('429'),'ai_provider_rate_limit'),(ZhipuTimeoutError('timeout'),'ai_timeout')])
def test_ai_failure_never_claims_completed(site,failure,code):
    _,_,_,ins,round_=site
    samples=[]
    ins._hub=SimpleNamespace(record_runtime=lambda *args,**kwargs:samples.append(args+(kwargs,) if kwargs else args))
    round_(failure)
    assert samples[-1][1:]==('online',code,None)


@pytest.mark.parametrize('error,status,code',[
    ('ffmpeg 截图超时','offline','stream_timeout'),
    ('RTSP 鉴权失败','offline','stream_auth'),
    ('RTSP 路径不存在','offline','stream_path'),
    ('RTSP 连接失败','offline','stream_unreachable'),
    ('找不到 ffmpeg','error','capture_error')])
def test_capture_failure_is_separate_from_ai(site,monkeypatch,error,status,code):
    _,cam,_,ins,round_=site
    samples=[]
    ins._hub=SimpleNamespace(record_runtime=lambda *args,**kwargs:samples.append(args+(kwargs,) if kwargs else args))
    monkeypatch.setattr(cam,'capture_frame',lambda *args,**kwargs:CaptureResult(False,None,error,1))
    round_(NORMAL)
    assert samples[0][-1]['heartbeat_at']>0
    assert samples[-1][1:]==(status,code,None,{'error_detail': error})


def test_heartbeat_saved_before_capture_starts(site,monkeypatch):
    _,cam,_,ins,round_=site
    samples=[]
    ins._hub=SimpleNamespace(record_runtime=lambda *args,**kw:samples.append((args,kw)))
    def capture(*args,**kwargs):
        assert samples[0][1]['heartbeat_at']>0
        raise RuntimeError('camera failed')
    monkeypatch.setattr(cam,'capture_frame',capture)
    round_(NORMAL)
    assert samples[-1][0][1]=='error'
