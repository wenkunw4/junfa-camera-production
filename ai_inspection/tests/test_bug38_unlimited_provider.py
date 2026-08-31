# -*- coding: utf-8 -*-
"""
BUG 38 + BUG 38b 修复验证测试
===============================

王大人 2026-07-10 13:52 拍板 (铁律):
  "大模型API配置信息 不做任何限制, 并不是只能填zhipu, tongyi, doubao, wenxin
   这几个, 包括URL, 大模型api key长度 这些都不做限制. 不是所有的大模型APIkey
   都是一个长度"

修法:
  1. src/config.py 删 valid_types 硬限制 (line 387-391)
  2. src/config.py 删 API KEY 长度 ≥ 30 硬限制 (line 402-405)
  3. src/ai_provider/base.py get_provider 未知 type → fallback 到 BaseAIProvider
  4. installer/installer_constants.py PROVIDER_TYPE_MAP 加 "其他(custom)" + BUG 38 修正
  5. installer/installer_core.py _patch_ai_provider regex 放宽到 7 种
  6. installer/installer_ui.py 大模型配置 Tab 加说明

铁律 (王大人 7/10 13:52 拍板, 绝对不能动):
  - ❌ 不动 src/inspector.py / src/feishu_*.py / src/main.py
  - ❌ 不动 deploy/
  - ❌ 不动 BUG 32-37 修法
  - ❌ 不动 _inspect_point / _inspect_point_locked / _execute_action
  - ❌ 不动 _cycle_locks_guard
  - ❌ 不动 6 Action 状态机
  - ❌ 不动 _sm.decide
  ✅ 只改 src/config.py + src/ai_provider/base.py + installer/* (PROVIDER_TYPE_MAP + regex + UI)

跑法:
  cd /home/gem/workspace/agent/workspace/ai_inspection
  python -m pytest tests/test_bug38_unlimited_provider.py -v
"""

from __future__ import annotations

import os
import sys
import pytest
from pathlib import Path

# 允许从 src/ 直接 import
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


# ─────────────────────────────────────────────
# 共享 fixture: 假飞书 + 假 AI key env
# ─────────────────────────────────────────────

@pytest.fixture
def fake_env(monkeypatch):
    """设置一组假环境变量 (FEISHU_APP_ID/SECRET + 测试用 KEY)"""
    monkeypatch.setenv("FEISHU_APP_ID", "cli_test_app_id")
    monkeypatch.setenv("FEISHU_APP_SECRET", "secret_test_secret")
    yield monkeypatch


_BASE_YAML = """
feishu:
  app_token: "U7BCbPxHeaA9ZLsnXU9cPVSanag"
  biz_app_token: "biz_token"
  app_id_env: "FEISHU_APP_ID"
  app_secret_env: "FEISHU_APP_SECRET"
  tables:
    units: "tbl_units"
    points: "tbl_points"
    rules: "tbl_rules"
    records: "tbl_records"
    orders: "tbl_orders"
  http_timeout_sec: 15
  max_retries: 3

inspection_unit: "测试小区秩序,测试小区环境"
"""


def _write_yaml(tmp_path: Path, body: str) -> Path:
    """把 yaml 字符串写到 tmp_path/config.yaml, 返回路径"""
    full = _BASE_YAML + body + """
screenshot:
  source: "camera"
  output_dir: "{tmp}/screenshots"
  quality: 2
  timeout_sec: 10
  max_consecutive_failures: 3

schedule:
  interval_minutes: 10
  cycle_window_sec: 60
  default_point_freq_sec: 300
  min_point_freq_sec: 10

notifier:
  enabled: false
  webhook_url_env: "FEISHU_WEBHOOK_URL"

logging:
  level: "INFO"
  file: "logs/app.log"
  max_size_mb: 100
  backup_count: 10
""".format(tmp=str(tmp_path))
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(full, encoding="utf-8")
    return cfg_path


# ─────────────────────────────────────────────
# Test 1: 任意 type 都能通过 validate (不限 4 厂商)
# ─────────────────────────────────────────────
class TestNoTypeRestriction:
    """BUG 38 修法: ai_provider.type 不做硬限制, 任意 type 都能通过 validate"""

    @pytest.mark.parametrize("provider_type", [
        "moonshot",     # 月之暗面
        "kimi",         # Moonshot 别名
        "custom",       # 用户自填
        "azure",        # 微软 Azure
        "anthropic",    # Claude
        "openai",       # OpenAI
        "claude",       # Anthropic 别名
        "ollama",       # 本地 Ollama
        "self_hosted",  # 自建
        "百川",         # 中文 type
    ])
    def test_no_type_restriction(self, tmp_path, fake_env, provider_type):
        """任意 type (如 moonshot / kimi / custom / azure) 都能通过 validate

        WHY: 王大人 7/10 13:52 拍板, 大模型API配置信息 不做任何限制
        """
        fake_env.setenv("TEST_KEY", "test_key_" + "x" * 30)
        body = f"""
ai_provider:
  type: "{provider_type}"
  api_key_env: "TEST_KEY"
  base_url: "https://api.example.com/v1"
  model: "test-model"
  qpm_limit: 60
  max_concurrency: 8
  max_retries: 3
  retry_backoff: [1, 2, 4]
  request_timeout_sec: 30
"""
        cfg_path = _write_yaml(tmp_path, body)

        from src.config import AppConfig
        cfg = AppConfig.load(cfg_path)
        # validate 不再抛 ConfigError
        cfg.validate()  # 不抛错就 OK
        assert cfg.ai_provider.type == provider_type


# ─────────────────────────────────────────────
# Test 2: 任意长度 key 都能通过 (不限 ≥ 30)
# ─────────────────────────────────────────────
class TestNoKeyLengthRestriction:
    """BUG 38 修法: API KEY 长度不限, 任意长度都接受"""

    @pytest.mark.parametrize("key_len", [5, 10, 20, 30, 50, 100, 200])
    def test_no_key_length_restriction(self, tmp_path, fake_env, key_len):
        """任意长度 key (5 / 10 / 30 / 100) 都能通过 validate

        WHY: 不同厂商的 key 长度差异巨大:
             - Claude/Anthropic 短 (几十字符)
             - OpenAI/Azure 长 (上百字符)
             - 本地 Ollama 几乎无 key
             任何非空字符串都接受
        """
        fake_key = "x" * key_len
        fake_env.setenv("VAR_LEN_KEY", fake_key)
        body = f"""
ai_provider:
  type: "zhipu"
  api_key_env: "VAR_LEN_KEY"
  base_url: "https://api.example.com/v1"
  model: "test-model"
  qpm_limit: 60
  max_concurrency: 8
  max_retries: 3
  retry_backoff: [1, 2, 4]
  request_timeout_sec: 30
"""
        cfg_path = _write_yaml(tmp_path, body)

        from src.config import AppConfig
        cfg = AppConfig.load(cfg_path)
        cfg.validate()  # 不抛错就 OK
        all_keys = cfg.ai_provider.get_all_keys()
        assert all_keys == [fake_key]


# ─────────────────────────────────────────────
# Test 3: get_provider 自定义 type → BaseAIProvider fallback
# ─────────────────────────────────────────────
class TestCustomProviderFallback:
    """BUG 38b 修法: 任意 type 走 BaseAIProvider (OpenAI 兼容 SDK)"""

    def _make_cfg(self, provider_type: str) -> "AIProviderConfig":
        from src.config import AIProviderConfig
        return AIProviderConfig(
            type=provider_type,
            api_key="test_key_" + "x" * 30,
            api_key_env="AI_API_KEY",
            base_url="https://api.example.com/v1",
            model="test-model",
            qpm_limit=60,
            max_concurrency=2,
            max_retries=2,
            retry_backoff=[0.01, 0.02, 0.04],
            request_timeout_sec=5,
        )

    @pytest.mark.parametrize("provider_type", [
        "moonshot", "kimi", "custom", "azure", "anthropic",
        "openai", "claude", "ollama", "self_hosted",
    ])
    def test_custom_provider_fallback(self, provider_type):
        """get_provider 任意 type 返回 BaseAIProvider 实例 (走 OpenAI 兼容 SDK)

        WHY: 4 家厂商差异只在 base_url/model/api_key, 用 OpenAI 兼容 SDK 任意 type 都能跑
        """
        from src.ai_provider import BaseAIProvider, get_ai_provider
        cfg = self._make_cfg(provider_type)
        provider = get_ai_provider(cfg)
        assert isinstance(provider, BaseAIProvider)
        assert provider._cfg.type == provider_type


# ─────────────────────────────────────────────
# Test 4: 已知 4 厂商仍正常返回
# ─────────────────────────────────────────────
class TestKnownProvidersStillWork:
    """BUG 38b 修法不 regress 已知 4 厂商"""

    def _make_cfg(self, provider_type: str) -> "AIProviderConfig":
        from src.config import AIProviderConfig
        return AIProviderConfig(
            type=provider_type,
            api_key="test_key_" + "x" * 30,
            api_key_env="AI_API_KEY",
            base_url="https://api.example.com/v1",
            model="test-model",
            qpm_limit=60,
            max_concurrency=2,
            max_retries=2,
            retry_backoff=[0.01, 0.02, 0.04],
            request_timeout_sec=5,
        )

    def test_known_provider_still_works_zhipu(self):
        """zhipu → ZhipuProvider"""
        from src.ai_provider import ZhipuProvider, get_ai_provider
        cfg = self._make_cfg("zhipu")
        provider = get_ai_provider(cfg)
        assert isinstance(provider, ZhipuProvider)

    def test_known_provider_still_works_tongyi(self):
        """tongyi → TongyiProvider"""
        from src.ai_provider import TongyiProvider, get_ai_provider
        cfg = self._make_cfg("tongyi")
        provider = get_ai_provider(cfg)
        assert isinstance(provider, TongyiProvider)

    def test_known_provider_still_works_doubao(self):
        """doubao → DoubaoProvider"""
        from src.ai_provider import DoubaoProvider, get_ai_provider
        cfg = self._make_cfg("doubao")
        provider = get_ai_provider(cfg)
        assert isinstance(provider, DoubaoProvider)

    def test_known_provider_still_works_wenxin(self):
        """wenxin → WenxinProvider"""
        from src.ai_provider import WenxinProvider, get_ai_provider
        cfg = self._make_cfg("wenxin")
        provider = get_ai_provider(cfg)
        assert isinstance(provider, WenxinProvider)


# ─────────────────────────────────────────────
# Test 5: installer/installer_constants.py mapping
# ─────────────────────────────────────────────
class TestInstallerProviderMap:
    """BUG 38 修法: installer/installer_constants.py PROVIDER_TYPE_MAP 修正"""

    def test_installer_map_zhipu(self):
        """智谱 → zhipu"""
        from installer.installer_constants import PROVIDER_TYPE_MAP
        assert PROVIDER_TYPE_MAP["智谱"] == "zhipu"

    def test_installer_map_tongyi(self):
        """通义千问 → tongyi (BUG 38 修正, 原 qwen)"""
        from installer.installer_constants import PROVIDER_TYPE_MAP
        assert PROVIDER_TYPE_MAP["通义千问"] == "tongyi"
        # 关键: 不再是 "qwen" (业务代码不支持 qwen)
        assert PROVIDER_TYPE_MAP["通义千问"] != "qwen"

    def test_installer_map_wenxin(self):
        """文心 → wenxin (BUG 38 修正, 原 ernie)"""
        from installer.installer_constants import PROVIDER_TYPE_MAP
        assert PROVIDER_TYPE_MAP["文心"] == "wenxin"
        assert PROVIDER_TYPE_MAP["文心"] != "ernie"

    def test_installer_map_doubao(self):
        """豆包 → doubao"""
        from installer.installer_constants import PROVIDER_TYPE_MAP
        assert PROVIDER_TYPE_MAP["豆包"] == "doubao"

    def test_installer_map_deepseek(self):
        """DeepSeek → deepseek (走 BUG 38b fallback)"""
        from installer.installer_constants import PROVIDER_TYPE_MAP
        assert PROVIDER_TYPE_MAP["DeepSeek"] == "deepseek"

    def test_installer_map_custom(self):
        """其他(custom) → custom (新增, BUG 38)"""
        from installer.installer_constants import PROVIDER_TYPE_MAP
        assert "其他(custom)" in PROVIDER_TYPE_MAP
        assert PROVIDER_TYPE_MAP["其他(custom)"] == "custom"

    def test_installer_key_env_map_tongyi(self):
        """通义千问 env → TONGYI_KEY_1 (BUG 38 修正, 原 QWEN_KEY_1)"""
        from installer.installer_constants import PROVIDER_KEY_ENV_MAP
        assert PROVIDER_KEY_ENV_MAP["通义千问"] == "TONGYI_KEY_1"

    def test_installer_key_env_map_custom(self):
        """其他(custom) env → CUSTOM_KEY_1 (新增, BUG 38)"""
        from installer.installer_constants import PROVIDER_KEY_ENV_MAP
        assert PROVIDER_KEY_ENV_MAP["其他(custom)"] == "CUSTOM_KEY_1"


# ─────────────────────────────────────────────
# Test 6: installer/installer_core.py _patch_ai_provider regex
# ─────────────────────────────────────────────
class TestInstallerRegex:
    """BUG 38 修法: _patch_ai_provider type regex 放宽到 7 种"""

    def test_installer_regex_matches_zhipu(self):
        """_patch_ai_provider 能 patch "zhipu" type"""
        from installer.installer_core import _patch_ai_provider
        content = '''ai_provider:
  type: "zhipu"
  base_url: "https://old.example.com/v1"
  model: "GLM-4.6V"
  api_key_env: "ZHIPU_KEY_1"
'''
        out = _patch_ai_provider(
            content,
            ptype="tongyi",
            base_url="https://new.example.com/v1",
            model="qwen-vl-plus",
            api_key_env="TONGYI_KEY_1",
        )
        assert "type: \"tongyi\"" in out

    def test_installer_regex_matches_tongyi(self):
        """_patch_ai_provider 能 patch "tongyi" type (BUG 38 新增匹配)"""
        from installer.installer_core import _patch_ai_provider
        content = '''ai_provider:
  type: "tongyi"
  base_url: "https://old.example.com/v1"
  model: "qwen-vl-plus"
  api_key_env: "TONGYI_KEY_1"
'''
        out = _patch_ai_provider(
            content,
            ptype="custom",
            base_url="https://new.example.com/v1",
            model="custom-model",
            api_key_env="CUSTOM_KEY_1",
        )
        assert "type: \"custom\"" in out

    def test_installer_regex_matches_doubao(self):
        """_patch_ai_provider 能 patch "doubao" type (BUG 38 新增)"""
        from installer.installer_core import _patch_ai_provider
        content = '''ai_provider:
  type: "doubao"
  base_url: "https://old.example.com/v1"
  model: "doubao-1-5-vision-pro-32k-250615"
  api_key_env: "DOUBAO_KEY_1"
'''
        out = _patch_ai_provider(
            content,
            ptype="zhipu",
            base_url="https://new.example.com/v1",
            model="GLM-4.6V",
            api_key_env="ZHIPU_KEY_1",
        )
        assert "type: \"zhipu\"" in out

    def test_installer_regex_matches_wenxin(self):
        """_patch_ai_provider 能 patch "wenxin" type (BUG 38 新增)"""
        from installer.installer_core import _patch_ai_provider
        content = '''ai_provider:
  type: "wenxin"
  base_url: "https://old.example.com/v1"
  model: "ernie-4.5-8k"
  api_key_env: "WENXIN_KEY_1"
'''
        out = _patch_ai_provider(
            content,
            ptype="zhipu",
            base_url="https://new.example.com/v1",
            model="GLM-4.6V",
            api_key_env="ZHIPU_KEY_1",
        )
        assert "type: \"zhipu\"" in out

    def test_installer_regex_matches_deepseek(self):
        """_patch_ai_provider 能 patch "deepseek" type (BUG 38 保留)"""
        from installer.installer_core import _patch_ai_provider
        content = '''ai_provider:
  type: "deepseek"
  base_url: "https://old.example.com/v1"
  model: "deepseek-chat"
  api_key_env: "DEEPSEEK_KEY_1"
'''
        out = _patch_ai_provider(
            content,
            ptype="zhipu",
            base_url="https://new.example.com/v1",
            model="GLM-4.6V",
            api_key_env="ZHIPU_KEY_1",
        )
        assert "type: \"zhipu\"" in out

    def test_installer_regex_matches_openai(self):
        """_patch_ai_provider 能 patch "openai" type (BUG 38 保留)"""
        from installer.installer_core import _patch_ai_provider
        content = '''ai_provider:
  type: "openai"
  base_url: "https://old.example.com/v1"
  model: "gpt-4o"
  api_key_env: "OPENAI_KEY_1"
'''
        out = _patch_ai_provider(
            content,
            ptype="zhipu",
            base_url="https://new.example.com/v1",
            model="GLM-4.6V",
            api_key_env="ZHIPU_KEY_1",
        )
        assert "type: \"zhipu\"" in out

    def test_installer_regex_matches_custom(self):
        """_patch_ai_provider 能 patch "custom" type (BUG 38 保留)"""
        from installer.installer_core import _patch_ai_provider
        content = '''ai_provider:
  type: "custom"
  base_url: "https://old.example.com/v1"
  model: "custom-model"
  api_key_env: "CUSTOM_KEY_1"
'''
        out = _patch_ai_provider(
            content,
            ptype="zhipu",
            base_url="https://new.example.com/v1",
            model="GLM-4.6V",
            api_key_env="ZHIPU_KEY_1",
        )
        assert "type: \"zhipu\"" in out

    def test_installer_regex_covers_7_types(self):
        """正则覆盖 7 种 type (zhipu/tongyi/doubao/wenxin/deepseek/openai/custom)

        用源代码静态检查: 验证 _patch_ai_provider 函数体里的 type 正则
        """
        from installer.installer_core import _patch_ai_provider
        import inspect
        source = inspect.getsource(_patch_ai_provider)
        # 必须包含 7 种 type
        for t in ["zhipu", "tongyi", "doubao", "wenxin", "deepseek", "openai", "custom"]:
            assert t in source, f"BUG 38: _patch_ai_provider regex 漏了 type={t!r}"


# ─────────────────────────────────────────────
# Test 7: validate 至少要有 1 个 key + qpm_limit > 0 + max_concurrency > 0
# ─────────────────────────────────────────────
class TestValidateStillEnforcesBasics:
    """BUG 38 修法后, validate 仍要校验 3 件硬性事项"""

    def test_no_keys_raises(self, tmp_path, fake_env):
        """没有 key → ConfigError (硬性, BUG 38 保留)

        AppConfig.load 调 require_env 直接拼错 (env 未设置), BUG 38 保留这个硬限制
        """
        fake_env.delenv("MISSING_KEY", raising=False)
        body = '''
ai_provider:
  type: "zhipu"
  api_key_env: "MISSING_KEY"
  base_url: "https://api.example.com/v1"
  model: "test-model"
  qpm_limit: 60
  max_concurrency: 8
  max_retries: 3
'''
        cfg_path = _write_yaml(tmp_path, body)

        from src.config import AppConfig
        from src.utils import ConfigError
        # AppConfig.load 内部 require_env 验 env, 缺少 env 拋 ConfigError
        with pytest.raises(ConfigError) as exc_info:
            AppConfig.load(cfg_path)
        assert "MISSING_KEY" in str(exc_info.value) or "API KEY" in str(exc_info.value)

    def test_qpm_zero_raises(self, tmp_path, fake_env):
        """qpm_limit = 0 → ConfigError (硬性, BUG 38 保留)"""
        fake_env.setenv("KEY_FOR_QPM", "x" * 30)
        body = '''
ai_provider:
  type: "zhipu"
  api_key_env: "KEY_FOR_QPM"
  base_url: "https://api.example.com/v1"
  model: "test-model"
  qpm_limit: 0
  max_concurrency: 8
  max_retries: 3
'''
        cfg_path = _write_yaml(tmp_path, body)

        from src.config import AppConfig
        from src.utils import ConfigError
        # AppConfig.load 内部会调 validate(), qpm_limit=0 拋 ConfigError
        with pytest.raises(ConfigError) as exc_info:
            AppConfig.load(cfg_path)
        assert "qpm_limit" in str(exc_info.value)
