"""豆包 Provider（字节跳动火山引擎 Ark）

WHY: 火山引擎 Ark 暴露 OpenAI 兼容协议端点（ark.cn-beijing.volces.com/api/v3），
     业务代码与厂商解耦，子类零特殊处理。
"""
from __future__ import annotations

from src.ai_provider.base import BaseAIProvider


class DoubaoProvider(BaseAIProvider):
    """豆包 doubao-1-5-vision-pro-32k-250615（火山引擎 Ark）

    端点：https://ark.cn-beijing.volces.com/api/v3
    模型：doubao-1-5-vision-pro-32k-250615

    所有能力由 BaseAIProvider 提供。
    """
