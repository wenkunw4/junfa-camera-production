"""大模型厂商抽象层（v2）

WHY: 4 家厂商（智谱/通义/豆包/文心）都用 OpenAI 兼容协议，差异只在
     base_url / model / API KEY。统一抽象后：
     1. config.yaml 改 `ai_provider.type` 即可切换厂商，零代码改动
     2. 限流 / 重试 / JSON 解析公共逻辑在 BaseAIProvider 复用
     3. 业务层（inspector.py）只依赖 AIProvider 接口，与厂商解耦

目录结构：
- base.py     ABC + BaseAIProvider（限流 + 重试 + JSON 解析 + 统计）
- zhipu.py    ZhipuProvider（智谱）
- tongyi.py   TongyiProvider（通义千问）
- doubao.py   DoubaoProvider（豆包）
- wenxin.py   WenxinProvider（文心）
"""
from __future__ import annotations

from src.ai_provider.base import (
    AIProvider,
    AIResult,
    BaseAIProvider,
    get_ai_provider,
)
from src.ai_provider.doubao import DoubaoProvider
from src.ai_provider.tongyi import TongyiProvider
from src.ai_provider.wenxin import WenxinProvider
from src.ai_provider.zhipu import ZhipuProvider
from src.utils import AIJSONError, AllKeysExhaustedError

__all__ = [
    "AIJSONError",
    "AIProvider",
    "AIResult",
    "AllKeysExhaustedError",  # v2.4 多 KEY 池
    "BaseAIProvider",
    "DoubaoProvider",
    "TongyiProvider",
    "WenxinProvider",
    "ZhipuProvider",
    "get_ai_provider",
]
