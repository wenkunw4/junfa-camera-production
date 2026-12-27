"""Opt-in fleet transport. No forwarding, redirects, proxy, credentials or retries."""
import asyncio

import httpx


async def _chat(payload, timeout, vllm=False):
    url = ("http://127.0.0.1:18139/v1/chat/completions" if vllm
           else "http://127.0.0.1:11434/api/chat")
    async with httpx.AsyncClient(trust_env=False, timeout=timeout) as client:
        response = await client.post(url, json=payload)
        if response.status_code != 200:
            raise ValueError(f"本机模型 返回 HTTP {response.status_code}")
        result = response.json()
        if vllm:
            choice = result["choices"][0]
            result = {"message": choice["message"], "done": choice.get("finish_reason") == "stop"}
        content = result["message"]["content"]
        if not result.get("done") or not isinstance(content, str) or not content.strip():
            raise ValueError("本机模型 返回不完整")
        return content


def analyze(model, image, prompt, timeout, options, *, structured=True):
    payload = dict(model=model, stream=False,
                   messages=[dict(role="user", content=prompt, images=[image])])
    if structured:
        payload["format"] = "json"
    if isinstance(options.get("think"), bool):
        payload["think"] = options["think"]
    vllm = options.get("vllm") is True
    if vllm:
        mime = "png" if image.startswith("iVBOR") else "jpeg"
        parts = [{"type": "text", "text": prompt},
                 {"type": "image_url", "image_url": {"url": f"data:image/{mime};base64,{image}"}}]
        payload = dict(model=model, messages=[dict(role="user", content=parts)], stream=False,
                       temperature=0, max_tokens=1024 if structured else 64)
        if structured:
            payload["response_format"] = {"type": "json_object"}
        if isinstance(options.get("think"), bool):
            payload["chat_template_kwargs"] = {"enable_thinking": options["think"]}

    async def request():
        return await asyncio.wait_for(_chat(payload, timeout, True) if vllm else _chat(payload, timeout), timeout)

    try:
        return asyncio.run(request())
    except (asyncio.TimeoutError, httpx.TimeoutException):
        raise TimeoutError("本机模型 已超时，已断开本轮连接") from None
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
        raise ValueError("本机模型 不可用或返回格式错误") from None
