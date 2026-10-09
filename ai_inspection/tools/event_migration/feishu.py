"""飞书客户端（改表脚本用）：凭证、token 缓存、可重试错误退避

凭证：环境变量 FEISHU_APP_ID / FEISHU_APP_SECRET，其次仓库根目录的 feishu-cri.txt（已 gitignore）。
与 .claude/skills/onboard-inspection-site/scripts/feishu.py 同一套写法。
"""
from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path
from typing import Any

import requests

BASE = "https://open.feishu.cn/open-apis"
RETRYABLE = {1254607, 1254036, 99991400, 1254045, 1255001, 1255002, 1255003}


class FeishuError(RuntimeError):
    def __init__(self, code: Any, msg: Any, path: str):
        super().__init__(f"{path} -> {code} {msg}")
        self.code, self.msg = code, msg


def _creds() -> tuple[str, str]:
    aid, sec = os.environ.get("FEISHU_APP_ID"), os.environ.get("FEISHU_APP_SECRET")
    if aid and sec:
        return aid, sec
    for p in (Path.cwd(), *Path.cwd().parents):
        f = p / "feishu-cri.txt"
        if f.exists():
            text = f.read_text(encoding="utf-8")
            a = re.search(r"App ID[：:]\s*(\S+)", text)
            s = re.search(r"App Secret[：:]\s*(\S+)", text)
            if a and s:
                return a.group(1), s.group(1)
    sys.exit("找不到飞书凭证：设置 FEISHU_APP_ID / FEISHU_APP_SECRET，或在仓库根目录放 feishu-cri.txt")


_tok: dict[str, Any] = {"v": None, "exp": 0.0}


def token() -> str:
    if _tok["v"] and time.time() < _tok["exp"]:
        return _tok["v"]
    aid, sec = _creds()
    r = requests.post(f"{BASE}/auth/v3/tenant_access_token/internal",
                      json={"app_id": aid, "app_secret": sec}, timeout=30).json()
    if r.get("code") != 0:
        raise FeishuError(r.get("code"), r.get("msg"), "tenant_access_token")
    _tok["v"] = r["tenant_access_token"]
    _tok["exp"] = time.time() + int(r.get("expire", 7200)) - 600
    return _tok["v"]


def api(method: str, path: str, **kw: Any) -> dict:
    last: Exception | None = None
    for i in range(6):
        try:
            r = requests.request(method, BASE + path, timeout=60,
                                 headers={"Authorization": "Bearer " + token(),
                                          "Content-Type": "application/json; charset=utf-8"}, **kw)
            j = r.json()
            if j.get("code") == 0:
                return j.get("data") or {}
            if j.get("code") in RETRYABLE:
                last = FeishuError(j["code"], j.get("msg"), path)
                time.sleep(2 + i * 2)
                continue
            raise FeishuError(j.get("code"), j.get("msg"), path)
        except requests.RequestException as e:
            last = e
            time.sleep(2 + i * 2)
    raise last or RuntimeError(f"{path} 重试耗尽")


def search(app: str, table: str, page_size: int = 500) -> list[dict]:
    """整表记录（不按视图；有的表唯一的视图被人筛过）"""
    out: list[dict] = []
    page: str | None = None
    while True:
        params: dict[str, Any] = {"page_size": page_size}
        if page:
            params["page_token"] = page
        d = api("POST", f"/bitable/v1/apps/{app}/tables/{table}/records/search", params=params, json={})
        out.extend(d.get("items", []))
        if not d.get("has_more"):
            return out
        page = d.get("page_token")


def fields(app: str, table: str) -> list[dict]:
    return api("GET", f"/bitable/v1/apps/{app}/tables/{table}/fields",
               params={"page_size": 200}).get("items", [])


def tables(app: str) -> dict[str, str]:
    return {t["name"]: t["table_id"] for t in
            api("GET", f"/bitable/v1/apps/{app}/tables", params={"page_size": 50}).get("items", [])}


def workflows(app: str) -> list[dict]:
    return api("GET", f"/bitable/v1/apps/{app}/workflows", params={"page_size": 50}).get("workflows", [])


def txt(v: Any) -> str:
    """单元格抹平成字符串；search 接口回的查找引用 / 公式是 {"type": .., "value": [..]}"""
    if isinstance(v, dict):
        return txt(v["value"]) if "value" in v else str(v.get("text") or "").strip()
    if isinstance(v, list):
        return "".join(txt(x) if isinstance(x, (dict, list)) else str(x) for x in v).strip()
    return str(v or "").strip()
