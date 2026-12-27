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


def test_direct_timeout_closes_socket_without_retry(monkeypatch):
    import socket
    import threading
    import json
    import pytest
    from src import ollama_chat as local_ollama
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        server.settimeout(4)
        seen = []
        def receive():
            conn, _ = server.accept()
            with conn:
                conn.settimeout(3)
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    data += chunk
                headers, body = data.split(b"\r\n\r\n",1)
                length = int(headers.lower().split(b"content-length: ")[1].splitlines()[0])
                while len(body) < length:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    body += chunk
                seen.append(json.loads(body))
                seen.append(conn.recv(1))
        old_post = local_ollama.httpx.AsyncClient.post
        async def local_post(client, url, **kwargs):
            assert url == "http://127.0.0.1:11434/api/chat"
            return await old_post(client, url.replace("11434", str(server.getsockname()[1])), **kwargs)
        monkeypatch.setattr(local_ollama.httpx.AsyncClient, "post", local_post)
        worker = threading.Thread(target=receive, daemon=True)
        worker.start()
        with pytest.raises(TimeoutError):
            local_ollama.analyze("qwen3.5:4b","YWJj","test",1,{"think":False})
        worker.join(3)
        assert seen[0]["think"] is False and seen[0]["model"] == "qwen3.5:4b"
        assert seen[1] == b""


def test_local_route_never_uses_compatibility_client(monkeypatch):
    from src import ollama_chat
    from src.config import AIProviderConfig
    from src.utils import ZhipuTimeoutError
    import pytest
    from contextlib import nullcontext
    cfg = AIProviderConfig(type="custom").with_overrides(
        dict(type="ollama",keys=["ollama"],base_url="http://127.0.0.1:11434",model="test:4b"),local_ollama=True)
    gate = SimpleNamespace(recovery=True,remaining=lambda seconds: 2)
    provider = SimpleNamespace(_cfg=cfg, fleet_limit=nullcontext(gate),direct_ollama=True,
                               inspection_options={"think":False})
    call = Mock(return_value="{}")
    monkeypatch.setattr(ollama_chat,"analyze",call)
    assert BaseAIProvider._openai_compatible_analyze(provider,"image","prompt",30)=="{}"
    call.assert_called_once_with("test:4b","image","prompt",2,{"think":False})
    call.side_effect=TimeoutError()
    with pytest.raises(ZhipuTimeoutError):
        BaseAIProvider._openai_compatible_analyze(provider,"image","prompt",30)
    assert call.call_count==2


def test_vllm_direct(monkeypatch):
    from src import ollama_chat
    async def post(self, url, json):
        assert url == "http://127.0.0.1:18139/v1/chat/completions"
        assert json["model"] == "qwen3.5:9b"
        assert json["chat_template_kwargs"] == {"enable_thinking": False}
        assert json["response_format"]["type"] == "json_object"
        assert json["messages"][0]["content"][1]["image_url"]["url"] == "data:image/jpeg;base64,abc"
        return ollama_chat.httpx.Response(200,json={"choices":[{"finish_reason":"stop","message":{"content":"{}"}}]})
    monkeypatch.setattr(ollama_chat.httpx.AsyncClient,"post",post)
    assert ollama_chat.analyze("qwen3.5:9b","abc","test",10,{"vllm":True,"think":False}) == "{}"
