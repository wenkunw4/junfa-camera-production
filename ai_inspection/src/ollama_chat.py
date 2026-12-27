"""Opt-in fleet transport. No forwarding, redirects, proxy, credentials or retries."""
import asyncio

import httpx


async def _chat(payload, timeout):
    async with httpx.AsyncClient(trust_env=False, timeout=timeout) as client:
        response = await client.post("http://127.0.0.1:11434/api/chat", json=payload)
        if response.status_code != 200:
            raise ValueError(f"本机 Ollama 返回 HTTP {response.status_code}")
        result = response.json()
        content = result["message"]["content"]
        if not result.get("done") or not isinstance(content, str) or not content.strip():
            raise ValueError("本机 Ollama 返回不完整")
        return content


def analyze(model, image, prompt, timeout, options, *, structured=True):
    payload = dict(model=model, stream=False,
                   messages=[dict(role="user", content=prompt, images=[image])])
    if structured:
        payload["format"] = "json"
    if isinstance(options.get("think"), bool):
        payload["think"] = options["think"]
    async def request():
        return await asyncio.wait_for(_chat(payload, timeout), timeout)

    try:
        return asyncio.run(request())
    except (asyncio.TimeoutError, httpx.TimeoutException):
        raise TimeoutError("本机 Ollama 已超时，已断开本轮连接") from None
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise ValueError("本机 Ollama 不可用或返回格式错误") from None
