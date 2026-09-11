# -*- coding: utf-8 -*-
"""
摄像头智能巡检 — Windows EXE 安装器 (PyQt5 GUI)
======================================================
角色: 金柱 (全栈开发)
日期: 2026-07-01
依据: 银柱架构文档 docs/UI_INSTALLER_ARCHITECTURE.md

页签 + 安装目录 + 服务可选 + 进度条:
  Tab 1 业务配置: ① 地块/小区名称(下拉)  ② 子地块(下拉)  ③ 业务表 token  ④ 业务表 id
  Tab 2 基础表配置: app_token + units/points/rules
  Tab 3 应用配置: APP ID + App Secret

v2.6 变更 —— 安装人员不再填任何大模型参数:
  - 删除原「大模型配置」页签(厂商/接口地址/模型版本/API Key 四项)
  - 地块从自由文本改为从飞书「模型配置」表拉取的下拉框，并显示该地块
    是否已配置模型。改下拉是因为名称打错一个字，程序就永远匹配不到那一行，
    而且是静默回落本地、不报错 —— 自由文本是这套机制最大的隐患点。
  - 拉不到列表时不阻断安装，下拉保持可编辑（小区机房网络不通是常态）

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
    APP_VERSION,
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
    DEFAULT_TABLE_MODELS,
)
from feishu_lookup import FeishuLookupError, fetch_plots

#: 子地块下拉在"该地块只有一行、且子地块为空"时显示的占位。
#: 现场数据里每一行的子地块**都是填了的**（没拆子地块的地块会把地块名
#: 重复填一遍），所以这个占位实际很少出现；留着是为了兼容将来真的留空的行。
SUB_PLOT_NONE_LABEL = "（无子地块）"

# 引入安装器核心 (8 步安装逻辑)
# 实际类名是 Installer, 不是 InstallerCore (王大人 2026-07-02 13:39 踩坑, 我猜错了)
from installer_core import Installer as InstallerCore
from installer_core import check_install_drive, ensure_install_subdir, is_windows_drive_root

from PyQt5.QtCore import Qt, QRegExp, QTimer, pyqtSignal
from PyQt5.QtGui import QRegExpValidator, QFont, QIcon
from PyQt5.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QCompleter,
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
        self.setWindowTitle(f"摄像头智能巡检 v{APP_VERSION} — 安装向导")
        self.setMinimumSize(720, 580)
        self.setWindowIcon(QIcon(str(Path(__file__).parent / "assets" / "installer.ico")))

        # 中心 widget
        central = QWidget()
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(10)

        # ── 标题 ──
        title = QLabel(f"摄像头智能巡检 v{APP_VERSION} — 安装向导")
        title_font = QFont()
        title_font.setPointSize(13)
        title_font.setBold(True)
        title.setFont(title_font)
        outer.addWidget(title)

        subtitle = QLabel("选择本机所在小区即可，大模型参数由飞书「模型配置」表按地块自动下发。")
        subtitle.setStyleSheet("color: #666;")
        outer.addWidget(subtitle)

        # ── 3 页签 ──
        self.tabs = QTabWidget()
        self._build_tab1_business()
        self._build_tab2_base()  # 王大人 2026-07-02 15:25 拍板: 加基础表配置
        self._build_tab3_app()  # 原 _build_tab2_app 改名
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

        # 实时校验（site_name 是下拉，用 currentTextChanged）
        for w in (
            self.biz_token, self.biz_table_id,
            self.app_id, self.app_secret,
        ):
            w.textChanged.connect(self._refresh_next_btn)
        self.site_name.currentTextChanged.connect(self._on_site_changed)
        # 换子地块 = 换了模型配置表里的另一行，状态提示要跟着变
        self.sub_plot.currentTextChanged.connect(self._on_sub_plot_changed)

        # 默认填王大人的飞书应用 (王大人 2026-07-02 11:55 拍板: 默认填好, Secret 隐藏)
        self.app_id.setText(DEFAULT_APP_ID)
        self.app_secret.setText(DEFAULT_APP_SECRET)
        # 密码模式默认开启 (隐藏显示, 王大人拍板) — 复选框不勾选
        self.app_secret.setEchoMode(QLineEdit.Password)
        self.show_secret.setChecked(False)

        self._refresh_next_btn()
        # 窗口画完后再去拉地块列表：网络调用会阻塞 GUI 线程最多 8 秒，
        # 放在构造函数里会让窗口迟迟不显示，像卡死。
        QTimer.singleShot(200, self._load_plots)

    # ─────────────────────────────────────────────
    # Tab 1: 业务配置
    # ─────────────────────────────────────────────
    def _build_tab1_business(self):
        tab = QWidget()
        form = QFormLayout(tab)
        form.setSpacing(8)
        form.setLabelAlignment(Qt.AlignRight)

        # v2.6: 地块改为从飞书「模型配置」表拉取的下拉框。
        # WHY: 这是整套远端配置最大的隐患点 —— 名称打错一个字，程序就永远
        #      匹配不到那一行，而且是**静默回落本地、不报错**。
        #      保留 editable=True 是为了现场网络不通时还能手填。
        self.site_name = QComboBox()
        self.site_name.setEditable(True)
        self.site_name.setInsertPolicy(QComboBox.NoInsert)
        self.site_name.lineEdit().setPlaceholderText("输入关键字筛选，如「玉龙湾」")
        # 关键字筛选：QComboBox 自带的补全器只做**前缀**匹配，而条目文本
        # 带了 "✓ "/"◻ " 状态前缀，输「玉龙湾」根本匹配不到「✓ 玉龙湾九语林溪」。
        # 换成包含匹配 + 不区分大小写，输任意片段都能弹出候选。
        self._site_completer = QCompleter(self.site_name.model(), self.site_name)
        self._site_completer.setCaseSensitivity(Qt.CaseInsensitive)
        self._site_completer.setFilterMode(Qt.MatchContains)
        self._site_completer.setCompletionMode(QCompleter.PopupCompletion)
        self.site_name.setCompleter(self._site_completer)
        site_box = QHBoxLayout()
        site_box.addWidget(self.site_name, 1)
        self.reload_plots_btn = QPushButton("重新加载")
        self.reload_plots_btn.setMaximumWidth(90)
        self.reload_plots_btn.clicked.connect(self._load_plots)
        site_box.addWidget(self.reload_plots_btn)
        form.addRow("① 地块/小区名称:", _wrap(site_box))

        self.site_status = QLabel("正在加载地块列表…")
        self.site_status.setWordWrap(True)
        self.site_status.setStyleSheet("color: #888; font-size: 11px;")
        form.addRow("", self.site_status)

        # v2.7 子地块。137 个地块里只有逸天峰拆了子地块，所以默认项是"无"。
        # WHY 必须显式选：程序按 (标准地块, 子地块) **精确相等**匹配点位，
        #     空只配空。逸天峰的机器漏选就一个点位都拉不到 —— 不给个明确的
        #     下拉，现场根本不会想到还有这么个字段。
        self.sub_plot = QComboBox()
        self.sub_plot.setEditable(True)
        self.sub_plot.addItem(SUB_PLOT_NONE_LABEL)
        form.addRow("② 子地块:", self.sub_plot)

        self.sub_plot_status = QLabel("多数地块没有子地块，保持「无」即可")
        self.sub_plot_status.setWordWrap(True)
        self.sub_plot_status.setStyleSheet("color: #888; font-size: 11px;")
        form.addRow("", self.sub_plot_status)

        self.biz_token = QLineEdit()
        self.biz_token.setPlaceholderText("如: PhyBb8Pbla9rSUsgjfZcqvLqn9t (业务多维表 app_token)")
        form.addRow("③ 业务表 token:", self.biz_token)

        self.biz_table_id = QLineEdit()
        self.biz_table_id.setPlaceholderText("如: tblZG7z1DfMDkOIj (异常记录表 table_id)")
        form.addRow("④ 业务表 id:", self.biz_table_id)

        # v2.6：业务包下载 URL 输入框已移除 —— 正式包一律用离线全包形态，
        # 业务包内置在 EXE 里，装机全程不下载。installer_core 仍保留 URL
        # 兜底路径（走 DEFAULT_BIZ_PKG_URL），供将来的分离形态使用。

        hint = QLabel(
            "💡 基础表 (units/points/rules) 在王大人共享多维表 (一般不变):\n"
            "   app_token = https://feishu.cn/base/<token> 里 <token> 部分\n"
            "   table id = ?table=<id> 里 <id> 部分 (必须以 tbl 开头)\n\n"
            "💡 业务表 (records/orders) 在各小区自己表, 在 ① 业务配置 tab 填\n\n"
            "💡 业务包已内置在本 EXE 内, 装机全程不需要联网下载"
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
    # 大模型配置已移除（v2.6）
    # 厂商 / 接口地址 / 模型版本 / API KEY 现在全部由飞书「模型配置」表下发，
    # 按 ① 选的地块精确匹配。安装人员不再需要填任何模型参数。
    # config.yaml 里仍会写一套兜底 ai_provider 段（见 collect_fields），
    # 仅在表里没有本地块配置时作为基准。

    # ─────────────────────────────────────────────
    # 联动 + 校验
    # ─────────────────────────────────────────────
    # ─────────────────────────────────────────────
    # v2.6 地块列表（来自飞书「模型配置」表）
    # ─────────────────────────────────────────────
    def _current_sub_plot(self) -> str:
        """子地块取值：「无」映射成空串

        空串**不是**"没填" —— 它在程序里是有含义的：只匹配子地块同样为空
        的点位。所以这里必须把 UI 上的「无」显式翻译成空串，而不是留着标签文字。
        """
        v = self.sub_plot.currentText().strip()
        return "" if v in ("", SUB_PLOT_NONE_LABEL) else v

    def _current_plot_name(self) -> str:
        """下拉条目带 ✓/◻ 状态前缀，取值时必须剥掉，否则会把前缀写进 config.yaml"""
        name = self.site_name.currentText().strip()
        return name[2:].strip() if name[:2] in ("✓ ", "◻ ") else name

    def _load_plots(self):
        """从飞书拉地块清单并填进下拉框

        网络调用跑在 GUI 线程上，最长阻塞 8 秒。放后台线程能更顺滑，但
        安装器是一次性交互、且引入 QThread 会显著增加不可测的复杂度，
        所以这里选择"阻塞 + 明确的加载提示"。

        拉不到时**不阻断安装**：下拉保持可编辑，安装人员手填即可 ——
        小区机房网络不通是常态，不能让安装器直接不可用。
        """
        if not DEFAULT_TABLE_MODELS:
            self.site_status.setText("未配置模型配置表，地块请手工输入")
            self.site_status.setStyleSheet("color: #888; font-size: 11px;")
            return
        current = self._current_plot_name()   # 必须剥前缀，否则重新加载会选不回原地块
        self.site_status.setText("正在从飞书加载地块列表…")
        self.site_status.setStyleSheet("color: #06C; font-size: 11px;")
        self.reload_plots_btn.setEnabled(False)
        QApplication.processEvents()      # 先把"加载中"画出来
        try:
            plots = fetch_plots(
                self.app_id.text().strip(),
                self.app_secret.text(),
                self.base_token.text().strip() or DEFAULT_BASE_TOKEN,
                DEFAULT_TABLE_MODELS,
            )
        except FeishuLookupError as e:
            self._plots = {}
            self.site_status.setText(
                f"⚠️ 加载地块列表失败（{e}）。可直接手工输入地块名，"
                f"但**必须与飞书「模型配置」表中的名称完全一致**，否则该小区拿不到模型配置。"
            )
            self.site_status.setStyleSheet("color: #A60; font-size: 11px;")
            return
        finally:
            self.reload_plots_btn.setEnabled(True)

        # v2.7: 模型配置表的粒度是 (标准地块, 子地块)，一个地块可能多行。
        # 地块下拉去重，子地块下拉在选中地块后再按这个分组填。
        self._plots: dict[str, list] = {}
        for p in plots:
            self._plots.setdefault(p.name, []).append(p)
        self.site_name.blockSignals(True)
        self.site_name.clear()
        self.site_name.addItem("")
        for name, group in self._plots.items():
            # 地块级别的"就绪"= 它下面至少有一行是就绪的
            self.site_name.addItem(("✓ " if any(g.ready for g in group) else "◻ ") + name)
        self.site_name.blockSignals(False)
        # clear()/addItem() 之后重挂一次，避免 Qt 把补全器重置回默认前缀匹配
        self._site_completer.setModel(self.site_name.model())
        self.site_name.setCompleter(self._site_completer)
        ready = sum(1 for g in self._plots.values() if any(x.ready for x in g))
        if current:
            self._select_plot(current)
        else:
            self.site_status.setText(
                f"已加载 {len(self._plots)} 个地块 / {len(plots)} 个地块-子地块组合"
                f"（✓ 表示模型配置已就绪，共 {ready} 个地块）。请选择本机所在小区。"
            )
            self.site_status.setStyleSheet("color: #888; font-size: 11px;")
        self._refresh_sub_plots()
        self._refresh_next_btn()

    def _refresh_sub_plots(self):
        """按当前选中的地块重填子地块下拉

        ⭐ 必须**级联**而不是列出全部子地块：模型配置表 171 行里有 170 个
        不同的子地块值，平铺出来根本没法选，还容易选到别的地块的。
        级联之后，每个地块下面通常只有 1-2 个选项。

        选错子地块的后果是**一个点位都拉不到**（程序按二元组精确相等匹配），
        所以只有一个选项时直接替用户选上，别让人有机会漏。
        """
        name = self._current_plot_name()
        group = getattr(self, "_plots", {}).get(name) or []
        current = self._current_sub_plot()

        self.sub_plot.blockSignals(True)
        self.sub_plot.clear()
        for g in group:
            self.sub_plot.addItem(g.sub_plot or SUB_PLOT_NONE_LABEL)
        if not group:
            self.sub_plot.addItem(SUB_PLOT_NONE_LABEL)
        self.sub_plot.blockSignals(False)

        if current:
            idx = self.sub_plot.findText(current)
            if idx >= 0:
                self.sub_plot.setCurrentIndex(idx)

        if len(group) == 1:
            self.sub_plot.setCurrentIndex(0)
            self.sub_plot_status.setText(
                f"该地块只有一个子地块「{group[0].sub_plot or SUB_PLOT_NONE_LABEL}」，已自动选中"
            )
            self.sub_plot_status.setStyleSheet("color: #888; font-size: 11px;")
        elif len(group) > 1:
            self.sub_plot_status.setText(
                f"⚠️ 该地块有 {len(group)} 个子地块，**必须选对本机所属的那一个** —— "
                f"选错会一个点位都拉不到（程序按 地块+子地块 精确匹配）。"
            )
            self.sub_plot_status.setStyleSheet("color: #C30; font-size: 11px;")
        else:
            self.sub_plot_status.setText(
                "该地块在「模型配置」表里没有任何行，需先在飞书补建"
            )
            self.sub_plot_status.setStyleSheet("color: #C30; font-size: 11px;")

    def _select_plot(self, name: str):
        """按名称选中下拉项（条目带 ✓/◻ 前缀，需按后缀匹配）"""
        for i in range(self.site_name.count()):
            if self.site_name.itemText(i)[2:] == name:
                self.site_name.setCurrentIndex(i)
                return
        self.site_name.setEditText(name)

    def _on_site_changed(self, _text: str):
        """选中地块后提示其模型配置状态

        不阻断安装：现场可能先装机后配表，或网络不通拉不到列表。
        但必须让"装完起不来"这件事在安装时就可见，而不是事后现场排查。
        """
        name = self._current_plot_name()
        plots = getattr(self, "_plots", {})
        # v2.7: 地块一变，子地块下拉必须跟着重填 —— 上一个地块的子地块
        # 留在框里，装出来就是一台拉不到任何点位的机器。
        self._refresh_sub_plots()
        if name and plots:
            group = plots.get(name)
            if group is None:
                # 还在打字时不要急着报错：只要有地块名包含这段文本，就说明
                # 用户正在筛选，提示还有几个候选即可。全都不匹配才是真错。
                hits = [n for n in plots if name in n]
                if hits:
                    self.site_status.setText(
                        f"输入中…{len(hits)} 个匹配"
                        + ("：" + "、".join(hits[:3]) + ("…" if len(hits) > 3 else "")
                           if len(hits) <= 8 else "")
                    )
                    self.site_status.setStyleSheet("color: #888; font-size: 11px;")
                else:
                    self.site_status.setText(
                        f"⚠️ 「{name}」不在「模型配置」表的地块清单中，该小区将拿不到模型配置。"
                    )
                    self.site_status.setStyleSheet("color: #C30; font-size: 11px;")
            else:
                # 选中子地块对应的那一行；还没选就先看该地块的第一行
                sub = self._current_sub_plot()
                p = next((g for g in group if g.sub_plot == sub), group[0])
                if p.ready:
                    self.site_status.setText(f"✓ {p.describe()}")
                    self.site_status.setStyleSheet("color: #080; font-size: 11px;")
                else:
                    self.site_status.setText(f"⚠️ {p.describe()}")
                    self.site_status.setStyleSheet("color: #C30; font-size: 11px;")
        self._refresh_next_btn()

    def _on_sub_plot_changed(self, _text: str):
        """换子地块 = 指向模型配置表的另一行，就绪状态要重算"""
        name = self._current_plot_name()
        group = getattr(self, "_plots", {}).get(name) or []
        if not group:
            return
        sub = self._current_sub_plot()
        p = next((g for g in group if g.sub_plot == sub), None)
        if p is None:
            return
        self.site_status.setText(("✓ " if p.ready else "⚠️ ") + p.describe())
        self.site_status.setStyleSheet(
            ("color: #080; " if p.ready else "color: #C30; ") + "font-size: 11px;"
        )
        self._refresh_next_btn()

    def _on_toggle_secret(self, state: int):
        """显示/隐藏 App Secret"""
        if state == Qt.Checked:
            self.app_secret.setEchoMode(QLineEdit.Normal)
        else:
            self.app_secret.setEchoMode(QLineEdit.Password)

    def _on_browse_dir(self):
        """弹目录选择"""
        d = QFileDialog.getExistingDirectory(
            self, "选安装目录", self.install_dir.text() or "D:\\"
        )
        if d:
            # 统一用 Windows 风格反斜杠
            d = d.replace("/", "\\")
            # ⭐ 补上 ai_inspection 这一级：对话框返回的是**已存在**的目录，
            # 选 E 盘拿到的就是 "E:\\"，直接用会把业务包/python/ffmpeg/logs
            # 全摊在盘根上，卸载脚本的盘根保护还会拒绝执行 —— 装完卸不掉。
            self.install_dir.setText(ensure_install_subdir(d))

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
        """10 字段校验: 返回 (ok, errors)"""
        errors = []

        # ① 地块/小区名称（下拉，可手填以兼容离线安装）
        v = self._current_plot_name()
        if not v:
            errors.append("① 地块/小区名称 不能为空")
        elif len(v) > 50:
            errors.append("① 地块/小区名称 不能超过 50 字符")

        # ② 子地块（可为空 —— 多数地块没拆子地块）
        v = self._current_sub_plot()
        if len(v) > 50:
            errors.append("② 子地块 不能超过 50 字符")

        # ② 业务表 token
        v = self.biz_token.text().strip()
        if not v:
            errors.append("③ 业务表 token 不能为空")
        elif len(v) < 16:
            errors.append("③ 业务表 token 长度 ≥ 16")

        # ③ 业务表 id (必须 tbl 开头)
        v = self.biz_table_id.text().strip()
        if not v:
            errors.append("④ 业务表 id 不能为空")
        elif not v.startswith("tbl"):
            errors.append("④ 业务表 id 必须以 tbl 开头")
        elif len(v) < 16:
            errors.append("④ 业务表 id 长度 ≥ 16")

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

        # v2.6: 大模型 4 个字段已移除 —— 由飞书「模型配置」表按地块下发。
        # 地块是否已配置不作为阻断条件（现场可能网络不通、或先装机后配表），
        # 只在 ① 下方给出醒目提示，见 _on_site_changed()。

        return (len(errors) == 0, errors)

    # ─────────────────────────────────────────────
    # D 盘空间预检 (王大人 2026-07-01 拍板)
    # ─────────────────────────────────────────────
    def check_install_drive(self) -> bool:
        """安装盘不存在时拦下来，提示用户改目录（不自动改）

        现场有部分机器没有 D 盘，而默认值是 D:\\ai_inspection\\。
        这里只报告问题并列出可用盘符，装到哪个盘由运维决定 ——
        C 盘可能是小容量 SSD、可能有配额或组策略限制，代码不替人做主。
        """
        install_dir = self.install_dir.text().strip() or "D:\\ai_inspection\\"
        ok, drive, avail = check_install_drive(install_dir)
        if ok:
            return True
        QMessageBox.critical(
            self,
            "安装盘不存在",
            f"安装目录指向 {drive} 盘，但这台电脑上没有这个盘。\n\n"
            f"当前可用盘符：{'  '.join(avail) if avail else '未检测到'}\n\n"
            f"请点「浏览…」重新选择安装目录后再继续。",
        )
        self.install_dir.setFocus()
        self.install_dir.selectAll()
        return False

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

        # ⭐ 盘符存在性检查 —— 必须排在空间预检**之前**：
        # 盘不存在时 shutil.disk_usage 会抛异常，而空间预检对异常是
        # "警告但放行"，于是会一路装到解压那步才失败，现场看不出根因。
        if not self.check_install_drive():
            return

        # 磁盘空间预检 (王大人 2026-07-01 拍板, 早于 8 步安装)
        if not self.check_disk_space():
            return  # 弹过警告了, 直接拦

        install_dir = self.install_dir.text().strip()
        if not install_dir:
            install_dir = "D:\\ai_inspection\\"
        # 手输一个光秃秃的盘符也补上子目录。只拦盘根这一种 —— 用户特意写
        # E:\\myapps\\video 是他自己的选择，不该被改写。
        if is_windows_drive_root(install_dir):
            install_dir = ensure_install_subdir(install_dir)
        if not install_dir.endswith("\\"):
            install_dir += "\\"

        # v2.6: 模型参数不再由用户填。这里写入的是 config.yaml 的**兜底基准**，
        # 只在飞书「模型配置」表里没有本地块可用配置时才生效。
        # api_key 留空 → step_5 不写模型 KEY 到 .env。
        provider = DEFAULT_PROVIDER
        _fallback_url, _fallback_model = PROVIDER_DEFAULTS[provider]
        fields = {
            "site_name":      self._current_plot_name(),
            "sub_plot":       self._current_sub_plot(),
            "biz_app_token":  self.biz_token.text().strip(),
            "biz_table_id":   self.biz_table_id.text().strip(),
            # v2.6: UI 不再收 URL；留空 → installer_core 走 DEFAULT_BIZ_PKG_URL 兜底
            "biz_pkg_url":    "",
            # 王大人 2026-07-02 15:25 拍板: 加基础表 4 字段
            "base_token":     self.base_token.text().strip() or DEFAULT_BASE_TOKEN,
            "table_units":    self.table_units.text().strip() or DEFAULT_TABLE_UNITS,
            "table_points":   self.table_points.text().strip() or DEFAULT_TABLE_POINTS,
            "table_rules":    self.table_rules.text().strip() or DEFAULT_TABLE_RULES,
            "app_id":         self.app_id.text().strip(),
            "app_secret":     self.app_secret.text(),
            "provider_name":  provider,                      # 中文 (智谱/通义/...)
            "provider_type":  PROVIDER_TYPE_MAP[provider],   # 英文 (zhipu/qwen/...)
            "base_url":       _fallback_url,
            "model":          _fallback_model,
            "api_key":        "",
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
            self.setWindowTitle(f"摄像头智能巡检 v{APP_VERSION} — 安装中 (请勿关闭)")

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
