# -*- coding: utf-8 -*-
"""
BUG 38b 修复验证测试 (EXE 安装器层)
====================================

王大人 2026-07-10 13:52 拍板 (铁律):
  "大模型API配置信息 不做任何限制, 并不是只能填zhipu, tongyi, doubao, wenxin
   这几个, 包括URL, 大模型api key长度 这些都不做限制. 不是所有的大模型APIkey
   都是一个长度"

修法 (BUG 38b 在 EXE 安装器层):
  1. installer/installer_constants.py:
     - PROVIDER_TYPE_MAP["通义千问"] = "qwen" → "tongyi" (BUG 38 修正)
     - PROVIDER_TYPE_MAP["文心"] = "ernie" → "wenxin" (BUG 38 修正)
     - PROVIDER_TYPE_MAP["其他(custom)"] = "custom" (BUG 38 新增)
     - PROVIDER_KEY_ENV_MAP 同步修正 (TONGYI_KEY_1 / WENXIN_KEY_1 / CUSTOM_KEY_1)
  2. installer/installer_core.py:
     - _patch_ai_provider type 正则: zhipu|deepseek|openai|qwen|custom (5 种)
       → zhipu|tongyi|doubao|wenxin|deepseek|openai|custom (7 种, BUG 38)
     - _patch_ai_provider api_key_env 正则: 加 TONGYI_KEY|WENXIN_KEY|DOUBAO_KEY|CUSTOM_KEY
  3. installer/installer_ui.py:
     - PROVIDER_DEFAULTS 加 "其他(custom)" 留空, 让用户自填
     - _on_provider_changed 在 "其他(custom)" 时清空 url/model
     - hint 文字加 BUG 38 说明

铁律 (王大人 7/10 13:52 拍板, 绝对不能动):
  - ❌ 不动 src/inspector.py / src/feishu_*.py / src/ai_provider.py
  - ❌ 不动 main.py / deploy/ 业务包脚本
  - ❌ 不动 _sm.decide / 6 Action 状态机 / BUG 18-37 修法
  - ❌ 不动 installer/installer_core.py (BUG 36a/37 修法保持, 只动 _patch_ai_provider)
  - ❌ 不动 _patch_config_template (BUG 37 修法保持)
  - ❌ 不动 _write_config_fresh
  - ❌ 不动 step_4_write_config
  - ❌ 不动 step_5_write_env (大模型 apikey 加密写 .env, 保留)
  ❌ 不动 _cycle_locks_guard
  ✅ 只改:
     - installer/installer_constants.py (PROVIDER_TYPE_MAP / PROVIDER_KEY_ENV_MAP / PROVIDER_DEFAULTS)
     - installer/installer_core.py (_patch_ai_provider 函数体内 regex)
     - installer/installer_ui.py (大模型配置 Tab + _on_provider_changed)

跑法:
  cd /home/gem/workspace/agent/workspace/ai_inspection
  python -m pytest installer/tests/test_bug38b_exe_unlimit.py -v
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

# 允许从 installer/ 目录 import
INSTALLER_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = INSTALLER_DIR.parent
sys.path.insert(0, str(INSTALLER_DIR))
sys.path.insert(0, str(PROJECT_ROOT))


# ─────────────────────────────────────────────
# Test 1: step_4 EXE 写 yaml 时, 7 种 type 都能 patch
# ─────────────────────────────────────────────
class TestStep4PatchesAll7Types:
    """BUG 38b 修法: EXE step_4_write_config 写 yaml 时, 7 种 type 都能 patch"""

    @pytest.mark.parametrize("ptype,model,api_key_env", [
        ("zhipu",    "GLM-4.6V",                   "ZHIPU_KEY_1"),
        ("tongyi",   "qwen-vl-plus",               "TONGYI_KEY_1"),
        ("doubao",   "doubao-1-5-vision-pro-32k",  "DOUBAO_KEY_1"),
        ("wenxin",   "ernie-4.5-8k",               "WENXIN_KEY_1"),
        ("deepseek", "deepseek-chat",              "DEEPSEEK_KEY_1"),
        ("openai",   "gpt-4o",                     "OPENAI_KEY_1"),
        ("custom",   "custom-model",               "CUSTOM_KEY_1"),
    ])
    def test_step_4_patches_each_type(self, tmp_path, ptype, model, api_key_env):
        """step_4 写 yaml 后, 7 种 type 都能正确 patch

        WHY: BUG 38 王大人 7/10 13:52 拍板, 不限 4 厂商, 任意 OpenAI 兼容大模型都能用
        """
        from installer_core import Installer

        install_dir = tmp_path / "install"
        install_dir.mkdir(parents=True, exist_ok=True)

        # 业务包自带 config.yaml 模板 (默认智谱)
        biz_template = install_dir / "config.yaml"
        biz_template.write_text(
            '''# 业务包 config.yaml 模板
feishu:
  app_token: "U7BCbPxHeaA9ZLsnXU9cPVSanag"
  biz_app_token: "OLD_BIZ_TOKEN"
  tables:
    units: "tbl_units"
    points: "tbl_points"
    rules: "tbl_rules"
    records: "OLD_RECORDS"
    orders: "tbl_orders"

inspection_unit: "OLD_UNIT_秩序,OLD_UNIT_环境"

ai_provider:
  type: "zhipu"
  base_url: "https://open.bigmodel.cn/api/paas/v4"
  model: "GLM-4.6V"
  api_key_env: "ZHIPU_KEY_1"

logging:
  level: "INFO"
  file: "logs/app.log"
''',
            encoding="utf-8",
        )

        fields = {
            "site_name":      "松云雅苑",
            "biz_app_token":  "PhyBb8Pbla9rSUsgjfZcqvLqn9t",
            "biz_table_id":   "tblNEW123456789",
            # BUG 37 (王大人 2026-07-10 11:50 拍板): 基础表 4 字段
            "base_token":     "U7BCbPxHeaA9ZLsnXU9cPVSanag",
            "table_units":    "tblzcmn03kwGznpY",
            "table_points":   "tblAy24TaPvMEoNQ",
            "table_rules":    "tblu5NVTkmgm8mE7",
            "app_id":         "cli_aa86b0b33a7b9bb4",
            "app_secret":     "this_is_a_secret_at_least_16",
            "provider_name":  "其他(custom)" if ptype == "custom" else "智谱",
            "provider_type":  ptype,
            "base_url":       "https://api.example.com/v1",
            "model":          model,
            "api_key":        "12345678901234567890",
            "api_key_env":    api_key_env,
            "install_dir":    str(install_dir) + "/",
            "register_service": False,
        }

        inst = Installer(fields, lambda m: None, lambda p, t: None)
        inst.step_4_write_config()

        import yaml
        cfg = yaml.safe_load((install_dir / "config.yaml").read_text(encoding="utf-8"))

        # 验证 4 个 ai_provider 字段都 patch 上 (BUG 38b 核心!)
        assert cfg["ai_provider"]["type"] == ptype, \
            f"ai_provider.type 没 patch: {cfg['ai_provider']['type']}, 应是 {ptype}"
        assert cfg["ai_provider"]["model"] == model, \
            f"BUG 38b 没修! model 还是 {cfg['ai_provider']['model']}, 应是 {model}"
        assert cfg["ai_provider"]["api_key_env"] == api_key_env, \
            f"api_key_env 没 patch: {cfg['ai_provider']['api_key_env']}, 应是 {api_key_env}"
        assert cfg["ai_provider"]["base_url"] == "https://api.example.com/v1", \
            f"base_url 没 patch: {cfg['ai_provider']['base_url']}"


# ─────────────────────────────────────────────
# Test 2: BUG 38 回归测试 - 通义千问必须用 tongyi 不是 qwen
# ─────────────────────────────────────────────
class TestBug38Regression:
    """BUG 38 回归测试: 通义千问必须用 tongyi (不是 qwen)"""

    def test_step_4_patches_tongyi_not_qwen(self, tmp_path):
        """通义千问 → type=tongyi (不是 qwen)"""
        from installer_core import Installer
        from installer_constants import PROVIDER_TYPE_MAP, PROVIDER_KEY_ENV_MAP

        # 静态检查: PROVIDER_TYPE_MAP["通义千问"] 必须是 "tongyi"
        assert PROVIDER_TYPE_MAP["通义千问"] == "tongyi", \
            f"BUG 38 没修! PROVIDER_TYPE_MAP['通义千问'] = {PROVIDER_TYPE_MAP['通义千问']}, 应是 tongyi"
        # 静态检查: PROVIDER_KEY_ENV_MAP["通义千问"] 必须是 "TONGYI_KEY_1"
        assert PROVIDER_KEY_ENV_MAP["通义千问"] == "TONGYI_KEY_1", \
            f"BUG 38 没修! PROVIDER_KEY_ENV_MAP['通义千问'] = {PROVIDER_KEY_ENV_MAP['通义千问']}, 应是 TONGYI_KEY_1"

        install_dir = tmp_path / "install"
        install_dir.mkdir(parents=True, exist_ok=True)

        biz_template = install_dir / "config.yaml"
        biz_template.write_text(
            '''feishu:
  app_token: "U7BCbPxHeaA9ZLsnXU9cPVSanag"
  biz_app_token: "OLD_BIZ_TOKEN"
  tables:
    units: "tbl_units"
    points: "tbl_points"
    rules: "tbl_rules"
    records: "OLD_RECORDS"
    orders: "tbl_orders"

inspection_unit: "OLD_UNIT_秩序,OLD_UNIT_环境"

ai_provider:
  type: "zhipu"
  base_url: "https://open.bigmodel.cn/api/paas/v4"
  model: "GLM-4.6V"
  api_key_env: "ZHIPU_KEY_1"
''',
            encoding="utf-8",
        )

        # 王大人选通义千问
        fields = {
            "site_name":      "松云雅苑",
            "biz_app_token":  "PhyBb8Pbla9rSUsgjfZcqvLqn9t",
            "biz_table_id":   "tblNEW123456789",
            "base_token":     "U7BCbPxHeaA9ZLsnXU9cPVSanag",
            "table_units":    "tblzcmn03kwGznpY",
            "table_points":   "tblAy24TaPvMEoNQ",
            "table_rules":    "tblu5NVTkmgm8mE7",
            "app_id":         "cli_aa86b0b33a7b9bb4",
            "app_secret":     "this_is_a_secret_at_least_16",
            "provider_name":  "通义千问",
            "provider_type":  "tongyi",  # BUG 38 修正: 原来是 "qwen"
            "base_url":       "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "model":          "qwen-vl-plus",
            "api_key":        "12345678901234567890",
            "api_key_env":    "TONGYI_KEY_1",  # BUG 38 修正: 原来是 "QWEN_KEY_1"
            "install_dir":    str(install_dir) + "/",
            "register_service": False,
        }

        inst = Installer(fields, lambda m: None, lambda p, t: None)
        inst.step_4_write_config()

        import yaml
        cfg = yaml.safe_load((install_dir / "config.yaml").read_text(encoding="utf-8"))

        # 关键断言: type 必须是 tongyi (不是 qwen)
        assert cfg["ai_provider"]["type"] == "tongyi", \
            f"BUG 38 没修! type={cfg['ai_provider']['type']}, 应是 tongyi (不是 qwen)"
        assert cfg["ai_provider"]["api_key_env"] == "TONGYI_KEY_1", \
            f"BUG 38 没修! api_key_env={cfg['ai_provider']['api_key_env']}, 应是 TONGYI_KEY_1"

    def test_step_4_patches_wenxin_not_ernie(self, tmp_path):
        """文心 → type=wenxin (不是 ernie)"""
        from installer_core import Installer
        from installer_constants import PROVIDER_TYPE_MAP, PROVIDER_KEY_ENV_MAP

        # 静态检查
        assert PROVIDER_TYPE_MAP["文心"] == "wenxin", \
            f"BUG 38 没修! PROVIDER_TYPE_MAP['文心'] = {PROVIDER_TYPE_MAP['文心']}, 应是 wenxin"
        assert PROVIDER_KEY_ENV_MAP["文心"] == "WENXIN_KEY_1", \
            f"BUG 38 没修! PROVIDER_KEY_ENV_MAP['文心'] = {PROVIDER_KEY_ENV_MAP['文心']}, 应是 WENXIN_KEY_1"

        install_dir = tmp_path / "install"
        install_dir.mkdir(parents=True, exist_ok=True)

        biz_template = install_dir / "config.yaml"
        biz_template.write_text(
            '''feishu:
  app_token: "U7BCbPxHeaA9ZLsnXU9cPVSanag"
  biz_app_token: "OLD_BIZ_TOKEN"
  tables:
    units: "tbl_units"
    points: "tbl_points"
    rules: "tbl_rules"
    records: "OLD_RECORDS"
    orders: "tbl_orders"

inspection_unit: "OLD_UNIT_秩序,OLD_UNIT_环境"

ai_provider:
  type: "zhipu"
  base_url: "https://open.bigmodel.cn/api/paas/v4"
  model: "GLM-4.6V"
  api_key_env: "ZHIPU_KEY_1"
''',
            encoding="utf-8",
        )

        fields = {
            "site_name":      "松云雅苑",
            "biz_app_token":  "PhyBb8Pbla9rSUsgjfZcqvLqn9t",
            "biz_table_id":   "tblNEW123456789",
            "base_token":     "U7BCbPxHeaA9ZLsnXU9cPVSanag",
            "table_units":    "tblzcmn03kwGznpY",
            "table_points":   "tblAy24TaPvMEoNQ",
            "table_rules":    "tblu5NVTkmgm8mE7",
            "app_id":         "cli_aa86b0b33a7b9bb4",
            "app_secret":     "this_is_a_secret_at_least_16",
            "provider_name":  "文心",
            "provider_type":  "wenxin",  # BUG 38 修正: 原来是 "ernie"
            "base_url":       "https://qianfan.baidubce.com/v2",
            "model":          "ernie-4.5-8k",
            "api_key":        "12345678901234567890",
            "api_key_env":    "WENXIN_KEY_1",  # BUG 38 修正
            "install_dir":    str(install_dir) + "/",
            "register_service": False,
        }

        inst = Installer(fields, lambda m: None, lambda p, t: None)
        inst.step_4_write_config()

        import yaml
        cfg = yaml.safe_load((install_dir / "config.yaml").read_text(encoding="utf-8"))

        assert cfg["ai_provider"]["type"] == "wenxin", \
            f"BUG 38 没修! type={cfg['ai_provider']['type']}, 应是 wenxin (不是 ernie)"
        assert cfg["ai_provider"]["api_key_env"] == "WENXIN_KEY_1"


# ─────────────────────────────────────────────
# Test 3: _patch_ai_provider regex 覆盖 7 种 type
# ─────────────────────────────────────────────
class TestRegexCoversAll7Types:
    """_patch_ai_provider 正则必须覆盖 7 种 type (BUG 38)"""

    def test_regex_covers_all_7_types(self):
        """_patch_ai_provider type 正则覆盖 7 种 type

        WHY: BUG 38 王大人 7/10 13:52 拍板, 不限 4 厂商, 任意 OpenAI 兼容大模型都能用
        """
        from installer_core import _patch_ai_provider
        import inspect

        source = inspect.getsource(_patch_ai_provider)
        # 检查 type: 行必须含 7 种 type
        # 找 type: 开头的行 (含在 re.sub 调用)
        type_lines = [l for l in source.splitlines() if "type:" in l and "zhipu" in l]
        assert type_lines, f"BUG 38: _patch_ai_provider 找不到 type 正则行, source:\n{source}"
        type_line = type_lines[0]
        for t in ["zhipu", "tongyi", "doubao", "wenxin", "deepseek", "openai", "custom"]:
            assert t in type_line, \
                f"BUG 38: _patch_ai_provider type regex 漏了 {t!r}, 实际: {type_line}"

    def test_regex_api_key_env_covers_all_8(self):
        """_patch_ai_provider api_key_env 正则覆盖 8 种 key_env

        WHY: BUG 38 王大人 7/10 13:52 拍板, 增 TONGYI/WENXIN/DOUBAO/CUSTOM
        """
        from installer_core import _patch_ai_provider
        import inspect

        source = inspect.getsource(_patch_ai_provider)
        # 检查 api_key_env: 行必须含 8 种 key_env
        # 找 regex 起点 r" (含完整 re.sub call)
        key_env_lines = [l for l in source.splitlines() if "r\"(" in l and "api_key_env:" in l]
        assert key_env_lines, f"BUG 38: _patch_ai_provider 找不到 api_key_env 正则行, source:\n{source}"
        key_env_line = " ".join(key_env_lines)  # join 多行
        for k in ["ZHIPU_KEY", "TONGYI_KEY", "WENXIN_KEY", "DOUBAO_KEY",
                  "OPENAI_KEY", "DEEPSEEK_KEY", "QWEN_KEY", "CUSTOM_KEY"]:
            assert k in key_env_line, \
                f"BUG 38: _patch_ai_provider api_key_env regex 漏了 {k!r}, 实际: {key_env_line}"


# ─────────────────────────────────────────────
# Test 4: 静态检查 PROVIDER_TYPE_MAP 必含 6 厂商 + 其他(custom)
# ─────────────────────────────────────────────
class TestProviderTypeMap:
    """PROVIDER_TYPE_MAP 必含 6 厂商 + 其他(custom)"""

    def test_map_has_6_providers(self):
        """PROVIDER_TYPE_MAP 必含 6 厂商"""
        from installer_constants import PROVIDER_TYPE_MAP
        required = ["智谱", "通义千问", "文心", "豆包", "DeepSeek", "其他(custom)"]
        for p in required:
            assert p in PROVIDER_TYPE_MAP, \
                f"BUG 38: PROVIDER_TYPE_MAP 漏了 {p!r}, 实际: {list(PROVIDER_TYPE_MAP.keys())}"

    def test_key_env_map_has_6_providers(self):
        """PROVIDER_KEY_ENV_MAP 必含 6 厂商"""
        from installer_constants import PROVIDER_KEY_ENV_MAP
        required = ["智谱", "通义千问", "文心", "豆包", "DeepSeek", "其他(custom)"]
        for p in required:
            assert p in PROVIDER_KEY_ENV_MAP, \
                f"BUG 38: PROVIDER_KEY_ENV_MAP 漏了 {p!r}, 实际: {list(PROVIDER_KEY_ENV_MAP.keys())}"

    def test_defaults_has_custom(self):
        """PROVIDER_DEFAULTS 必含 "其他(custom)" 留空"""
        from installer_constants import PROVIDER_DEFAULTS
        assert "其他(custom)" in PROVIDER_DEFAULTS, \
            f"BUG 38: PROVIDER_DEFAULTS 漏了 '其他(custom)', 实际: {list(PROVIDER_DEFAULTS.keys())}"
        # 其他(custom) 必须 url+model 都为空 (让用户自填)
        url, model = PROVIDER_DEFAULTS["其他(custom)"]
        assert url == "", \
            f"BUG 38: PROVIDER_DEFAULTS['其他(custom)'].url={url!r}, 应是空字符串"
        assert model == "", \
            f"BUG 38: PROVIDER_DEFAULTS['其他(custom)'].model={model!r}, 应是空字符串"
