# -*- coding: utf-8 -*-
"""v2.6 安装器飞书查询（installer/feishu_lookup.py）

用途：安装时把「地块/小区名称」从自由文本改成下拉选择。
这是整套远端配置最大的隐患点 —— 名称打错一个字，程序就永远匹配不到那一行，
而且是**静默回落本地、不报错**。从表里拉选项可以根治。

核心不变量：
1. 地块名单以**单选选项**为准，不是以记录为准（选项是运营维护的权威名单，
   记录可能漏建；漏建的以 exists=False 返回，让安装界面能提示补建）
2. 任何失败都收敛成 FeishuLookupError，调用方据此降级为手工输入 ——
   小区机房网络不通时不能让安装器直接不可用
3. 只用标准库，不引入 requests
"""
from __future__ import annotations

import io
import json
import sys
import urllib.error
from pathlib import Path
from typing import Any

import pytest

INSTALLER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(INSTALLER_DIR))

import feishu_lookup as fl  # noqa: E402

APP, TBL = "app_token_x", "tblx"
CRED = ("cli_x", "secret_x")
URL = "https://open.bigmodel.cn/api/paas/v4/"


# ─── 打桩：按 URL 分派假响应 ────────────────────────────────


def _fake_http(monkeypatch: pytest.MonkeyPatch, routes: dict[str, Any]) -> list[str]:
    """routes: {url 关键字: dict 响应 或 Exception}；返回被请求过的 URL 列表"""
    seen: list[str] = []

    def fake_urlopen(req: Any, timeout: int = 0) -> Any:
        url = req.full_url if hasattr(req, "full_url") else str(req)
        seen.append(url)
        for key, resp in routes.items():
            if key in url:
                if isinstance(resp, Exception):
                    raise resp
                body = json.dumps(resp).encode("utf-8")

                class _Ctx:
                    def __enter__(self_inner): return io.BytesIO(body)
                    def __exit__(self_inner, *a): return False
                return _Ctx()
        raise AssertionError(f"未打桩的 URL: {url}")

    monkeypatch.setattr(fl.urllib.request, "urlopen", fake_urlopen)
    return seen


def _tok(code: int = 0) -> dict:
    return {"code": code, "msg": "ok", "tenant_access_token": "t_abc"}


def _fields(options: list[str]) -> dict:
    return {"code": 0, "data": {"items": [
        {"field_name": "别的字段", "type": 1},
        {"field_name": fl.F_PLOT, "type": 3,
         "property": {"options": [{"name": o} for o in options]}},
    ]}}


def _records(rows: list[dict]) -> dict:
    return {"code": 0, "data": {"items": [{"fields": r} for r in rows],
                                "has_more": False}}


def _full(plot: str, **over: Any) -> dict:
    d = {fl.F_PLOT: plot, fl.F_STATUS: "有效", fl.F_TYPE: "zhipu",
         fl.F_BASE_URL: URL, fl.F_MODEL: "glm-4.6v", fl.F_API_KEY: "K1,K2"}
    d.update(over)
    return d


# ─── 正常路径 ───────────────────────────────────────────────


def test_fetch_plots_states(monkeypatch: pytest.MonkeyPatch) -> None:
    """四种地块状态都要能被准确区分"""
    _fake_http(monkeypatch, {
        "tenant_access_token": _tok(),
        "/fields": _fields(["已就绪", "未填写", "已停用", "缺行"]),
        "/records": _records([
            _full("已就绪"),
            {fl.F_PLOT: "未填写"},
            _full("已停用", **{fl.F_STATUS: "无效"}),
            # "缺行" 故意不给记录
        ]),
    })
    got = {p.name: p for p in fl.fetch_plots(*CRED, APP, TBL)}
    assert len(got) == 4, "地块数应以单选选项为准"

    ok = got["已就绪"]
    assert ok.ready and ok.provider == "zhipu" and ok.key_count == 2
    assert "已就绪" in ok.describe()

    assert not got["未填写"].ready and got["未填写"].exists
    assert "尚未填写" in got["未填写"].describe()

    assert not got["已停用"].ready and not got["已停用"].active
    assert "无效" in got["已停用"].describe()

    assert not got["缺行"].exists
    assert "补建" in got["缺行"].describe()


def test_plot_list_comes_from_options_not_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """⭐ 记录里多出来的地块不算数：单选选项才是权威名单"""
    _fake_http(monkeypatch, {
        "tenant_access_token": _tok(),
        "/fields": _fields(["A"]),
        "/records": _records([_full("A"), _full("野生地块B")]),
    })
    names = [p.name for p in fl.fetch_plots(*CRED, APP, TBL)]
    assert names == ["A"]


@pytest.mark.parametrize("missing", [fl.F_TYPE, fl.F_BASE_URL, fl.F_MODEL, fl.F_API_KEY])
def test_incomplete_row_is_not_ready(
    monkeypatch: pytest.MonkeyPatch, missing: str,
) -> None:
    """身份字段缺任一即未就绪 —— 与运行时「全有或全无」保持一致"""
    _fake_http(monkeypatch, {
        "tenant_access_token": _tok(),
        "/fields": _fields(["A"]),
        "/records": _records([_full("A", **{missing: ""})]),
    })
    assert not fl.fetch_plots(*CRED, APP, TBL)[0].ready


def test_blank_status_treated_as_active(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_http(monkeypatch, {
        "tenant_access_token": _tok(),
        "/fields": _fields(["A"]),
        "/records": _records([_full("A", **{fl.F_STATUS: ""})]),
    })
    assert fl.fetch_plots(*CRED, APP, TBL)[0].ready


def test_pagination(monkeypatch: pytest.MonkeyPatch) -> None:
    """记录分页要走完，否则后面的地块会被误判成「缺行」"""
    pages = [
        {"code": 0, "data": {"items": [{"fields": _full("A")}],
                             "has_more": True, "page_token": "p2"}},
        {"code": 0, "data": {"items": [{"fields": _full("B")}], "has_more": False}},
    ]

    def fake_urlopen(req: Any, timeout: int = 0) -> Any:
        url = req.full_url
        if "tenant_access_token" in url:
            body = _tok()
        elif "/fields" in url:
            body = _fields(["A", "B"])
        else:
            body = pages[1] if "page_token=p2" in url else pages[0]

        class _Ctx:
            def __enter__(self): return io.BytesIO(json.dumps(body).encode())
            def __exit__(self, *a): return False
        return _Ctx()

    monkeypatch.setattr(fl.urllib.request, "urlopen", fake_urlopen)
    assert all(p.exists for p in fl.fetch_plots(*CRED, APP, TBL))


def test_key_count_mixed_separators() -> None:
    assert fl._key_count("K1, K2\nK3；K4，K5") == 5
    assert fl._key_count("") == 0
    assert fl._key_count(" ") == 0


# ─── 失败一律降级 ───────────────────────────────────────────


def test_missing_credentials() -> None:
    with pytest.raises(fl.FeishuLookupError, match="缺少"):
        fl.fetch_plots("", "", APP, TBL)


def test_network_down(monkeypatch: pytest.MonkeyPatch) -> None:
    """⭐ 小区机房网络不通 → 抛可识别异常，让安装器退回手工输入而不是崩掉"""
    _fake_http(monkeypatch, {
        "tenant_access_token": urllib.error.URLError("no route to host"),
    })
    with pytest.raises(fl.FeishuLookupError, match="网络不通"):
        fl.fetch_plots(*CRED, APP, TBL)


def test_bad_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_http(monkeypatch, {
        "tenant_access_token": {"code": 10003, "msg": "invalid param"},
    })
    with pytest.raises(fl.FeishuLookupError, match="鉴权失败"):
        fl.fetch_plots(*CRED, APP, TBL)


def test_table_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_http(monkeypatch, {
        "tenant_access_token": _tok(),
        "/fields": {"code": 1254041, "msg": "TableIdNotFound"},
    })
    with pytest.raises(fl.FeishuLookupError, match="1254041"):
        fl.fetch_plots(*CRED, APP, TBL)


def test_plot_field_without_options(monkeypatch: pytest.MonkeyPatch) -> None:
    """表结构不对（标准地块不是单选）→ 明确报错而不是返回空列表"""
    _fake_http(monkeypatch, {
        "tenant_access_token": _tok(),
        "/fields": {"code": 0, "data": {"items": [
            {"field_name": fl.F_PLOT, "type": 1},        # 文本，没有 options
        ]}},
    })
    with pytest.raises(fl.FeishuLookupError, match="没有可选项"):
        fl.fetch_plots(*CRED, APP, TBL)


def test_no_requests_dependency() -> None:
    """安装器要被 PyInstaller 打包，不能引入 requests"""
    src = (INSTALLER_DIR / "feishu_lookup.py").read_text(encoding="utf-8")
    assert "import requests" not in src and "from requests" not in src


# ─── v2.7: 表的粒度是 (标准地块, 子地块) 二元组 ──────────────
#
# 现场数据实测：模型配置表 171 行、170 个不同的子地块值，**每一行都填了
# 子地块**（没拆子地块的地块会把地块名重复填一遍）。所以"一个地块一行"
# 的旧假设不成立，安装界面必须做成地块→子地块的级联。

def test_one_plot_can_have_multiple_sub_plots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """逸天峰2、3地块 在表里就是两行"""
    _fake_http(monkeypatch, {
        "tenant_access_token": _tok(),
        "/fields": _fields(["逸天峰2、3地块"]),
        "/records": _records([
            _full("逸天峰2、3地块", **{fl.F_SUBPLOT: "逸天峰2地块"}),
            _full("逸天峰2、3地块", **{fl.F_SUBPLOT: "逸天峰3地块"}),
        ]),
    })
    plots = fl.fetch_plots(*CRED, APP, TBL)
    assert [p.sub_plot for p in plots] == ["逸天峰2地块", "逸天峰3地块"]
    assert {p.name for p in plots} == {"逸天峰2、3地块"}


def test_sub_plot_defaults_to_empty_when_column_blank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_http(monkeypatch, {
        "tenant_access_token": _tok(),
        "/fields": _fields(["A"]),
        "/records": _records([_full("A")]),
    })
    assert fl.fetch_plots(*CRED, APP, TBL)[0].sub_plot == ""


def test_plot_without_any_row_still_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """选项里有、记录里没有 → 仍要列出来，好让界面提示「需先补建这一行」"""
    _fake_http(monkeypatch, {
        "tenant_access_token": _tok(),
        "/fields": _fields(["A", "还没建行的地块"]),
        "/records": _records([_full("A")]),
    })
    plots = {p.name: p for p in fl.fetch_plots(*CRED, APP, TBL)}
    assert plots["还没建行的地块"].exists is False
    assert plots["还没建行的地块"].ready is False


def test_records_read_via_search_post(monkeypatch: pytest.MonkeyPatch) -> None:
    """主 base 的 GET list 慢到超时，记录必须走 POST records/search"""
    methods: dict[str, str] = {}

    def fake_urlopen(req: Any, timeout: int = 0) -> Any:
        methods[req.full_url] = req.get_method()
        if "tenant_access_token" in req.full_url:
            body = _tok()
        elif "/fields" in req.full_url:
            body = _fields(["A"])
        else:
            body = _records([_full("A")])

        class _Ctx:
            def __enter__(self): return io.BytesIO(json.dumps(body).encode())
            def __exit__(self, *a): return False
        return _Ctx()

    monkeypatch.setattr(fl.urllib.request, "urlopen", fake_urlopen)
    fl.fetch_plots(*CRED, APP, TBL)
    rec = [u for u in methods if "/records" in u]
    assert rec and all("/records/search" in u and methods[u] == "POST" for u in rec)
