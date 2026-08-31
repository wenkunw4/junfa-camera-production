"""v2.4 KEY 切换测试（429/5xx 触发切 KEY，所有 KEY 失败 → AllKeysExhaustedError）

WHY: 60+ 小区共享 N 个 KEY 时，单 KEY 偶发 429/5xx 不应阻塞业务。
     BaseAIProvider 必须：
     1. 429 触发切下个 KEY（轮询）
     2. 5xx 触发切下个 KEY
     3. 所有 KEY 都失败 → 抛 AllKeysExhaustedError（快速失败，不无限重试）

业务约束：单 KEY 模式（v2.3 行为）保持兼容 —— 仍抛原异常（ZhipuRateLimitError / ZhipuServerError）。

⚠️ 测试 mock 技巧：因为 BaseAIProvider 在切 KEY 时会创建**新的** OpenAI client，
   所以不能只 patch `provider._client.chat.completions.create`（patch 会留在旧 client 上）。
   必须 mock `OpenAI` 工厂类，让每次新 client 都返回带 side_effect 的 mock。
"""
from __future__ import annotations

import threading
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from src.ai_provider import AllKeysExhaustedError
from src.ai_provider import base as ai_base
from src.ai_provider.base import STATUS_UNCERTAIN
from src.ai_provider.zhipu import ZhipuProvider
from src.config import AIProviderConfig, APIKey
from src.utils import (
    ZhipuAuthError,
    ZhipuRateLimitError,
    ZhipuServerError,
)


# ─── Fixture ────────────────────────────────────────────────


def _make_multi_key_cfg(num_keys: int = 3, **kwargs: Any) -> AIProviderConfig:
    keys = [
        APIKey(env=f"ZHIPU_KEY_{i}", key=f"key_{i}_" + "x" * 30)
        for i in range(1, num_keys + 1)
    ]
    defaults: dict[str, Any] = dict(
        type="zhipu",
        base_url="https://test.bigmodel.cn/api/paas/v4",
        model="GLM-4.6V",
        qpm_limit=60,
        max_concurrency=2,
        max_retries=1,  # 加速测试：1 次重试后切 KEY
        retry_backoff=[0.001, 0.002, 0.004],
        request_timeout_sec=5,
    )
    defaults.update(kwargs)
    return AIProviderConfig(api_keys=keys, **defaults)


def _ok_response(status: str = "正常", reason: str = "ok") -> MagicMock:
    resp = MagicMock()
    resp.choices = [MagicMock(message=MagicMock(
        content=f'{{"status": "{status}", "reason": "{reason}"}}',
    ))]
    return resp


def _patch_openai_factory(per_key_side_effects: dict | list) -> Any:
    """mock OpenAI 工厂：每个新 client 的 chat.completions.create 都有 side_effect

    关键：BaseAIProvider 切 KEY 时会 OpenAI(api_key=...) 创建新 client。
    patch.object(ai_base, "OpenAI", factory) 让工厂每次都返回带 side_effect 的 mock。

    per_key_side_effects 可传：
    - list: 所有 KEY 共享同一组 side_effects（按调用顺序消耗）
    - dict: 按 api_key 区分，每 KEY 独立 side_effects 列表
    """
    def factory(api_key: str = "", **kwargs: Any) -> MagicMock:
        mock_client = MagicMock()
        mock_client.api_key = api_key
        if isinstance(per_key_side_effects, dict):
            # 按 KEY 选 side_effects
            se = per_key_side_effects.get(api_key, [])
        else:
            se = per_key_side_effects
        mock_client.chat.completions.create = MagicMock(side_effect=se)
        return mock_client

    return patch.object(ai_base, "OpenAI", factory)


# ─── test_switch_key_on_429 ───────────────────────────────


def test_switch_key_on_429() -> None:
    """429 后切下个 KEY 成功

    业务场景：KEY_1 触发限流 → 切到 KEY_2 重试 → 成功
    """
    cfg = _make_multi_key_cfg(num_keys=3)
    fail_exc = Exception("HTTP 429 rate limit")
    # KEY_1 只限流 2 次后切走（1 初始 + 1 重试）
    # KEY_2 走 mock 返回成功
    key1 = cfg.api_keys[0].key
    key2 = cfg.api_keys[1].key
    per_key = {
        key1: [fail_exc, fail_exc],      # 限流 2 次
        key2: [_ok_response("违规", "x")],  # 成功
        cfg.api_keys[2].key: [],         # 用不到
    }
    with _patch_openai_factory(per_key):
        provider = ZhipuProvider(cfg)
        # 强制选 KEY_1：设 idx + 重建 client
        provider._key_idx = 0
        provider._client = ai_base.OpenAI(
            api_key=key1, base_url=provider._cfg.base_url,
        )
        r = provider.analyze(b"fake", "prompt")
    assert r.status == "违规"
    # 切到 KEY_2
    assert provider._key_idx == 1


def test_switch_key_on_5xx() -> None:
    """5xx 后切下个 KEY 成功

    业务场景：KEY_1 触发 502 → 切到 KEY_2 重试 → 成功
    """
    cfg = _make_multi_key_cfg(num_keys=3)
    fail_exc = Exception("HTTP 502 Bad Gateway")
    key1 = cfg.api_keys[0].key
    key2 = cfg.api_keys[1].key
    per_key = {
        key1: [fail_exc, fail_exc],
        key2: [_ok_response("正常", "ok")],
        cfg.api_keys[2].key: [],
    }
    with _patch_openai_factory(per_key):
        provider = ZhipuProvider(cfg)
        provider._key_idx = 0
        provider._client = ai_base.OpenAI(
            api_key=key1, base_url=provider._cfg.base_url,
        )
        r = provider.analyze(b"fake", "prompt")
    assert r.status == "正常"
    # 切到 KEY_2
    assert provider._key_idx == 1


# ─── test_exhausted_all_keys_raises ─────────────────────────


def test_exhausted_all_keys_raises() -> None:
    """所有 KEY 都失败 → 抛 AllKeysExhaustedError"""
    cfg = _make_multi_key_cfg(num_keys=3)
    fail_exc = Exception("HTTP 503 Service Unavailable")
    # 3 KEY × (1 重试 + 1 初始) = 6 次调用
    side_effects = [fail_exc] * 10
    with _patch_openai_factory(side_effects):
        provider = ZhipuProvider(cfg)
        with pytest.raises(AllKeysExhaustedError) as exc_info:
            provider.analyze(b"fake", "prompt")
    # 异常信息应包含类型名 + 原始错误
    assert "zhipu" in str(exc_info.value)
    assert "503" in str(exc_info.value) or "5xx" in str(exc_info.value)


def test_single_key_exhausts_preserves_original_error() -> None:
    """单 KEY 模式（v2.3 行为）：仍抛原异常（向后兼容）"""
    cfg = AIProviderConfig(
        type="zhipu",
        api_key="single_key_" + "x" * 30,
        api_key_env="AI_API_KEY",
        base_url="https://test.bigmodel.cn/api/paas/v4",
        model="GLM-4.6V",
        qpm_limit=60,
        max_concurrency=2,
        max_retries=2,
        retry_backoff=[0.001, 0.002, 0.004],
        request_timeout_sec=5,
    )
    fail_exc = Exception("HTTP 500 Internal Server Error")
    with _patch_openai_factory([fail_exc] * 5):
        provider = ZhipuProvider(cfg)
        with pytest.raises(ZhipuServerError):  # 仍是原异常（兼容）
            provider.analyze(b"fake", "prompt")


def test_single_key_429_raises_rate_limit_error() -> None:
    """单 KEY 模式 + 429 → 抛 ZhipuRateLimitError（兼容 v2.3）"""
    cfg = AIProviderConfig(
        type="zhipu",
        api_key="single_key_" + "x" * 30,
        api_key_env="AI_API_KEY",
        base_url="https://test.bigmodel.cn/api/paas/v4",
        model="GLM-4.6V",
        qpm_limit=60,
        max_concurrency=2,
        max_retries=2,
        retry_backoff=[0.001, 0.002, 0.004],
        request_timeout_sec=5,
    )
    fail_exc = Exception("HTTP 429 rate limit exceeded")
    with _patch_openai_factory([fail_exc] * 5):
        provider = ZhipuProvider(cfg)
        with pytest.raises(ZhipuRateLimitError):  # 兼容：仍是 RateLimitError
            provider.analyze(b"fake", "prompt")


# ─── 额外：超时和 JSON 错误的 KEY 切换行为 ─────────────


def test_timeout_does_not_switch_key() -> None:
    """超时只在当前 KEY 上重试，不切 KEY（可能是网络抖动）"""
    cfg = _make_multi_key_cfg(num_keys=3)
    timeout_exc = Exception("Request timed out")
    side_effects = [
        timeout_exc, _ok_response(),  # KEY_X: 1 超时 + 1 重试成功
    ]
    with _patch_openai_factory(side_effects):
        provider = ZhipuProvider(cfg)
        # 强制选 KEY_1，便于断言 KEY 没切
        provider._key_idx = 0
        r = provider.analyze(b"fake", "prompt")
    assert r.status == "正常"
    # KEY 没切（超时是网络问题）
    assert provider._key_idx == 0


def test_json_error_does_not_switch_key() -> None:
    """BUG 45: 非 JSON 走容错降级, 不切 KEY（prompt 问题，换 KEY 也没用）"""
    cfg = _make_multi_key_cfg(num_keys=3)
    bad_resp = MagicMock()
    bad_resp.choices = [MagicMock(message=MagicMock(content="not a json at all"))]
    with _patch_openai_factory([bad_resp]):
        provider = ZhipuProvider(cfg)
        provider._key_idx = 0
        # BUG 45: 不再抛 AIJSONError, 走容错降级返回 status=无法判断
        r = provider.analyze(b"fake", "prompt")
    assert r.status == STATUS_UNCERTAIN
    # KEY 没切
    assert provider._key_idx == 0


def test_auth_error_does_not_switch_key() -> None:
    """鉴权错误不切 KEY（KEY 本身错了）"""
    cfg = _make_multi_key_cfg(num_keys=3)
    auth_exc = Exception("HTTP 401 invalid api key")
    with _patch_openai_factory([auth_exc]):
        provider = ZhipuProvider(cfg)
        provider._key_idx = 0
        with pytest.raises(ZhipuAuthError):
            provider.analyze(b"fake", "prompt")
    # KEY 没切
    assert provider._key_idx == 0


# ─── 额外：KEY 切换并发安全 ──────────────────────────────


def test_next_key_thread_safe() -> None:
    """_next_key 在并发调用下保持 key_pool 索引在合法范围内"""
    cfg = _make_multi_key_cfg(num_keys=3)
    with _patch_openai_factory([_ok_response()]):
        provider = ZhipuProvider(cfg)
        pool_size = provider.get_key_pool_size()
        seen_keys: set[str] = set()
        errors: list[Exception] = []

        def worker() -> None:
            try:
                for _ in range(50):
                    new_key = provider._next_key()
                    seen_keys.add(new_key)
                    # 关键：key_idx 必须始终在 [0, pool_size) 范围
                    assert 0 <= provider._key_idx < pool_size
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert errors == []
    # 三个 KEY 都出现过
    assert len(seen_keys) == 3


# ─── 额外：切换 KEY 后 OpenAI client 也换 ─────────────────


def test_switch_key_rebuilds_openai_client() -> None:
    """切 KEY 后 _client 的 api_key 也要变"""
    cfg = _make_multi_key_cfg(num_keys=3)
    with _patch_openai_factory([_ok_response()]):
        provider = ZhipuProvider(cfg)
        # 强制选 KEY_1（重新创建 client）
        provider._key_idx = 0
        # 重建 client（手动调用 _init_key_idx 同款逻辑）
        provider._client = ai_base.OpenAI(
            api_key=provider._key_pool[0], base_url=provider._cfg.base_url,
        )
        initial_client_key = provider._client.api_key
        assert initial_client_key == cfg.api_keys[0].key
        # 切到下个 KEY
        new_key = provider._next_key()
        assert new_key == cfg.api_keys[1].key
        assert new_key != initial_client_key
        # client 也换
        assert provider._client.api_key == new_key
