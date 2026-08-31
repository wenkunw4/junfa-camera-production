"""AI Provider 抽象层测试（限流、重试、JSON 解析、4 家厂商共用）

WHY: v2 把 v1 zhipu_client.py 重构成 ai_provider 抽象层，
     4 家厂商共用 BaseAIProvider 的限流/重试/解析逻辑。
     测试覆盖：令牌桶、重试路径、异常映射、JSON 解析降级、统计。

    本文件是 v1 test_zhipu_client.py 的升级版，保留 25+ 个核心 case。
"""
from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import pytest

from src.ai_provider import (
    AIResult,
    BaseAIProvider,
    ZhipuProvider,
)
from src.ai_provider.base import (
    STATUS_NO_IMAGE,
    STATUS_NORMAL,
    STATUS_UNCERTAIN,
    STATUS_VIOLATION,
)
from src.config import AIProviderConfig
from src.rate_limit import TokenBucket
from src.utils import (
    AIJSONError,
    ZhipuAuthError,
    ZhipuRateLimitError,
    ZhipuServerError,
    ZhipuTimeoutError,
)


# ─── Fixture ────────────────────────────────────────────────


@pytest.fixture
def cfg() -> AIProviderConfig:
    return AIProviderConfig(
        type="zhipu",
        api_key="test_key_" + "x" * 30,
        api_key_env="AI_API_KEY",
        base_url="https://test.bigmodel.cn/api/paas/v4",
        model="GLM-4.6V",
        qpm_limit=60,
        max_concurrency=2,
        max_retries=2,
        retry_backoff=[0.01, 0.02, 0.04],  # 加速测试
        request_timeout_sec=5,
    )


@pytest.fixture
def client(cfg: AIProviderConfig) -> ZhipuProvider:
    """用 ZhipuProvider 测 BaseAIProvider 的通用行为（4 家厂商共享）"""
    return ZhipuProvider(cfg)


# ─── 令牌桶单测 ────────────────────────────────────────────


def test_token_bucket_initial_capacity() -> None:
    """令牌桶初始化满桶"""
    b = TokenBucket(capacity=10, refill_rate=1.0)
    assert b.available() == 10.0


def test_token_bucket_acquire_decreases() -> None:
    """取令牌后剩余减少"""
    b = TokenBucket(capacity=10, refill_rate=0.1)
    assert b.acquire(blocking=False) is True
    assert b.available() < 10.0


def test_token_bucket_exhausted_blocks() -> None:
    """桶空时 acquire(blocking=False) 立刻返回 False"""
    b = TokenBucket(capacity=1, refill_rate=0.0001)
    assert b.acquire(blocking=False) is True
    assert b.acquire(blocking=False) is False


def test_token_bucket_refill_over_time() -> None:
    """等待后令牌补充"""
    b = TokenBucket(capacity=10, refill_rate=10.0)  # 10 个/秒
    b._tokens = 0
    b._last_refill = time.monotonic() - 0.2  # 200ms 前
    b.acquire(blocking=False)  # 触发 refill
    assert b.available() >= 1.0  # 200ms 内补充 ≥ 2 个


def test_token_bucket_timeout() -> None:
    """桶空时 acquire(blocking=True, timeout=...) 超时返回 False"""
    b = TokenBucket(capacity=1, refill_rate=0.0001)
    b.acquire(blocking=False)  # 消耗唯一令牌
    t0 = time.monotonic()
    result = b.acquire(blocking=True, timeout=0.05)
    elapsed = time.monotonic() - t0
    assert result is False
    assert elapsed < 0.2  # 不应等待太久


# ─── 解析逻辑 ──────────────────────────────────────────────


def test_parse_response_normal(client: BaseAIProvider) -> None:
    """解析正常 JSON"""
    content = '{"status": "正常", "reason": "现场无异常"}'
    r = client._parse_response(content)
    assert r.status == STATUS_NORMAL
    assert r.reason == "现场无异常"
    assert r.raw == content


def test_parse_response_violation(client: BaseAIProvider) -> None:
    """解析违规 JSON"""
    content = '{"status": "违规", "reason": "发现垃圾"}'
    r = client._parse_response(content)
    assert r.status == STATUS_VIOLATION


def test_parse_response_uncertain(client: BaseAIProvider) -> None:
    """解析无法判断"""
    content = '{"status": "无法判断", "reason": "图片模糊"}'
    r = client._parse_response(content)
    assert r.status == STATUS_UNCERTAIN


def test_parse_response_no_image(client: BaseAIProvider) -> None:
    """解析无相关图像"""
    content = '{"status": "无相关图像", "reason": "画面无目标"}'
    r = client._parse_response(content)
    assert r.status == STATUS_NO_IMAGE


def test_parse_response_json_decode_error(client: BaseAIProvider) -> None:
    """BUG 45: 完全空字符串才抛 AIJSONError, 其他非 JSON 走容错降级"""
    with pytest.raises(AIJSONError):
        client._parse_response("")


def test_parse_response_non_dict(client: BaseAIProvider) -> None:
    """BUG 45: 数组 JSON 走容错降级（提取不出 reason 仍返回"无法判断"）"""
    # 数组没有 reason 字段, fallback 返回 status=无法判断 + reason=数组内容
    r = client._parse_response("[1, 2, 3]")
    assert r.status == STATUS_UNCERTAIN  # 保守降级
    assert "1" in r.reason or "2" in r.reason  # 数组内容被包进 reason


def test_parse_response_unknown_status_normalized(client: BaseAIProvider) -> None:
    """未知 status 归一化为"无法判断"（防御性编程）"""
    content = '{"status": "这是啥", "reason": "测试"}'
    r = client._parse_response(content)
    assert r.status == STATUS_UNCERTAIN


# ─── 异常映射（openai SDK → 我们的异常）─────────────────────


def test_map_exception_timeout() -> None:
    exc = Exception("Request timed out after 30s")
    mapped = BaseAIProvider._map_exception(exc)
    assert isinstance(mapped, ZhipuTimeoutError)


def test_map_exception_rate_limit() -> None:
    exc = Exception("Rate limit 429 exceeded")
    mapped = BaseAIProvider._map_exception(exc)
    assert isinstance(mapped, ZhipuRateLimitError)


def test_map_exception_auth() -> None:
    exc = Exception("401 Unauthorized, invalid api key")
    mapped = BaseAIProvider._map_exception(exc)
    assert isinstance(mapped, ZhipuAuthError)


def test_map_exception_server_5xx() -> None:
    exc = Exception("500 Internal Server Error")
    mapped = BaseAIProvider._map_exception(exc)
    assert isinstance(mapped, ZhipuServerError)


def test_map_exception_unknown() -> None:
    exc = Exception("Weird error")
    mapped = BaseAIProvider._map_exception(exc)
    from src.utils import ZhipuError
    assert isinstance(mapped, ZhipuError)
    assert not isinstance(mapped, ZhipuServerError)


# ─── 重试逻辑（mock openai 客户端）─────────────────────────


def test_call_with_retry_success_first_try(client: BaseAIProvider) -> None:
    """第一次就成功"""
    mock_resp = MagicMock()
    mock_resp.choices = [MagicMock(message=MagicMock(content='{"status": "正常", "reason": "ok"}'))]
    with patch.object(client._client.chat.completions, "create", return_value=mock_resp):
        r = client._call_with_retry(b"fake_img_bytes", "prompt", timeout=5.0)
    assert r.status == STATUS_NORMAL


def test_call_with_retry_recovers_from_429(client: BaseAIProvider) -> None:
    """429 后重试成功"""
    fail_exc = Exception("429 rate limit")
    success_resp = MagicMock()
    success_resp.choices = [MagicMock(message=MagicMock(content='{"status": "违规", "reason": "x"}'))]
    with patch.object(
        client._client.chat.completions, "create",
        side_effect=[fail_exc, success_resp],
    ):
        r = client._call_with_retry(b"fake", "prompt", timeout=5.0)
    assert r.status == STATUS_VIOLATION


def test_call_with_retry_gives_up_on_429(client: BaseAIProvider) -> None:
    """429 重试 max_retries 次后仍失败"""
    fail_exc = Exception("429 rate limit")
    with patch.object(
        client._client.chat.completions, "create",
        side_effect=fail_exc,
    ):
        with pytest.raises(ZhipuRateLimitError):
            client._call_with_retry(b"fake", "prompt", timeout=5.0)


def test_call_with_retry_no_retry_on_json_error(client: BaseAIProvider) -> None:
    """BUG 45: 非 JSON 走容错降级（返回 AIResult status=无法判断）, 不重试

    v2 原本: 任意非 JSON 都抛 AIJSONError, 不重试.
    BUG 45 修法: 非 JSON 走 fallback 提取 reason/status, 仍只调一次不重试.
    """
    mock_resp = MagicMock()
    mock_resp.choices = [MagicMock(message=MagicMock(content="not a json at all"))]
    with patch.object(
        client._client.chat.completions, "create", return_value=mock_resp,
    ) as mock_create:
        # BUG 45: 不再抛 AIJSONError, 走容错降级返回 status=无法判断
        r = client._call_with_retry(b"fake", "prompt", timeout=5.0)
    assert r.status == STATUS_UNCERTAIN  # 保守降级
    assert mock_create.call_count == 1  # 只调一次不重试


def test_call_with_retry_no_retry_on_auth_error(client: BaseAIProvider) -> None:
    """鉴权失败不重试"""
    auth_exc = Exception("401 invalid key")
    with patch.object(
        client._client.chat.completions, "create", side_effect=auth_exc,
    ) as mock_create:
        with pytest.raises(ZhipuAuthError):
            client._call_with_retry(b"fake", "prompt", timeout=5.0)
    assert mock_create.call_count == 1


# ─── 业务工具方法 ──────────────────────────────────────────


def test_treat_as_normal(client: BaseAIProvider) -> None:
    """保守策略：不确定的状态按正常处理

    treat_as_normal 只检查 "无法判断" / "无相关图像" 这两种不确定状态；
    "正常" 本身不需要转换。
    """
    assert client.treat_as_normal(STATUS_UNCERTAIN) is True
    assert client.treat_as_normal(STATUS_NO_IMAGE) is True
    assert client.treat_as_normal(STATUS_VIOLATION) is False
    # "正常" 不在转换范围内（本身已是正常）
    assert client.treat_as_normal(STATUS_NORMAL) is False


# ─── 统计 ─────────────────────────────────────────────────


def test_stats_increments_on_success(client: BaseAIProvider) -> None:
    mock_resp = MagicMock()
    mock_resp.choices = [MagicMock(message=MagicMock(content='{"status": "正常", "reason": "ok"}'))]
    with patch.object(client._client.chat.completions, "create", return_value=mock_resp):
        client.analyze(b"fake", "prompt")
    s = client.get_stats()
    assert s["total"] == 1
    assert s["success"] == 1
    assert s["failed"] == 0
    assert s["success_rate"] == 1.0
    # v2 增强：get_stats() 包含 provider_type 字段
    assert s["provider_type"] == "zhipu"


def test_stats_records_failures(client: BaseAIProvider) -> None:
    fail_exc = Exception("500 server error")
    with patch.object(
        client._client.chat.completions, "create", side_effect=fail_exc,
    ):
        with pytest.raises(ZhipuServerError):
            client.analyze(b"fake", "prompt")
    s = client.get_stats()
    # max_retries=2，所以 total=1 (初始) + 2 (重试) = 3 次调用
    assert s["total"] == 3
    assert s["success"] == 0
    assert s["failed"] == 3


# ─── v2 新增：AIResult 数据类 ──────────────────────────────


def test_ai_result_dataclass_fields() -> None:
    """AIResult 必须有 status / reason / raw 三个字段（reference §3.4）"""
    r = AIResult(status="正常", reason="ok", raw='{"status": "正常", "reason": "ok"}')
    assert r.status == "正常"
    assert r.reason == "ok"
    assert r.raw == '{"status": "正常", "reason": "ok"}'


# ─── v2 新增：analyze 公开接口 ─────────────────────────────


def test_analyze_public_entry_point(client: BaseAIProvider) -> None:
    """v2 公开方法 analyze() 替代 v1 的 analyze_image()"""
    mock_resp = MagicMock()
    mock_resp.choices = [MagicMock(message=MagicMock(content='{"status": "违规", "reason": "x"}'))]
    with patch.object(client._client.chat.completions, "create", return_value=mock_resp):
        r = client.analyze(b"fake", "prompt")
    assert isinstance(r, AIResult)
    assert r.status == STATUS_VIOLATION
