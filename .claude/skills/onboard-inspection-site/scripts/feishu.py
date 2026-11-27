"""飞书客户端：token 缓存、限流退避、错误码分类。

凭证来源优先级：环境变量 FEISHU_APP_ID / FEISHU_APP_SECRET，
其次仓库根目录的 feishu-cri.txt（已 gitignore）。
"""
from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path

import requests

BASE = "https://open.feishu.cn/open-apis"
RETRYABLE = {1254607, 1254036, 99991400, 1254045, 1255001, 1255002, 1255003}

# 主 base 与各表（2026-09-20 核准）
MAIN_APP = "U7BCbPxHeaA9ZLsnXU9cPVSanag"
T_MODELS = "tblsq0qKGr9gh2Iu"   # 模型配置_todesk远程信息
T_ROSTER = "tbljps5EtNkAqTnc"   # 项目地块各专业负责人明细表
T_POINTS = "tblwHKS6ZNVRgtpo"   # 巡检点位_摄像头明细表
T_RELEASE = "tblLoH8sXqiQCRsY"  # 版本发布
SCHED_APP = "H1OEbSXhcaYHfusMCW6cwLWQnRe"
T_SCHED = "tblNFKedkMMJHlCH"    # AI巡检接入排期清单

TEMPLATE_APP = "Bxdgbi0RTau5mBsb09qcaufcncE"   # 模板_正式上线版
BIZ_FOLDER = "ZQjCf2HI8lOROddiswQcrKF1nQb"     # AI巡检业务表 文件夹

# 职能责任人按场景固定
FUNC_HEAD = {
    "环境类": ("刘涛", "ou_3a64b6620be1105080ab292cb2806e37"),
    "秩序类": ("李建明", "ou_a815e3f733ef4b26be0c709d7b5d0348"),
    "监控室类": ("李建明", "ou_a815e3f733ef4b26be0c709d7b5d0348"),
    "门岗类": ("李建明", "ou_a815e3f733ef4b26be0c709d7b5d0348"),
}
SCENES = list(FUNC_HEAD)

# 复制模板后需要打开的流程，其余保持关闭
WORKFLOWS_ON = ["巡检记录创建工单", "巡检异常复判正常", "二次报警派单"]


class FeishuError(RuntimeError):
    def __init__(self, code, msg, path):
        super().__init__(f"{path} -> {code} {msg}")
        self.code, self.msg = code, msg


def _creds() -> tuple[str, str]:
    aid, sec = os.environ.get("FEISHU_APP_ID"), os.environ.get("FEISHU_APP_SECRET")
    if aid and sec:
        return aid, sec
    for p in (Path.cwd(), *Path.cwd().parents):
        f = p / "feishu-cri.txt"
        if f.exists():
            txt = f.read_text(encoding="utf-8")
            aid = re.search(r"App ID[：:]\s*(\S+)", txt)
            sec = re.search(r"App Secret[：:]\s*(\S+)", txt)
            if aid and sec:
                return aid.group(1), sec.group(1)
    sys.exit("找不到飞书凭证：设置 FEISHU_APP_ID / FEISHU_APP_SECRET，"
             "或在仓库根目录放 feishu-cri.txt")


_tok = {"v": None, "exp": 0.0}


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


def api(method: str, path: str, **kw):
    last = None
    for i in range(6):
        try:
            headers = {"Authorization": "Bearer " + token(),
                       "Content-Type": "application/json; charset=utf-8"}
            if path.startswith("/base/v3/"):
                headers["X-App-Id"] = _creds()[0]
            r = requests.request(method, BASE + path,
                                 headers=headers,
                                 timeout=60, **kw)
            j = r.json()
            if j.get("code") == 0:
                return j.get("data", {}) or {}
            if j.get("code") in RETRYABLE:
                last = FeishuError(j["code"], j.get("msg"), path)
                time.sleep(2 + i * 2)
                continue
            raise FeishuError(j.get("code"), j.get("msg"), path)
        except requests.RequestException as e:
            last = e
            time.sleep(2 + i * 2)
    raise last if last else RuntimeError(f"{path} 重试耗尽")


def search(app: str, table: str, page_size: int = 500) -> list[dict]:
    out, pt = [], None
    while True:
        p = {"page_size": page_size}
        if pt:
            p["page_token"] = pt
        d = api("POST", f"/bitable/v1/apps/{app}/tables/{table}/records/search",
                params=p, json={})
        out += d.get("items", [])
        if not d.get("has_more"):
            return out
        pt = d.get("page_token")


def txt(v) -> str:
    """飞书文本/单选/公式值 → 纯字符串。"""
    if isinstance(v, str):
        return v
    if isinstance(v, list) and v and isinstance(v[0], dict):
        return v[0].get("text", "")
    if isinstance(v, dict):
        if "value" in v:
            return txt(v["value"])
        return v.get("text", "")
    return "" if v is None else str(v)


def people(v) -> list[tuple[str, str]]:
    """人员字段 → [(姓名, open_id)]。"""
    items = v.get("value") if isinstance(v, dict) else v
    if not isinstance(items, list):
        return []
    return [(x.get("name") or "", x["id"]) for x in items
            if isinstance(x, dict) and x.get("id")]
