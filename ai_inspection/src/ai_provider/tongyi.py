"""通义千问 Provider（阿里云 DashScope）

WHY: 阿里 DashScope 暴露 OpenAI 兼容协议端点
     （dashscope.aliycs.com/compatible-mode/v1），
     业务代码与厂商解耦，子类零特殊处理。
"""
from __future__ import annotations

from src.ai_provider.base import BaseAIProvider


class TongyiProvider(BaseAIProvider):
    """通义千问 qwen-vl-plus（阿里云 DashScope）

    端点：https://dashscope.aliycs.com/compatible-mode/v1
    模型：qwen-vl-plus

    所有能力由 BaseAIProvider 提供。
    """
