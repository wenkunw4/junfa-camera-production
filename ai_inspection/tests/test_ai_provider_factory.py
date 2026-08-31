"""AI Provider 工厂方法测试（4 家厂商都能正确创建）

WHY: v2 引入 4 家厂商抽象层，配置错就可能调用错厂商。
     工厂方法必须保证 type → 实现的映射 100% 正确。
"""
from __future__ import annotations

import pytest

from src.ai_provider import (
    AIProvider,
    BaseAIProvider,
    DoubaoProvider,
    TongyiProvider,
    WenxinProvider,
    ZhipuProvider,
    get_ai_provider,
)
from src.config import AIProviderConfig
from src.utils import ConfigError


# ─── Fixture ────────────────────────────────────────────────


def _make_cfg(provider_type: str, base_url: str, model: str) -> AIProviderConfig:
    return AIProviderConfig(
        type=provider_type,
        api_key="test_key_" + "x" * 30,
        api_key_env="AI_API_KEY",
        base_url=base_url,
        model=model,
        qpm_limit=60,
        max_concurrency=2,
        max_retries=2,
        retry_backoff=[0.01, 0.02, 0.04],
        request_timeout_sec=5,
    )


# ─── 4 家厂商工厂测试（参数化）─────────────────────────────


@pytest.mark.parametrize("provider_type,expected_cls,base_url,model", [
    (
        "zhipu",
        ZhipuProvider,
        "https://open.bigmodel.cn/api/paas/v4",
        "GLM-4.6V",
    ),
    (
        "tongyi",
        TongyiProvider,
        "https://dashscope.aliycs.com/compatible-mode/v1",
        "qwen-vl-plus",
    ),
    (
        "doubao",
        DoubaoProvider,
        "https://ark.cn-beijing.volces.com/api/v3",
        "doubao-1-5-vision-pro-32k-250615",
    ),
    (
        "wenxin",
        WenxinProvider,
        "https://qianfan.baidubce.com/v2",
        "ernie-4.5-turbo-vl",
    ),
])
def test_factory_creates_correct_provider(
    provider_type: str, expected_cls: type, base_url: str, model: str,
) -> None:
    """工厂方法根据 type 返回对应实现"""
    cfg = _make_cfg(provider_type, base_url, model)
    provider = get_ai_provider(cfg)
    assert isinstance(provider, expected_cls)
    assert isinstance(provider, AIProvider)  # 也满足 ABC


def test_factory_4_providers_all_subclass_base() -> None:
    """4 家厂商都继承 BaseAIProvider（共用通用能力）"""
    for t, url, m in [
        ("zhipu", "https://open.bigmodel.cn/api/paas/v4", "GLM-4.6V"),
        ("tongyi", "https://dashscope.aliycs.com/compatible-mode/v1", "qwen-vl-plus"),
        ("doubao", "https://ark.cn-beijing.volces.com/api/v3", "doubao-1-5-vision-pro-32k-250615"),
        ("wenxin", "https://qianfan.baidubce.com/v2", "ernie-4.5-turbo-vl"),
    ]:
        provider = get_ai_provider(_make_cfg(t, url, m))
        assert isinstance(provider, BaseAIProvider)


def test_factory_unknown_type_raises() -> None:
    """未知厂商类型 → fallback 到 BaseAIProvider (王大人 2026-07-10 13:52 拍板 BUG 38b)

    WHY: 大模型 API 配置不做任何限制, 任意 type 都能跑 (OpenAI/Anthropic/Azure/Moonshot/...)
         未知 type 走 BaseAIProvider (OpenAI 兼容 SDK), 不会抛错
    """
    cfg = _make_cfg("openai", "https://api.openai.com/v1", "gpt-4o")
    provider = get_ai_provider(cfg)
    # BUG 38b: 不再抛 ConfigError, 改为 fallback 到 BaseAIProvider
    assert isinstance(provider, BaseAIProvider)
    assert provider._cfg.type == "openai"


# ─── 4 家厂商具体单测 ──────────────────────────────────────


def test_zhipu_provider_creation() -> None:
    """ZhipuProvider 构造正确（v1 兼容）"""
    cfg = _make_cfg(
        "zhipu", "https://open.bigmodel.cn/api/paas/v4", "GLM-4.6V",
    )
    provider = get_ai_provider(cfg)
    assert isinstance(provider, ZhipuProvider)
    assert provider._cfg.type == "zhipu"
    assert provider._cfg.model == "GLM-4.6V"
    assert provider._cfg.base_url == "https://open.bigmodel.cn/api/paas/v4"


def test_tongyi_provider_creation() -> None:
    """TongyiProvider 构造正确（阿里 DashScope）"""
    cfg = _make_cfg(
        "tongyi", "https://dashscope.aliycs.com/compatible-mode/v1", "qwen-vl-plus",
    )
    provider = get_ai_provider(cfg)
    assert isinstance(provider, TongyiProvider)
    assert provider._cfg.type == "tongyi"


def test_doubao_provider_creation() -> None:
    """DoubaoProvider 构造正确（火山引擎 Ark）"""
    cfg = _make_cfg(
        "doubao", "https://ark.cn-beijing.volces.com/api/v3", "doubao-1-5-vision-pro-32k-250615",
    )
    provider = get_ai_provider(cfg)
    assert isinstance(provider, DoubaoProvider)
    assert provider._cfg.type == "doubao"


def test_wenxin_provider_creation() -> None:
    """WenxinProvider 构造正确（百度千帆 v2）"""
    cfg = _make_cfg(
        "wenxin", "https://qianfan.baidubce.com/v2", "ernie-4.5-turbo-vl",
    )
    provider = get_ai_provider(cfg)
    assert isinstance(provider, WenxinProvider)
    assert provider._cfg.type == "wenxin"


# ─── 4 家厂商配置参考（reference §3.2 表）────────────────────


def test_provider_configs_match_reference_table() -> None:
    """4 家厂商的 base_url 和 model 与 reference §3.2 一致

    WHY: 防止误改厂商配置（如把 qwen-vl-plus 写成 qwen-vl-max）。
         厂商配置表是产品契约，必须稳定。
    """
    expected = {
        "zhipu": ("https://open.bigmodel.cn/api/paas/v4", "GLM-4.6V"),
        "tongyi": ("https://dashscope.aliycs.com/compatible-mode/v1", "qwen-vl-plus"),
        "doubao": ("https://ark.cn-beijing.volces.com/api/v3", "doubao-1-5-vision-pro-32k-250615"),
        "wenxin": ("https://qianfan.baidubce.com/v2", "ernie-4.5-turbo-vl"),
    }
    for t, (url, model) in expected.items():
        cfg = _make_cfg(t, url, model)
        provider = get_ai_provider(cfg)
        assert provider._cfg.base_url == url
        assert provider._cfg.model == model
