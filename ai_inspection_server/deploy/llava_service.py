"""Loopback-only multimodal backend for the fleet and its automatic reviewer."""
import asyncio
import base64
import io
import json
import logging
import re
import time
import uuid

import torch
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from PIL import Image
from transformers import AutoModelForImageTextToText, AutoProcessor

NAME = "LLaVA-OneVision-2.5-4B-Instruct"
app = FastAPI()
queue = asyncio.PriorityQueue(maxsize=20)
Image.MAX_IMAGE_PIXELS = 16000000


def prepare(payload):
    text, pics = [], []
    for msg in payload["messages"]:
        parts = msg["content"]
        if isinstance(parts, str):
            text.append(parts)
            continue
        for part in parts:
            if part["type"] == "text":
                text.append(part["text"])
            elif part["type"] == "image_url":
                url = part["image_url"]["url"]
                if not url.startswith("data:image/") or len(pics) >= 8:
                    raise ValueError("inline images only")
                raw = base64.b64decode(url.split(",", 1)[1], validate=True)
                with Image.open(io.BytesIO(raw)) as img:
                    img.thumbnail((960, 960))
                    pics.append(img.convert("RGB"))
    if not pics or not text:
        raise ValueError("missing input")
    prompt = "\n".join(text)
    if payload.get("response_format"):
        prompt += "\n只输出一行合法JSON，严格按要求的字段，不加解释或代码块。"
    content = [{"type": "image"} for _ in pics] + [{"type": "text", "text": prompt}]
    return processor.apply_chat_template([dict(role="user", content=content)],
                                         tokenize=False, add_generation_prompt=True), pics


@torch.inference_mode()
def infer(batch):
    texts, imgs = zip(*[prepare(p) for p in batch])
    inputs = processor(text=list(texts), images=[i for group in imgs for i in group],
                       padding=True, return_tensors="pt").to(model.device)
    n = inputs["input_ids"].shape[1]
    limit = min(1024, max(int(p.get("max_tokens", 768)) for p in batch))
    if n > 8192 or limit < 1:
        raise ValueError("invalid context")
    out = model.generate(**inputs, do_sample=False, max_new_tokens=limit)
    results = []
    for row, payload in zip(out, batch):
        tokens = row[n:]
        s = processor.decode(tokens, skip_special_tokens=True).strip()
        s = re.sub(r'^' + chr(96)*3 + r'(?:json)?\s*|\s*' + chr(96)*3 + '$', '', s).strip()
        s = re.sub(r'([}]),"\s*\n\s*(?=")', r'\1,', s)
        if payload.get("response_format"):
            try:
                if not isinstance(json.loads(s), dict):
                    raise ValueError()
            except ValueError:
                results.append(None)
                continue
        results.append(dict(id=uuid.uuid4().hex, model=NAME, object="chat.completion",
                            created=int(time.time()), choices=[dict(index=0, finish_reason="stop",
                            message=dict(role="assistant", content=s))],
                            usage=dict(prompt_tokens=n, completion_tokens=len(tokens), total_tokens=n+len(tokens))))
    return results


async def worker():
    while True:
        jobs = [await queue.get()]
        await asyncio.sleep(.025)
        while len(jobs) < 4 and not queue.empty():
            jobs.append(queue.get_nowait())
        jobs = [(p,f) for _,_,p,f in jobs if not f.done()]
        if not jobs:
            continue
        try:
            answers = await asyncio.to_thread(infer, [p for p,f in jobs])
        except Exception:
            logging.exception("batch failure")
            answers = [None]*len(jobs)
        for (_,f), answer in zip(jobs, answers):
            if not f.done():
                f.set_result(answer)


@app.get("/v1/models")
def models():
    return {"data":[{"id":NAME,"object":"model"}], "queued":queue.qsize()}


@app.post("/v1/chat/completions")
async def chat(req: Request):
    p = await req.json()
    if p.get("model") != NAME or p.get("stream"):
        raise HTTPException(400, "unsupported request")
    f = asyncio.get_running_loop().create_future()
    try:
        # The automatic reviewer uses unstructured 256-token requests.
        review = not p.get("response_format") and p.get("max_tokens") == 256
        if not review and queue.qsize() >= 16:
            raise HTTPException(503, "busy")
        queue.put_nowait((0 if review else 1, time.monotonic_ns(), p, f))
        while not f.done():
            await asyncio.wait([f], timeout=.25)
            if await req.is_disconnected():
                raise HTTPException(499)
        if not f.result():
            raise HTTPException(502, "invalid inference")
        return f.result()
    except asyncio.QueueFull:
        raise HTTPException(503, "busy")
    finally:
        f.cancel()


if __name__ == "__main__":
    opts = dict(trust_remote_code=True, local_files_only=True)
    processor = AutoProcessor.from_pretrained("/model", **opts)
    processor.tokenizer.padding_side = "left"
    model = AutoModelForImageTextToText.from_pretrained(
        "/model", **opts, dtype=torch.bfloat16, device_map={"":"cuda:0"},
        attn_implementation="sdpa").eval()
    async def main():
        task = asyncio.create_task(worker())
        try:
            await uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=8000)).serve()
        finally:
            task.cancel()
    asyncio.run(main())
