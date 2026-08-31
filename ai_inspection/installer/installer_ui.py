# -*- coding: utf-8 -*-
"""
摄像头智能巡检 v2.5.8 — Windows EXE 安装器 (PyQt5 GUI)
======================================================
角色: 金柱 (全栈开发)
日期: 2026-07-01
依据: 银柱架构文档 docs/UI_INSTALLER_ARCHITECTURE.md

3 页签 + 9 字段 + 安装目录 + 服务可选 + 进度条:
  Tab 1 业务配置: ① 地块/小区名称  ② 业务表 token  ③ 业务表 id
  Tab 2 应用配置: ④ APP ID  ⑤ App Secret
  Tab 3 大模型配置: ⑥ 大模型厂商  ⑦ 接口地址  ⑧ 模型版本  ⑨ API Key

王大人 10:23 拍板:
  - ⑨ API Key 加进 Tab 3 当第 9 字段 (避免运维漏填)
  - DeepSeek 弹窗默认 [No] 切回智谱

铁律:
  - 不动 src/inspector.py / feishu_api.py / feishu_business.py / feishu_constants.py
  - 字段映射严格对齐 v2.5.8 schema
  - 安装器代码独立在 installer/ 目录
"""

import os
import sys
import shutil
from pathlib import Path

# 安装器最低磁盘空间预检 (王大人 2026-07-01 拍板: 防止用户 D 盘满导致装到一半失败)
REQUIRED_FREE_MB = 250  # 60MB 完整包 + 10MB Python + 10MB venv + 50MB ffmpeg + 120MB 临时解压

# 引入无 PyQt5 依赖的常量
from installer_constants import (
    PROVIDER_DEFAULTS,
    PROVIDER_TYPE_MAP,
    PROVIDER_KEY_ENV_MAP,
    PROVIDER_VISION_SUPPORT,
    DEFAULT_APP_ID,
    DEFAULT_APP_SECRET,  # 王大人 2026-07-02 11:55 拍板: 默认填好, 隐藏显示
    DEFAULT_PROVIDER,
    DEFAULT_BASE_TOKEN,        # 王大人 2026-07-02 15:25 拍板: 加基础表配置
    DEFAULT_TABLE_RULES,
    DEFAULT_TABLE_POINTS,
    DEFAULT_TABLE_UNITS,
)

# 引入安装器核心 (8 步安装逻辑)
# 实际类名是 Installer, 不是 InstallerCore (王大人 2026-07-02 13:39 踩坑, 我猜错了)
from installer_core import Installer as InstallerCore

from PyQt5.QtCore import Qt, QRegExp, pyqtSignal
from PyQt5.QtGui import QRegExpValidator, QFont, QIcon
from PyQt5.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

# ── 向后兼容: 老代码 import installer_ui.PROVIDER_DEFAULTS 也行 ──
__all__ = [
    "InstallerWindow",
    "PROVIDER_DEFAULTS",
    "PROVIDER_TYPE_MAP",
    "PROVIDER_KEY_ENV_MAP",
    "PROVIDER_VISION_SUPPORT",
    "DEFAULT_APP_ID",
    "DEFAULT_APP_SECRET",
    "DEFAULT_PROVIDER",
    "main",
]


class InstallerWindow(QMainWindow):
    """主窗口: 3 Tab + 9 字段 + 安装目录 + 进度条"""

    install_requested = pyqtSignal(dict)   # 给后台 worker 用的信号

    def __init__(self):
        super().__init__()
        self.setWindowTitle("摄像头智能巡检 v2.5.8 — 安装向导")
        self.setMinimumSize(720, 580)
        self.setWindowIcon(QIcon(str(Path(__file__).parent / "assets" / "installer.ico")))

        # 中心 widget
        central = QWidget()
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(10)

        # ── 标题 ──
        title = QLabel("摄像头智能巡检 v2.5.8 — 安装向导")
        title_font = QFont()
        title_font.setPointSize(13)
        title_font.setBold(True)
        title.setFont(title_font)
        outer.addWidget(title)

        subtitle = QLabel("9 个字段必填, 切换厂商自动填默认值, DeepSeek 无视觉会被警告。")
        subtitle.setStyleSheet("color: #666;")
        outer.addWidget(subtitle)

        # ── 3 页签 ──
        self.tabs = QTabWidget()
        self._build_tab1_business()
        self._build_tab2_base()  # 王大人 2026-07-02 15:25 拍板: 加基础表配置
        self._build_tab3_app()  # 原 _build_tab2_app 改名
        self._build_tab4_ai()   # 原 _build_tab3_ai 改名
        outer.addWidget(self.tabs)

        # ── 安装目录 ──
        dir_box = QGroupBox("安装目录")
        dir_layout = QHBoxLayout(dir_box)
        self.install_dir = QLineEdit("D:\\ai_inspection\\")
        self.install_dir.setPlaceholderText("选安装目录, 建议 D:\\ai_inspection\\")
        dir_btn = QPushButton("浏览...")
        dir_btn.clicked.connect(self._on_browse_dir)
        dir_layout.addWidget(QLabel("路径:"))
        dir_layout.addWidget(self.install_dir, 1)
        dir_layout.addWidget(dir_btn)
        outer.addWidget(dir_box)

        # ── 服务选项 ──
        opts_box = QHBoxLayout()
        self.register_service = QCheckBox("注册为 Windows 服务 (24/7 后台运行, 需管理员)")
        self.register_service.setChecked(True)
        opts_box.addWidget(self.register_service)
        opts_box.addStretch(1)
        outer.addLayout(opts_box)

        # ── 进度条 + 状态 ──
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setTextVisible(True)
        self.progress.setFormat("等待开始... %p%")
        outer.addWidget(self.progress)

        self.status_label = QLabel("状态: 等待用户填写配置...")
        self.status_label.setStyleSheet("color: #666;")
        outer.addWidget(self.status_label)

        # ── 底部按钮 ──
        btn_layout = QHBoxLayout()
        btn_layout.addStretch(1)
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.clicked.connect(self.close)
        self.next_btn = QPushButton("下一步 >")
        self.next_btn.setMinimumWidth(120)
        self.next_btn.setDefault(True)
        self.next_btn.clicked.connect(self._on_next)
        btn_layout.addWidget(self.cancel_btn)
        btn_layout.addWidget(self.next_btn)
        outer.addLayout(btn_layout)

        # ── 联动: 厂商切换 → 自动填 ⑦⑧ ──
        self.provider_combo.currentTextChanged.connect(self._on_provider_changed)

        # 9 字段都做 textChanged → 实时校验
        for w in (
            self.site_name, self.biz_token, self.biz_table_id, self.biz_pkg_url,
            self.app_id, self.app_secret,
            self.base_url, self.model, self.api_key,
        ):
            w.textChanged.connect(self._refresh_next_btn)

        # 默认填王大人的飞书应用 (王大人 2026-07-02 11:55 拍板: 默认填好, Secret 隐藏)
        self.app_id.setText(DEFAULT_APP_ID)
        self.app_secret.setText(DEFAULT_APP_SECRET)
        # 密码模式默认开启 (隐藏显示, 王大人拍板) — 复选框不勾选
        self.app_secret.setEchoMode(QLineEdit.Password)
        self.show_secret.setChecked(False)

        # 默认厂商 = 智谱, 触发一次联动
        # 王大人 2026-07-03 11:50 拍板: setCurrentText 不触发 currentTextChanged, 用 setCurrentIndex
        idx = self.provider_combo.findText(DEFAULT_PROVIDER)
        if idx >= 0:
            self.provider_combo.setCurrentIndex(idx)  # 触发 currentTextChanged → 填 URL+model
        self._refresh_next_btn()

    # ─────────────────────────────────────────────
    # Tab 1: 业务配置
    # ─────────────────────────────────────────────
    def _build_tab1_business(self):
        tab = QWidget()
        form = QFormLayout(tab)
        form.setSpacing(8)
        form.setLabelAlignment(Qt.AlignRight)

        self.site_name = QLineEdit()
        self.site_name.setPlaceholderText("如: 逸天峰3地块")
        form.addRow("① 地块/小区名称:", self.site_name)

        self.biz_token = QLineEdit()
        self.biz_token.setPlaceholderText("如: PhyBb8Pbla9rSUsgjfZcqvLqn9t (业务多维表 app_token)")
        form.addRow("② 业务表 token:", self.biz_token)

        self.biz_table_id = QLineEdit()
        self.biz_table_id.setPlaceholderText("如: tblZG7z1DfMDkOIj (异常记录表 table_id)")
        form.addRow("③ 业务表 id:", self.biz_table_id)

        # ④ 业务包下载 URL (王大人 2026-07-02 20:56 拍板: 在 Tab 配, 隐藏显示)
        from installer_constants import DEFAULT_BIZ_PKG_URL
        self.biz_pkg_url = QLineEdit(DEFAULT_BIZ_PKG_URL)
        self.biz_pkg_url.setPlaceholderText("如: http://server:port/ai_inspection_..._full.tar.gz")
        self.biz_pkg_url.setEchoMode(QLineEdit.Password)  # 隐藏
        form.addRow("④ 业务包下载 URL:", self.biz_pkg_url)

        # 显示 URL 复选框 (王大人 2026-07-02 20:56 拍板: 跟大模型 Key 一样)
        url_box = QHBoxLayout()
        self.show_biz_url = QCheckBox("显示 URL")
        self.show_biz_url.stateChanged.connect(self._on_toggle_biz_url)
        url_box.addWidget(self.show_biz_url)
        url_box.addStretch(1)
        form.addRow("", _wrap(url_box))

        hint = QLabel(
            "💡 基础表 (units/points/rules) 在王大人共享多维表 (一般不变):\n"
            "   app_token = https://feishu.cn/base/<token> 里 <token> 部分\n"
            "   table id = ?table=<id> 里 <id> 部分 (必须以 tbl 开头)\n\n"
            "💡 业务表 (records/orders) 在各小区自己表, 在 ① 业务配置 tab 填\n\n"
            "💡 业务包下载 URL 默认王大人服务器, 隐藏显示 (跟 API Key 一样)\n"
            "   改 URL: 勾选 显示 URL → 改完取消勾选 → 隐藏\n"
            "   URL 下载失败 → 自动找 EXE 同级目录业务包"
        )
        hint.setStyleSheet("color: #888; font-size: 11px;")
        hint.setWordWrap(True)
        form.addRow("", hint)

        self.tabs.addTab(tab, "① 业务配置")


    # ─────────────────────────────────────────────
    # Tab 2: 基础表配置 (王大人 2026-07-02 15:25 拍板: 方便换 base 表)
    # ─────────────────────────────────────────────
    def _build_tab2_base(self):
        tab = QWidget()
        form = QFormLayout(tab)
        form.setSpacing(8)
        form.setLabelAlignment(Qt.AlignRight)

        self.base_token = QLineEdit(DEFAULT_BASE_TOKEN)
        self.base_token.setPlaceholderText("如: U7BCbPxHeaA9ZLsnXU9cPVSanag (基础表 app_token)")
        form.addRow("① 基础表 token:", self.base_token)

        self.table_units = QLineEdit(DEFAULT_TABLE_UNITS)
        self.table_units.setPlaceholderText("如: tblzcmn03kwGznpY (巡检单位)")
        form.addRow("② 巡检单位表 id:", self.table_units)

        self.table_points = QLineEdit(DEFAULT_TABLE_POINTS)
        self.table_points.setPlaceholderText("如: tblAy24TaPvMEoNQ (巡检点位)")
        form.addRow("③ 巡检点位表 id:", self.table_points)

        self.table_rules = QLineEdit(DEFAULT_TABLE_RULES)
        self.table_rules.setPlaceholderText("如: tblu5NVTkmgm8mE7 (巡检规则)")
        form.addRow("④ 巡检规则表 id:", self.table_rules)

        hint = QLabel(
            "💡 基础表 (units/points/rules) 在王大人共享多维表 (一般不变):\n"
            "   app_token = https://feishu.cn/base/<token> 里 <token> 部分\n"
            "   table id = ?table=<id> 里 <id> 部分 (必须以 tbl 开头)\n\n"
            "💡 业务表 (records/orders) 在各小区自己表, 在 ① 业务配置 tab 填"
        )
        hint.setStyleSheet("color: #888; font-size: 11px;")
        hint.setWordWrap(True)
        form.addRow("", hint)

        self.tabs.addTab(tab, "② 基础表配置")

    # ─────────────────────────────────────────────
    # Tab 2: 应用配置
    # ─────────────────────────────────────────────
    def _build_tab3_app(self):
        tab = QWidget()
        form = QFormLayout(tab)
        form.setSpacing(8)
        form.setLabelAlignment(Qt.AlignRight)

        self.app_id = QLineEdit()
        self.app_id.setPlaceholderText("飞书应用 ID, 以 cli_ 开头")
        form.addRow("⑤ APP ID:", self.app_id)

        self.app_secret = QLineEdit()
        self.app_secret.setEchoMode(QLineEdit.Password)
        self.app_secret.setPlaceholderText("飞书应用密钥, 跟 APP ID 配对")
        form.addRow("⑥ App Secret:", self.app_secret)

        # 显示密码复选框
        show_box = QHBoxLayout()
        self.show_secret = QCheckBox("显示密钥")
        self.show_secret.stateChanged.connect(self._on_toggle_secret)
        show_box.addWidget(self.show_secret)
        show_box.addStretch(1)
        form.addRow("", _wrap(show_box))

        hint = QLabel(
            "💡 APP ID 和 App Secret 在飞书开发者后台 → 应用 → 凭证 → Basic 凭据里拿。\n"
            "   安装器会用 Fernet 加密 App Secret 后存到 .env。"
        )
        hint.setStyleSheet("color: #888; font-size: 11px;")
        hint.setWordWrap(True)
        form.addRow("", hint)

        self.tabs.addTab(tab, "③ 应用配置")

    # ─────────────────────────────────────────────
    # Tab 3: 大模型配置
    # ─────────────────────────────────────────────
    def _build_tab4_ai(self):
        tab = QWidget()
        form = QFormLayout(tab)
        form.setSpacing(8)
        form.setLabelAlignment(Qt.AlignRight)

        self.provider_combo = QComboBox()
        self.provider_combo.addItems(list(PROVIDER_DEFAULTS.keys()))
        form.addRow("⑦ 大模型厂商:", self.provider_combo)

        self.base_url = QLineEdit()
        self.base_url.setPlaceholderText("以 http(s):// 开头")
        form.addRow("⑧ 接口地址:", self.base_url)

        self.model = QLineEdit()
        self.model.setPlaceholderText("模型版本, 如 glm-4.6v")
        form.addRow("⑨ 模型版本:", self.model)

        self.api_key = QLineEdit()
        self.api_key.setEchoMode(QLineEdit.Password)
        self.api_key.setPlaceholderText("API Key, 至少 20 字符")
        form.addRow("⑩ 大模型 API Key:", self.api_key)

        hint = QLabel(
            "💡 切换厂商自动填 ⑦⑧ 默认值, 手动可改。\n"
            "   ⚠️ DeepSeek 只有 deepseek-chat 文本模型, 不支持视觉, 选它会弹警告。\n"
            "   API Key 会用 Fernet 加密后存到 .env。\n"
            "\n"
            "   王大人 7/10 13:52 拍板: 不限于预设 5 厂商, 任何 OpenAI 兼容大模型\n"
            "   (Anthropic / Azure / Moonshot / Kimi / 自建 / ...) 都能用. 选「其他(custom)」\n"
            "   后, ⑦⑧⑨ 填对应厂商的 base_url + model + API key 即可, 不限 URL 和 key 长度。"
        )
        hint.setStyleSheet("color: #888; font-size: 11px;")
        hint.setWordWrap(True)
        form.addRow("", hint)

        self.tabs.addTab(tab, "④ 大模型配置")

    # ─────────────────────────────────────────────
    # 联动 + 校验
    # ─────────────────────────────────────────────
    def _on_provider_changed(self, text: str):
        """切换厂商 → 自动填 ⑦⑧, DeepSeek 时弹警告"""
        if text in PROVIDER_DEFAULTS:
            url, model = PROVIDER_DEFAULTS[text]
            # BUG 38 (王大人 7/10 13:52 拍板): "其他(custom)" 默认是空, 需要清空让用户填
            if text == "其他(custom)":
                self.base_url.setText("")
                self.model.setText("")
            else:
                self.base_url.setText(url)
                self.model.setText(model)

        if text == "DeepSeek":
            ret = QMessageBox.warning(
                self,
                "⚠️ DeepSeek 不支持视觉",
                "DeepSeek 只有 deepseek-chat 文本模型, 没有视觉能力!\n\n"
                "本项目需要分析摄像头截图, 用 DeepSeek 会导致 AI 判定失败。\n\n"
                "[Yes] 强行用 DeepSeek (不推荐, 跑不通)\n"
                "[No]  换回 智谱 (推荐, 王大人默认)",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,  # 王大人 10:23 拍板: 默认 [No]
            )
            if ret == QMessageBox.No:
                self.provider_combo.blockSignals(True)
                self.provider_combo.setCurrentText("智谱")
                self.provider_combo.blockSignals(False)
                # 重新触发联动 (智谱默认值)
                url, model = PROVIDER_DEFAULTS["智谱"]
                self.base_url.setText(url)
                self.model.setText(model)
                self.base_url.setStyleSheet("")
            else:
                # 强行用 DeepSeek, 红色警告
                self.base_url.setStyleSheet("background-color: #FFE6E6;")

    def _on_toggle_secret(self, state: int):
        """显示/隐藏 App Secret"""
        if state == Qt.Checked:
            self.app_secret.setEchoMode(QLineEdit.Normal)
            self.api_key.setEchoMode(QLineEdit.Normal)
            if hasattr(self, "biz_pkg_url"):
                self.biz_pkg_url.setEchoMode(QLineEdit.Normal)
        else:
            self.app_secret.setEchoMode(QLineEdit.Password)
            self.api_key.setEchoMode(QLineEdit.Password)
            if hasattr(self, "biz_pkg_url"):
                self.biz_pkg_url.setEchoMode(QLineEdit.Password)

    def _on_toggle_biz_url(self, state: int):
        """王大人 2026-07-02 20:56 拍板: 业务包 URL 单独切换"""
        if state == Qt.Checked:
            self.biz_pkg_url.setEchoMode(QLineEdit.Normal)
        else:
            self.biz_pkg_url.setEchoMode(QLineEdit.Password)

    def _on_browse_dir(self):
        """弹目录选择"""
        d = QFileDialog.getExistingDirectory(
            self, "选安装目录", self.install_dir.text() or "D:\\"
        )
        if d:
            # 统一用 Windows 风格反斜杠
            d = d.replace("/", "\\")
            if not d.endswith("\\"):
                d += "\\"
            self.install_dir.setText(d)

    def _refresh_next_btn(self):
        """实时校验: 9 字段都非空 + 格式对, 才能点下一步"""
        ok, errors = self.validate_all()
        self.next_btn.setEnabled(ok)
        if errors:
            self.status_label.setText("❌ " + "; ".join(errors[:3]))
            self.status_label.setStyleSheet("color: #C00;")
        else:
            self.status_label.setText("✅ 9 字段都填好了, 可以点下一步")
            self.status_label.setStyleSheet("color: #080;")

    def validate_all(self) -> tuple[bool, list[str]]:
        """9 字段校验: 返回 (ok, errors)"""
        errors = []

        # ① 地块/小区名称
        v = self.site_name.text().strip()
        if not v:
            errors.append("① 地块/小区名称 不能为空")
        elif len(v) > 50:
            errors.append("① 地块/小区名称 不能超过 50 字符")

        # ② 业务表 token
        v = self.biz_token.text().strip()
        if not v:
            errors.append("② 业务表 token 不能为空")
        elif len(v) < 16:
            errors.append("② 业务表 token 长度 ≥ 16")

        # ③ 业务表 id (必须 tbl 开头)
        v = self.biz_table_id.text().strip()
        if not v:
            errors.append("③ 业务表 id 不能为空")
        elif not v.startswith("tbl"):
            errors.append("③ 业务表 id 必须以 tbl 开头")
        elif len(v) < 16:
            errors.append("③ 业务表 id 长度 ≥ 16")

        # ④ APP ID — 飞书 App ID 是 20 字符 (cli_ + 16 字符), 不是 18
        # 王大人 2026-07-02 11:55 反馈: 18 位限制是错的, 飞书 App ID 都是 20 位
        v = self.app_id.text().strip()
        if not v:
            errors.append("④ APP ID 不能为空")
        elif not v.startswith("cli_"):
            errors.append("④ APP ID 必须以 cli_ 开头")
        elif len(v) != 20:
            errors.append(f"④ APP ID 长度应为 20 (当前 {len(v)} 位, 飞书 App ID 格式 cli_xxxxxxxxxxxxxxxx)")

        # ⑤ App Secret
        v = self.app_secret.text()
        if not v:
            errors.append("⑤ App Secret 不能为空")
        elif len(v) < 16:
            errors.append("⑤ App Secret 长度 ≥ 16")

        # ⑥ 厂商 (下拉, 必选)
        if not self.provider_combo.currentText():
            errors.append("⑥ 大模型厂商 必须选")

        # ⑦ 接口地址
        v = self.base_url.text().strip()
        if not v:
            errors.append("⑦ 接口地址 不能为空")
        elif not v.startswith("http"):
            errors.append("⑦ 接口地址 必须以 http 开头")

        # ⑧ 模型版本
        if not self.model.text().strip():
            errors.append("⑧ 模型版本 不能为空")

        # ⑨ API Key (王大人 10:23 加的, 必填, ≥ 20 字符)
        v = self.api_key.text()
        if not v:
            errors.append("⑨ 大模型 API Key 不能为空")
        elif len(v) < 20:
            errors.append("⑨ API Key 至少 20 字符")

        # ⑩ 业务包下载 URL (王大人 2026-07-02 20:56 拍板)
        if hasattr(self, "biz_pkg_url"):
            v = self.biz_pkg_url.text().strip()
            if not v:
                errors.append("⑩ 业务包下载 URL 不能为空")
            elif not v.startswith("http"):
                errors.append("⑩ 业务包 URL 必须以 http 开头")

        return (len(errors) == 0, errors)

    # ─────────────────────────────────────────────
    # D 盘空间预检 (王大人 2026-07-01 拍板)
    # ─────────────────────────────────────────────
    def check_disk_space(self) -> bool:
        """
        检查安装目录所在盘符剩余空间, 不足弹警告并返回 False
        装前预检: 60MB 业务包 + 10MB Python + 10MB venv + 50MB ffmpeg + 120MB 临时 = 250MB
        返回 True = 空间够, 可以走 8 步安装
        返回 False = 空间不够, UI 弹警告, 不进安装
        """
        install_dir = self.install_dir.text().strip() or "D:\\ai_inspection\\"
        try:
            drive = Path(install_dir).drive  # Windows: "D:\\", Linux: ""
            if drive:
                # Windows: 直接用盘符查
                total, used, free = shutil.disk_usage(drive)
                drive_label = drive
            else:
                # Linux / 用户改了相对路径: 用 install_dir 所在 anchor
                anchor = Path(install_dir).anchor or "."
                total, used, free = shutil.disk_usage(anchor)
                drive_label = anchor
        except Exception as e:
            # 预检本身失败不装, 但不阻 (沙箱无 C 盘也能跑测)
            self._safe_log(f"⚠️ 磁盘预检失败: {e}, 跳过")
            return True

        free_mb = free // (1024 * 1024)
        if free_mb < REQUIRED_FREE_MB:
            QMessageBox.critical(
                self,
                "⚠️ 磁盘空间不足",
                f"安装需要至少 {REQUIRED_FREE_MB} MB 剩余空间\n"
                f"当前 {drive_label} 剩余: {free_mb} MB (还差 {REQUIRED_FREE_MB - free_mb} MB)\n\n"
                f"建议: 清理 {drive_label} 磁盘, 或改选其他盘符 (E:/F:)\n"
                f"组成: 60MB 业务包 + 10MB Python + 10MB venv + 50MB ffmpeg + 120MB 临时"
            )
            return False
        return True

    def _safe_log(self, msg: str):
        """预检阶段 UI 未锁, 状态栏打个信息"""
        self.status_label.setText(msg)
        self.status_label.setStyleSheet("color: #06C;")

    def _log(self, msg: str):
        """王大人 2026-07-03 16:33 拍板: 子线程 Qt signal 回调, 写状态栏 + log 文件
        跟 _safe_log 类似, 但加错误着色"""
        # 错误 / 失败 → 红色; 成功 → 蓝色
        if msg.startswith("❌") or "失败" in msg or "异常" in msg:
            self.status_label.setStyleSheet("color: #C00;")
        else:
            self.status_label.setStyleSheet("color: #06C;")
        self.status_label.setText(msg)

    # ─────────────────────────────────────────────
    # 收集字段 + 发信号
    # ─────────────────────────────────────────────
    def _on_next(self):
        ok, errors = self.validate_all()
        if not ok:
            QMessageBox.warning(self, "校验失败", "\n".join(errors))
            return

        # D 盘空间预检 (王大人 2026-07-01 拍板, 早于 8 步安装)
        if not self.check_disk_space():
            return  # 弹过警告了, 直接拦

        install_dir = self.install_dir.text().strip()
        if not install_dir:
            install_dir = "D:\\ai_inspection\\"
        if not install_dir.endswith("\\"):
            install_dir += "\\"

        provider = self.provider_combo.currentText()
        fields = {
            "site_name":      self.site_name.text().strip(),
            "biz_app_token":  self.biz_token.text().strip(),
            "biz_table_id":   self.biz_table_id.text().strip(),
            # 王大人 2026-07-02 20:56 拍板: 加业务包 URL (Tab ① 配, 隐藏显示)
            "biz_pkg_url":    self.biz_pkg_url.text().strip() or DEFAULT_BIZ_PKG_URL,
            # 王大人 2026-07-02 15:25 拍板: 加基础表 4 字段
            "base_token":     self.base_token.text().strip() or DEFAULT_BASE_TOKEN,
            "table_units":    self.table_units.text().strip() or DEFAULT_TABLE_UNITS,
            "table_points":   self.table_points.text().strip() or DEFAULT_TABLE_POINTS,
            "table_rules":    self.table_rules.text().strip() or DEFAULT_TABLE_RULES,
            "app_id":         self.app_id.text().strip(),
            "app_secret":     self.app_secret.text(),
            "provider_name":  provider,                      # 中文 (智谱/通义/...)
            "provider_type":  PROVIDER_TYPE_MAP[provider],   # 英文 (zhipu/qwen/...)
            "base_url":       self.base_url.text().strip(),
            "model":          self.model.text().strip(),
            "api_key":        self.api_key.text(),
            "api_key_env":    PROVIDER_KEY_ENV_MAP[provider],
            "install_dir":    install_dir,
            "register_service": self.register_service.isChecked(),
        }

        # 锁定 UI, 让后台 worker 跑
        self._set_ui_locked(True)
        self.status_label.setText("开始安装...")
        self.status_label.setStyleSheet("color: #06C;")
        self.install_requested.emit(fields)

    def _set_ui_locked(self, locked: bool):
        """安装中锁住 UI, 防误操作"""
        self.tabs.setEnabled(not locked)
        self.install_dir.setEnabled(not locked)
        self.next_btn.setEnabled(not locked)
        self.cancel_btn.setText("取消" if not locked else "后台跑, 关窗不退出")
        # 关窗时弹确认
        if locked:
            self.setWindowTitle("摄像头智能巡检 v2.5.8 — 安装中 (请勿关闭)")

    def set_progress(self, percent: int, text: str):
        """后台 worker 回调: 更新进度条 + 状态"""
        self.progress.setValue(percent)
        self.progress.setFormat(f"{text} %p%")
        self.status_label.setText(text)

    def install_done(self, success: bool, message: str):
        """安装完成回调"""
        self._set_ui_locked(False)
        if success:
            QMessageBox.information(self, "✅ 安装完成", message)
            self.close()
        else:
            QMessageBox.critical(self, "❌ 安装失败", message)
            self.cancel_btn.setText("关闭")
            self.cancel_btn.clicked.disconnect()
            self.cancel_btn.clicked.connect(self.close)

    # ─────────────────────────────────────────────
    # 关窗拦截
    # ─────────────────────────────────────────────
    def closeEvent(self, ev):
        if self.next_btn.isEnabled():
            # 没在装, 直接关
            ev.accept()
            return
        # 在装, 确认
        ret = QMessageBox.question(
            self, "确认关闭?",
            "安装正在进行中, 确定要关闭吗?\n\n"
            "[Yes] 关闭 (已装的文件会保留, 可重跑安装器)\n"
            "[No]  继续安装",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if ret == QMessageBox.Yes:
            ev.accept()
        else:
            ev.ignore()


def _wrap(layout) -> QWidget:
    """QFormLayout 要 QWidget, 把 layout 包一下"""
    w = QWidget()
    w.setLayout(layout)
    return w


# ─────────────────────────────────────────────
# main: 启动入口
# ─────────────────────────────────────────────
def main():
    # 允许打包后从 _MEIPASS 找资源
    if hasattr(sys, "_MEIPASS"):
        os.chdir(sys._MEIPASS)

    app = QApplication(sys.argv)
    app.setStyle("Fusion")  # Win10 友好
    app.setFont(QFont("Microsoft YaHei", 9))

    win = InstallerWindow()
    # 关键: 接上 install_requested 信号到 InstallerCore
    # 王大人 2026-07-02 13:01 踩坑: 金柱之前只 emit 信号, 没 connect, 8 步安装根本不会跑
    def _start_install(fields):
        core = InstallerCore(
            fields,
            log_callback=lambda msg: win._log(msg) if hasattr(win, "_log") else None,
            progress_callback=win.set_progress,
            done_callback=lambda ok, msg: win.install_done(ok, msg),
        )
        # 王大人 2026-07-03 16:25 拍板: 跨线程 Qt signal (修 90% 闪退)
        # signal 自动 Qt.QueuedConnection, 子线程 emit → 主线程执行
        if core.log_signal is not None:
            core.log_signal.connect(win._log, Qt.QueuedConnection)
        if core.progress_signal is not None:
            core.progress_signal.connect(win.set_progress, Qt.QueuedConnection)
        if core.done_signal is not None:
            core.done_signal.connect(win.install_done, Qt.QueuedConnection)

        # 在后台线程跑, 避免卡住 UI
        import threading
        def _runner():
            try:
                ok, msg = core.run()
                # 跨线程 emit done_signal → 主线程 install_done
                if core.done_signal is not None:
                    core.done_signal.emit(ok, msg)
                else:
                    core.done_cb(ok, msg)
            except Exception as e:
                import traceback
                tb = traceback.format_exc()
                if core.log_signal is not None:
                    core.log_signal.emit(f"❌ 未捕获异常: {e}\n{tb}")
                if core.done_signal is not None:
                    core.done_signal.emit(False, f"异常: {e}")
                else:
                    core.done_cb(False, f"异常: {e}")
        t = threading.Thread(target=_runner, daemon=True)
        t.start()

    win.install_requested.connect(_start_install)

    win.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
