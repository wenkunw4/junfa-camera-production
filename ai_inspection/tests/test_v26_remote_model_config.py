"""v2.6 大模型配置远端化

把厂商 / 接口地址 / 模型版本 / API KEY / 限流参数从每台机器的 config.yaml + .env
搬到飞书「模型配置」表（一个地块一行），实现「改一处表格 → 全网生效」。

核心不变量：
1. 匹配用**精确相等**，不能用前缀匹配
   —— 134 个地块中「俊发城芙蓉苑」是「俊发城芙蓉苑公寓」的前缀
2. 身份字段**全有或全无**，数值字段**逐项回落**
3. 降级链：表 → 本地缓存 → config.yaml/.env，任一级拿到完整配置即停
4. 三级都拿不到 KEY → 拒绝启动（校验点后移，不是取消校验）
"""
from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock

import pytest

import main as main_mod
from src.config import (
    AIProviderConfig,
    APIKey,
    AppConfig,
    FeishuConfig,
    FeishuTables,
    LoggingConfig,
    NotifierConfig,
    ScheduleConfig,
    ScreenshotConfig,
)
from src.feishu_business import _split_api_keys, get_ai_provider_override
from src.utils import ConfigError

URL = "https://open.bigmodel.cn/api/paas/v4/"


# ─── fixtures ───────────────────────────────────────────────


def _local_ai(keys: list[str] | None = None) -> AIProviderConfig:
    if keys is None:
        keys = ["localkey"]           # 注意：空列表是有意义的输入，不能用 `or` 兜底
    return AIProviderConfig(
        type="zhipu", base_url=URL, model="glm-4.6v",
        api_keys=[APIKey(env="ZHIPU_KEY_1", key=k) for k in keys],
        qpm_limit=60, max_concurrency=8, max_retries=3, request_timeout_sec=30,
    )


def _app_cfg(models_table: str = "tblmodels", site_name: str = "",
             units: list[str] | None = None,
             keys: list[str] | None = None) -> AppConfig:
    tables = FeishuTables(units="tu", points="tp", rules="tr",
                          records="trec", orders="tord", models=models_table)
    local = _local_ai(keys)
    return AppConfig(
        feishu=FeishuConfig(app_token="at", app_id="id", app_secret="sec", tables=tables),
        ai_provider=local,
        local_ai_provider=local,      # 与 load() 一致：钉住本地基准
        # v2.7: inspection_unit 已废弃；只剩 _legacy_units 供老机器推导 site_name
        _legacy_units=units if units is not None else ["俊发城茉莉苑秩序", "俊发城茉莉苑环境"],
        screenshot=ScreenshotConfig(), schedule=ScheduleConfig(),
        notifier=NotifierConfig(), logging=LoggingConfig(),
        site_name=site_name,
    )


def _row(plot: str, **f: Any) -> dict:
    return {"record_id": f"rec_{plot}", "fields": {"标准地块": plot, **f}}


def _full_row(plot: str, **over: Any) -> dict:
    base = {"状态": "有效", "厂商": "zhipu", "接口地址": URL,
            "模型版本": "glm-4.6v", "API KEY": "K1"}
    base.update(over)
    return _row(plot, **base)


def _fake_api(rows: list[dict], models_table: str = "tblmodels") -> MagicMock:
    api = MagicMock()
    api._cfg.tables.models = models_table
    api.list_records.return_value = rows
    return api


# ─── 1) 地块名解析 ──────────────────────────────────────────


def test_site_name_from_config_wins() -> None:
    cfg = _app_cfg(site_name="俊发城茉莉苑", units=["别的秩序", "别的环境"])
    assert cfg.resolve_site_name() == ("俊发城茉莉苑", "config.site_name")


def test_site_name_derived_from_units() -> None:
    """旧装机没有 site_name：去掉专业后缀推导，无需重装"""
    cfg = _app_cfg(units=["俊发城芙蓉苑公寓秩序", "俊发城芙蓉苑公寓环境"])
    name, src = cfg.resolve_site_name()
    assert name == "俊发城芙蓉苑公寓"
    assert "推导" in src


def test_site_name_ambiguous_returns_empty() -> None:
    """两个单位指向不同地块 → 不猜，返回空让调用方回落"""
    cfg = _app_cfg(units=["A秩序", "B环境"])
    name, src = cfg.resolve_site_name()
    assert name == ""
    assert "无法推导" in src


def test_site_name_no_units() -> None:
    assert _app_cfg(units=[]).resolve_site_name()[0] == ""


# ─── 2) KEY 池拆分 ──────────────────────────────────────────


@pytest.mark.parametrize("raw, expect", [
    ("K1,K2", ["K1", "K2"]),
    ("K1, K2\nK3；K4，K5", ["K1", "K2", "K3", "K4", "K5"]),
    ("K1,K1,K2", ["K1", "K2"]),                 # 去重保序
    ("  K1  ", ["K1"]),
    ("", []),
    (None, []),
])
def test_split_api_keys(raw: Any, expect: list[str]) -> None:
    assert _split_api_keys(raw) == expect


# ─── 3) 合并规则 with_overrides ─────────────────────────────


def test_overrides_full() -> None:
    local = _local_ai()
    merged = local.with_overrides({
        "type": "tongyi", "base_url": "https://dashscope.aliyuncs.com/x",
        "model": "qwen-vl", "keys": ["A", "B"],
        "request_timeout_sec": 45, "qpm_limit": 120, "max_concurrency": 12,
    })
    assert (merged.type, merged.model) == ("tongyi", "qwen-vl")
    assert merged.get_all_keys() == ["A", "B"]
    assert (merged.request_timeout_sec, merged.qpm_limit, merged.max_concurrency) == (45, 120, 12)


def test_overrides_returns_new_instance() -> None:
    """必须返回新实例：BaseAIProvider 的令牌桶/信号量在 __init__ 建好，改字段无效"""
    local = _local_ai()
    merged = local.with_overrides({"type": "x", "base_url": "https://a/b",
                                   "model": "m", "keys": ["K"]})
    assert merged is not local
    assert local.model == "glm-4.6v"          # 原对象未被修改
    assert local.get_all_keys() == ["localkey"]


def test_overrides_clears_single_key_fields() -> None:
    """切到远端 KEY 池后，单 KEY 兼容字段必须清空，避免与 api_keys 混淆"""
    local = AIProviderConfig(type="zhipu", base_url=URL, model="m",
                             api_key="old", api_key_env="ZHIPU_KEY_1")
    merged = local.with_overrides({"type": "zhipu", "base_url": URL,
                                   "model": "m2", "keys": ["NEW"]})
    assert merged.api_key == "" and merged.api_key_env == ""
    assert merged.get_all_keys() == ["NEW"]


@pytest.mark.parametrize("missing", ["type", "base_url", "model", "keys"])
def test_overrides_identity_all_or_nothing(missing: str) -> None:
    """身份字段缺任一 → 整行作废，绝不允许半套配置生效"""
    remote = {"type": "zhipu", "base_url": URL, "model": "m", "keys": ["K"]}
    remote[missing] = [] if missing == "keys" else ""
    with pytest.raises(ConfigError, match="身份字段缺失"):
        _local_ai().with_overrides(remote)


def test_overrides_rejects_non_https() -> None:
    with pytest.raises(ConfigError, match="https"):
        _local_ai().with_overrides({"type": "z", "base_url": "http://evil/x",
                                    "model": "m", "keys": ["K"]})


@pytest.mark.parametrize("field, bad", [
    ("request_timeout_sec", 3),      # < 5
    ("request_timeout_sec", 999),    # > 300
    ("qpm_limit", 0),
    ("qpm_limit", 5000),
    ("max_concurrency", 800),        # 手滑把 8 填成 800
    ("max_concurrency", 0),
])
def test_overrides_numeric_out_of_range_falls_back(field: str, bad: int) -> None:
    """数值越界只回落该项，模型仍按远端切换 —— 不能因调优参数手滑丢掉整套配置"""
    local = _local_ai()
    merged = local.with_overrides({"type": "zhipu", "base_url": URL,
                                   "model": "new-model", "keys": ["K"], field: bad})
    assert getattr(merged, field) == getattr(local, field)
    assert merged.model == "new-model"


@pytest.mark.parametrize("raw", [None, "", "abc", {}])
def test_overrides_numeric_blank_or_invalid_falls_back(raw: Any) -> None:
    merged = _local_ai().with_overrides({"type": "zhipu", "base_url": URL,
                                         "model": "m", "keys": ["K"],
                                         "qpm_limit": raw})
    assert merged.qpm_limit == 60


def test_url_whitelist() -> None:
    assert _local_ai().url_in_whitelist() is True
    off = AIProviderConfig(type="z", base_url="https://evil.example.com/v1", model="m")
    assert off.url_in_whitelist() is False


# ─── 4) 读表 get_ai_provider_override ───────────────────────


def test_override_exact_match() -> None:
    api = _fake_api([_full_row("俊发城茉莉苑", **{"API KEY": "K1,K2"})])
    got = get_ai_provider_override(api, "俊发城茉莉苑")
    assert got is not None
    assert got["keys"] == ["K1", "K2"] and got["model"] == "glm-4.6v"


def test_override_prefix_trap() -> None:
    """⭐ 核心：「俊发城芙蓉苑」不得命中「俊发城芙蓉苑公寓」那行"""
    api = _fake_api([_row("俊发城芙蓉苑"),                      # 本行未配置
                     _full_row("俊发城芙蓉苑公寓", 模型版本="glm-4v-flash")])
    # 命中的是自己那行（空 → 尚未配置），而不是「…公寓」那行
    assert get_ai_provider_override(api, "俊发城芙蓉苑") is None
    got = get_ai_provider_override(api, "俊发城芙蓉苑公寓")
    assert got is not None and got["model"] == "glm-4v-flash"


def test_override_status_inactive_is_opt_out() -> None:
    """状态=无效 → 该地块单独退出远端配置（就地回滚开关）"""
    api = _fake_api([_full_row("俊发城蔷薇苑", 状态="无效")])
    assert get_ai_provider_override(api, "俊发城蔷薇苑") is None


def test_override_blank_status_is_active() -> None:
    api = _fake_api([_full_row("A", 状态="")])
    assert get_ai_provider_override(api, "A") is not None


@pytest.mark.parametrize("table, site", [("", "A"), ("tblmodels", "")])
def test_override_disabled_paths(table: str, site: str) -> None:
    """未配置表 / 地块名为空 → 特性关闭"""
    assert get_ai_provider_override(_fake_api([_full_row("A")], table), site) is None


def test_override_no_row_for_site() -> None:
    assert get_ai_provider_override(_fake_api([_full_row("别的地块")]), "本地块") is None


# ─── 5) 四级降级 resolve_ai_config ──────────────────────────


def _patch_override(monkeypatch: pytest.MonkeyPatch, value: Any) -> None:
    def fake(_api: Any, _site: str, _sub: str = "") -> Any:
        if isinstance(value, Exception):
            raise value
        return value
    monkeypatch.setattr(main_mod, "get_ai_provider_override", fake)


def test_resolve_feature_off_when_no_table(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _app_cfg(models_table="")
    assert main_mod.resolve_ai_config(cfg, MagicMock()) is cfg.ai_provider


def test_resolve_uses_remote_and_writes_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    cfg = _app_cfg(site_name="俊发城茉莉苑")
    _patch_override(monkeypatch, {"type": "zhipu", "base_url": URL,
                                  "model": "remote-model", "keys": ["RK"]})
    out = main_mod.resolve_ai_config(cfg, MagicMock(), str(tmp_path / "config.yaml"))
    assert out.model == "remote-model" and out.get_all_keys() == ["RK"]
    cache = tmp_path / "config" / "ai_provider.cache.json"
    assert cache.exists()
    assert json.loads(cache.read_text(encoding="utf-8"))["model"] == "remote-model"


def test_resolve_falls_back_to_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    """飞书挂了 → 用上次已知可用值"""
    cache = tmp_path / "config" / "ai_provider.cache.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({"type": "zhipu", "base_url": URL,
                                 "model": "cached-model", "keys": ["CK"]}),
                     encoding="utf-8")
    cfg = _app_cfg(site_name="A")
    _patch_override(monkeypatch, RuntimeError("飞书不可达"))
    out = main_mod.resolve_ai_config(cfg, MagicMock(), str(tmp_path / "config.yaml"))
    assert out.model == "cached-model" and out.get_all_keys() == ["CK"]


def test_resolve_falls_back_to_local(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    cfg = _app_cfg(site_name="A")
    _patch_override(monkeypatch, RuntimeError("飞书不可达"))
    out = main_mod.resolve_ai_config(cfg, MagicMock(), str(tmp_path / "config.yaml"))
    assert out.model == "glm-4.6v" and out.get_all_keys() == ["localkey"]


def test_resolve_invalid_remote_row_falls_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    """远端行缺模型版本 → 整行作废；无缓存时回落本地（绝不半套生效）"""
    cfg = _app_cfg(site_name="A")
    _patch_override(monkeypatch, {"type": "zhipu", "base_url": URL,
                                  "model": "", "keys": ["RK"]})
    out = main_mod.resolve_ai_config(cfg, MagicMock(), str(tmp_path / "config.yaml"))
    assert out.model == "glm-4.6v" and out.get_all_keys() == ["localkey"]


def _seed_cache(tmp_path: Any, model: str = "cached-model") -> Any:
    cache = tmp_path / "config" / "ai_provider.cache.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"type": "zhipu", "base_url": URL,
                                 "model": model, "keys": ["CK"]}), encoding="utf-8")
    return cache


def test_explicit_optout_skips_cache_and_drops_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    """⭐ 状态=无效 是**指令**不是失败：必须跳过缓存直接回落本地，并清掉缓存

    端到端测出来的缺陷：不区分「读不到」与「明确不用」时，运营把某地块
    置为无效想就地回滚，进程却从缓存里把旧的远端配置又捡了回来 ——
    这个开关等于失效。清缓存还让回滚是持久的：之后飞书挂了也不会复活。
    """
    cache = _seed_cache(tmp_path)
    cfg = _app_cfg(site_name="A")
    _patch_override(monkeypatch, None)          # None = 明确不用远端
    out = main_mod.resolve_ai_config(cfg, MagicMock(), str(tmp_path / "config.yaml"))
    assert out.model == "glm-4.6v", "应回落本地而非缓存"
    assert out.get_all_keys() == ["localkey"]
    assert not cache.exists(), "明确退出远端时必须清掉缓存，否则回滚不持久"


def test_read_failure_still_uses_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    """飞书不可达 = 失败 → 缓存是正确兜底，且不得删除缓存"""
    cache = _seed_cache(tmp_path)
    cfg = _app_cfg(site_name="A")
    _patch_override(monkeypatch, RuntimeError("飞书不可达"))
    out = main_mod.resolve_ai_config(cfg, MagicMock(), str(tmp_path / "config.yaml"))
    assert out.model == "cached-model"
    assert cache.exists()


def test_malformed_remote_row_uses_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    """行填错了（缺字段）= 失败而非指令 → 仍用缓存，保持该地块可用"""
    _seed_cache(tmp_path)
    cfg = _app_cfg(site_name="A")
    _patch_override(monkeypatch, {"type": "zhipu", "base_url": URL,
                                  "model": "", "keys": ["RK"]})
    out = main_mod.resolve_ai_config(cfg, MagicMock(), str(tmp_path / "config.yaml"))
    assert out.model == "cached-model"


def test_explicit_optout_without_local_key_raises(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    """明确退出远端 + 本地也没 KEY → 拒绝启动（不能靠缓存蒙混过关）"""
    _seed_cache(tmp_path)
    cfg = _app_cfg(site_name="A", keys=[])
    _patch_override(monkeypatch, None)
    with pytest.raises(ConfigError, match="三级降级后仍为空"):
        main_mod.resolve_ai_config(cfg, MagicMock(), str(tmp_path / "config.yaml"))


def test_resolve_raises_when_no_key_anywhere(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    """⭐ 校验点后移不等于取消校验：三级都拿不到 KEY 必须拒绝启动"""
    cfg = _app_cfg(site_name="A", keys=[])
    _patch_override(monkeypatch, None)
    with pytest.raises(ConfigError, match="三级降级后仍为空"):
        main_mod.resolve_ai_config(cfg, MagicMock(), str(tmp_path / "config.yaml"))


# ─── 6) 从 YAML 加载：KEY 可以整个来自远端 ──────────────────


_YAML = """
feishu:
  app_token: "at"
  app_id_env: "T_APP_ID"
  app_secret_env: "T_APP_SECRET"
  tables:
    units: "tu"
    points: "tp"
    rules: "tr"
    records: "trec"
    orders: "tord"
{models_line}
inspection_unit: "俊发城茉莉苑秩序,俊发城茉莉苑环境"
site_name: "俊发城茉莉苑"
ai_provider:
  type: zhipu
  api_key_env: "T_MODEL_KEY"
  base_url: "https://open.bigmodel.cn/api/paas/v4/"
  model: "glm-4.6v"
screenshot:
  source: screenshot
schedule: {{}}
"""


def _write_yaml(tmp_path: Any, with_models: bool) -> str:
    line = '    models: "tblmodels"' if with_models else ""
    p = tmp_path / "config.yaml"
    p.write_text(_YAML.format(models_line=line), encoding="utf-8")
    return str(p)


def test_load_without_local_model_key_when_models_table_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    """⭐ 安装器不再写模型 KEY 后，配置必须仍能加载

    这个缺陷在 _from_dict 阶段就发作：api_key_env 指向的环境变量不存在时
    require_env 直接抛 ConfigError，进程连配置都读不完，**根本走不到**
    resolve_ai_config 的远端降级。只放宽 validate() 是不够的。
    """
    monkeypatch.setenv("T_APP_ID", "cli_x")
    monkeypatch.setenv("T_APP_SECRET", "sec_x")
    monkeypatch.delenv("T_MODEL_KEY", raising=False)

    cfg = AppConfig.load(_write_yaml(tmp_path, with_models=True))
    assert cfg.feishu.tables.models == "tblmodels"
    assert cfg.ai_provider.get_all_keys() == [], "本地无 KEY，等远端补"
    assert cfg.site_name == "俊发城茉莉苑"


def test_load_without_models_table_still_requires_local_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    """没配 models 表 → 保持 v2.5 行为：缺 KEY 就拒绝启动"""
    monkeypatch.setenv("T_APP_ID", "cli_x")
    monkeypatch.setenv("T_APP_SECRET", "sec_x")
    monkeypatch.delenv("T_MODEL_KEY", raising=False)

    with pytest.raises(ConfigError, match="T_MODEL_KEY"):
        AppConfig.load(_write_yaml(tmp_path, with_models=False))


def test_load_uses_local_key_when_present(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    """本地有 KEY 时仍照常读入，作为远端不可用时的兜底"""
    monkeypatch.setenv("T_APP_ID", "cli_x")
    monkeypatch.setenv("T_APP_SECRET", "sec_x")
    monkeypatch.setenv("T_MODEL_KEY", "local_fallback_key")

    cfg = AppConfig.load(_write_yaml(tmp_path, with_models=True))
    assert cfg.ai_provider.get_all_keys() == ["local_fallback_key"]
    assert cfg.local_ai_provider is not None, "load() 必须钉住本地基准"


# ─── 7) 表路由与启动校验 ────────────────────────────────────


def test_models_table_routes_to_own_app_token() -> None:
    tables = FeishuTables(units="tu", points="tp", rules="tr",
                          records="trec", orders="tord", models="tbm")
    f = FeishuConfig(app_token="BASE", app_id="i", app_secret="s", tables=tables,
                     biz_app_token="BIZ", models_app_token="SECRET")
    assert f.get_app_token("tp") == "BASE"
    assert f.get_app_token("trec") == "BIZ"
    assert f.get_app_token("tbm") == "SECRET"


def test_models_app_token_defaults_to_app_token() -> None:
    tables = FeishuTables(units="tu", points="tp", rules="tr",
                          records="trec", orders="tord", models="tbm")
    f = FeishuConfig(app_token="BASE", app_id="i", app_secret="s", tables=tables)
    assert f.get_app_token("tbm") == "BASE"


def test_validate_allows_empty_keys_when_models_table_set() -> None:
    """配了 models 表 → 启动期放行空 KEY 池（延迟到 resolve_ai_config 校验）"""
    _app_cfg(models_table="tbm", keys=[]).validate()


def test_validate_still_rejects_empty_keys_without_models_table() -> None:
    with pytest.raises(ConfigError, match="API KEY"):
        _app_cfg(models_table="", keys=[]).validate()
