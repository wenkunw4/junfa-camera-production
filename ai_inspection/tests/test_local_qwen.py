from types import SimpleNamespace
from unittest.mock import Mock

from src.ai_provider.base import BaseAIProvider


def test_only_opted_in_vision_calls_disable_reasoning():
    client = Mock()
    client.chat.completions.create.return_value.choices = [SimpleNamespace(message=SimpleNamespace(content="{}"))]
    provider = SimpleNamespace(_client=client, _cfg=SimpleNamespace(model="qwen3.8:latest"))
    for options in ({}, {"reasoning_effort":"none"}, {"enable_thinking":False}, {"enable_thinking":True}):
        provider.inspection_options = options
        assert BaseAIProvider._send_vision(provider, "aW1n", "prompt", 30) == "{}"
        kwargs = client.chat.completions.create.call_args.kwargs
        assert kwargs.get("extra_body") == (options or None)
        assert kwargs["response_format"] == {"type": "json_object"}
