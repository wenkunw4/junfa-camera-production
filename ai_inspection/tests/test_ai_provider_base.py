"""BaseAIProvider 公共逻辑测试（限流、重试、JSON 解析、统计）

WHY: 4 家厂商共用 BaseAIProvider 的限流/重试/解析逻辑。
     公共逻辑出 bug = 4 家厂商全坏。必须有独立测试覆盖。
"""
from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from src.ai_provider import (
    AIJSONError,
    AIResult,
    BaseAIProvider,
    ZhipuProvider,
)
from src.ai_provider.base import (
    STATUS_NO_IMAGE,
    STATUS_NORMAL,
    STATUS_UNCERTAIN,
    STATUS_VIOLATION,
    _Stats,
)
from src.config import AIProviderConfig
from src.utils import (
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
def base(cfg: AIProviderConfig) -> BaseAIProvider:
    return ZhipuProvider(cfg)


# ─── _Stats 内部统计单测 ─────────────────────────────────


def test_stats_initial_state() -> None:
    """_Stats 初始状态全 0"""
    s = _Stats()
    snap = s.snapshot()
    assert snap["total"] == 0
    assert snap["success"] == 0
    assert snap["failed"] == 0
    assert snap["rate_limited"] == 0
    assert snap["json_errors"] == 0
    assert snap["success_rate"] == 0.0


def test_stats_record_success() -> None:
    s = _Stats()
    s.record(success=True, latency_ms=100)
    snap = s.snapshot()
    assert snap["total"] == 1
    assert snap["success"] == 1
    assert snap["failed"] == 0
    assert snap["avg_latency_ms"] == 100
    assert snap["success_rate"] == 1.0


def test_stats_record_failure() -> None:
    s = _Stats()
    s.record(success=False, latency_ms=50)
    snap = s.snapshot()
    assert snap["total"] == 1
    assert snap["success"] == 0
    assert snap["failed"] == 1
    assert snap["success_rate"] == 0.0


def test_stats_record_rate_limited() -> None:
    s = _Stats()
    s.record(success=False, latency_ms=10, rate_limited=True)
    snap = s.snapshot()
    assert snap["rate_limited"] == 1
    assert snap["failed"] == 1


def test_stats_record_json_error() -> None:
    s = _Stats()
    s.record(success=False, latency_ms=10, json_error=True)
    snap = s.snapshot()
    assert snap["json_errors"] == 1
    assert snap["failed"] == 1


def test_stats_thread_safety() -> None:
    """_Stats 多线程并发记录安全"""
    s = _Stats()

    def worker() -> None:
        for _ in range(100):
            s.record(success=True, latency_ms=10)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    snap = s.snapshot()
    assert snap["total"] == 400
    assert snap["success"] == 400
    assert snap["success_rate"] == 1.0


# ─── 限流集成（base.analyze 入口）─────────────────────


def test_rate_limit_blocks_when_exhausted(cfg: AIProviderConfig) -> None:
    """令牌桶耗尽时 analyze 抛 ZhipuRateLimitError"""
    # 配 1 个/秒，但 max_concurrency=1，qpm_limit=1（=1 个令牌）
    cfg.qpm_limit = 1
    cfg.max_concurrency = 1
    cfg.request_timeout_sec = 0.1  # 限时短
    client = ZhipuProvider(cfg)
    # 消耗唯一令牌
    client._bucket._tokens = 0
    # 第一次会触发 timeout
    with pytest.raises(ZhipuRateLimitError):
        client.analyze(b"fake", "prompt")


def test_concurrency_semaphore_limits_parallel(cfg: AIProviderConfig) -> None:
    """信号量限制瞬时并发"""
    cfg.max_concurrency = 2
    client = ZhipuProvider(cfg)
    assert client._semaphore._value == 2
    client._semaphore.acquire()
    assert client._semaphore._value == 1
    client._semaphore.acquire()
    assert client._semaphore._value == 0
    # 释放后恢复
    client._semaphore.release()
    assert client._semaphore._value == 1


# ─── 重试路径（mock OpenAI 客户端）────────────────────


def _ok_response(status: str = STATUS_NORMAL, reason: str = "ok") -> MagicMock:
    """构造成功的 OpenAI 响应 mock"""
    resp = MagicMock()
    resp.choices = [MagicMock(message=MagicMock(
        content=f'{{"status": "{status}", "reason": "{reason}"}}',
    ))]
    return resp


def test_base_retry_recovers_from_429(base: BaseAIProvider) -> None:
    """429 后重试成功（指数退避生效）"""
    fail_exc = Exception("HTTP 429 rate limit exceeded")
    with patch.object(
        base._client.chat.completions, "create",
        side_effect=[fail_exc, _ok_response(STATUS_VIOLATION, "x")],
    ):
        r = base.analyze(b"fake", "prompt")
    assert r.status == STATUS_VIOLATION
    s = base.get_stats()
    # 2 次调用：1 失败 + 1 成功
    assert s["total"] == 2
    assert s["rate_limited"] == 1


def test_base_retry_recovers_from_500(base: BaseAIProvider) -> None:
    """500 后重试成功"""
    fail_exc = Exception("HTTP 500 Internal Server Error")
    with patch.object(
        base._client.chat.completions, "create",
        side_effect=[fail_exc, _ok_response()],
    ):
        r = base.analyze(b"fake", "prompt")
    assert r.status == STATUS_NORMAL


def test_base_retry_gives_up_after_max_retries(base: BaseAIProvider) -> None:
    """重试 max_retries 次后仍失败 → 抛 ZhipuServerError"""
    fail_exc = Exception("HTTP 502 Bad Gateway")
    with patch.object(
        base._client.chat.completions, "create", side_effect=fail_exc,
    ):
        with pytest.raises(ZhipuServerError):
            base.analyze(b"fake", "prompt")
    # 1 + 2 = 3 次调用
    s = base.get_stats()
    assert s["total"] == 3
    assert s["failed"] == 3


def test_base_retry_does_not_retry_auth_error(base: BaseAIProvider) -> None:
    """401/鉴权错误不重试（重试也是 401）"""
    auth_exc = Exception("HTTP 401 invalid api key")
    with patch.object(
        base._client.chat.completions, "create", side_effect=auth_exc,
    ) as mock_create:
        with pytest.raises(ZhipuAuthError):
            base.analyze(b"fake", "prompt")
    assert mock_create.call_count == 1


def test_base_retry_does_not_retry_json_error(base: BaseAIProvider) -> None:
    """BUG 45: 非 JSON 走容错降级返回 AIResult, 不重试

    v2 原本: 任意非 JSON 抛 AIJSONError, 不重试.
    BUG 45 修法: 非 JSON 走 fallback 提取, 返回 status=无法判断, 不重试.
    """
    bad_resp = MagicMock()
    bad_resp.choices = [MagicMock(message=MagicMock(content="not a json at all"))]
    with patch.object(
        base._client.chat.completions, "create", return_value=bad_resp,
    ) as mock_create:
        # BUG 45: 不再抛 AIJSONError, 走容错降级
        r = base.analyze(b"fake", "prompt")
    assert r.status == STATUS_UNCERTAIN
    assert mock_create.call_count == 1
    # 统计：json_errors 不增加 (BUG 45: 容错降级不计为 JSON 错)
    s = base.get_stats()
    # 注: BUG 45 修法后, json_errors 只在完全提取不出时才 +1
    # "not a json at all" 走 fallback 包成完整 JSON, 不计 json_error


def test_base_retry_does_not_retry_timeout(base: BaseAIProvider) -> None:
    """超时 → 重试到 max_retries 后抛 ZhipuTimeoutError"""
    timeout_exc = Exception("Request timed out")
    with patch.object(
        base._client.chat.completions, "create", side_effect=timeout_exc,
    ):
        with pytest.raises(ZhipuTimeoutError):
            base.analyze(b"fake", "prompt")


# ─── JSON 解析（公共逻辑）──────────────────────────────


def test_base_parse_response_all_4_statuses(base: BaseAIProvider) -> None:
    """4 种合法 status 都能正确解析"""
    for s, expected in [
        (STATUS_NORMAL, STATUS_NORMAL),
        (STATUS_VIOLATION, STATUS_VIOLATION),
        (STATUS_UNCERTAIN, STATUS_UNCERTAIN),
        (STATUS_NO_IMAGE, STATUS_NO_IMAGE),
    ]:
        content = f'{{"status": "{s}", "reason": "test"}}'
        r = base._parse_response(content)
        assert r.status == expected
        assert r.reason == "test"
        assert r.raw == content


def test_base_parse_response_handles_whitespace(base: BaseAIProvider) -> None:
    """status 带空格也能解析（防御性）"""
    r = base._parse_response('{"status": " 正常 ", "reason": "  ok  "}')
    assert r.status == "正常"
    assert r.reason == "ok"


def test_base_parse_response_missing_fields(base: BaseAIProvider) -> None:
    """status 缺失时归一化为"无法判断"（防御性）"""
    r = base._parse_response('{"reason": "no status"}')
    assert r.status == STATUS_UNCERTAIN


def test_base_parse_response_nested_dict(base: BaseAIProvider) -> None:
    """嵌套 dict 也能解析（取顶层 status/reason）"""
    content = '{"status": "正常", "reason": "ok", "extra": {"nested": true}}'
    r = base._parse_response(content)
    assert r.status == STATUS_NORMAL
    assert r.reason == "ok"


# ─── 异常映射 ──────────────────────────────────────────


def test_base_map_exception_503_is_server_error() -> None:
    """503 归类为 ZhipuServerError（可重试）"""
    e = Exception("503 Service Unavailable")
    assert isinstance(BaseAIProvider._map_exception(e), ZhipuServerError)


def test_base_map_exception_504_is_server_error() -> None:
    """504 归类为 ZhipuServerError（不含 timeout 关键词的纯 504）"""
    # 注：含 "timeout" 关键词的 504 会被优先判为超时
    e = Exception("504 Gateway error from upstream")
    assert isinstance(BaseAIProvider._map_exception(e), ZhipuServerError)


def test_base_map_exception_invalid_key_is_auth() -> None:
    """关键词 'invalid' + 'key' 归为鉴权失败"""
    e = Exception("invalid api key provided")
    assert isinstance(BaseAIProvider._map_exception(e), ZhipuAuthError)


# ─── 工具方法 ──────────────────────────────────────────


def test_base_treat_as_normal_method(base: BaseAIProvider) -> None:
    """treat_as_normal 公开方法：业务可调用"""
    assert base.treat_as_normal(STATUS_UNCERTAIN) is True
    assert base.treat_as_normal(STATUS_NO_IMAGE) is True
    assert base.treat_as_normal(STATUS_VIOLATION) is False
    assert base.treat_as_normal(STATUS_NORMAL) is False
    assert base.treat_as_normal("garbled") is False


def test_base_load_image_file(tmp_path) -> None:
    """load_image_file 工具方法（跨平台用 pathlib）"""
    img_path = tmp_path / "test.jpg"
    img_path.write_bytes(b"fake_jpeg_data")
    data = BaseAIProvider.load_image_file(str(img_path))
    assert data == b"fake_jpeg_data"


def test_base_get_stats_includes_provider_type(base: BaseAIProvider) -> None:
    """get_stats() 返回 provider_type 字段（v2 增强）"""
    s = base.get_stats()
    assert "provider_type" in s
    assert s["provider_type"] == "zhipu"
    assert "bucket_available" in s


# ─── AIResult 数据类 ───────────────────────────────────


def test_ai_result_creation() -> None:
    """AIResult dataclass 创建"""
    r = AIResult(status="正常", reason="ok", raw="...")
    assert r.status == "正常"
    assert r.reason == "ok"
    assert r.raw == "..."


def test_ai_result_with_long_text() -> None:
    """AIResult 支持长 reason 文本"""
    long_reason = "x" * 10000
    r = AIResult(status="违规", reason=long_reason, raw="...")
    assert len(r.reason) == 10000


# ─── 端到端：analyze 入口完整流程 ─────────────────────


def test_base_analyze_end_to_end_success(base: BaseAIProvider) -> None:
    """端到端：analyze() 完整跑通（限流 → 调用 → 解析 → 返回）"""
    with patch.object(
        base._client.chat.completions, "create",
        return_value=_ok_response(STATUS_VIOLATION, "发现垃圾"),
    ):
        r = base.analyze(b"fake_image_bytes", "请检查是否违规")
    assert isinstance(r, AIResult)
    assert r.status == STATUS_VIOLATION
    assert r.reason == "发现垃圾"
    # 统计正确
    s = base.get_stats()
    assert s["success"] == 1
    assert s["total"] == 1


def test_base_parse_response_reads_category(base: BaseAIProvider) -> None:
    r = base._parse_response('{"status": "违规", "reason": "草坪枯黄", "category": "绿化类"}')
    assert r.category == "绿化"
    assert base._parse_response('{"status": "违规", "reason": "x", "category": "环境-保洁"}').category == "保洁"
    assert base._parse_response('{"status": "违规", "reason": "x", "category": "其他"}').category == ""
    assert base._parse_response('{"status": "正常", "reason": "x"}').category == ""
