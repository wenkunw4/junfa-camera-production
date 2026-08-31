"""文心 Provider（百度千帆 v2）

WHY: 百度千帆 v2 暴露 OpenAI 兼容协议端点（qianfan.baidubce.com/v2），
     业务代码与厂商解耦，子类零特殊处理。
"""
from __future__ import annotations

from src.ai_provider.base import BaseAIProvider


class WenxinProvider(BaseAIProvider):
    """文心 ernie-4.5-turbo-vl（百度千帆 v2）

    端点：https://qianfan.baidubce.com/v2
    模型：ernie-4.5-turbo-vl

    所有能力由 BaseAIProvider 提供。
    """
