"""v2.6 第 2 步：大模型配置热切换

全局兜底 job 按 TTL 复查飞书「模型配置」表，指纹变化则重建 provider 实例
并原子替换 inspector._ai —— 换模型 / 换 Key / 调限流不再需要重启 60 台机器。

核心不变量：
1. **必须重建实例**：BaseAIProvider.__init__ 里建好了 OpenAI client、
   每 KEY 的 TokenBucket 与 Semaphore，改 cfg 字段不会生效
2. **两处一起换**：inspector.py 的 max_workers 读 cfg.ai_provider.max_concurrency，
   不是 provider 内部值
3. **任何一步失败都保持旧 provider**：热切换失败绝不能让巡检停摆
4. 指纹里的 KEY 用 sha256，不能有明文（指纹会进日志）
"""
from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

import main as main_mod
from src.config import AIProviderConfig, APIKey

from tests.test_v26_remote_model_config import _app_cfg, _local_ai

URL = "https://open.bigmodel.cn/api/paas/v4/"


@pytest.fixture(autouse=True)
def _reset_swap_state() -> Any:
    """每个用例前后重置模块级热切换状态，避免互相污染"""
    main_mod._ai_cfg_last_check = 0.0
    main_mod._ai_cfg_fingerprint = None
    main_mod._config_path = "config.yaml"
    yield
    main_mod._ai_cfg_last_check = 0.0
    main_mod._ai_cfg_fingerprint = None


def _inspector(cfg: Any) -> MagicMock:
    insp = MagicMock()
    insp._cfg = cfg
    insp._feishu = MagicMock()
    insp._ai = MagicMock(name="old_provider")
    return insp


def _remote(model: str = "remote-model", keys: list[str] | None = None,
            **over: Any) -> AIProviderConfig:
    return AIProviderConfig(
        type="zhipu", base_url=URL, model=model,
        api_keys=[APIKey(env="<remote>", key=k) for k in (keys or ["RK1"])],
        qpm_limit=over.get("qpm_limit", 60),
        max_concurrency=over.get("max_concurrency", 8),
        max_retries=3,
        request_timeout_sec=over.get("request_timeout_sec", 30),
    )


def _patch(monkeypatch: pytest.MonkeyPatch, *, resolve: Any = None,
           provider: Any = None) -> MagicMock:
    """打桩 resolve_ai_config / get_ai_provider，返回新 provider 的 mock"""
    new_ai = MagicMock(name="new_provider")

    def fake_resolve(_cfg: Any, _feishu: Any, _path: str = "") -> Any:
        if isinstance(resolve, Exception):
            raise resolve
        return resolve

    def fake_factory(_ai_cfg: Any) -> Any:
        if isinstance(provider, Exception):
            raise provider
        return new_ai

    monkeypatch.setattr(main_mod, "resolve_ai_config", fake_resolve)
    monkeypatch.setattr(main_mod, "get_ai_provider", fake_factory)
    return new_ai


# ─── 指纹 ───────────────────────────────────────────────────


def test_fingerprint_detects_every_tracked_field() -> None:
    base = _remote()
    fp = main_mod._ai_config_fingerprint
    assert fp(base) == fp(_remote())                       # 同配置同指纹
    assert fp(base) != fp(_remote(model="other"))
    assert fp(base) != fp(_remote(keys=["RK2"]))           # 仅 KEY 变
    assert fp(base) != fp(_remote(qpm_limit=120))
    assert fp(base) != fp(_remote(max_concurrency=12))
    assert fp(base) != fp(_remote(request_timeout_sec=45))


def test_fingerprint_is_key_order_insensitive() -> None:
    """KEY 池顺序变化不算配置变化，避免无谓重建"""
    fp = main_mod._ai_config_fingerprint
    assert fp(_remote(keys=["A", "B"])) == fp(_remote(keys=["B", "A"]))


def test_fingerprint_contains_no_plaintext_key() -> None:
    """⭐ 指纹会进日志，绝不能含明文 KEY"""
    secret = "sk-super-secret-value-123456"
    joined = "".join(
        str(x) for x in main_mod._ai_config_fingerprint(_remote(keys=[secret]))
    )
    assert secret not in joined


# ─── 切换行为 ───────────────────────────────────────────────


def test_swap_happens_on_change(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _app_cfg(site_name="A")
    insp = _inspector(cfg)
    old_ai = insp._ai
    new_ai = _patch(monkeypatch, resolve=_remote(model="new-model",
                                                 max_concurrency=12))
    assert main_mod._maybe_swap_ai_provider(insp) is True
    assert insp._ai is new_ai and insp._ai is not old_ai
    # ⭐ 两处必须一起换：max_workers 读的是 AppConfig 那份
    assert cfg.ai_provider.model == "new-model"
    assert cfg.ai_provider.max_concurrency == 12


def test_no_swap_when_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _app_cfg(site_name="A")
    insp = _inspector(cfg)
    same = _remote()
    main_mod._ai_cfg_fingerprint = main_mod._ai_config_fingerprint(same)
    _patch(monkeypatch, resolve=same)
    old_ai = insp._ai
    assert main_mod._maybe_swap_ai_provider(insp) is False
    assert insp._ai is old_ai


def test_ttl_throttles_second_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """TTL 内的第二次调用直接返回，不再查飞书"""
    cfg = _app_cfg(site_name="A")
    insp = _inspector(cfg)
    calls: list[int] = []

    def counting_resolve(*_a: Any, **_k: Any) -> Any:
        calls.append(1)
        return _remote(model=f"m{len(calls)}")

    monkeypatch.setattr(main_mod, "resolve_ai_config", counting_resolve)
    monkeypatch.setattr(main_mod, "get_ai_provider", lambda _c: MagicMock())
    assert main_mod._maybe_swap_ai_provider(insp) is True
    assert main_mod._maybe_swap_ai_provider(insp) is False
    assert len(calls) == 1, "TTL 内不应重复查飞书"


def test_ttl_expiry_allows_recheck(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _app_cfg(site_name="A")
    insp = _inspector(cfg)
    _patch(monkeypatch, resolve=_remote(model="m1"))
    assert main_mod._maybe_swap_ai_provider(insp) is True
    main_mod._ai_cfg_last_check -= main_mod._AI_CFG_TTL_SEC + 1   # 让 TTL 过期
    _patch(monkeypatch, resolve=_remote(model="m2"))
    assert main_mod._maybe_swap_ai_provider(insp) is True
    assert cfg.ai_provider.model == "m2"


def test_feature_off_without_models_table(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _app_cfg(models_table="")
    insp = _inspector(cfg)
    monkeypatch.setattr(main_mod, "resolve_ai_config",
                        lambda *a, **k: pytest.fail("不该查飞书"))
    assert main_mod._maybe_swap_ai_provider(insp) is False


# ─── 失败时保持旧 provider ──────────────────────────────────


def test_resolve_failure_keeps_old_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _app_cfg(site_name="A")
    insp = _inspector(cfg)
    old_ai, old_cfg = insp._ai, cfg.ai_provider
    _patch(monkeypatch, resolve=RuntimeError("飞书不可达"))
    assert main_mod._maybe_swap_ai_provider(insp) is False
    assert insp._ai is old_ai and cfg.ai_provider is old_cfg


def test_provider_construction_failure_keeps_old(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """⭐ 新配置能解析但构造 provider 失败（如 base_url 不可达）→ 不能把巡检搞停"""
    cfg = _app_cfg(site_name="A")
    insp = _inspector(cfg)
    old_ai, old_cfg = insp._ai, cfg.ai_provider
    _patch(monkeypatch, resolve=_remote(model="bad"),
           provider=ValueError("构造失败"))
    assert main_mod._maybe_swap_ai_provider(insp) is False
    assert insp._ai is old_ai
    assert cfg.ai_provider is old_cfg, "构造失败时 AppConfig 也不能被改掉"


def test_swap_failure_does_not_advance_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """构造失败后指纹不能推进，否则下个周期会误判「配置未变」而永不重试"""
    cfg = _app_cfg(site_name="A")
    insp = _inspector(cfg)
    _patch(monkeypatch, resolve=_remote(model="bad"), provider=ValueError("x"))
    main_mod._maybe_swap_ai_provider(insp)
    assert main_mod._ai_cfg_fingerprint is None

    main_mod._ai_cfg_last_check -= main_mod._AI_CFG_TTL_SEC + 1
    new_ai = _patch(monkeypatch, resolve=_remote(model="bad"))   # 这次构造成功
    assert main_mod._maybe_swap_ai_provider(insp) is True
    assert insp._ai is new_ai


# ─── 本地基准不被热切换污染 ─────────────────────────────────


def _real_resolve(monkeypatch: pytest.MonkeyPatch, remote: Any) -> None:
    """只打桩读表，走真实的 resolve_ai_config —— 基准逻辑必须被真正执行"""
    monkeypatch.setattr(main_mod, "get_ai_provider_override",
                        lambda _a, _s, _sub="": remote)
    monkeypatch.setattr(main_mod, "get_ai_provider", lambda _c: MagicMock())


def test_local_baseline_survives_hot_swap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    """⭐ 端到端测出的缺陷：热切换后「回落本地」必须退到 config.yaml 原值

    热切换把 cfg.ai_provider 整个替换成远端配置。若继续拿它当"本地值"，
    第一次切换后本地基准就永久丢了 —— 运营把地块置为无效想回滚，
    实际会退到上一次的远端配置，回滚等于没做。
    """
    cfg = _app_cfg(site_name="A")
    insp = _inspector(cfg)
    main_mod._config_path = str(tmp_path / "config.yaml")

    # ① 切到远端
    _real_resolve(monkeypatch, {"type": "zhipu", "base_url": URL,
                                "model": "remote-model", "keys": ["RK"],
                                "request_timeout_sec": 45})
    assert main_mod._maybe_swap_ai_provider(insp) is True
    assert cfg.ai_provider.model == "remote-model"
    assert cfg.local_ai_provider is not None
    assert cfg.local_ai_provider.model == "glm-4.6v", "基准不能被改写"

    # ② 该地块退出远端 → 必须回到 config.yaml 原值，而不是 remote-model
    main_mod._ai_cfg_last_check -= main_mod._AI_CFG_TTL_SEC + 1
    _real_resolve(monkeypatch, None)
    assert main_mod._maybe_swap_ai_provider(insp) is True
    assert cfg.ai_provider.model == "glm-4.6v"
    assert cfg.ai_provider.request_timeout_sec == 30
    assert cfg.ai_provider.get_all_keys() == ["localkey"]


def test_blank_numeric_falls_back_to_original_local_after_swap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    """数值留空 = 沿用 config.yaml 值，不是"沿用上次远端值"

    同一个基准污染问题的另一个出口：先切到 qpm=120 的远端配置，
    再改成留空，应回到本地的 60 而不是停在 120。
    """
    cfg = _app_cfg(site_name="A")
    insp = _inspector(cfg)
    main_mod._config_path = str(tmp_path / "config.yaml")
    base = {"type": "zhipu", "base_url": URL, "model": "m", "keys": ["RK"]}

    _real_resolve(monkeypatch, {**base, "qpm_limit": 120})
    assert main_mod._maybe_swap_ai_provider(insp) is True
    assert cfg.ai_provider.qpm_limit == 120

    main_mod._ai_cfg_last_check -= main_mod._AI_CFG_TTL_SEC + 1
    _real_resolve(monkeypatch, {**base, "qpm_limit": None})   # 运营清空了该列
    assert main_mod._maybe_swap_ai_provider(insp) is True
    assert cfg.ai_provider.qpm_limit == 60, "应回到 config.yaml 的 60"


def test_baseline_self_pinned_on_first_resolve(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    """基准在 resolve_ai_config 内部自钉，手工构造 AppConfig 的路径也绕不过去"""
    cfg = _app_cfg(site_name="A")
    cfg.local_ai_provider = None                     # 模拟未经 load() 构造
    original = cfg.ai_provider
    monkeypatch.setattr(main_mod, "get_ai_provider_override", lambda _a, _s, _sub="": None)
    main_mod.resolve_ai_config(cfg, MagicMock(), str(tmp_path / "config.yaml"))
    assert cfg.local_ai_provider is original


# ─── provider_type 公开属性 ─────────────────────────────────


def test_provider_type_property() -> None:
    from unittest.mock import patch as _p

    from src.ai_provider import base as ai_base
    from src.ai_provider.zhipu import ZhipuProvider
    cfg = _local_ai()
    with _p.object(ai_base, "OpenAI", lambda **kw: MagicMock()):
        p = ZhipuProvider(cfg)
    assert p.provider_type == "zhipu"
