# -*- coding: utf-8 -*-
"""安装器用的飞书只读查询（v2.6）

WHY 单独一个模块：
- 安装器的 UI 依赖 PyQt5，很多环境装不上，逻辑写在 UI 里就没法测。
  把「查飞书」这段抽出来，可以脱离 GUI 单测，也能拿真表跑。
- 只用标准库 urllib，不引入 requests —— 安装器要被 PyInstaller 打包，
  少一个依赖就少几 MB，也少一处打包坑。

用途：安装时把「地块/小区名称」从自由文本改成下拉选择。
     这是整套远端配置最大的隐患点 —— 名称打错一个字，程序就永远匹配
     不到那一行，而且是**静默回落本地、不报错**。从表里拉选项可以根治。
"""
from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass

_BASE = "https://open.feishu.cn/open-apis"
_TIMEOUT = 10

# 「模型配置」表字段名（与 src/feishu_constants.py 的 F_MODEL_* 保持一致）
F_PLOT = "标准地块"
F_STATUS = "状态"
F_TYPE = "厂商"
F_BASE_URL = "接口地址"
F_MODEL = "模型版本"
F_API_KEY = "API KEY"
STATUS_ACTIVE = "有效"


class FeishuLookupError(Exception):
    """查询失败（网络不通 / 凭证错 / 表不存在）—— 调用方应降级为手工输入"""


@dataclass(frozen=True)
class PlotConfig:
    """一个地块在「模型配置」表里的状态"""

    name: str
    exists: bool = False        # 表里有这一行
    active: bool = True         # 状态字段不是「无效」
    has_model: bool = False     # 厂商/接口地址/模型版本/API KEY 齐全
    provider: str = ""
    model: str = ""
    key_count: int = 0

    @property
    def ready(self) -> bool:
        """装机后服务能否正常起来"""
        return self.exists and self.active and self.has_model

    def describe(self) -> str:
        """给安装界面看的一句话"""
        if not self.exists:
            return "该地块不在「模型配置」表中，需先在飞书补建这一行"
        if not self.active:
            return "该地块状态=无效，远端配置已关闭，装完服务将无法启动"
        if not self.has_model:
            return "该地块尚未填写模型配置，装完服务将无法启动"
        return f"模型配置已就绪：{self.provider} / {self.model} / {self.key_count} 个 KEY"


def _get_json(url: str, token: str) -> dict:
    req = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {token}"}, method="GET",
    )
    return _send(req)


def _send(req: urllib.request.Request) -> dict:
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, socket.timeout, TimeoutError) as e:
        raise FeishuLookupError(f"网络不通: {e}") from e
    except (ValueError, UnicodeDecodeError) as e:
        raise FeishuLookupError(f"返回不是 JSON: {e}") from e
    if body.get("code") != 0:
        raise FeishuLookupError(f"飞书返回 {body.get('code')}: {body.get('msg')}")
    return body.get("data", {})


def get_token(app_id: str, app_secret: str) -> str:
    """取 tenant_access_token

    注意：它在响应的**根层级**返回，不在 data 里，所以不能复用 _send()。
    """
    if not app_id or not app_secret:
        raise FeishuLookupError("缺少 APP ID / App Secret")
    req = urllib.request.Request(
        f"{_BASE}/auth/v3/tenant_access_token/internal",
        data=json.dumps({"app_id": app_id, "app_secret": app_secret}).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, socket.timeout, TimeoutError) as e:
        raise FeishuLookupError(f"网络不通: {e}") from e
    if body.get("code") != 0:
        raise FeishuLookupError(f"鉴权失败 {body.get('code')}: {body.get('msg')}")
    token = body.get("tenant_access_token", "")
    if not token:
        raise FeishuLookupError("未取到 tenant_access_token")
    return token


def _cell(fields: dict, name: str) -> str:
    val = fields.get(name)
    if val is None:
        return ""
    if isinstance(val, list):
        out = []
        for item in val:
            out.append(str(item.get("text", "")) if isinstance(item, dict) else str(item))
        return "".join(out).strip()
    return str(val).strip()


def _key_count(raw: str) -> int:
    import re
    return len([k for k in re.split(r"[,，;；\r\n]+", raw or "") if k.strip()])


def fetch_plots(
    app_id: str, app_secret: str, app_token: str, table_id: str,
) -> list[PlotConfig]:
    """拉「模型配置」表的全部地块及其配置状态

    地块清单以**单选选项**为准而不是以记录为准：选项是运营维护的权威名单，
    而记录可能漏建。选项里有、记录里没有的地块会以 exists=False 返回，
    安装界面据此提示「需先在飞书补建这一行」。

    :raises FeishuLookupError: 任何一步失败 —— 调用方应降级为手工输入
    """
    token = get_token(app_id, app_secret)

    # 1) 单选选项 = 权威地块名单
    fields = _get_json(
        f"{_BASE}/bitable/v1/apps/{app_token}/tables/{table_id}/fields?page_size=100",
        token,
    ).get("items", [])
    options: list[str] = []
    for f in fields:
        if f.get("field_name") == F_PLOT:
            for opt in (f.get("property") or {}).get("options") or []:
                name = str(opt.get("name", "")).strip()
                if name:
                    options.append(name)
            break
    if not options:
        raise FeishuLookupError(f"字段「{F_PLOT}」没有可选项，请检查表结构")

    # 2) 记录 → 每个地块的配置状态
    rows: dict[str, dict] = {}
    page_token = ""
    while True:
        url = (f"{_BASE}/bitable/v1/apps/{app_token}/tables/{table_id}"
               f"/records?page_size=500")
        if page_token:
            url += f"&page_token={page_token}"
        data = _get_json(url, token)
        for rec in data.get("items", []):
            f = rec.get("fields", {})
            name = _cell(f, F_PLOT)
            if name:
                rows[name] = f
        if not data.get("has_more"):
            break
        page_token = data.get("page_token", "")
        if not page_token:
            break

    result: list[PlotConfig] = []
    for name in options:
        f = rows.get(name)
        if f is None:
            result.append(PlotConfig(name=name, exists=False))
            continue
        provider = _cell(f, F_TYPE)
        base_url = _cell(f, F_BASE_URL)
        model = _cell(f, F_MODEL)
        keys = _key_count(_cell(f, F_API_KEY))
        status = _cell(f, F_STATUS) or STATUS_ACTIVE
        result.append(PlotConfig(
            name=name,
            exists=True,
            active=(status == STATUS_ACTIVE),
            has_model=bool(provider and base_url and model and keys),
            provider=provider,
            model=model,
            key_count=keys,
        ))
    return result
