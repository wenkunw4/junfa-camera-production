"""BUG 46: _map_exception 误判修复

背景：旧版 _map_exception 是纯子串匹配，两处会造成生产事故的误判——

1. `"key" in err_str` → 归为 ZhipuAuthError → **不重试、不切 KEY、直接放弃**。
   而 openai SDK 的 4xx/5xx 错误正文里普遍带 `api_key` 字段名，于是
   「服务端 500 且正文提到 api_key」被当成鉴权失败而放弃重试。
   大模型配置改为从飞书多维表下发后，这条会放大成全网故障：
   某个 Key 粘贴时多个空格 → 返回的错误必然含 `api_key` 字样 →
   整个 KEY 池的轮询容错完全失效，日志却写着「鉴权失败」。

2. `"rate" in err_str` → 归为限流。而 "generate" 里就含 "rate"，
   模型侧 "failed to generate" 会被误判成限流去做退避重试。

修法：优先用 SDK 的 status_code / 异常类型分类，措辞白名单仅作兜底。
"""
from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import openai
import pytest

from src.ai_provider import base as ai_base
from src.ai_provider.base import BaseAIProvider
from src.ai_provider.zhipu import ZhipuProvider
from src.config import AIProviderConfig, APIKey
from src.utils import (
    ZhipuAuthError,
    ZhipuError,
    ZhipuRateLimitError,
    ZhipuServerError,
    ZhipuTimeoutError,
)

_map = BaseAIProvider._map_exception


# ─── 1) 两处误判的直接回归 ──────────────────────────────────


def test_500_mentioning_api_key_is_server_not_auth() -> None:
    """⭐ 核心回归：5xx 正文提到 api_key，必须判为可重试的 ServerError

    旧版行为：命中 `"key" in err_str` → ZhipuAuthError → 不重试不切 KEY。
    """
    e = Exception(
        "Error code: 500 - {'error': {'message': 'internal error while "
        "validating api_key', 'type': 'server_error'}}"
    )
    mapped = _map(e)
    assert isinstance(mapped, ZhipuServerError)
    assert not isinstance(mapped, ZhipuAuthError)


def test_429_mentioning_api_key_is_rate_limit_not_auth() -> None:
    """限流正文提到 api_key，必须判为限流（可重试 + 切 KEY）"""
    e = Exception(
        "Error code: 429 - {'error': {'message': 'api_key quota exceeded'}}"
    )
    assert isinstance(_map(e), ZhipuRateLimitError)


def test_generate_failure_is_not_rate_limit() -> None:
    """⭐ 核心回归：'generate' 含子串 'rate'，不能被误判为限流"""
    e = Exception("model failed to generate a response")
    mapped = _map(e)
    assert not isinstance(mapped, ZhipuRateLimitError)
    assert isinstance(mapped, ZhipuError)


def test_bad_model_name_is_not_auth() -> None:
    """远端表里模型版本填错 → 400/404，不可重试但**不是鉴权失败**

    关键：不能冒充 AuthError，否则会把 KEY 轮询逻辑短路掉。
    """
    for msg in (
        "Error code: 404 - {'error': {'message': 'model not found', "
        "'param': 'api_key'}}",
        "Error code: 400 - {'error': {'message': \"Invalid value for 'model'\"}}",
    ):
        mapped = _map(Exception(msg))
        assert isinstance(mapped, ZhipuError)
        assert not isinstance(mapped, ZhipuAuthError), msg
        assert not isinstance(mapped, ZhipuServerError), msg


def test_timeout_with_500ms_is_timeout_not_server() -> None:
    """'timed out after 500ms' 里的 500 不是状态码"""
    assert isinstance(_map(Exception("Request timed out after 500ms")), ZhipuTimeoutError)


# ─── 2) SDK status_code 优先 ────────────────────────────────


def _resp(code: int) -> httpx.Response:
    return httpx.Response(code, request=httpx.Request("POST", "https://x/y"))


@pytest.mark.parametrize("exc_cls, code, expected", [
    (openai.AuthenticationError, 401, ZhipuAuthError),
    (openai.PermissionDeniedError, 403, ZhipuAuthError),
    (openai.RateLimitError, 429, ZhipuRateLimitError),
    (openai.InternalServerError, 500, ZhipuServerError),
    (openai.InternalServerError, 503, ZhipuServerError),
    (openai.BadRequestError, 400, ZhipuError),
    (openai.NotFoundError, 404, ZhipuError),
])
def test_sdk_status_code_wins(exc_cls: Any, code: int, expected: type) -> None:
    """SDK 异常的 status_code 是权威依据，不看措辞"""
    e = exc_cls("api_key rate generate", response=_resp(code), body=None)
    mapped = _map(e)
    assert isinstance(mapped, expected)
    # 4xx 非鉴权类不得冒充 Auth / Server
    if code in (400, 404):
        assert not isinstance(mapped, (ZhipuAuthError, ZhipuServerError))


def test_sdk_timeout_error() -> None:
    e = openai.APITimeoutError(request=httpx.Request("POST", "https://x/y"))
    assert isinstance(_map(e), ZhipuTimeoutError)


def test_sdk_connection_error_is_retryable() -> None:
    """连接失败属临时故障，归为可重试的 ServerError"""
    e = openai.APIConnectionError(request=httpx.Request("POST", "https://x/y"))
    mapped = _map(e)
    assert isinstance(mapped, ZhipuServerError)
    assert not isinstance(mapped, ZhipuTimeoutError)


def test_status_408_is_timeout() -> None:
    e = Exception("Error code: 408 - request timeout at gateway")
    assert isinstance(_map(e), ZhipuTimeoutError)


# ─── 3) 旧行为不回退（原 8 个用例的等价断言）────────────────


@pytest.mark.parametrize("msg, expected", [
    ("Request timed out after 30s", ZhipuTimeoutError),
    ("Rate limit 429 exceeded", ZhipuRateLimitError),
    ("401 Unauthorized, invalid api key", ZhipuAuthError),
    ("500 Internal Server Error", ZhipuServerError),
    ("503 Service Unavailable", ZhipuServerError),
    ("504 Gateway error from upstream", ZhipuServerError),
    ("invalid api key provided", ZhipuAuthError),
])
def test_legacy_messages_unchanged(msg: str, expected: type) -> None:
    """措辞兜底路径必须保持原有分类，不能因收紧规则而回退"""
    assert isinstance(_map(Exception(msg)), expected)


def test_unknown_error_stays_generic() -> None:
    mapped = _map(Exception("Weird error"))
    assert isinstance(mapped, ZhipuError)
    assert not isinstance(mapped, (ZhipuServerError, ZhipuAuthError,
                                   ZhipuRateLimitError, ZhipuTimeoutError))


# ─── 4) 端到端：500+api_key 现在能触发切 KEY ────────────────


def _cfg(num_keys: int = 2) -> AIProviderConfig:
    return AIProviderConfig(
        type="zhipu",
        api_keys=[APIKey(env=f"K{i}", key=f"key_{i}_" + "x" * 30)
                  for i in range(1, num_keys + 1)],
        base_url="https://test.bigmodel.cn/api/paas/v4",
        model="GLM-4.6V",
        qpm_limit=60, max_concurrency=2, max_retries=1,
        retry_backoff=[0.001, 0.002], request_timeout_sec=5,
    )


def _ok() -> MagicMock:
    r = MagicMock()
    r.choices = [MagicMock(message=MagicMock(
        content='{"status": "正常", "reason": "ok"}'))]
    return r


def test_500_with_api_key_now_switches_key() -> None:
    """⭐ 真实后果验证：500 正文含 api_key 时应切 KEY 并成功

    旧版会判成 ZhipuAuthError 直接放弃 —— KEY 池形同虚设。
    """
    cfg = _cfg(2)
    k1, k2 = cfg.api_keys[0].key, cfg.api_keys[1].key
    boom = Exception(
        "Error code: 500 - {'error': {'message': 'upstream failure "
        "while checking api_key'}}"
    )
    per_key = {k1: [boom, boom], k2: [_ok()]}

    def factory(api_key: str = "", **kw: Any) -> MagicMock:
        c = MagicMock()
        c.chat.completions.create = MagicMock(side_effect=per_key.get(api_key, []))
        return c

    with patch.object(ai_base, "OpenAI", factory):
        p = ZhipuProvider(cfg)
        p._key_idx = 0
        p._client = ai_base.OpenAI(api_key=k1, base_url=cfg.base_url)
        result = p.analyze(b"fake", "prompt")

    assert result.status == "正常"
    assert p._key_idx == 1, "应已切到第 2 个 KEY"
