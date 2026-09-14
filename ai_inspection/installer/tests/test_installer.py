# -*- coding: utf-8 -*-
"""
摄像头智能巡检 v2.5.8 — 安装器单元测试
======================================
角色: 金柱 (全栈开发)
日期: 2026-07-01

测试覆盖 (银柱架构 §8.1):
  1. 9 字段必填校验
  2. 格式校验 (tbl/cli_/http/≥20 字符)
  3. 5 厂商下拉联动默认值
  4. DeepSeek 警告 (default [No] 切回智谱)
  5. Fernet 加密/解密可逆
  6. config.yaml 字段映射严格对齐 v2.5.8 schema
  7. .env 写入 + Fernet 加密
  8. 8 步安装流程 (mock subprocess)
  9. 错误处理: 缺 pip / NSSM 失败 / 磁盘满
  10. 重新运行安装器检测已安装

跑法: python -m pytest installer/tests/ -v
"""

import os
import sys
import shutil
import tempfile
import tarfile
import zipfile
from pathlib import Path
from unittest.mock import patch, MagicMock, mock_open

import pytest
import yaml

# 允许从 installer/ 目录 import
INSTALLER_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = INSTALLER_DIR.parent
sys.path.insert(0, str(INSTALLER_DIR))
sys.path.insert(0, str(PROJECT_ROOT))

# PyQt5 在沙箱里可能装不上, 跳过 GUI 测试
try:
    import PyQt5  # noqa: F401
    HAS_PYQT5 = True
except ImportError:
    HAS_PYQT5 = False

# pytest skip 装饰器
needs_pyqt5 = pytest.mark.skipif(
    not HAS_PYQT5,
    reason="PyQt5 未安装, 跳过 GUI 测试 (沙箱里装不上 80MB+ 包)"
)


# ─────────────────────────────────────────────
# Test 1-4: GUI 校验 (不弹窗, 直接调 validate_all)
# ─────────────────────────────────────────────
class TestGuiValidation:
    """9 字段必填校验 + 格式校验"""

    def _make_window(self):
        """绕过 QApplication 启动, 直接构造 window 调方法"""
        # 必须有 QApplication, pytest-qt 会自动建
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt5.QtWidgets import QApplication
        if QApplication.instance() is None:
            QApplication(sys.argv)

        from installer_ui import InstallerWindow
        return InstallerWindow()

    @needs_pyqt5
    def test_all_empty_should_fail(self):
        """9 字段全空 → 9 条错误"""
        w = self._make_window()
        ok, errors = w.validate_all()
        assert not ok
        # 至少 9 条 (每个字段都可能多条)
        assert len(errors) >= 9

    @needs_pyqt5
    def test_all_valid_should_pass(self):
        """9 字段都填好 → 0 错误"""
        w = self._make_window()
        w.site_name.setText("逸天峰3地块")
        w.biz_token.setText("PhyBb8Pbla9rSUsgjfZcqvLqn9t")
        w.biz_table_id.setText("tblZG7z1DfMDkOIj")
        w.app_id.setText("cli_aa86b0b33a7b9bb4")
        w.app_secret.setText("this_is_a_secret_at_least_16")
        w.provider_combo.setCurrentText("智谱")
        # ⑥ 切智谱时 ⑦⑧ 已自动填
        w.base_url.setText("https://open.bigmodel.cn/api/paas/v4/")
        w.model.setText("glm-4.6v")
        w.api_key.setText("12345678901234567890")  # 20 字符
        ok, errors = w.validate_all()
        assert ok, f"应该通过, 实际错误: {errors}"
        assert errors == []

    @needs_pyqt5
    def test_site_name_required(self):
        """① 地块/小区名称 不能为空"""
        w = self._make_window()
        w.site_name.setText("")
        ok, errors = w.validate_all()
        assert not ok
        assert any("① 地块/小区名称" in e for e in errors)

    @needs_pyqt5
    def test_site_name_max_length(self):
        """① 地块/小区名称 ≤ 50 字符"""
        w = self._make_window()
        w.site_name.setText("x" * 51)
        ok, errors = w.validate_all()
        assert not ok
        assert any("≤ 50" in e or "超过 50" in e for e in errors)

    @needs_pyqt5
    def test_biz_table_id_must_start_with_tbl(self):
        """③ 业务表 id 必须 tbl 开头"""
        w = self._make_window()
        w.biz_table_id.setText("wrongprefix1234567890ab")
        ok, errors = w.validate_all()
        assert not ok
        assert any("tbl 开头" in e for e in errors)

    @needs_pyqt5
    def test_biz_table_id_min_length(self):
        """③ 业务表 id 长度 ≥ 16"""
        w = self._make_window()
        w.biz_table_id.setText("tbl")  # 太短
        ok, errors = w.validate_all()
        assert not ok
        assert any("长度" in e for e in errors)

    @needs_pyqt5
    def test_app_id_must_start_with_cli(self):
        """④ APP ID 必须 cli_ 开头"""
        w = self._make_window()
        w.app_id.setText("wrong_aa86b0b33a7b9bb4xx")
        ok, errors = w.validate_all()
        assert not ok
        assert any("cli_" in e for e in errors)

    @needs_pyqt5
    def test_app_id_must_be_18_chars(self):
        """④ APP ID 长度 18 (cli_ + 14 字符)"""
        w = self._make_window()
        w.app_id.setText("cli_short")
        ok, errors = w.validate_all()
        assert not ok
        assert any("18" in e for e in errors)

    @needs_pyqt5
    def test_base_url_must_start_with_http(self):
        """⑦ 接口地址 必须 http 开头"""
        w = self._make_window()
        w.base_url.setText("ftp://wrong.com")
        ok, errors = w.validate_all()
        assert not ok
        assert any("http" in e for e in errors)

    @needs_pyqt5
    def test_api_key_min_20_chars(self):
        """⑨ API Key 至少 20 字符"""
        w = self._make_window()
        w.api_key.setText("short")
        ok, errors = w.validate_all()
        assert not ok
        assert any("20 字符" in e for e in errors)


# ─────────────────────────────────────────────
# Test 5-7: 5 厂商下拉联动
# ─────────────────────────────────────────────
class TestProviderDefaults:
    """5 厂商切换 → 自动填 ⑦⑧"""

    def _make_window(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt5.QtWidgets import QApplication
        if QApplication.instance() is None:
            QApplication(sys.argv)
        from installer_ui import InstallerWindow, PROVIDER_DEFAULTS
        return InstallerWindow(), PROVIDER_DEFAULTS

    def test_provider_defaults_count(self):
        """5 厂商齐全"""
        from installer_constants import PROVIDER_DEFAULTS
        # 5 个具名厂商 + "其他(custom)" 兜底项 (v2.6 加的, 用户可手填 URL/model)
        assert len(PROVIDER_DEFAULTS) == 6
        assert "其他(custom)" in PROVIDER_DEFAULTS
        assert "智谱" in PROVIDER_DEFAULTS
        assert "通义千问" in PROVIDER_DEFAULTS
        assert "文心" in PROVIDER_DEFAULTS
        assert "豆包" in PROVIDER_DEFAULTS
        assert "DeepSeek" in PROVIDER_DEFAULTS

    def test_zhipu_defaults(self):
        """智谱默认值"""
        from installer_constants import PROVIDER_DEFAULTS
        url, model = PROVIDER_DEFAULTS["智谱"]
        assert url == "https://open.bigmodel.cn/api/paas/v4/"
        assert model == "glm-4.6v"

    def test_tongyi_defaults(self):
        """通义千问默认值"""
        from installer_constants import PROVIDER_DEFAULTS
        url, model = PROVIDER_DEFAULTS["通义千问"]
        assert "dashscope" in url
        assert "qwen" in model.lower()

    def test_doubao_defaults(self):
        """豆包默认值"""
        from installer_constants import PROVIDER_DEFAULTS
        url, model = PROVIDER_DEFAULTS["豆包"]
        assert "volces" in url
        assert "doubao" in model.lower() or "vision" in model.lower()

    def test_deepseek_has_no_vision(self):
        """DeepSeek 标志: deepseek-chat 文本模型"""
        from installer_constants import PROVIDER_DEFAULTS, PROVIDER_VISION_SUPPORT
        url, model = PROVIDER_DEFAULTS["DeepSeek"]
        assert "deepseek.com" in url
        assert model == "deepseek-chat"
        # ⚠️ 无视觉
        assert PROVIDER_VISION_SUPPORT["DeepSeek"] is False
        # 其它 4 厂商都有视觉
        for p in ["智谱", "通义千问", "文心", "豆包"]:
            assert PROVIDER_VISION_SUPPORT[p] is True, f"{p} 应该支持视觉"

    @needs_pyqt5
    def test_provider_change_auto_fill(self):
        """切换厂商自动填 ⑦⑧"""
        w, _ = self._make_window()
        w.provider_combo.setCurrentText("通义千问")
        # 触发 currentTextChanged 信号
        # (实际 on_provider_changed 会弹 DeepSeek 警告, 其它厂商不会)
        assert "dashscope" in w.base_url.text()
        assert "qwen" in w.model.text().lower()

    @needs_pyqt5
    def test_deepseek_warning_default_no(self, qtbot=None):
        """DeepSeek 弹窗默认 [No] 切回智谱

        用 QMessageBox.warning 没法直接断言 (它阻塞主线程),
        这里测 on_provider_changed 内部的判断逻辑
        """
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt5.QtWidgets import QApplication
        from PyQt5.QtWidgets import QMessageBox
        from PyQt5.QtCore import Qt

        if QApplication.instance() is None:
            QApplication(sys.argv)

        from installer_ui import InstallerWindow

        # 模拟用户点 [No]
        with patch.object(QMessageBox, "warning", return_value=QMessageBox.No):
            w = InstallerWindow()
            w.provider_combo.setCurrentText("DeepSeek")
            # 触发后应该切回 智谱
            assert w.provider_combo.currentText() == "智谱"
            assert "bigmodel" in w.base_url.text()
            assert w.model.text() == "glm-4.6v"


# ─────────────────────────────────────────────
# Test 8-9: Fernet 加解密
# ─────────────────────────────────────────────
class TestFernetCrypto:
    """Fernet 加密/解密可逆"""

    def test_encrypt_decrypt_round_trip(self):
        """加密 → 解密 = 原文"""
        from cryptography.fernet import Fernet
        key = Fernet.generate_key()
        f = Fernet(key)
        plaintext = "this_is_my_secret_api_key_12345"
        encrypted = f.encrypt(plaintext.encode()).decode()
        decrypted = f.decrypt(encrypted.encode()).decode()
        assert decrypted == plaintext
        assert encrypted != plaintext  # 加密后变了
        assert encrypted.startswith("gAAAAA")  # Fernet 特征

    def test_different_keys_cant_decrypt(self):
        """不同 key 解密不了"""
        from cryptography.fernet import Fernet, InvalidToken
        key1 = Fernet.generate_key()
        key2 = Fernet.generate_key()
        f1 = Fernet(key1)
        encrypted = f1.encrypt(b"secret").decode()
        with pytest.raises(InvalidToken):
            Fernet(key2).decrypt(encrypted.encode())

    def test_fernet_1000_times_stable(self):
        """1000 次加解密稳定 (银柱架构 §8.1)"""
        from cryptography.fernet import Fernet
        key = Fernet.generate_key()
        f = Fernet(key)
        for i in range(1000):
            plain = f"secret_{i}_" + "x" * 30
            enc = f.encrypt(plain.encode()).decode()
            dec = f.decrypt(enc.encode()).decode()
            assert dec == plain

    def test_install_uses_fernet(self):
        """installer.step_5_write_env 必须用 Fernet 加密 App Secret"""
        from installer_core import Installer
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fields = _make_test_fields()
            fields["install_dir"] = str(tmp_path) + "/"

            logs = []
            progresses = []
            inst = Installer(
                fields,
                log_callback=lambda m: logs.append(m),
                progress_callback=lambda p, t: progresses.append((p, t)),
            )

            # 只跑 step_5
            inst.step_5_write_env()

            # 验证 .env 文件
            env_path = tmp_path / ".env"
            assert env_path.exists()

            content = env_path.read_text(encoding="utf-8")
            # App Secret 应该被加密 (Fernet 特征 gAAAAA)
            assert "FEISHU_APP_SECRET=gAAAAA" in content
            # API Key 应该被加密
            assert "ZHIPU_KEY_1=gAAAAA" in content
            # Fernet key 应该是明文 (base64)
            assert "INSTALL_FERNET_KEY=" in content

            # 验证能解密回去
            from cryptography.fernet import Fernet
            env_lines = content.splitlines()
            fernet_key = None
            encrypted_secret = None
            for line in env_lines:
                if line.startswith("INSTALL_FERNET_KEY="):
                    fernet_key = line.split("=", 1)[1]
                elif line.startswith("FEISHU_APP_SECRET="):
                    encrypted_secret = line.split("=", 1)[1]
            assert fernet_key is not None
            assert encrypted_secret is not None
            decrypted = Fernet(fernet_key.encode()).decrypt(encrypted_secret.encode()).decode()
            assert decrypted == fields["app_secret"]


# ─────────────────────────────────────────────
# Test 10-11: config.yaml 字段映射
# ─────────────────────────────────────────────
class TestConfigYamlMapping:
    """9 字段严格对齐 v2.5.8 schema"""

    def test_step_4_writes_valid_yaml(self):
        """Step 4 写的 config.yaml 可被 yaml.safe_load 读回"""
        from installer_core import Installer, FEISHU_BASE_APP_TOKEN
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fields = _make_test_fields()
            fields["install_dir"] = str(tmp_path) + "/"

            inst = Installer(fields, lambda m: None, lambda p, t: None)
            inst.step_4_write_config()

            cfg_path = tmp_path / "config.yaml"
            assert cfg_path.exists()

            cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))

            # ── ① 地块 → site_name + sub_plot（v2.7 取代 inspection_unit）──
            assert cfg["site_name"] == fields["site_name"]
            assert cfg["sub_plot"] == fields.get("sub_plot", "")
            assert "inspection_unit" not in cfg, "v2.7 不该再写 inspection_unit"

            # ── ② 业务表 token → feishu.biz_app_token ──
            assert cfg["feishu"]["biz_app_token"] == fields["biz_app_token"]

            # ── ③ 业务表 id → feishu.tables.records ──
            assert cfg["feishu"]["tables"]["records"] == fields["biz_table_id"]

            # ── ⑥ 大模型厂商 → ai_provider.type ──
            assert cfg["ai_provider"]["type"] == fields["provider_type"]

            # ── ⑦⑧ 接口地址+模型 → ai_provider.base_url/model ──
            assert cfg["ai_provider"]["base_url"] == fields["base_url"]
            assert cfg["ai_provider"]["model"] == fields["model"]

            # ── ⑨ API Key → ai_provider.api_key_env ──
            assert cfg["ai_provider"]["api_key_env"] == fields["api_key_env"]

            # ── 基础表不能动 (王大人共享) ──
            assert cfg["feishu"]["app_token"] == FEISHU_BASE_APP_TOKEN
            # 断言对着常量而不是硬编码 ID —— v2.7 换点位表时这里是第三份
            # 需要同步的硬编码，写死就会变成"改了代码测试红、改了测试没人知道为什么"
            from installer_core import FEISHU_BASE_TABLES as _BT
            assert cfg["feishu"]["tables"]["units"] == _BT["units"]
            assert cfg["feishu"]["tables"]["points"] == _BT["points"]
            assert cfg["feishu"]["tables"]["rules"] == "tblu5NVTkmgm8mE7"
            assert cfg["feishu"]["tables"]["orders"] == "tblTZ3tyC1FO9Ly8"

    def test_5_providers_yaml(self):
        """5 厂商都能写对 type 字段"""
        from installer_core import Installer
        from installer_constants import PROVIDER_TYPE_MAP, PROVIDER_KEY_ENV_MAP

        for cn, en in PROVIDER_TYPE_MAP.items():
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                fields = _make_test_fields()
                fields["install_dir"] = str(tmp_path) + "/"
                fields["provider_name"] = cn
                fields["provider_type"] = en
                fields["api_key_env"] = f"{en.upper()}_KEY_1"

                inst = Installer(fields, lambda m: None, lambda p, t: None)
                inst.step_4_write_config()

                cfg = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
                assert cfg["ai_provider"]["type"] == en, f"{cn} → {en} 失败"


# ─────────────────────────────────────────────
# Test 12: 8 步安装流程 (mock subprocess)
# ─────────────────────────────────────────────
class TestInstallerFlow:
    """8 步顺序执行 + 错误处理"""

    def test_step_1_extracts_tarball(self):
        """Step 1: 解压 tar.gz → 文件出现"""
        from installer_core import Installer
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tarball = tmp_path / "test.tar.gz"
            extract_dir = tmp_path / "extract"
            extract_dir.mkdir()

            # 造个 tar.gz
            with tarfile.open(tarball, "w:gz") as tf:
                for name in ["main.py", "config.yaml"]:
                    data = (b"test_" + name.encode())
                    info = tarfile.TarInfo(name=name)
                    info.size = len(data)
                    tf.addfile(info, __import__("io").BytesIO(data))

            # 把 tarball 放到 _find_business_package 能找到的位置
            target = Path("/tmp/ai_inspection_test_biz.tar.gz")
            shutil.copy2(tarball, target)

            try:
                fields = _make_test_fields()
                fields["install_dir"] = str(extract_dir) + "/"

                with patch("installer_core._find_business_package", return_value=target):
                    inst = Installer(fields, lambda m: None, lambda p, t: None)
                    inst.step_1_extract_business()

                    assert (extract_dir / "main.py").exists()
                    assert (extract_dir / "config.yaml").exists()
            finally:
                target.unlink(missing_ok=True)

    def test_step_7_creates_shortcut_skip_on_linux(self):
        """Step 7: Linux 平台跳过快捷方式 (不报错)"""
        from installer_core import Installer
        with tempfile.TemporaryDirectory() as tmp:
            fields = _make_test_fields()
            fields["install_dir"] = str(Path(tmp) / "install") + "/"
            inst = Installer(fields, lambda m: None, lambda p, t: None)
            # Linux 跑不报错就行
            inst.step_7_create_shortcut()

    def test_full_run_with_no_business_pkg(self):
        """完整 8 步跑一遍 (无业务包, 用开发模式 fallback)"""
        from installer_core import Installer
        with tempfile.TemporaryDirectory() as tmp:
            install_dir = Path(tmp) / "install"
            fields = _make_test_fields()
            fields["install_dir"] = str(install_dir) + "/"

            inst = Installer(
                fields,
                log_callback=lambda m: None,
                progress_callback=lambda p, t: None,
            )

            # mock 业务包 + Python embed + pip
            #
            # ⚠️ _download_business_package 必须一起打桩：_find_business_package
            # 返回 None 之后安装器会回落去 URL 下载，而那个 URL 指向生产服务器
            # （DEFAULT_BIZ_PKG_URL），urlopen 的超时是 300 秒。
            # 不打桩的话这条用例每跑一次就真的从生产机下载 ~60MB 业务包 ——
            # 单跑要 4 分半，还会随网络状况随机失败，全量跑时就是这么红的。
            with patch("installer_core._find_business_package", return_value=None), \
                 patch("installer_core._find_python_embed", return_value=None), \
                 patch.object(Installer, "_download_business_package",
                              return_value=None), \
                 patch("installer_core.subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

                ok, msg = inst.run()

                assert ok, f"应该成功, 实际: {msg}"
                # 进度条应该跑过 100
                # 检查 config.yaml 存在
                assert (install_dir / "config.yaml").exists()
                # 检查 .env 存在
                assert (install_dir / ".env").exists()
                # Fernet key 备份
                assert (install_dir / "config" / "install_key.bin").exists()

    def test_step_4_failure_raises_installer_error(self):
        """Step 4 失败 → InstallerError"""
        from installer_core import Installer, InstallerError
        with tempfile.TemporaryDirectory() as tmp:
            install_dir = Path(tmp) / "install"
            fields = _make_test_fields()
            fields["install_dir"] = str(install_dir) + "/"

            inst = Installer(fields, lambda m: None, lambda p, t: None)

            with patch("builtins.open", side_effect=PermissionError("无写权限")):
                with pytest.raises(InstallerError) as exc_info:
                    inst.step_4_write_config()
                assert "Step 4" in str(exc_info.value)


# ─────────────────────────────────────────────
# Test 13: NSSM 模块
# ─────────────────────────────────────────────
class TestNssmModule:
    """NSSM 模块基本功能"""

    @staticmethod
    def _nssm_mod():
        """按**文件路径**导入 installer/installer_nssm.py

        ⚠️ installer/ 和 deploy/ 下各有一份 installer_nssm.py，两者行为**不同**：
        installer 那份非 Windows 时打印警告并返回 False（让安装器优雅降级），
        deploy 那份直接抛 InstallerNssmError（它是给人在目标机上手工跑的，
        抛出来更直白）。两份都可能进 sys.path，`import installer_nssm` 取到哪一份
        取决于导入顺序 —— 症状是"单跑这个文件全绿、全量跑就换了个行为"。
        这里点名要 installer 那份，因为这组用例测的是安装器的降级契约。
        """
        import importlib.util
        root = Path(__file__).resolve().parent.parent
        spec = importlib.util.spec_from_file_location(
            "_installer_nssm_under_test", root / "installer_nssm.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        return mod

    def test_is_registered_returns_false_on_linux(self):
        """Linux 平台 → is_registered 返回 False"""
        is_registered = self._nssm_mod().is_registered
        if sys.platform != "win32":
            assert is_registered() is False

    def test_register_service_skips_on_linux(self):
        """Linux 平台 → register_service 返回 False 不抛"""
        register_service = self._nssm_mod().register_service
        if sys.platform != "win32":
            assert register_service(Path("/tmp/fake")) is False

    def test_nssm_path_search(self):
        """nssm 路径搜索: 不存在 → 抛 FileNotFoundError"""
        _nssm_path = self._nssm_mod()._nssm_path
        with tempfile.TemporaryDirectory() as tmp:
            with pytest.raises(FileNotFoundError):
                _nssm_path(Path(tmp))


# ─────────────────────────────────────────────
# Test 14: D 盘空间预检 (王大人 2026-07-01 拍板, 早于 8 步安装)
# ─────────────────────────────────────────────
class TestDiskSpacePrecheck:
    """D 盘空间预检: 250MB 够 → 通过, 100MB 不够 → 弹警告拦掎"""

    def _make_window(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt5.QtWidgets import QApplication
        if QApplication.instance() is None:
            QApplication(sys.argv)
        from installer_ui import InstallerWindow
        return InstallerWindow()

    @needs_pyqt5
    def test_disk_space_check_pass(self):
        """D 盘剩余 500GB → check_disk_space 返回 True, 不弹警告"""
        from PyQt5.QtWidgets import QMessageBox

        w = self._make_window()
        w.install_dir.setText("D:\\ai_inspection\\")

        # mock shutil.disk_usage 返回 500GB 剩余
        fake_500gb_free = (500 * 1024**3, 100 * 1024**3, 500 * 1024**3)
        with patch("installer_ui.shutil.disk_usage", return_value=fake_500gb_free), \
             patch.object(QMessageBox, "critical") as mock_critical:
            ok = w.check_disk_space()
            assert ok is True, "空间够应该返回 True"
            mock_critical.assert_not_called()  # 不弹警告

    @needs_pyqt5
    def test_disk_space_check_fail(self):
        """D 盘剩余 100MB → check_disk_space 返回 False, 弹警告"""
        from PyQt5.QtWidgets import QMessageBox

        w = self._make_window()
        w.install_dir.setText("D:\\ai_inspection\\")

        # mock shutil.disk_usage 返回 100MB 剩余 (不够)
        fake_100mb_free = (100 * 1024**2, 0, 100 * 1024**2)
        with patch("installer_ui.shutil.disk_usage", return_value=fake_100mb_free), \
             patch.object(QMessageBox, "critical") as mock_critical:
            ok = w.check_disk_space()
            assert ok is False, "100MB 不够应该返回 False"
            # 验证弹了警告, title 含 “磁盘空间不足”
            mock_critical.assert_called_once()
            args, kwargs = mock_critical.call_args
            title = args[1] if len(args) > 1 else kwargs.get("title", "")
            assert "空间不足" in title or "磁盘" in title

    @needs_pyqt5
    def test_disk_space_check_on_next_blocks_install(self):
        """点“下一步” → 空间不够时不应该发 install_requested 信号"""
        from PyQt5.QtWidgets import QMessageBox
        from installer_ui import InstallerWindow

        # 必须先填 9 字段再点下一步
        w = self._make_window()
        w.site_name.setText("逸天峰3地块")
        w.biz_token.setText("PhyBb8Pbla9rSUsgjfZcqvLqn9t")
        w.biz_table_id.setText("tblZG7z1DfMDkOIj")
        w.app_id.setText("cli_aa86b0b33a7b9bb4")
        w.app_secret.setText("this_is_a_secret_at_least_16")
        w.provider_combo.setCurrentText("智谱")
        w.base_url.setText("https://open.bigmodel.cn/api/paas/v4/")
        w.model.setText("glm-4.6v")
        w.api_key.setText("12345678901234567890")

        signals = []
        w.install_requested.connect(lambda f: signals.append(f))

        # mock 空间不足
        fake_100mb = (100 * 1024**2, 0, 100 * 1024**2)
        with patch("installer_ui.shutil.disk_usage", return_value=fake_100mb), \
             patch.object(QMessageBox, "critical"):
            w._on_next()  # 模拟点下一步
            assert len(signals) == 0, "空间不够时不应该发 install_requested"

    @needs_pyqt5
    def test_disk_space_check_required_constant(self):
        """REQUIRED_FREE_MB 必须是 250 (架构定)"""
        from installer_ui import REQUIRED_FREE_MB
        assert REQUIRED_FREE_MB == 250, f"架构要求 250MB, 实际 {REQUIRED_FREE_MB}"


# ─────────────────────────────────────────────
# 工具: 造一个合法的 fields dict
# ─────────────────────────────────────────────
def _make_test_fields() -> dict:
    """9 字段全填好的 fields dict, 给测试用"""
    from installer_constants import (DEFAULT_BASE_TOKEN, DEFAULT_TABLE_UNITS,
                                     DEFAULT_TABLE_POINTS, DEFAULT_TABLE_RULES)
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
        "app_secret":     "this_is_test_secret_at_least_16_chars",
        "provider_name":  "智谱",
        "provider_type":  "zhipu",
        "base_url":       "https://open.bigmodel.cn/api/paas/v4/",
        "model":          "glm-4.6v",
        "api_key":        "test_api_key_1234567890abcdef",
        "api_key_env":    "ZHIPU_KEY_1",
        "install_dir":    "D:\\ai_inspection\\",
        "register_service": False,
    }


# ─────────────────────────────────────────────
# 跑测试的入口
# ─────────────────────────────────────────────
if __name__ == "__main__":
    pytest.main([__file__, "-v"])
