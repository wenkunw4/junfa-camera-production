"""v2.4 多 KEY 配置加载测试（YAML → AIProviderConfig）

WHY: 60+ 小区部署时，config.yaml 必须能加载多 KEY 列表（从 env 读 KEY 值）。
     同时保留单 KEY 兼容（v2.3 旧 config.yaml 不改也能跑）。
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from src.config import AIProviderConfig, APIKey, AppConfig, ConfigError


# ─── Fixture ────────────────────────────────────────────────


@pytest.fixture
def fake_env(monkeypatch: pytest.MonkeyPatch):
    """设置一组假环境变量（FEISHU + 3 个 ZHIPU_KEY）"""
    monkeypatch.setenv("FEISHU_APP_ID", "cli_test")
    monkeypatch.setenv("FEISHU_APP_SECRET", "secret_test")
    monkeypatch.setenv("ZHIPU_KEY_1", "key_1_" + "x" * 30)
    monkeypatch.setenv("ZHIPU_KEY_2", "key_2_" + "y" * 30)
    monkeypatch.setenv("ZHIPU_KEY_3", "key_3_" + "z" * 30)
    monkeypatch.setenv("SINGLE_KEY", "single_" + "x" * 30)
    return monkeypatch


def _write_yaml(tmp_path: Path, body: str) -> str:
    p = tmp_path / "config.yaml"
    p.write_text(body, encoding="utf-8")
    return str(p)


_BASE_YAML = """
feishu:
  app_token: "U_test"
  app_id_env: "FEISHU_APP_ID"
  app_secret_env: "FEISHU_APP_SECRET"
  tables:
    units: "tblU"
    points: "tblP"
    rules: "tblR"
    records: "tblRec"
    orders: "tblO"
inspection_unit: ["unit_test"]
screenshot:
  source: "camera"
  output_dir: "/tmp/test"
schedule:
  interval_minutes: 10
notifier:
  enabled: false
logging:
  level: "INFO"
"""


# ─── test_load_multi_key_config ─────────────────────────────


def test_load_multi_key_config(fake_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """YAML 含 api_keys: list[dict] → 加载后 3 个 KEY"""
    yaml = _BASE_YAML + """
ai_provider:
  type: "zhipu"
  api_keys:
    - env: "ZHIPU_KEY_1"
    - env: "ZHIPU_KEY_2"
    - env: "ZHIPU_KEY_3"
  base_url: "https://test.bigmodel.cn/api/paas/v4"
  model: "GLM-4.6V"
  qpm_limit: 60
  max_concurrency: 4
  max_retries: 2
"""
    path = _write_yaml(tmp_path, yaml)
    cfg = AppConfig.load(path)
    # 三个 KEY 都加载
    assert len(cfg.ai_provider.api_keys) == 3
    envs = [k.env for k in cfg.ai_provider.api_keys]
    assert envs == ["ZHIPU_KEY_1", "ZHIPU_KEY_2", "ZHIPU_KEY_3"]
    # key 字段从 env 读
    for k in cfg.ai_provider.api_keys:
        assert k.key.startswith("key_") or k.key.startswith("single_")
    # get_all_keys 返回 3 个
    assert len(cfg.ai_provider.get_all_keys()) == 3


def test_load_single_base_compat(fake_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """v2.3 旧 config.yaml（api_key_env 单 KEY）仍兼容"""
    yaml = _BASE_YAML + """
ai_provider:
  type: "zhipu"
  api_key_env: "AI_API_KEY"
  base_url: "https://test.bigmodel.cn/api/paas/v4"
  model: "GLM-4.6V"
  qpm_limit: 60
  max_concurrency: 4
  max_retries: 2
"""
    # 给 AI_API_KEY 配一个值（旧 yaml 习惯）
    fake_env.setenv("AI_API_KEY", "legacy_key_" + "x" * 30)
    path = _write_yaml(tmp_path, yaml)
    cfg = AppConfig.load(path)
    # 单 KEY 模式
    assert cfg.ai_provider.api_keys == []
    assert cfg.ai_provider.api_key_env == "AI_API_KEY"
    assert len(cfg.ai_provider.api_key) >= 30
    # get_all_keys 返回 [api_key]
    assert cfg.ai_provider.get_all_keys() == [cfg.ai_provider.api_key]


def test_get_master_api_lazy_init_does_not_apply(tmp_path: Path) -> None:
    """v2.4 没有 master/社区 base 概念——本测试是占位：单 base 模式直接返回 cfg"""
    # 占位：v2.4 取消了混合 base 架构，所以本测试只验证单 base 仍工作
    yaml = _BASE_YAML + """
ai_provider:
  type: "zhipu"
  api_key_env: "AI_API_KEY"
  base_url: "https://test.bigmodel.cn/api/paas/v4"
  model: "GLM-4.6V"
  qpm_limit: 60
"""
    # 不需要真 env，纯结构验证
    import os
    os.environ["FEISHU_APP_ID"] = "cli_test"
    os.environ["FEISHU_APP_SECRET"] = "secret_test"
    os.environ["AI_API_KEY"] = "k_" + "x" * 30
    path = _write_yaml(tmp_path, yaml)
    cfg = AppConfig.load(path)
    # 单 base 模式：app_token 仍存在
    assert cfg.feishu.app_token == "U_test"
    assert cfg.feishu.tables.units == "tblU"


def test_get_community_api_lazy_init_does_not_apply(tmp_path: Path) -> None:
    """v2.4 占位：单 base 模式没有 community_api"""
    import os
    os.environ["FEISHU_APP_ID"] = "cli_test"
    os.environ["FEISHU_APP_SECRET"] = "secret_test"
    os.environ["AI_API_KEY"] = "k_" + "x" * 30
    yaml = _BASE_YAML + """
ai_provider:
  type: "zhipu"
  api_key_env: "AI_API_KEY"
  base_url: "https://test"
  model: "GLM-4.6V"
"""
    path = _write_yaml(tmp_path, yaml)
    cfg = AppConfig.load(path)
    # 单 base 模式：tables 5 张表都在
    assert cfg.feishu.tables.points == "tblP"
    assert cfg.feishu.tables.records == "tblRec"


def test_is_multi_base_detection_returns_false(tmp_path: Path) -> None:
    """v2.4 没有 is_multi_base 概念（已取消混合 base），本测试是占位"""
    import os
    os.environ["FEISHU_APP_ID"] = "cli_test"
    os.environ["FEISHU_APP_SECRET"] = "secret_test"
    os.environ["AI_API_KEY"] = "k_" + "x" * 30
    yaml = _BASE_YAML + """
ai_provider:
  type: "zhipu"
  api_key_env: "AI_API_KEY"
  base_url: "https://test"
  model: "GLM-4.6V"
"""
    path = _write_yaml(tmp_path, yaml)
    cfg = AppConfig.load(path)
    # 占位：v2.4 简化为单 base，FeishuConfig 不再有 master/community 字段
    assert hasattr(cfg.feishu, "app_token")
    assert hasattr(cfg.feishu, "tables")
    # 5 张表都在
    assert all([
        cfg.feishu.tables.units,
        cfg.feishu.tables.points,
        cfg.feishu.tables.rules,
        cfg.feishu.tables.records,
        cfg.feishu.tables.orders,
    ])


# ─── APIKey / api_keys 边界测试 ────────────────────────────


def test_api_key_field_missing_raises_config_error(
    fake_env: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """api_keys 项缺 env 字段 → ConfigError"""
    yaml = _BASE_YAML + """
ai_provider:
  type: "zhipu"
  api_keys:
    - env: "ZHIPU_KEY_1"
    - wrong: "ZHIPU_KEY_2"   # 缺 env
  base_url: "https://test"
  model: "GLM-4.6V"
"""
    path = _write_yaml(tmp_path, yaml)
    with pytest.raises(ConfigError) as exc_info:
        AppConfig.load(path)
    assert "env" in str(exc_info.value)


def test_api_keys_env_not_set_raises_config_error(
    fake_env: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """api_keys 中的 env 没设置 → ConfigError"""
    fake_env.delenv("ZHIPU_KEY_2", raising=False)
    yaml = _BASE_YAML + """
ai_provider:
  type: "zhipu"
  api_keys:
    - env: "ZHIPU_KEY_1"
    - env: "ZHIPU_KEY_2"  # 这个 env 不存在
  base_url: "https://test"
  model: "GLM-4.6V"
"""
    path = _write_yaml(tmp_path, yaml)
    with pytest.raises(ConfigError) as exc_info:
        AppConfig.load(path)
    assert "ZHIPU_KEY_2" in str(exc_info.value)


def test_no_keys_configured_raises_config_error(
    fake_env: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """既无 api_keys 也无 api_key_env → ConfigError"""
    yaml = _BASE_YAML + """
ai_provider:
  type: "zhipu"
  base_url: "https://test"
  model: "GLM-4.6V"
"""
    path = _write_yaml(tmp_path, yaml)
    with pytest.raises(ConfigError) as exc_info:
        AppConfig.load(path)
    assert "API KEY" in str(exc_info.value)


def test_api_key_too_short_raises_config_error(
    fake_env: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """API KEY 长度不限 (王大人 2026-07-10 13:52 拍板 BUG 38)

    原行为: API KEY 长度 < 30 → ConfigError
    现行为: 大模型 API KEY 不做任何限制, 任意长度都接受
    不同厂商的 key 长度差异巨大 (Anthropic 短, OpenAI/Azure 长, Ollama 本地无 key)
    """
    fake_env.setenv("SHORT_KEY", "abc")
    yaml = _BASE_YAML + """
ai_provider:
  type: "zhipu"
  api_keys:
    - env: "SHORT_KEY"
  base_url: "https://test"
  model: "GLM-4.6V"
"""
    path = _write_yaml(tmp_path, yaml)
    # BUG 38: 不再抛错, 任何长度 key 都接受
    cfg = AppConfig.load(path)
    assert cfg.ai_provider.get_all_keys() == ["abc"]


def test_api_keys_take_priority_over_api_key_env(
    fake_env: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """同时配 api_keys 和 api_key_env → api_keys 优先（api_key_env 被忽略）"""
    fake_env.setenv("AI_API_KEY", "single_" + "x" * 30)
    yaml = _BASE_YAML + """
ai_provider:
  type: "zhipu"
  api_keys:
    - env: "ZHIPU_KEY_1"
    - env: "ZHIPU_KEY_2"
  api_key_env: "AI_API_KEY"   # 这行被忽略
  base_url: "https://test"
  model: "GLM-4.6V"
"""
    path = _write_yaml(tmp_path, yaml)
    cfg = AppConfig.load(path)
    # api_keys 生效，api_key_env 不强制读
    assert len(cfg.ai_provider.api_keys) == 2
    # api_key_env 字段被记录但不影响 KEY 池
    assert cfg.ai_provider.get_all_keys() == [k.key for k in cfg.ai_provider.api_keys]
