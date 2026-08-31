"""智谱 AI Provider

WHY: 智谱是 v1 唯一在用的厂商，v2 保持完全兼容。
     4 家厂商都用 OpenAI 兼容协议，所以子类无需额外代码，
     仅在工厂里做 type 区分。
"""
from __future__ import annotations

from src.ai_provider.base import BaseAIProvider


class ZhipuProvider(BaseAIProvider):
    """智谱 AI（GLM-4.6V 视觉大模型）

    端点：https://open.bigmodel.cn/api/paas/v4
    模型：GLM-4.6V

    所有能力由 BaseAIProvider 提供（限流 / 重试 / 解析），
    本类不做任何特殊处理。
    """
