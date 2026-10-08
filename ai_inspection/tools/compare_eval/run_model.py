"""调用智谱跑比对：V1×3、V2×1、V3×1，结果逐条追加到 results.jsonl（可断点续跑）

用法：
    ZHIPU_TEST_KEY=... python run_model.py --data <测试数据目录> [--workers 2] [--groups D] [--limit 3]

调用方式与线上 BaseAIProvider 一致：同一接口、同一模型版本、先文字后图片、要求返回 JSON、不设温度。
线上超时是 30 秒；这里放宽到 120 秒以便拿到答案，另记耗时，报告里统计超过 30 秒的比例。
KEY 只从环境变量读，不落盘、不打印。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

from common import data_dir, load_json
from prompts import build

API = "https://open.bigmodel.cn/api/paas/v4/chat/completions"
MODEL = "GLM-4.1V-Thinking-Flash"          # 与线上 40 个地块的模型配置一致
PLAN = {"V1": 3, "V2": 1, "V3": 1, "V4": 1}
CLIENT_TIMEOUT = 120


def _img(path) -> dict:
    return {"type": "image_url",
            "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(path.read_bytes()).decode()}}


def content_for(d, pair: dict, variant: str) -> list:
    text = build(variant, pair["left"]["desc"], pair["left"]["rule_scene"])
    pid = pair["id"]
    if variant == "V4":
        return [{"type": "text", "text": text}, _img(d / "pairs" / f"{pid}_crop.jpg")]
    if variant == "V3":
        return [{"type": "text", "text": text}, _img(d / "pairs" / f"{pid}_L.jpg"), _img(d / "pairs" / f"{pid}_R.jpg")]
    return [{"type": "text", "text": text}, _img(d / "pairs" / f"{pid}.jpg")]


def call(key: str, content: list, api: str = API, model: str = MODEL) -> dict:
    body = {"model": model, "messages": [{"role": "user", "content": content}],
            "response_format": {"type": "json_object"}}
    err = ""
    waits = [10, 20, 40, 60, 90]            # 智谱按账户限流（1302），撞上就退得更久
    for attempt in range(1, len(waits) + 2):
        t0 = time.monotonic()
        try:
            r = requests.post(api, headers={"Authorization": f"Bearer {key}"}, json=body, timeout=CLIENT_TIMEOUT)
        except requests.RequestException as e:
            err = f"网络/超时: {type(e).__name__}"
            if attempt <= len(waits):
                time.sleep(waits[attempt - 1])
            continue
        latency = time.monotonic() - t0
        if r.status_code == 429 or r.status_code >= 500:
            err = f"HTTP {r.status_code}: {r.text[:200]}"
            if attempt <= len(waits):
                time.sleep(waits[attempt - 1])
            continue
        if r.status_code != 200:
            return {"ok": False, "error": f"HTTP {r.status_code}: {r.text[:300]}", "latency": latency,
                    "attempts": attempt}
        j = r.json()
        msg = (j.get("choices") or [{}])[0].get("message") or {}
        return {"ok": True, "raw": msg.get("content") or "", "reasoning": (msg.get("reasoning_content") or "")[-1500:],
                "latency": round(latency, 2), "attempts": attempt, "usage": j.get("usage")}
    return {"ok": False, "error": err, "attempts": len(waits) + 1}


def _norm(v: str, table: list[tuple[str, str]]) -> str | None:
    v = str(v).strip()
    if not v or "|" in v:                     # 模型把模板原样抄回来
        return None
    for key, val in table:
        if key in v:
            return val
    return None


Q1 = [("看不清", "看不清"), ("不在", "不在"), ("在", "在")]
Q2 = [("看不清", "看不清"), ("没有", "没有"), ("无", "没有"), ("有", "有")]


def parse(raw: str) -> dict | None:
    """思考模型会带 <think> 或 <|begin_of_box|> 包裹，取最后一个能解析、且两个答案都合法的 JSON"""
    s = re.sub(r"<think>.*?</think>", "", raw or "", flags=re.S)
    s = s.replace("<|begin_of_box|>", "").replace("<|end_of_box|>", "")
    for c in reversed(re.findall(r"\{[^{}]*\}", s, flags=re.S)):
        try:
            obj = json.loads(c)
        except json.JSONDecodeError:
            continue
        q1 = _norm(obj.get("上次问题", ""), Q1)
        q2 = _norm(obj.get("新问题", ""), Q2) if "新问题" in obj else "—"   # V4 只问第 1 问
        if q1 and q2:
            return {"q1": q1, "q2": q2, "new_desc": str(obj.get("新问题描述", ""))[:200],
                    "reason": str(obj.get("理由", ""))[:400]}
    return None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data")
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--groups", default="ABCD")
    ap.add_argument("--variants", default="V1,V2,V3")
    ap.add_argument("--limit", type=int, default=0, help="每组只跑前 N 对（调试用）")
    ap.add_argument("--only", help="数据目录里的配对清单文件，只跑清单里的配对")
    ap.add_argument("--api", default=API, help="换模型时改：OpenAI 兼容的 chat/completions 地址")
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--key-env", default="ZHIPU_TEST_KEY")
    ap.add_argument("--out", default="results.jsonl", help="不同模型写不同结果文件，互不覆盖")
    a = ap.parse_args()
    key = os.environ.get(a.key_env, "").strip()
    if not key:
        raise SystemExit(f"缺环境变量 {a.key_env}")
    d = data_dir(a.data)
    out = d / a.out
    done = set()
    if out.exists():
        for line in out.read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            if r.get("ok"):                   # 失败的下次续跑时重试；报告按每个键最新的一条算
                done.add((r["pair"], r["variant"], r["rep"]))
    pairs = [p for p in load_json(d / "pairs.json") if not p.get("excluded") and p["group"] in a.groups]
    if a.only:
        keep = set((d / a.only).read_text(encoding="utf-8").split())
        pairs = [p for p in pairs if p["id"] in keep]
    if a.limit:
        pairs = [p for g in a.groups for p in [x for x in pairs if x["group"] == g][:a.limit]]
    variants = [v for v in a.variants.split(",") if v in PLAN]
    tasks = [(p, v, rep) for p in pairs for v in variants for rep in range(1, PLAN[v] + 1)
             if (p["id"], v, rep) not in done]
    # 先把每对的 V1 第 1 次跑完，主指标最早出来；再补 V1 的第 2、3 次和 V2、V3
    order = {v: i for i, v in enumerate(PLAN)}
    tasks.sort(key=lambda t: (t[2] > 1 or t[1] != "V1", t[2], order[t[1]], t[0]["id"]))
    print(f"待跑 {len(tasks)} 次调用（已完成 {len(done)}），并发 {a.workers}")
    lock = threading.Lock()
    n = 0

    def one(task):
        p, v, rep = task
        res = call(key, content_for(d, p, v), a.api, a.model)
        res.update(pair=p["id"], group=p["group"], variant=v, rep=rep, ts=time.strftime("%H:%M:%S"))
        res["parsed"] = parse(res.get("raw", "")) if res.get("ok") else None
        return res

    with ThreadPoolExecutor(a.workers) as ex, out.open("a", encoding="utf-8") as f:
        for fut in as_completed([ex.submit(one, t) for t in tasks]):
            res = fut.result()
            with lock:
                f.write(json.dumps(res, ensure_ascii=False) + "\n")
                f.flush()
                n += 1
                if n % 25 == 0 or n == len(tasks):
                    print(f"  {n}/{len(tasks)}  {time.strftime('%H:%M:%S')}", flush=True)


if __name__ == "__main__":
    main()
