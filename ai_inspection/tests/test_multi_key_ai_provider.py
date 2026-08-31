"""v2.4 多 KEY 池测试（启动随机选 / 限流器独立 / 信号量独立）

WHY: 60+ 小区部署共享 N 个 KEY 时，BaseAIProvider 必须：
     1. 启动时随机选 1 个 KEY（概率均分）
     2. 限流器 / 信号量按 KEY 独立（一个 KEY 限流不影响其他）
     3. 单 KEY 模式向后兼容（api_key_env 仍可用）

业务约束：v2.3 的 194 个测试全保留，本文件加 ≥5 个新 case。
"""
from __future__ import annotations

import threading
import time
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from src.ai_provider import (
    AllKeysExhaustedError,
    BaseAIProvider,
    ZhipuProvider,
)
from src.config import AIProviderConfig, APIKey
from src.rate_limit import TokenBucket


# ─── Fixture ────────────────────────────────────────────────


def _make_multi_key_cfg(num_keys: int = 3, **kwargs: Any) -> AIProviderConfig:
    """构造多 KEY 配置（n 个 ZHIPU_KEY_n）"""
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
        max_retries=2,
        retry_backoff=[0.01, 0.02, 0.04],
        request_timeout_sec=5,
    )
    defaults.update(kwargs)
    return AIProviderConfig(api_keys=keys, **defaults)


def _make_single_key_cfg(**kwargs: Any) -> AIProviderConfig:
    """构造单 KEY 配置（兼容 v2.3）"""
    defaults: dict[str, Any] = dict(
        type="zhipu",
        api_key="single_key_" + "x" * 30,
        api_key_env="AI_API_KEY",
        base_url="https://test.bigmodel.cn/api/paas/v4",
        model="GLM-4.6V",
        qpm_limit=60,
        max_concurrency=2,
        max_retries=2,
        retry_backoff=[0.01, 0.02, 0.04],
        request_timeout_sec=5,
    )
    defaults.update(kwargs)
    return AIProviderConfig(**defaults)


# ─── test_load_multi_key_config ─────────────────────────────


def test_load_multi_key_config() -> None:
    """AIProviderConfig 接受多 KEY 列表，get_all_keys 返回全部"""
    cfg = _make_multi_key_cfg(num_keys=3)
    assert len(cfg.api_keys) == 3
    assert cfg.get_all_keys() == [k.key for k in cfg.api_keys]
    # 三个 KEY 都有 key 字段（从 env 读到的实际值）
    for k in cfg.api_keys:
        assert len(k.key) >= 30
    # get_initial_key 应返回池中任一 KEY
    initial = cfg.get_initial_key()
    assert initial in cfg.get_all_keys()


def test_init_random_key() -> None:
    """启动时随机选 1 个 KEY（多次启动应分摊到不同 KEY）"""
    cfg = _make_multi_key_cfg(num_keys=3)
    pool = cfg.get_all_keys()
    # 启动 100 个 provider，记录初始 KEY 的分布
    counts: dict[str, int] = {k: 0 for k in pool}
    for _ in range(100):
        provider = ZhipuProvider(cfg)
        initial_key = provider.get_current_key()
        counts[initial_key] += 1
    # 三个 KEY 都被选中过（100 次随机不可能都集中）
    for k, n in counts.items():
        assert n > 0, f"KEY {k[:8]} 在 100 次启动中从未被选中"
    # 当前 KEY 必须在池中
    for k in counts:
        assert k in pool


def test_get_all_keys_fallback_to_single() -> None:
    """单 KEY 模式下 get_all_keys 退化为 [api_key]"""
    cfg = _make_single_key_cfg()
    assert cfg.api_keys == []
    assert len(cfg.get_all_keys()) == 1
    assert cfg.get_all_keys()[0] == cfg.api_key
    # 启动正常
    provider = ZhipuProvider(cfg)
    assert provider.get_key_pool_size() == 1
    assert provider.get_current_key() == cfg.api_key


def test_get_all_keys_empty_when_neither_set() -> None:
    """既无 api_keys 也无 api_key → get_all_keys 返回 []"""
    cfg = AIProviderConfig(
        type="zhipu",
        base_url="https://test",
        model="GLM-4.6V",
    )
    assert cfg.get_all_keys() == []


def test_get_initial_key_raises_when_empty() -> None:
    """空 KEY 池 → get_initial_key 抛 ConfigError"""
    from src.utils import ConfigError
    cfg = AIProviderConfig(
        type="zhipu",
        base_url="https://test",
        model="GLM-4.6V",
    )
    with pytest.raises(ConfigError) as exc_info:
        cfg.get_initial_key()
    assert "API KEY" in str(exc_info.value)


# ─── 限流器按 KEY 独立 ─────────────────────────────────


def test_rate_limiter_per_key() -> None:
    """每个 KEY 独立的 TokenBucket（互不影响）"""
    cfg = _make_multi_key_cfg(num_keys=3, qpm_limit=10)
    provider = ZhipuProvider(cfg)
    # KEY 池中应有 3 个独立 TokenBucket
    assert len(provider._rate_limiters) == 3
    # 每个 bucket 都是 TokenBucket 实例
    for k, bucket in provider._rate_limiters.items():
        assert isinstance(bucket, TokenBucket)
        # 每个 bucket 容量都是 qpm_limit
        assert bucket._capacity == 10
    # 不同 KEY 的 bucket 是不同对象
    keys = list(provider._rate_limiters.keys())
    assert provider._rate_limiters[keys[0]] is not provider._rate_limiters[keys[1]]
    assert provider._rate_limiters[keys[1]] is not provider._rate_limiters[keys[2]]


def test_concurrency_semaphore_per_key() -> None:
    """每个 KEY 独立的 Semaphore（互不影响）"""
    cfg = _make_multi_key_cfg(num_keys=3, max_concurrency=4)
    provider = ZhipuProvider(cfg)
    # KEY 池中应有 3 个独立 Semaphore
    assert len(provider._concurrency_semaphores) == 3
    # 每个 semaphore 的初始 value 都是 max_concurrency
    for k, sem in provider._concurrency_semaphores.items():
        assert sem._value == 4
    # 不同 KEY 的 semaphore 是不同对象
    keys = list(provider._concurrency_semaphores.keys())
    assert provider._concurrency_semaphores[keys[0]] is not provider._concurrency_semaphores[keys[1]]


# ─── KEY 池对外接口 ──────────────────────────────────────


def test_get_key_pool_size() -> None:
    """get_key_pool_size 返回 KEY 池大小"""
    p1 = ZhipuProvider(_make_multi_key_cfg(num_keys=2))
    p2 = ZhipuProvider(_make_multi_key_cfg(num_keys=5))
    p3 = ZhipuProvider(_make_single_key_cfg())
    assert p1.get_key_pool_size() == 2
    assert p2.get_key_pool_size() == 5
    assert p3.get_key_pool_size() == 1


def test_get_current_key_returns_pool_member() -> None:
    """get_current_key 永远返回池中的某个 KEY"""
    cfg = _make_multi_key_cfg(num_keys=4)
    provider = ZhipuProvider(cfg)
    pool = set(cfg.get_all_keys())
    for _ in range(50):
        assert provider.get_current_key() in pool


# ─── KEY 池导入导出 ──────────────────────────────────────


def test_api_key_dataclass_fields() -> None:
    """APIKey dataclass 字段（env + key）"""
    k = APIKey(env="ZHIPU_KEY_1", key="secret_xyz")
    assert k.env == "ZHIPU_KEY_1"
    assert k.key == "secret_xyz"
    # 默认值
    k2 = APIKey(env="ZHIPU_KEY_2")
    assert k2.key == ""


def test_multi_key_analyze_uses_only_pool_keys() -> None:
    """analyze 内部 OpenAI client 的 api_key 来自池中"""
    cfg = _make_multi_key_cfg(num_keys=3)
    provider = ZhipuProvider(cfg)
    # 启动后 client 的 api_key 应在池中
    assert provider._client.api_key in cfg.get_all_keys()
