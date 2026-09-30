"""比对测试工具共用：飞书只读访问 + 数据目录约定

WHY 不复用 src/feishu_api.py：那边的 FeishuAPI 绑定了 config.yaml 的单个地块，
而测试要横扫 40 个业务表；这里只需要最小的只读能力，自带一份更省事。
凭证与接入脚本同一套：环境变量 FEISHU_APP_ID / FEISHU_APP_SECRET，
没有则回退到仓库根目录的 feishu-cri.txt（已 gitignore）。
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

import requests

BASE = "https://open.feishu.cn/open-apis"
MAIN_APP = "U7BCbPxHeaA9ZLsnXU9cPVSanag"
T_MODELS = "tblsq0qKGr9gh2Iu"    # 模型配置：每个地块一行，带业务表 token/id
T_RULES = "tblu5NVTkmgm8mE7"     # 巡检规则：规则编码 → 场景
RETRYABLE = {1254607, 1254036, 99991400, 1255001, 1255002, 1255003}

REPO_ROOT = Path(__file__).resolve().parents[3]


def data_dir(arg: str | None) -> Path:
    """测试数据目录：图片只放这里，测完整个删掉"""
    d = Path(arg or os.environ.get("COMPARE_EVAL_DATA") or "compare_eval_data").resolve()
    d.mkdir(parents=True, exist_ok=True)
    return d


def _creds() -> tuple[str, str]:
    aid, sec = os.environ.get("FEISHU_APP_ID"), os.environ.get("FEISHU_APP_SECRET")
    if aid and sec:
        return aid, sec
    f = REPO_ROOT / "feishu-cri.txt"
    if f.exists():
        txt = f.read_text(encoding="utf-8")
        a = re.search(r"App ID[：:]\s*(\S+)", txt)
        s = re.search(r"App Secret[：:]\s*(\S+)", txt)
        if a and s:
            return a.group(1), s.group(1)
    raise SystemExit("找不到飞书凭证：设置 FEISHU_APP_ID / FEISHU_APP_SECRET，或在仓库根目录放 feishu-cri.txt")


_tok: dict[str, Any] = {"v": None, "exp": 0.0}


def token() -> str:
    if _tok["v"] and time.time() < _tok["exp"]:
        return _tok["v"]
    aid, sec = _creds()
    r = requests.post(f"{BASE}/auth/v3/tenant_access_token/internal",
                      json={"app_id": aid, "app_secret": sec}, timeout=30).json()
    if r.get("code") != 0:
        raise RuntimeError(f"取 token 失败: {r.get('code')} {r.get('msg')}")
    _tok["v"] = r["tenant_access_token"]
    _tok["exp"] = time.time() + int(r.get("expire", 7200)) - 600
    return _tok["v"]


def api(method: str, path: str, **kw) -> dict:
    last: Exception | None = None
    for i in range(6):
        try:
            r = requests.request(method, BASE + path, timeout=60,
                                 headers={"Authorization": "Bearer " + token()}, **kw)
            j = r.json()
            if j.get("code") == 0:
                return j.get("data") or {}
            if j.get("code") in RETRYABLE:
                last = RuntimeError(f"{path} -> {j.get('code')} {j.get('msg')}")
                time.sleep(2 + i * 2)
                continue
            raise RuntimeError(f"{path} -> {j.get('code')} {j.get('msg')}")
        except requests.RequestException as e:
            last = e
            time.sleep(2 + i * 2)
    raise last or RuntimeError(f"{path} 重试耗尽")


def search(app: str, table: str) -> list[dict]:
    out, pt = [], None
    while True:
        params: dict[str, Any] = {"page_size": 500}
        if pt:
            params["page_token"] = pt
        d = api("POST", f"/bitable/v1/apps/{app}/tables/{table}/records/search", params=params, json={})
        out += d.get("items", [])
        if not d.get("has_more"):
            return out
        pt = d.get("page_token")


def txt(v: Any) -> str:
    """文本 / 单选 / 公式 / 多段富文本 → 纯字符串（多段要拼起来，不能只取第一段）"""
    if v is None:
        return ""
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, (int, float)):
        return str(int(v)) if isinstance(v, float) and v.is_integer() else str(v)
    if isinstance(v, dict):
        return txt(v.get("value", v.get("text", "")))
    if isinstance(v, list):
        return "".join(x.get("text", "") if isinstance(x, dict) else str(x) for x in v).strip()
    return str(v).strip()


def download_media(file_token: str) -> bytes:
    """下载多维表附件原文件（应用自己上传的，tenant token 就有权限）"""
    for i in range(4):
        r = requests.get(f"{BASE}/drive/v1/medias/{file_token}/download", timeout=60,
                         headers={"Authorization": "Bearer " + token()})
        if r.status_code == 200 and r.content and not r.headers.get("Content-Type", "").startswith("application/json"):
            return r.content
        time.sleep(2 + i * 2)
    raise RuntimeError(f"附件下载失败 {file_token[:8]}…: HTTP {r.status_code} {r.text[:120]}")


def load_json(p: Path, default: Any = None) -> Any:
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def save_json(p: Path, obj: Any) -> None:
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
