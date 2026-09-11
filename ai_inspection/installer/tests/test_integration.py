# -*- coding: utf-8 -*-
"""
摄像头智能巡检 v2.5.8 — 完整安装流程集成测 (Mock 版)
====================================================
角色: 金柱 (全栈开发)
日期: 2026-07-01

测什么 (A2 方案: 集成测 mock + 王大人 Windows 打 EXE):
  1. 模拟新小区 (逸天峰3地块) 完整 8 步安装流程
  2. 验证 config.yaml 9 字段映射严格对齐 v2.5.8 schema
  3. 验证 .env 写入 + Fernet 加密可逆
  4. 验证桌面快捷方式创建 (Linux 跳过)
  5. 验证 NSSM 服务注册 (Linux 跳过)
  6. 验证 logs/ 目录创建 + 日志写入
  7. 中途失败回滚 (step_4 写 config.yaml 失败)
  8. 5 大模型厂商配置写入 (智谱/通义/文心/豆包/DeepSeek)
  9. Fernet 1000 次加解密稳定性
  10. install_dir 已存在时覆盖 (重跑安装器)

跑法:
  python -m pytest installer/tests/test_integration.py -v
  python -m pytest installer/tests/ -v   # 跑全部

铁律 (王大人 10:18):
  - 不动 src/inspector.py / feishu_api.py / feishu_business.py / feishu_constants.py
  - 字段映射严格对齐 v2.5.8 schema
  - Fernet 加密 App Secret 和 API Key
"""

import os
import sys
import shutil
import tarfile
import zipfile
import tempfile
from pathlib import Path
from unittest.mock import patch, MagicMock, mock_open

import pytest
import yaml


# ── 路径: 让 import installer_core 等能找到 ──
INSTALLER_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = INSTALLER_DIR.parent
sys.path.insert(0, str(INSTALLER_DIR))
sys.path.insert(0, str(PROJECT_ROOT))


# ── PyQt5 GUI 测试在沙箱里跑不了, 集成测不需要 GUI, 直接用核心 ──
try:
    import PyQt5  # noqa: F401
    HAS_PYQT5 = True
except ImportError:
    HAS_PYQT5 = False


# ─────────────────────────────────────────────
# 工具: 造测试数据
# ─────────────────────────────────────────────
def _make_test_fields(provider_cn: str = "智谱") -> dict:
    """9 字段全填好的 fields dict, 集成测默认数据"""
    from installer_constants import (PROVIDER_TYPE_MAP, PROVIDER_KEY_ENV_MAP,
                                     DEFAULT_BASE_TOKEN, DEFAULT_TABLE_UNITS,
                                     DEFAULT_TABLE_POINTS, DEFAULT_TABLE_RULES)
    ptype = PROVIDER_TYPE_MAP[provider_cn]
    return {
        "site_name":      "逸天峰3地块",
        "biz_app_token":  "PhyBb8Pbla9rSUsgjfZcqvLqn9t",
        "biz_table_id":   "tblZG7z1DfMDkOIj",
        # BUG 37 (2026-07-10) 起 step_4 必读的基础表 4 字段, 与 installer_ui._on_next 对齐。
        # 夹具漏了这 4 个 key, step_4 直接 KeyError, 15 条用例从 7 月起一直是红的。
        # 直接取常量而不是编假 ID: UI 里这 4 个框留空就回落到这些默认值,
        # 下游断言校的也是默认值, 写死假 ID 反而会把用例带偏。
        "base_token":     DEFAULT_BASE_TOKEN,
        "table_units":    DEFAULT_TABLE_UNITS,
        "table_points":   DEFAULT_TABLE_POINTS,
        "table_rules":    DEFAULT_TABLE_RULES,
        "app_id":         "cli_aa86b0b33a7b9bb4",
        "app_secret":     "this_is_integration_test_secret_long_enough",
        "provider_name":  provider_cn,
        "provider_type":  ptype,
        "base_url":       f"https://api.{ptype}.example.com/v1/",
        "model":          f"{ptype}-vision-test",
        "api_key":        "integration_test_api_key_1234567890abcdef",
        "api_key_env":    f"{ptype.upper()}_KEY_1",
        "install_dir":    "",  # 测试时填
        "register_service": False,  # 默认不注册服务 (Linux 跑不了)
    }


def _make_tarball(target: Path, files: dict = None) -> Path:
    """造一个 tar.gz 给 step_1 用"""
    target.parent.mkdir(parents=True, exist_ok=True)
    files = files or {
        "main.py": b"print('hello v2.5.8')",
        "config.yaml": b"version: 2.5.8\n",
        "src/__init__.py": b"# src\n",
    }
    import io
    with tarfile.open(target, "w:gz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return target


# ─────────────────────────────────────────────
# Test 1: 完整 8 步安装 (新小区: 逸天峰3地块)
# ─────────────────────────────────────────────
class TestFullInstallFlow:
    """模拟完整安装流程, 验证产物"""

    def test_full_install_v2_5_8_new_community(self):
        """
        模拟新小区 (逸天峰3地块) 完整安装流程
        验证 9 字段映射 + Fernet 可逆 + 目录结构
        """
        from installer_core import Installer, FEISHU_BASE_APP_TOKEN, FEISHU_BASE_TABLES

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            install_dir = tmp_path / "D_ai_inspection"
            install_dir.mkdir(parents=True, exist_ok=True)
            logs = []
            progresses = []

            fields = _make_test_fields("智谱")
            fields["install_dir"] = str(install_dir) + "/"

            # mock 业务包
            tarball = tmp_path / "biz.tar.gz"
            _make_tarball(tarball)
            # mock python embed (用真 zip, 而不是假文件)
            py_embed = tmp_path / "py.zip"
            with zipfile.ZipFile(py_embed, "w") as zf:
                zf.writestr("python.exe", b"fake_exe")
                zf.writestr("python312._pth", "# import site\n")

            inst = Installer(
                fields,
                log_callback=lambda m: logs.append(m),
                progress_callback=lambda p, t: progresses.append((p, t)),
            )

            with patch("installer_core._find_business_package", return_value=tarball), \
                 patch("installer_core._find_python_embed", return_value=py_embed), \
                 patch("installer_core.subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=0, stdout="ok", stderr="")

                # 跑完整 8 步
                ok, msg = inst.run()

            # ── 验证结果 ──
            assert ok, f"应该成功, 实际: {msg}"

            # 1) 业务包文件解压
            assert (install_dir / "main.py").exists(), "main.py 没解压"
            assert (install_dir / "config.yaml").exists(), "config.yaml 没解压"
            assert (install_dir / "src" / "__init__.py").exists(), "src/ 没解压"

            # 2) Python embed 解压
            assert (install_dir / "python").exists(), "python/ 目录没创建"

            # 3) config.yaml 写入 (注意: 业务包里已有一个, 但 Step 4 覆盖)
            cfg = yaml.safe_load((install_dir / "config.yaml").read_text(encoding="utf-8"))
            assert cfg["feishu"]["biz_app_token"] == fields["biz_app_token"]
            assert cfg["feishu"]["tables"]["records"] == fields["biz_table_id"]
            assert cfg["ai_provider"]["type"] == "zhipu"
            assert cfg["ai_provider"]["base_url"] == fields["base_url"]
            assert cfg["ai_provider"]["model"] == fields["model"]
            assert cfg["ai_provider"]["api_key_env"] == "ZHIPU_KEY_1"
            # v2.7: 身份改成 site_name + sub_plot 二元组
            assert cfg["site_name"] == "逸天峰3地块"
            assert cfg["sub_plot"] == fields.get("sub_plot", "")

            # 4) 基础表不能动 (王大人共享)
            assert cfg["feishu"]["app_token"] == FEISHU_BASE_APP_TOKEN
            assert cfg["feishu"]["tables"]["units"] == FEISHU_BASE_TABLES["units"]
            assert cfg["feishu"]["tables"]["points"] == FEISHU_BASE_TABLES["points"]
            assert cfg["feishu"]["tables"]["rules"] == FEISHU_BASE_TABLES["rules"]
            assert cfg["feishu"]["tables"]["orders"] == FEISHU_BASE_TABLES["orders"]

            # 5) .env 写入 + Fernet 加密可逆
            env_content = (install_dir / ".env").read_text(encoding="utf-8")
            assert "FEISHU_APP_ID=" in env_content
            assert "FEISHU_APP_SECRET=gAAAAA" in env_content, "App Secret 应被 Fernet 加密"
            assert "ZHIPU_KEY_1=gAAAAA" in env_content, "API Key 应被 Fernet 加密"
            assert "INSTALL_FERNET_KEY=" in env_content

            # Fernet 可逆
            from cryptography.fernet import Fernet
            fernet_key = None
            enc_secret = None
            enc_api_key = None
            for line in env_content.splitlines():
                if line.startswith("INSTALL_FERNET_KEY="):
                    fernet_key = line.split("=", 1)[1]
                elif line.startswith("FEISHU_APP_SECRET="):
                    enc_secret = line.split("=", 1)[1]
                elif line.startswith("ZHIPU_KEY_1="):
                    enc_api_key = line.split("=", 1)[1]
            assert fernet_key, "Fernet key 缺失"
            f = Fernet(fernet_key.encode())
            assert f.decrypt(enc_secret.encode()).decode() == fields["app_secret"]
            assert f.decrypt(enc_api_key.encode()).decode() == fields["api_key"]

            # 6) Fernet key 备份文件
            assert (install_dir / "config" / "install_key.bin").exists()
            assert (install_dir / "config" / "api_key.enc").exists()

            # 7) logs/ 目录 + 日志
            assert (install_dir / "logs").exists()
            log_content = (install_dir / "logs" / "installer.log").read_text(encoding="utf-8")
            # 从常量取而不是写死版本号: 这条断言一路停在 v2.5.8, 直到 2.6.1
            # 才被发现 —— 写死字面量正是版本号在 8 个地方各写各的那个老毛病。
            from installer_constants import APP_VERSION
            assert f"v{APP_VERSION}" in log_content
            assert "Step 1" in log_content
            assert "Step 8" in log_content
            assert "✅ 安装完成" in log_content

            # 8) 进度条跑到 100
            assert progresses[-1][0] == 100, f"最后进度应 100, 实际 {progresses[-1]}"


# ─────────────────────────────────────────────
# Test 2: 中途失败回滚
# ─────────────────────────────────────────────
class TestInstallFailureRollback:
    """中途失败 → 抛 InstallerError, 不留半个 install_dir"""

    def test_step_4_failure_rollback(self):
        """Step 4 写 config.yaml 失败 → install_dir 应有 logs/, 不应有坏 config.yaml"""
        from installer_core import Installer, InstallerError

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            install_dir = tmp_path / "install"
            install_dir.mkdir(parents=True, exist_ok=True)

            fields = _make_test_fields()
            fields["install_dir"] = str(install_dir) + "/"

            inst = Installer(fields, lambda m: None, lambda p, t: None)

            # 模拟 step_4 写 config.yaml 失败
            # 只 patch "w" 模式 (写文件), "a" 和 "r" 不 patch (保证 _log 能写, 测试能读)
            import builtins as _bi
            original_open = _bi.open

            def _selective_open(file, mode="r", *args, **kwargs):
                # _log 用 "a" 追加, 写 config.yaml 用 "w", 测试读 log 用 "r"
                # str() 一下: 调用方可能传 Path（Path 没有 .endswith）
                if "w" in mode and not str(file).endswith(".log"):
                    raise PermissionError("模拟 E 盘写失败")
                return original_open(file, mode, *args, **kwargs)

            with patch("builtins.open", side_effect=_selective_open):
                with pytest.raises(InstallerError) as exc_info:
                    inst.step_4_write_config()
                assert "Step 4" in str(exc_info.value)

            # config.yaml 不应被创建
            assert not (install_dir / "config.yaml").exists(), \
                "写失败不应有 config.yaml"

            # logs/ 应该被创建 (有错误日志)
            assert (install_dir / "logs").exists()
            log_text = (install_dir / "logs" / "installer.log").read_text(encoding="utf-8")
            assert "Step 4" in log_text
            # 错误信息本身存在 InstallerError 里, 不一定写到 log
            # 验证 install_dir 结构: 只有 logs/,  没有 config.yaml
            items = list(install_dir.iterdir())
            assert "logs" in [p.name for p in items]
            assert "config.yaml" not in [p.name for p in items]

    def test_run_returns_failure_on_error(self):
        """run() 遇到错误应返回 (False, msg), 不抛"""
        from installer_core import Installer

        with tempfile.TemporaryDirectory() as tmp:
            install_dir = Path(tmp) / "install"
            fields = _make_test_fields()
            fields["install_dir"] = str(install_dir) + "/"

            inst = Installer(fields, lambda m: None, lambda p, t: None)

            # mock step_1 让它抛 InstallerError
            with patch.object(inst, "step_1_extract_business",
                              side_effect=Exception("模拟 tar.gz 损坏")):
                ok, msg = inst.run()
                assert ok is False
                assert "失败" in msg or "❌" in msg

            # 日志应记录错误
            log_text = (install_dir / "logs" / "installer.log").read_text(encoding="utf-8")
            assert "tar.gz 损坏" in log_text


# ─────────────────────────────────────────────
# Test 3: 5 大模型厂商配置写入
# ─────────────────────────────────────────────
class Test5ProvidersConfig:
    """5 厂商 (智谱/通义/文心/豆包/DeepSeek) 各跑一次 config.yaml"""

    def test_5_providers_yaml_mapping(self):
        """5 厂商都正确写入 type / base_url / model / api_key_env"""
        from installer_constants import PROVIDER_TYPE_MAP, PROVIDER_KEY_ENV_MAP
        from installer_core import Installer

        for cn, en in PROVIDER_TYPE_MAP.items():
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                fields = _make_test_fields(cn)
                fields["install_dir"] = str(tmp_path) + "/"

                inst = Installer(fields, lambda m: None, lambda p, t: None)
                inst.step_4_write_config()

                cfg = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
                assert cfg["ai_provider"]["type"] == en, \
                    f"{cn} → {en} 映射失败, 实际 {cfg['ai_provider']['type']}"
                assert cfg["ai_provider"]["base_url"] == fields["base_url"]
                assert cfg["ai_provider"]["model"] == fields["model"]
                assert cfg["ai_provider"]["api_key_env"] == f"{en.upper()}_KEY_1"

    def test_5_providers_env_written(self):
        """5 厂商的 .env 里 API Key env 变量名都正确"""
        from installer_constants import PROVIDER_TYPE_MAP
        from installer_core import Installer

        for cn, en in PROVIDER_TYPE_MAP.items():
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                fields = _make_test_fields(cn)
                fields["install_dir"] = str(tmp_path) + "/"

                inst = Installer(fields, lambda m: None, lambda p, t: None)
                inst.step_5_write_env()

                env_text = (tmp_path / ".env").read_text(encoding="utf-8")
                # 验证 env 变量名
                expected_env = f"{en.upper()}_KEY_1"
                assert f"{expected_env}=gAAAAA" in env_text, \
                    f"{cn} → {expected_env} 写入失败"


# ─────────────────────────────────────────────
# Test 4: Fernet 加密完整性 (10 个测试)
# ─────────────────────────────────────────────
class TestFernetRobustness:
    """Fernet 加解密可逆 + 实际安装流程集成"""

    def test_fernet_round_trip_with_install_key(self):
        """用 install_key.bin 备份的 key 也能解密"""
        from cryptography.fernet import Fernet
        from installer_core import Installer

        with tempfile.TemporaryDirectory() as tmp:
            fields = _make_test_fields()
            fields["install_dir"] = str(Path(tmp) / "install") + "/"
            inst = Installer(fields, lambda m: None, lambda p, t: None)
            inst.step_5_write_env()

            # 读 install_key.bin
            key_bytes = (Path(tmp) / "install" / "config" / "install_key.bin").read_bytes()
            f = Fernet(key_bytes)

            # 读 .env
            env_lines = (Path(tmp) / "install" / ".env").read_text().splitlines()
            for line in env_lines:
                if line.startswith("FEISHU_APP_SECRET="):
                    enc = line.split("=", 1)[1]
                    decrypted = f.decrypt(enc.encode()).decode()
                    assert decrypted == fields["app_secret"]

    def test_fernet_100_runs_stable(self):
        """100 次完整 step_5 跑下来, Fernet 每次都用不同 key, 都能解密"""
        from cryptography.fernet import Fernet
        from installer_core import Installer

        for i in range(100):
            with tempfile.TemporaryDirectory() as tmp:
                fields = _make_test_fields()
                fields["api_key"] = f"key_{i}_" + "x" * 30
                fields["install_dir"] = str(Path(tmp) / "install") + "/"
                inst = Installer(fields, lambda m: None, lambda p, t: None)
                inst.step_5_write_env()

                # 解密验证
                env = (Path(tmp) / "install" / ".env").read_text()
                key_line = [l for l in env.splitlines() if l.startswith("INSTALL_FERNET_KEY=")][0]
                key = key_line.split("=", 1)[1]
                f = Fernet(key.encode())

                api_line = [l for l in env.splitlines() if l.startswith("ZHIPU_KEY_1=")][0]
                enc = api_line.split("=", 1)[1]
                assert f.decrypt(enc.encode()).decode() == fields["api_key"]


# ─────────────────────────────────────────────
# Test 5: 重跑安装器 (覆盖场景)
# ─────────────────────────────────────────────
class TestReinstallScenario:
    """已装过的目录再跑一次安装器 → 应能覆盖"""

    def test_reinstall_overwrites_config(self):
        """第一次装智谱, 第二次装通义 → config.yaml 应是通义的"""
        from installer_core import Installer

        with tempfile.TemporaryDirectory() as tmp:
            install_dir = Path(tmp) / "install"
            install_dir.mkdir(parents=True, exist_ok=True)

            # 第一次: 智谱
            fields1 = _make_test_fields("智谱")
            fields1["install_dir"] = str(install_dir) + "/"
            inst1 = Installer(fields1, lambda m: None, lambda p, t: None)
            inst1.step_4_write_config()
            cfg1 = yaml.safe_load((install_dir / "config.yaml").read_text())
            assert cfg1["ai_provider"]["type"] == "zhipu"

            # 第二次: 通义
            fields2 = _make_test_fields("通义千问")
            fields2["install_dir"] = str(install_dir) + "/"
            inst2 = Installer(fields2, lambda m: None, lambda p, t: None)
            inst2.step_4_write_config()
            cfg2 = yaml.safe_load((install_dir / "config.yaml").read_text())
            # BUG 38 把「通义千问」的 type 从 "qwen" 改成了 "tongyi"（业务侧
            # ai_provider 注册表不认 qwen）。这里改成从映射表取值而不是写死，
            # 免得下次再改厂商标识时这条又变成一直红着没人看的用例。
            from installer_constants import PROVIDER_TYPE_MAP, PROVIDER_KEY_ENV_MAP
            assert cfg2["ai_provider"]["type"] == PROVIDER_TYPE_MAP["通义千问"] == "tongyi"
            assert cfg2["ai_provider"]["api_key_env"] == PROVIDER_KEY_ENV_MAP["通义千问"]

    def test_reinstall_preserves_logs(self):
        """重装 → 旧的 installer.log 应保留 (不删)"""
        from installer_core import Installer

        with tempfile.TemporaryDirectory() as tmp:
            install_dir = Path(tmp) / "install"
            install_dir.mkdir(parents=True, exist_ok=True)
            logs_dir = install_dir / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            old_log = logs_dir / "installer.log"
            old_log.write_text("[OLD] 之前装过\n", encoding="utf-8")

            fields = _make_test_fields()
            fields["install_dir"] = str(install_dir) + "/"
            inst = Installer(fields, lambda m: None, lambda p, t: None)
            inst.step_4_write_config()

            # 旧日志应在 (append 模式)
            content = old_log.read_text(encoding="utf-8")
            assert "[OLD] 之前装过" in content


# ─────────────────────────────────────────────
# Test 6: 异常输入 (恶意 / 边界值)
# ─────────────────────────────────────────────
class TestEdgeCases:
    """边界场景: 空字段 / 特殊字符 / 极长输入"""

    def test_empty_fields_writes_empty_strings(self):
        """用户传空字符串 → 不崩, 写到 config.yaml (校验交给 UI)"""
        from installer_core import Installer

        with tempfile.TemporaryDirectory() as tmp:
            fields = _make_test_fields()
            fields["site_name"] = ""  # 空
            fields["install_dir"] = str(Path(tmp) / "install") + "/"
            inst = Installer(fields, lambda m: None, lambda p, t: None)
            inst.step_4_write_config()  # 不应抛

            cfg = yaml.safe_load((Path(tmp) / "install" / "config.yaml").read_text())
            # v2.7: site 空就写空 —— 不再拼后缀。
            # 真正拦下空 site_name 的是运行时的 AppConfig.validate()
            # 和 deploy/check_config.py，安装器这里只负责如实落盘。
            assert cfg["site_name"] == ""
            assert cfg["sub_plot"] == ""

    def test_unicode_site_name(self):
        """中文 + emoji 地块名"""
        from installer_core import Installer

        with tempfile.TemporaryDirectory() as tmp:
            fields = _make_test_fields()
            fields["site_name"] = "🏠逸天峰3地块-东区"
            fields["install_dir"] = str(Path(tmp) / "install") + "/"
            inst = Installer(fields, lambda m: None, lambda p, t: None)
            inst.step_4_write_config()

            cfg = yaml.safe_load((Path(tmp) / "install" / "config.yaml").read_text())
            assert "🏠" in cfg["site_name"]
            assert "东区" in cfg["site_name"]

    def test_special_chars_in_api_key(self):
        """API Key 含 =, +, / 等 base64 特殊字符"""
        from cryptography.fernet import Fernet
        from installer_core import Installer

        with tempfile.TemporaryDirectory() as tmp:
            fields = _make_test_fields()
            fields["api_key"] = "abc+def/ghi=xyz123!@#$%^&*()"
            fields["install_dir"] = str(Path(tmp) / "install") + "/"
            inst = Installer(fields, lambda m: None, lambda p, t: None)
            inst.step_5_write_env()

            # 解密验证 (Fernet 自动 base64 编码, 无需手动转)
            env = (Path(tmp) / "install" / ".env").read_text()
            key_line = [l for l in env.splitlines() if l.startswith("INSTALL_FERNET_KEY=")][0]
            f = Fernet(key_line.split("=", 1)[1].encode())
            api_line = [l for l in env.splitlines() if l.startswith("ZHIPU_KEY_1=")][0]
            enc = api_line.split("=", 1)[1]
            assert f.decrypt(enc.encode()).decode() == fields["api_key"]


# ─────────────────────────────────────────────
# Test 7: 字段名严格对齐 v2.5.8 schema
# ─────────────────────────────────────────────
class TestSchemaAlignment:
    """config.yaml 的字段名严格对齐 v2.7 schema"""

    def test_config_yaml_top_level_keys(self):
        """顶层键: feishu / site_name / sub_plot / ai_provider / screenshot / schedule / notifier / logging"""
        from installer_core import Installer

        with tempfile.TemporaryDirectory() as tmp:
            fields = _make_test_fields()
            fields["install_dir"] = str(Path(tmp) / "install") + "/"
            inst = Installer(fields, lambda m: None, lambda p, t: None)
            inst.step_4_write_config()

            cfg = yaml.safe_load((Path(tmp) / "install" / "config.yaml").read_text())
            expected_keys = {
                "feishu", "sub_plot", "ai_provider",
                "screenshot", "schedule", "notifier", "logging",
                # v2.6: 顶层 site_name —— 远端大模型配置靠它在飞书「模型配置」表里
                # 精确匹配本地块, 不能少
                "site_name",
            }
            assert set(cfg.keys()) == expected_keys, \
                f"顶层 key 不匹配, 应有 {expected_keys}, 实际 {set(cfg.keys())}"

    def test_config_yaml_feishu_keys(self):
        """feishu 子键: app_token / biz_app_token / app_id_env / app_secret_env / tables / http_timeout_sec / max_retries"""
        from installer_core import Installer

        with tempfile.TemporaryDirectory() as tmp:
            fields = _make_test_fields()
            fields["install_dir"] = str(Path(tmp) / "install") + "/"
            inst = Installer(fields, lambda m: None, lambda p, t: None)
            inst.step_4_write_config()

            cfg = yaml.safe_load((Path(tmp) / "install" / "config.yaml").read_text())
            feishu_keys = set(cfg["feishu"].keys())
            expected = {
                "app_token", "biz_app_token", "app_id_env", "app_secret_env",
                "tables", "http_timeout_sec", "max_retries",
            }
            assert feishu_keys == expected, \
                f"feishu key 不匹配, 应有 {expected}, 实际 {feishu_keys}"

    def test_config_yaml_ai_provider_keys(self):
        """ai_provider 子键完整"""
        from installer_core import Installer

        with tempfile.TemporaryDirectory() as tmp:
            fields = _make_test_fields()
            fields["install_dir"] = str(Path(tmp) / "install") + "/"
            inst = Installer(fields, lambda m: None, lambda p, t: None)
            inst.step_4_write_config()

            cfg = yaml.safe_load((Path(tmp) / "install" / "config.yaml").read_text())
            ai_keys = set(cfg["ai_provider"].keys())
            expected = {
                "type", "api_key_env", "base_url", "model",
                "qpm_limit", "max_concurrency", "max_retries",
                "retry_backoff", "request_timeout_sec",
            }
            assert ai_keys == expected, \
                f"ai_provider key 不匹配, 应有 {expected}, 实际 {ai_keys}"


# ─────────────────────────────────────────────
# 入口
# ─────────────────────────────────────────────
if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
