# -*- coding: utf-8 -*-
"""
摄像头智能巡检 — 后台 8 步安装器
========================================
角色: 金柱 (全栈开发)
日期: 2026-07-01

8 步顺序执行, 每步 log + progress:
  1. 解压业务包 (ai_inspection_20260701_final_full.tar.gz) → install_dir
  2. 解压 Python 3.12 embeddable → install_dir/python
  3. (可选) 解压 ffmpeg → install_dir/ffmpeg  (从 tar.gz 自带)
  4. 写入 config.yaml (9 字段严格对齐 v2.5.8 schema)
  5. 写入 .env (Fernet 加密 App Secret + API Key)
  6. pip install -r requirements.txt
  7. 创建桌面快捷方式 "摄像头智能巡检.lnk"
  8. (可选) NSSM 注册 Windows 服务 "AiInspection"

错误处理:
  - 任何一步失败 → 抛 InstallerError, UI 弹 QMessageBox.critical
  - 日志写 install_dir/logs/installer.log
"""

import os
import re
import sys
import shutil
import tarfile
import zipfile
import platform
import subprocess
from pathlib import Path

# PyQt5 信号 (王大人 2026-07-03 16:25 拍板: 跨线程安全, 修 90% 闪退)
try:
    from PyQt5.QtCore import QObject, pyqtSignal
    _HAS_PYQT = True
except ImportError:
    _HAS_PYQT = False
    class QObject:
        def __init__(self, *a, **k): pass
    def pyqtSignal(*a, **k):
        return None
from datetime import datetime

import yaml
from cryptography.fernet import Fernet


try:
    from installer_constants import DEFAULT_TABLE_MODELS as _DEFAULT_TABLE_MODELS
    from installer_constants import DEFAULT_TABLE_RELEASES as _DEFAULT_TABLE_RELEASES
    from installer_constants import DEFAULT_TABLE_ROSTER as _DEFAULT_TABLE_ROSTER
    from installer_constants import DEFAULT_BIZ_APP_TOKEN as _DEFAULT_BIZ_APP_TOKEN
    from installer_constants import DEFAULT_BIZ_TABLE_RECORDS as _DEFAULT_BIZ_TABLE_RECORDS
    from installer_constants import DEFAULT_TABLE_UNITS as _DEFAULT_TABLE_UNITS
    from installer_constants import DEFAULT_TABLE_POINTS as _DEFAULT_TABLE_POINTS
    from installer_constants import DEFAULT_TABLE_RULES as _DEFAULT_TABLE_RULES
    from installer_constants import BIZ_PKG_NAMES
    from installer_constants import APP_VERSION as _APP_VERSION
except ImportError:      # 极端情况下常量模块不可用时不阻断安装，特性自动关闭
    _DEFAULT_TABLE_MODELS = ""
    _DEFAULT_TABLE_RELEASES = ""
    _DEFAULT_TABLE_ROSTER = "tbljps5EtNkAqTnc"
    _DEFAULT_BIZ_APP_TOKEN = ""
    _DEFAULT_BIZ_TABLE_RECORDS = ""
    _DEFAULT_TABLE_UNITS = "tblzcmn03kwGznpY"
    _DEFAULT_TABLE_POINTS = "tblwHKS6ZNVRgtpo"
    _DEFAULT_TABLE_RULES = "tblu5NVTkmgm8mE7"
    # 常量模块不可用时的兜底：直接读仓库/安装包根的 VERSION，
    # 而不是再手抄一份版本字面量 —— 手抄的那份从 2.7.0 起就没人同步过，
    # 而它会经 INSTALLER_VERSION 显示给装机的人看。
    def _read_version_fallback() -> str:
        _here = os.path.dirname(os.path.abspath(__file__))
        for _p in (os.path.join(os.path.dirname(_here), "VERSION"),
                   os.path.join(_here, "VERSION"),
                   os.path.join(getattr(sys, "_MEIPASS", _here), "VERSION")):
            try:
                with open(_p, encoding="utf-8") as _fh:
                    _v = _fh.read().strip()
                if _v:
                    return _v
            except OSError:
                continue
        return "0.0.0"          # 连 VERSION 都读不到：显式的"不知道"，不是假装知道

    _APP_VERSION = _read_version_fallback()
    BIZ_PKG_NAMES = ("ai_inspection_business.tar.gz",
                     "ai_inspection_20260701_final_full.tar.gz")

# ── 银柱架构文档定的硬编码值 ─────────────────
# 飞书基础表 (王大人共享, 不变)
FEISHU_BASE_APP_TOKEN = "U7BCbPxHeaA9ZLsnXU9cPVSanag"
# ⚠️ 这里的表 ID 必须与 installer_constants 一致 —— 它们本来是两份独立硬编码，
# v2.7 换点位表时这份没跟着改，装出来的机器就会指向已废弃的旧表。
FEISHU_BASE_TABLES = {
    "units":  _DEFAULT_TABLE_UNITS,
    "points": _DEFAULT_TABLE_POINTS,
    "rules":  _DEFAULT_TABLE_RULES,
    "orders": "tblTZ3tyC1FO9Ly8",
    # v2.6 模型配置表：一个地块一行，程序按 site_name 精确匹配后取厂商/
    # 接口地址/模型版本/API KEY。留空 = 关闭远端配置，回落 config.yaml。
    # 从 installer_constants 取，避免与安装器 UI 用的表 ID 漂移。
    "models": _DEFAULT_TABLE_MODELS,
    # v2.7 版本发布表。留空 = 自动升级关闭。
    "releases": _DEFAULT_TABLE_RELEASES,
    # v2.9 花名册：报警事件化取责任人。程序里也有同值兜底（老 config.yaml 没有这一项）
    "roster": _DEFAULT_TABLE_ROSTER,
}

INSTALLER_VERSION = _APP_VERSION


def build_tables_dict(table_units: str, table_points: str, table_rules: str,
                      biz_table: str) -> dict:
    """装机要写进 config.yaml 的 feishu.tables —— **唯一出处**

    v2.8.4 抽出来的。在此之前同一份表清单在 step_4_write_config 里内联一份、
    _write_config_fresh 里一份、_patch_config_template 里又补一部分，
    三份各写各的 —— 结果 v2.7 新增的 releases 只进了其中一份，
    而那一份恰好是**死代码**（建完就没人用），另两条真在跑的都漏了。
    后果是所有装出来的机器 releases 为空，自动升级和版本上报从没启用过。

    加新表时只改这里。
    """
    return {
        "units":    table_units,
        "points":   table_points,
        "rules":    table_rules,
        # 业务表：UI 不再收，运行时由「模型配置」表按地块下发；
        # 这里写兜底值，保证远端没填时机器仍然可用。
        "records":  biz_table or _DEFAULT_BIZ_TABLE_RECORDS,
        "orders":   FEISHU_BASE_TABLES["orders"],
        "models":   FEISHU_BASE_TABLES["models"],
        "releases": FEISHU_BASE_TABLES["releases"],
        "roster":   FEISHU_BASE_TABLES["roster"],
    }

# 业务包路径 (开发模式: 相对 installer/ 上两级找; 打包模式: 在 _MEIPASS/ai_inspection)
def parse_windows_drive(install_dir: str) -> str:
    """从安装路径里取出 Windows 盘符（如 "D:"）；不是盘符路径则返回 ""

    用 PureWindowsPath 而不是 Path：Path 在 macOS/Linux 上是 PosixPath，
    解析不出 "D:\\..." 的盘符，会让这个检查在非 Windows 上静默失效
    （也就没法在开发机上测到 Windows 那条分支）。
    """
    from pathlib import PureWindowsPath
    drive = PureWindowsPath(install_dir).drive
    # UNC 路径（\\server\share）也会有 drive，但没有盘符含义，排除掉
    if len(drive) == 2 and drive[1] == ":" and drive[0].isalpha():
        return drive.upper()
    return ""


INSTALL_LEAF = "ai_inspection"


def ensure_install_subdir(path: str, leaf: str = INSTALL_LEAF) -> str:
    """确保安装目录带上 ai_inspection 这一级子目录

    浏览对话框返回的是一个**已存在**的目录 —— 选 E 盘拿到的就是 "E:\\"。
    直接拿它当安装目录, 业务包 / python / ffmpeg / logs 会全摊在盘根上,
    而且 uninstall.cmd 的盘根保护会拒绝执行, 等于装完卸不掉。

    已经以 leaf 结尾的不重复追加 —— 否则用户浏览到现有的 E:\\ai_inspection
    就会变成 E:\\ai_inspection\\ai_inspection。Windows 路径大小写不敏感,
    比较时统一转小写。
    """
    from pathlib import PureWindowsPath
    if not path or not path.strip():
        return path
    p = PureWindowsPath(path.strip())
    # "E:" 不是 "E:\\" —— 前者是"E 盘的当前目录", 拼出来的 E:ai_inspection
    # 是个盘相对路径, 装到哪要看进程 cwd。补上根分隔符再拼。
    if p.drive and not p.root:
        p = PureWindowsPath(p.drive + "\\") / p.relative_to(p.drive)
    if p.name.lower() != leaf.lower():
        p = p / leaf
    return str(p) + "\\"


def is_windows_drive_root(path: str) -> bool:
    """是不是光秃秃一个盘符 (E:\\ / E:) —— 这种绝不能直接当安装目录"""
    from pathlib import PureWindowsPath
    p = PureWindowsPath(path.strip()) if path else PureWindowsPath("")
    return bool(p.drive) and p.name == ""


def list_available_drives() -> list[str]:
    """列出这台机器上实际存在的盘符（如 ["C:", "D:"]）；非 Windows 返回 []"""
    if os.name != "nt":
        return []
    return [f"{ch}:" for ch in "CDEFGHIJKLMNOPQRSTUVWXYZAB"
            if Path(f"{ch}:\\").exists()]


def check_install_drive(install_dir: str) -> tuple[bool, str, list[str]]:
    """检查安装目录所在盘符是否存在

    :return: (是否可用, 盘符, 当前可用盘符列表)

    WHY: 部分现场机器没有 D 盘，而安装器默认值是 D:\ai_inspection\。
    直接往下走会在 8 步流程里以各种难懂的方式失败（解压失败 / 写配置失败），
    现场很难看出根因是"盘不存在"。这里在点「下一步」时就拦下来。

    刻意**不自动改到 C 盘** —— 装在哪个盘是运维的决定：C 盘可能是小容量
    SSD、可能有磁盘配额、可能被组策略限制。代码只负责把问题和可选项讲清楚。
    """
    drive = parse_windows_drive(install_dir)
    if not drive or os.name != "nt":
        return True, drive, []      # 非盘符路径 / 非 Windows：交给磁盘空间预检
    return Path(drive + "\\").exists(), drive, list_available_drives()


def _find_business_package():
    """找业务包 tar.gz

    查找顺序 = 目录 × 文件名。目录优先级：
      1. _MEIPASS（EXE 内置 —— 离线全包形态，build.py --offline 打进来的）
      2. EXE / 脚本旁边（现场手动拷贝）
      3. 开发模式的 releases/ 目录

    ⭐ 内置命中这一级，意味着离线安装**完全不会尝试 URL 下载**。
       这很重要：URL 超时是 300 秒，断网现场会让安装看起来像卡死。
    """
    meipass = Path(getattr(sys, "_MEIPASS", "."))
    here = Path(__file__).resolve().parent          # installer/
    dirs = [
        meipass / "ai_inspection",
        meipass,
        Path.cwd(),
        here.parent.parent / "releases" / "ai_inspection",
        here.parent,
    ]
    for d in dirs:
        for name in BIZ_PKG_NAMES:
            p = d / name
            if p.exists():
                return p
    return None


def _find_python_embed():
    """找 Python 3.10.2 embeddable zip (王大人 2026-07-03 12:30 拍板: 100 个小区不依赖系统 Python)
    
    优先级 (王大人 7/3 12:30 拍板):
    1. EXE 内置 _MEIPASS/python/ (金柱 build.py --add-data 打的)
    2. EXE 旁边 (老 EXE 兼容)
    3. installer/deploy/ (开发模式)
    """
    import sys
    meipass = Path(getattr(sys, "_MEIPASS", "."))
    here = Path(__file__).resolve().parent
    here_parent = here.parent
    candidates = [
        # EXE 内置 (build.py 把 deploy/python-3.10.2-embed-with-pip-amd64.zip 打到 _MEIPASS/python/)
        meipass / "python" / "python-3.10.2-embed-with-pip-amd64.zip",  # ⭐ 优先: 自带 pip
        # 兜底: 不带 pip 的版本 (老 EXE 兼容)
        meipass / "python" / "python-3.10.2-embed-amd64.zip",
        # EXE 旁边
        meipass / "python-3.10.2-embed-with-pip-amd64.zip",
        meipass / "python-3.10.2-embed-amd64.zip",
        Path.cwd() / "python-3.10.2-embed-with-pip-amd64.zip",
        # 开发模式: installer/deploy/ (here = installer/)
        here / "deploy" / "python-3.10.2-embed-with-pip-amd64.zip",  # ✅ 正确路径
        here / "deploy" / "python-3.10.2-embed-amd64.zip",
        # 兜底: 兼容 3.12 老 EXE
        meipass / "python" / "python-3.12-embed-amd64.zip",
    ]
    for p in candidates:
        if p.exists():
            return p
    return None


def _get_biz_pkg_url() -> str:
    """
    获取业务包下载 URL (王大人 2026-07-02 20:53 拍板)
    隐藏: 不在 UI 显示 URL
    可改: 优先级 环境变量 > 配置文件 > 默认
    1. 环境变量 BIZ_PKG_URL (最高优先级, 王大人改系统环境变量即可)
    2. EXE 旁边的 installer_config.json (王大人改一个文件即可, 不用重打 EXE)
    3. installer_constants.py 的 DEFAULT_BIZ_PKG_URL (默认, 改完重打 EXE)
    """
    import os
    import json

    # 1. 环境变量 (最高优先级)
    env_url = os.environ.get("BIZ_PKG_URL", "").strip()
    if env_url:
        return env_url

    # 2. EXE 旁边的 installer_config.json
    candidates = [
        # EXE 模式: _MEIPASS 上一级 (EXE 所在目录)
        Path(getattr(sys, "_MEIPASS", ".")).parent / "installer_config.json",
        # 开发模式: installer/ 上一级
        Path(__file__).resolve().parent.parent / "installer_config.json",
        # 当前工作目录
        Path.cwd() / "installer_config.json",
    ]
    for cfg in candidates:
        if cfg.exists():
            try:
                with open(cfg, "r", encoding="utf-8") as f:
                    data = json.load(f)
                url = data.get("biz_pkg_url", "").strip()
                if url:
                    return url
            except Exception:
                pass

    # 3. 默认值 (installer_constants.py)
    from installer_constants import DEFAULT_BIZ_PKG_URL
    return DEFAULT_BIZ_PKG_URL


# ── 异常类 ───────────────────────────────────
class _SkipBackup(Exception):
    """内部信号：无本地模型 KEY 时跳过 api_key.enc 备份（不是错误）"""


class InstallerError(Exception):
    """安装过程中任何一步失败的统一异常"""
    def __init__(self, step: str, message: str, log_path: str = None):
        self.step = step
        self.message = message
        self.log_path = log_path
        super().__init__(f"[{step}] {message}")


# ── 全局异常处理 (王大人 2026-07-03 15:50 拍板: 防止 --windowed 闪退) ───
def _crash_log_candidates() -> list:
    """未捕获异常的落盘位置, 按优先级排列

    D 盘排第一是因为现场排障的习惯就是去 D:/ai_inspection/logs/ 翻 installer.log。
    但 v2.6.1 起安装目录可以不在 D 盘 —— 部分机器根本没有 D 盘, 这时 mkdir 直接抛
    异常、traceback 被外层 try 吞掉, 崩溃现场就彻底没了。而没有 D 盘的机器恰恰是
    最容易装出问题、最需要这份日志的那批。所以必须有回落。
    """
    cands = [Path("D:/ai_inspection/logs")]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        cands.append(Path(local) / "ai_inspection" / "logs")
    import tempfile
    cands.append(Path(tempfile.gettempdir()) / "ai_inspection_logs")
    return cands


def _global_excepthook(exc_type, exc_value, exc_tb):
    """PyInstaller --windowed 模式下未捕获异常 → 写 log, 不闪退"""
    import traceback
    import datetime
    tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    written_to = None
    for log_dir in _crash_log_candidates():
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            log_path = log_dir / "installer.log"
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"\n[UNCAUGHT @ {datetime.datetime.now()}]\n")
                f.write(tb_text)
                f.write("\n")
        except Exception:
            continue  # 盘不存在 / 无写权限 → 试下一个
        written_to = log_path
        break
    # 写 stderr (调试时能看到); 带上落盘位置, 免得现场对着空的 D 盘找日志
    sys.stderr.write(f"[UNCAUGHT] 崩溃日志: {written_to or '未能落盘'}\n{tb_text}\n")
    sys.stderr.flush()


sys.excepthook = _global_excepthook


# ── 主类 ─────────────────────────────────────
class Installer(QObject):
    """后台 8 步安装器, 配合 QThread 用 (王大人 7/3 16:25: 跨线程 Qt signal)"""

    # 王大人 2026-07-03 16:25 拍板: 跨线程安全, 修 90% 闪退
    log_signal = pyqtSignal(str) if _HAS_PYQT else None
    progress_signal = pyqtSignal(int, str) if _HAS_PYQT else None
    done_signal = pyqtSignal(bool, str) if _HAS_PYQT else None

    def __init__(self, fields: dict, log_callback=None, progress_callback=None, done_callback=None):
        """
        fields: installer_ui._on_next() 收集的 9 字段 dict
        log_callback: fn(str) → 把日志推到 UI 状态栏
        progress_callback: fn(percent: int, text: str) → 更新进度条
        """
        self.fields = fields
        super().__init__()  # QObject 初始化
        self.log_cb = log_cb = log_callback or (lambda msg: print(f"[installer] {msg}"))
        self.progress_cb = progress_cb = progress_callback or (lambda p, t: None)
        self.done_cb = done_callback or (lambda ok, msg: None)

        self.install_dir = Path(fields["install_dir"])
        self.logs_dir = self.install_dir / "logs"
        self.log_path = self.logs_dir / "installer.log"
        self.fernet_key: bytes = None
        self._stopped = False

    # ── 主流程 ──
    def run(self):
        """8 步顺序执行"""
        try:
            self._log(f"=== 开始安装 v{INSTALLER_VERSION} ===")
            self._log(f"安装目录: {self.install_dir}")
            self._log(f"地块/小区: {self.fields.get('site_name')}"
                      f" / {self.fields.get('sub_plot') or '无子地块'}")
            self._log(f"大模型厂商: {self.fields.get('provider_name')}")

            # 准备目录
            self.install_dir.mkdir(parents=True, exist_ok=True)
            self.logs_dir.mkdir(parents=True, exist_ok=True)

            # 8 步
            self.step_1_extract_business()
            self.step_2_extract_python()
            self.step_3_extract_ffmpeg()
            self.step_4_write_config()
            self.step_5_write_env()
            self.step_6_pip_install()
            self.step_7_create_shortcut()
            self.step_8_register_service()

            self._log("=== ✅ 安装完成 ===")
            self._emit_progress(100, "✅ 安装完成")
            return True, f"安装成功!\n\n目录: {self.install_dir}\n日志: {self.log_path}"

        except InstallerError as e:
            self._log(f"❌ {e}", error=True)
            return False, f"❌ 安装失败:\n\n{e}\n\n详细日志: {self.log_path}"
        except Exception as e:
            import traceback
            tb = traceback.format_exc()
            self._log(f"❌ 未捕获异常: {e}\n{tb}", error=True)
            return False, f"❌ 未知错误:\n\n{e}\n\n日志: {self.log_path}"

    # ── 工具方法 ──
    def _log(self, msg: str, error: bool = False):
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] {msg}"
        try:
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
        # 王大人 2026-07-03 16:25 拍板: 跨线程 Qt signal 优先, 修 90% 闪退
        if _HAS_PYQT and self.log_signal is not None:
            try:
                self.log_signal.emit(msg)
                return
            except Exception:
                pass
        prefix = "❌" if error else "ℹ️"
        self.log_cb(f"{prefix} {msg}")

    def _emit_progress(self, p: int, t: str):
        """王大人 2026-07-03 16:25 拍板: 跨线程 Qt signal"""
        if _HAS_PYQT and self.progress_signal is not None:
            try:
                self.progress_signal.emit(p, t)
                return
            except Exception:
                pass
        # 兜底: 走 progress_cb (开发模式 / 测试, 没 PyQt5)
        self.__dict__["progress_cb"](p, t)

    def _check_stop(self):
        if self._stopped:
            raise InstallerError("用户取消", "用户中途取消了安装")

    def _download_business_package(self, urls: list):
        """
        从 URL 下载业务包 (王大人 7/2 20:35 拍板)
        隐藏: 不显示在 UI, 不让用户改
        静默: 不弹 URL 窗口
        顺序: 按 urls 顺序试, 失败 fallback 下一个
        """
        import urllib.request
        import tempfile
        import sys

        for url in urls:
            try:
                self._log(f"  ⬇️  下载业务包: {url[:60]}...")
                # 写临时文件
                tmp_dir = Path(getattr(sys, "_MEIPASS", tempfile.gettempdir()))
                tmp_pkg = tmp_dir / Path(url).name

                # 下载
                with urllib.request.urlopen(url, timeout=300) as resp:
                    total = int(resp.headers.get("Content-Length", 0))
                    downloaded = 0
                    chunk_size = 1024 * 1024  # 1MB
                    with open(tmp_pkg, "wb") as f:
                        while True:
                            chunk = resp.read(chunk_size)
                            if not chunk:
                                break
                            f.write(chunk)
                            downloaded += len(chunk)
                            if total > 0:
                                pct = downloaded * 100 // total
                                # 进度: 10-25% (Step 1 内部子进度)
                                sub = 10 + (downloaded * 15 // total)
                                self._emit_progress(sub, f"[1/8] 下载业务包 {pct}%...")
                size_mb = tmp_pkg.stat().st_size // 1024 // 1024
                self._log(f"  ✅ 下载完成 ({size_mb} MB)")
                return tmp_pkg
            except Exception as e:
                self._log(f"  ⚠️ URL 失败: {type(e).__name__}: {e}")
                continue
        raise InstallerError(
            "Step 1",
            f"所有 URL 都下载失败!\n"
            f"   试过: {len(urls)} 个 URL\n"
            f"   改 URL: 编辑 installer/installer_constants.py 的 DEFAULT_BIZ_PKG_URL\n"
            f"   或手动复制业务包到: D:\\ai_inspection_20260701_final_full.tar.gz"
        )

    # ─────────────────────────────────────────
    # Step 1: 解压业务包
    # ─────────────────────────────────────────
    def step_1_extract_business(self):
        self._emit_progress(10, "[1/8] 解压业务包...")
        self._log("Step 1: 解压业务包...")

        # 优先级 (王大人 2026-07-02 20:53 拍板):
        # 1. EXE 旁边的 tar.gz (王大人手动复制, 离线首选)
        # 2. URL 下载 (隐藏可改: 环境变量 BIZ_PKG_URL > 配置文件 installer_config.json > 默认值)
        # 3. 源码模式 fallback (开发用)
        pkg = _find_business_package()
        if not pkg:
            # 走 URL 下载 (王大人 2026-07-02 20:56 拍板: URL 从 UI 来, 隐藏)
            url = (self.fields.get("biz_pkg_url") or "").strip()
            if not url:
                # 没填, 走默认值
                from installer_constants import DEFAULT_BIZ_PKG_URL
                url = DEFAULT_BIZ_PKG_URL
            self._log(f"  ⬇️  本地无业务包, 走 URL 下载")
            try:
                pkg = self._download_business_package([url])
            except Exception as e:
                # URL 失败, 不阻断, 走 fallback
                self._log(f"  ⚠️ URL 下载失败: {e}")
                self._log(f"  ↪️ 走源码模式 fallback (开发用)")
                pkg = None
        if not pkg:
            # 没业务包时, 尝试源码模式复制 (EXE 模式用 sys._MEIPASS 找源)
            self._log(f"⚠️ 业务包未找到, 改用源码模式复制 (开发用)")
            copied = self._copy_source_files()
            if not copied:
                # 复制 0 个文件, 说明源码也没找到 → 报错
                raise InstallerError(
                    "Step 1",
                    f"业务包未找到 且 源码也复制不了。\n"
                    f"   预期位置: 1) EXE 旁边的业务包 (60MB tar.gz)\n"
                    f"   2) {self.install_dir.parent} 下的 releases/ai_inspection/ai_inspection_20260701_final_full.tar.gz\n"
                    f"   3) installer/deploy/ 下的源码\n\n"
                    f"   请提供业务包, 或把 60MB tar.gz 放到 EXE 同目录后重跑。"
                )
            return

        self._log(f"业务包: {pkg} ({pkg.stat().st_size // 1024 // 1024} MB)")

        # 智能识别格式 (王大人 2026-07-02 21:10 拍板: 支持 tar.gz + RAR)
        # RAR 头: 52 61 72 21 1a 07 (Rar!)
        # gzip 头: 1f 8b
        # zip 头: 50 4b 03 04
        with open(pkg, "rb") as f:
            magic = f.read(8)
        if magic.startswith(b"Rar!"):
            self._log("  📦 识别为 RAR 格式")
            self._extract_rar(pkg)
        elif magic.startswith(b"\x1f\x8b"):
            self._log("  📦 识别为 tar.gz 格式")
            self._extract_tar_gz(pkg)
        elif magic.startswith(b"PK"):
            self._log("  📦 识别为 ZIP 格式")
            self._extract_zip(pkg)
        else:
            raise InstallerError(
                "Step 1",
                f"业务包格式不支持! 头 8 字节: {magic[:8].hex()}\n"
                f"   支持: tar.gz (gzip), RAR, ZIP"
            )

        # 王大人 2026-07-02 21:37 拍板: 自动 strip 多余嵌套目录
        self._strip_nested_dirs()
        self._log("✅ Step 1 完成: 业务包已解压到 " + str(self.install_dir))

    def _extract_tar_gz(self, pkg):
        """解压 tar.gz (用 r:* 自动检测格式)"""
        try:
            with tarfile.open(pkg, "r:*") as tf:
                members = tf.getmembers()
                total_size = sum(m.size for m in members)
                extracted_size = 0
                for i, m in enumerate(members):
                    tf.extract(m, self.install_dir, set_attrs=False)
                    extracted_size += m.size
                    if i % 50 == 0 and total_size > 0:
                        pct = int(extracted_size * 100 / total_size)
                        mb = extracted_size // 1024 // 1024
                        total_mb = total_size // 1024 // 1024
                        self._log(f"  解压进度: {i+1}/{len(members)} 文件, {mb}/{total_mb} MB ({pct}%)")
        except Exception as e:
            raise InstallerError("Step 1", f"解压 tar.gz 失败: {e}")

    def _extract_rar(self, pkg):
        """解压 RAR (王大人 2026-07-02 21:10 拍板)
        优先级: 1) rarfile 库  2) unrar.exe 命令行  3) 7z.exe 命令行
        """
        import subprocess
        import shutil

        # 1) 试 rarfile 库
        try:
            import rarfile
            self._log("  用 rarfile 库解压")
            with rarfile.RarFile(pkg) as rf:
                members = rf.infolist()
                total = len(members)
                for i, m in enumerate(members):
                    rf.extract(m, self.install_dir)
                    if i % 50 == 0 and total > 0:
                        pct = int(i * 100 / total)
                        self._log(f"  解压进度: {i+1}/{total} 文件 ({pct}%)")
            return
        except ImportError:
            self._log("  rarfile 库未装, 试 unrar/7z 命令行")
        except Exception as e:
            self._log(f"  rarfile 库失败: {e}, 试 unrar/7z 命令行")

        # 2) 试 unrar.exe / 7z.exe 命令行
        for cmd_name in ["unrar", "7z", "7za"]:
            cmd_path = shutil.which(cmd_name)
            if not cmd_path:
                continue
            try:
                self._log(f"  用 {cmd_path} 命令行解压")
                if cmd_name == "unrar":
                    r = subprocess.run(
                        [cmd_path, "x", "-y", str(pkg), str(self.install_dir) + "\\"],
                        capture_output=True, text=True, timeout=600
                    )
                else:  # 7z
                    r = subprocess.run(
                        [cmd_path, "x", "-y", f"-o{self.install_dir}", str(pkg)],
                        capture_output=True, text=True, timeout=600
                    )
                if r.returncode == 0:
                    return
                self._log(f"  {cmd_name} 失败: {r.stderr[:200]}")
            except Exception as e:
                self._log(f"  {cmd_name} 失败: {e}")

        raise InstallerError(
            "Step 1",
            f"解压 RAR 失败, 需要装 rarfile 库 或 unrar.exe!\n\n"
            f"   方法 1: pip install rarfile\n"
            f"   方法 2: 安装 WinRAR (自带 unrar.exe)\n"
            f"   方法 3: 安装 7-Zip (自带 7z.exe)"
        )

    def _extract_zip(self, pkg):
        """解压 ZIP"""
        import zipfile
        try:
            with zipfile.ZipFile(pkg) as zf:
                members = zf.infolist()
                total = len(members)
                for i, m in enumerate(members):
                    zf.extract(m, self.install_dir)
                    if i % 50 == 0 and total > 0:
                        pct = int(i * 100 / total)
                        self._log(f"  解压进度: {i+1}/{total} 文件 ({pct}%)")
        except Exception as e:
            raise InstallerError("Step 1", f"解压 ZIP 失败: {e}")

    def _strip_nested_dirs(self):
        """自动 strip 多余嵌套目录 (王大人 2026-07-02 21:37 拍板)
        场景: 业务包解压到 D:\ai_inspection\, 但业务包自带 ai_inspection_v2.4.4_full_最终完整版\
              ai_inspection_v2.4.4_full\ai_inspection\, 多 3 层
        逻辑: 如果 install_dir 下只有 1 个子目录 (递归), 自动移到 install_dir
        """
        try:
            import shutil
            while True:
                items = list(self.install_dir.iterdir())
                subdirs = [i for i in items if i.is_dir()]
                files = [i for i in items if i.is_file()]
                # 条件: 只有 1 个子目录, 没有文件
                if len(subdirs) == 1 and len(files) == 0:
                    only_dir = subdirs[0]
                    self._log(f"  ↪️  strip 多余目录: {only_dir.name}/")
                    # 移动 only_dir 的所有内容到 install_dir
                    for item in only_dir.iterdir():
                        target = self.install_dir / item.name
                        if target.exists():
                            if target.is_dir():
                                shutil.rmtree(target)
                            else:
                                target.unlink()
                        shutil.move(str(item), str(target))
                    # 删空 only_dir
                    only_dir.rmdir()
                else:
                    break
            self._log(f"  ✅ strip 完成, install_dir 干净")
        except Exception as e:
            self._log(f"  ⚠️ strip 失败 (不阻断): {e}")

    def _copy_source_files(self):
        """开发模式/EXE 模式: 没有 tar.gz 时, 直接复制源码目录
        返回复制的文件数 (0 = 全部没找到)
        """
        # 多路径找: EXE 模式用 _MEIPASS, 开发模式用 installer/ 上级
        candidates = [
            Path(getattr(sys, "_MEIPASS", ".")),  # EXE 模式: 临时目录
            Path(__file__).resolve().parent.parent,  # 开发模式: installer/ 上级 = ai_inspection/
            Path(__file__).resolve().parent.parent.parent,  # workspace/ 模式
        ]
        items = ["main.py", "config.yaml", ".env.example", "requirements.txt", "src", "tests", "deploy", "ffmpeg", "docs"]
        copied_count = 0
        for src_root in candidates:
            # 跳过不存在的根
            if not src_root.exists():
                continue
            for item in items:
                src = src_root / item
                if not src.exists():
                    continue
                dst = self.install_dir / item
                try:
                    if src.is_dir():
                        if dst.exists():
                            shutil.rmtree(dst)
                        shutil.copytree(src, dst)
                        self._log(f"  复制目录: {item}/ (从 {src_root})")
                    else:
                        shutil.copy2(src, dst)
                        self._log(f"  复制文件: {item} (从 {src_root})")
                    copied_count += 1
                except Exception as e:
                    self._log(f"  ⚠️ 复制 {item} 失败: {e}")
            if copied_count > 0:
                return copied_count  # 找到了, 跳出
        return copied_count  # 0 = 没找到任何东西

    # ─────────────────────────────────────────
    # Step 2: 解压 Python 3.12 embeddable
    # ─────────────────────────────────────────
    def step_2_extract_python(self):
        self._emit_progress(20, "[2/8] 安装 Python 3.12 (10MB, 免安装)...")
        self._log("Step 2: 解压 Python 3.10.2 embeddable (含 pip)...")

        pkg = _find_python_embed()
        if not pkg:
            # 警告但 不阻断 — 走系统 Python 兑底 (开发模式)
            # 王大人 2026-07-02 踩坑: 全新电脑跳过导致 v2.5.8 跑不起来
            self._log(f"⚠️ Python embeddable 未找到, 走系统 Python 兑底")
            self._log(f"   预期位置: 1) EXE 旁边的 python-3.10.2-embed-amd64.zip (8MB)")
            self._log(f"   2) installer/deploy/python-3.10.2-embed-amd64.zip")
            self._log(f"   后期补装: 从 https://www.python.org/ftp/python/3.10.2/ 下 8MB embed zip")
            return

        py_dir = self.install_dir / "python"
        py_dir.mkdir(parents=True, exist_ok=True)
        try:
            with zipfile.ZipFile(pkg, "r") as zf:
                zf.extractall(py_dir)
        except Exception as e:
            raise InstallerError("Step 2", f"解压 Python 失败: {e}")

        # 修 .pth 文件, 解除 site 限制 (银柱架构 §1.4 PITFALLS)
        pth_files = list(py_dir.glob("python*._pth"))
        for pth in pth_files:
            try:
                content = pth.read_text(encoding="utf-8")
                # 王大人 7/3 17:54 拍板: import site + 加 ..\ 指向业务包根
                # 王大人 7/3 20:05 拍板: 要匹配 #import site 和 # import site (有/无空格)
                if re.search(r"^\s*#\s*import\s+site\s*$", content, re.MULTILINE):
                    content = re.sub(r"^\s*#\s*import\s+site\s*$", "import site", content, flags=re.MULTILINE)
                if "import site" in content and "..\\" not in content:
                    # 加 ..\ 让 Python 找业务包根 (src/ python/lib/site-packages)
                    content = content.rstrip() + "\n..\\\n"
                # 王大人 7/3 20:05 拍板: import site 默认加小写 lib, 但 Windows NTFS 是大写 Lib
                # 必须加一行 Lib\site-packages 让 Python 找 cryptography
                if "import site" in content and "Lib\\site-packages" not in content and "lib\\site-packages" not in content:
                    content = content.rstrip() + "\nLib\\site-packages\n"
                pth.write_text(content, encoding="utf-8")
                self._log(f"  ✅ 解除 {pth.name} 限制 + 加 ..\ 路径 + Lib\site-packages")
            except Exception as e:
                self._log(f"  ⚠️ 修改 {pth.name} 失败: {e}")

        self._log("✅ Step 2 完成: Python 3.10.2 embeddable 已安装 (含 pip)")

    # ─────────────────────────────────────────
    # Step 3: 解压 ffmpeg (从业务包自带, 没有就跳过)
    # ─────────────────────────────────────────
    def step_3_extract_ffmpeg(self):
        self._emit_progress(30, "[3/8] 安装 ffmpeg...")
        self._log("Step 3: 检查 ffmpeg...")

        ffmpeg_dir = self.install_dir / "ffmpeg"
        if (ffmpeg_dir / "ffmpeg.exe").exists():
            self._log("✅ ffmpeg 已在业务包里, 跳过解压")
            return

        # 业务包自带的 ffmpeg 已经通过 step_1 解出来了
        if not (ffmpeg_dir / "ffmpeg.exe").exists():
            # 警告但 不阻断 — 后期可补装 (winget install Gyan.FFmpeg)
            # 王大人 2026-07-02 14:02 踩坑: 全新电脑跳过导致 v2.5.8 跑不起来
            self._log(f"⚠️ ffmpeg.exe 未找到, 走系统 PATH 兜底")
            self._log(f"   预期位置: {ffmpeg_dir / 'ffmpeg.exe'} (业务包自带)")
            self._log(f"   后期补装: winget install Gyan.FFmpeg")
            return

    # ─────────────────────────────────────────
    # Step 4: 写入 config.yaml
    # ─────────────────────────────────────────
    def step_4_write_config(self):
        self._emit_progress(45, "[4/8] 写入 config.yaml (7 字段)...")
        self._log("Step 4: 写入 config.yaml...")

        site = self.fields["site_name"]
        # v2.7 子地块：UI 上多数地块选"（无 / 不区分）"，落成空串
        sub_plot = str(self.fields.get("sub_plot") or "").strip()
        # v2.8.4: UI 不再收业务表 token，空值时用兜底 —— 远端「模型配置」表
        # 填好之后会在运行时覆盖。不给兜底的话装出来的机器 biz_app_token 为空，
        # 连 check_config 闸门都过不去。
        biz_token = self.fields["biz_app_token"] or _DEFAULT_BIZ_APP_TOKEN
        biz_table = self.fields["biz_table_id"]
        # BUG 37 (王大人 2026-07-10 11:50 拍板): 基础表 4 字段从 UI 读
        # 不再硬编码 FEISHU_BASE_APP_TOKEN / FEISHU_BASE_TABLES
        # 这样王大人换基础表时, EXE 重装一次就能切到新 base
        base_token   = self.fields["base_token"]
        table_units  = self.fields["table_units"]
        table_points = self.fields["table_points"]
        table_rules  = self.fields["table_rules"]
        ptype = self.fields["provider_type"]
        base_url = self.fields["base_url"]
        model = self.fields["model"]
        api_key_env = self.fields["api_key_env"]

        # 严格对齐 v2.5.8 schema
        cfg = {
            "feishu": {
                "app_token": base_token,                       # BUG 37
                "biz_app_token": biz_token,
                "app_id_env": "FEISHU_APP_ID",
                "app_secret_env": "FEISHU_APP_SECRET",
                "tables": build_tables_dict(table_units, table_points,
                                            table_rules, biz_table),
                "http_timeout_sec": 15,
                "max_retries": 3,
            },
            # v2.7 本机身份：(标准地块, 子地块) 二元组，点位表/模型配置表/
            # 版本发布表三张表统一用它匹配。inspection_unit 那套
            # f"{site}秩序,{site}环境" 拼接已废弃。
            "site_name": site,                                  # ①
            "sub_plot": sub_plot,
            "ai_provider": {
                "type": ptype,                                  # ⑥
                "api_key_env": api_key_env,
                "base_url": base_url,                           # ⑦
                "model": model,                                 # ⑧
                "qpm_limit": 60,
                "max_concurrency": 8,
                "max_retries": 3,
                "retry_backoff": [1, 2, 4],
                "request_timeout_sec": 30,
            },
            "screenshot": {
                "source": "camera",
                "output_dir": str(self.install_dir / "screenshots"),
                "quality": 2,
                "timeout_sec": 10,
                "max_consecutive_failures": 3,
                "screenshot_region": None,
            },
            "schedule": {
                "interval_minutes": 10,
                "cycle_window_sec": 60,
                "default_point_freq_sec": 300,
                "min_point_freq_sec": 10,
            },
            "notifier": {
                "enabled": False,
                "webhook_url_env": "FEISHU_WEBHOOK_URL",
            },
            "logging": {
                "level": "INFO",
                "file": "logs/app.log",
                "max_size_mb": 100,
                "backup_count": 10,
            },
        }

        cfg_path = self.install_dir / "config.yaml"
        # 王大人 7/3 20:55 拍板: 用业务包 config.yaml 模板, 不重写 (避免乱码)
        # 业务包自带 config.yaml 已经是 UTF-8 编码, 只改 7 个字段
        template_cfg = self.install_dir / "config.yaml"
        biz_cfg_in_pkg = _find_business_config_template(self)
        if biz_cfg_in_pkg and biz_cfg_in_pkg.exists():
            try:
                # 读业务包模板, 用 UTF-8 解码
                content = biz_cfg_in_pkg.read_text(encoding="utf-8")
                # 只改 7 个字段 (site_name / biz_app_token / records table_id /
                #               ai_provider.type / base_url / model / api_key_env)
                # BUG 36a (王大人 2026-07-08 14:20 拍板): 4 个 ai_provider 字段也 patch
                # BUG 37 (王大人 2026-07-10 11:50 拍板): 基础表 4 字段 (app_token / units/points/rules) 也 patch
                content = _patch_config_template(
                    content, site, biz_token, biz_table,
                    base_token, table_units, table_points, table_rules,
                    ptype, base_url, model, api_key_env,
                    self.install_dir, sub_plot,
                )
                cfg_path.write_text(content, encoding="utf-8")
                self._log(f"  使用业务包 config.yaml 模板 (UTF-8) + patch 11 字段")
            except Exception as e:
                # 模板 patch 失败（含字段没写进去的 InstallerError）**有意**
                # 回落到从零重写：目标是产出一份正确的 config.yaml，
                # 模板只是省事的捷径，捷径断了就走原路，不该让装机失败。
                self._log(f"  ⚠️ 业务包 config.yaml 模板读失败: {e}, 改用 installer 字段重写")
                try:
                    _write_config_fresh(self, cfg_path, site, biz_token, biz_table,
                                        base_token, table_units, table_points, table_rules,
                                        ptype, base_url, model, api_key_env, sub_plot)
                except OSError as e2:
                    raise InstallerError("Step 4", f"写 {cfg_path} 失败: {e2}") from e2
        else:
            self._log(f"  业务包无 config.yaml 模板, 用 installer 字段重写")
            try:
                _write_config_fresh(self, cfg_path, site, biz_token, biz_table,
                                    base_token, table_units, table_points, table_rules,
                                    ptype, base_url, model, api_key_env, sub_plot)
            except OSError as e:
                # 写不进去（目标盘只读 / 被杀软锁 / 路径不存在）是装机最常见的
                # 硬故障之一。裸抛 PermissionError 会绕过 InstallerError 那套
                # "第几步 + 日志路径" 的报错契约，现场只看到一句英文异常。
                raise InstallerError("Step 4", f"写 {cfg_path} 失败: {e}") from e

        # 落盘校验：写不成 config.yaml 是装机最常见的硬故障之一
        # （目标盘只读、被杀软锁、路径不存在）。不确认一下，Step 4 会"成功"
        # 返回，然后 Step 8 起服务时才炸，现场根本对不上因果。
        if not cfg_path.exists():
            raise InstallerError("Step 4", f"config.yaml 没能写到 {cfg_path}")

        self._log(f"✅ Step 4 完成: {cfg_path}")

    # ─────────────────────────────────────────
    # Step 5: 写入 .env (Fernet 加密)
    # ─────────────────────────────────────────
    def step_5_write_env(self):
        self._emit_progress(60, "[5/8] 写入 .env (Fernet 加密密钥)...")
        self._log("Step 5: 写入 .env (Fernet 加密)...")

        # 生成 Fernet key
        self.fernet_key = Fernet.generate_key()
        fernet = Fernet(self.fernet_key)

        # 加密 App Secret 和 API Key
        app_secret_enc = fernet.encrypt(self.fields["app_secret"].encode()).decode()
        api_key_env = self.fields["api_key_env"]
        # v2.6: 安装器不再收模型 API Key（由飞书「模型配置」表下发），
        # 空值不写进 .env —— 写了会得到一个"加密的空串"，被 config.py 读成空，
        # 反而制造一个看起来有值实则无效的环境变量。
        raw_api_key = self.fields.get("api_key") or ""
        api_key_enc = fernet.encrypt(raw_api_key.encode()).decode() if raw_api_key else ""

        env_path = self.install_dir / ".env"
        try:
            with open(env_path, "w", encoding="utf-8") as f:
                f.write(f"# 飞书凭证 (v{INSTALLER_VERSION} 安装器生成)\n")
                f.write(f"FEISHU_APP_ID={self.fields['app_id']}\n")
                f.write(f"FEISHU_APP_SECRET={app_secret_enc}\n")
                if api_key_enc:
                    f.write(f"\n# 大模型 API Key ({self.fields['provider_name']}, Fernet 加密)\n")
                    f.write(f"{api_key_env}={api_key_enc}\n")
                else:
                    f.write("\n# 大模型 API Key 由飞书「模型配置」表按地块下发, 本地不存\n")
                f.write(f"\n# Fernet 主密钥 (删了 = 密钥全丢, 需重装)\n")
                f.write(f"INSTALL_FERNET_KEY={self.fernet_key.decode()}\n")
                f.write(f"\n# 安装元信息\n")
                f.write(f"INSTALLER_VERSION={INSTALLER_VERSION}\n")
                f.write(f"INSTALLER_TIMESTAMP={datetime.now().isoformat()}\n")
                f.write(f"INSTALLER_INSTALL_DIR={str(self.install_dir)}\n")
        except Exception as e:
            raise InstallerError("Step 5", f"写 .env 失败: {e}")

        # 备份 Fernet key 到独立文件 (防 .env 损坏时能恢复)
        key_backup = self.install_dir / "config" / "install_key.bin"
        try:
            key_backup.parent.mkdir(parents=True, exist_ok=True)
            key_backup.write_bytes(self.fernet_key)
        except Exception as e:
            self._log(f"⚠️ Fernet key 备份失败 (不致命): {e}")

        # 也存一份加密的 api_key.enc (冗余) —— v2.6 起 key 可能为空，空则不落盘
        api_key_enc_path = self.install_dir / "config" / "api_key.enc"
        if not api_key_enc:
            self._log("   (未配本地模型 KEY, 跳过 api_key.enc 备份)")
        try:
            if not api_key_enc:
                raise _SkipBackup()
            api_key_enc_path.parent.mkdir(parents=True, exist_ok=True)
            api_key_enc_path.write_text(api_key_enc, encoding="utf-8")
        except _SkipBackup:
            pass
        except Exception as e:
            self._log(f"⚠️ api_key.enc 备份失败: {e}")

        self._log(f"✅ Step 5 完成: {env_path}")
        self._log(f"   Fernet 密钥: {self.install_dir / 'config' / 'install_key.bin'}")

    # ─────────────────────────────────────────
    # Step 6: pip install
    # ─────────────────────────────────────────
    def step_6_pip_install(self):
        self._emit_progress(70, "[6/8] pip install -r requirements.txt (1-3 分钟)...")
        self._log("Step 6: pip install...")

        # 找 python.exe
        py_exe = self.install_dir / "python" / "python.exe"
        if not py_exe.exists():
            # 兜底: 用系统 PATH 里的 python (王大人 7/3 11:45 拍板: 不用 sys.executable, EXE 自己!)
            import shutil
            sys_py = shutil.which("python") or shutil.which("python3") or shutil.which("py")
            if sys_py:
                py_exe = Path(sys_py)
                self._log(f"  找到系统 Python (PATH): {py_exe}")
            else:
                # 真没 Python, 报错
                raise InstallerError("Step 6", "找不到 Python! 请先装 Python 3.10+ 或下 python-3.10.2-embed-amd64.zip 放 EXE 旁边")

        req_file = self.install_dir / "requirements.txt"
        if not req_file.exists():
            self._log("⚠️ requirements.txt 不存在, 跳过 pip install")
            return

        # 装 pip (embeddable 缺 pip, 用 get-pip.py)
        self._ensure_pip(py_exe)

        # ⭐ 离线优先：EXE 内置 wheels 时走 --no-index，完全不联网。
        # 这是"完全离线部署"的最后一块 —— 其余步骤都已可离线，只有 pip
        # 还在连 PyPI 镜像。内置 wheels 约 18MB（win_amd64/cp310，34 个包）。
        wheels = self._find_wheels_dir()
        if wheels:
            self._log(f"  用内置 wheels 离线安装: {wheels}")
            cmd = [
                str(py_exe), "-m", "pip", "install",
                "--no-index", f"--find-links={wheels}",
                "-r", str(req_file),
                "--disable-pip-version-check", "--no-warn-script-location",
            ]
            try:
                result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
                if result.returncode == 0:
                    self._log("  ✅ pip install 成功 (离线 wheels)")
                    self._log(f"✅ Step 6 完成")
                    return
                self._log(f"  ⚠️ 离线安装失败, 回落在线镜像: {result.stderr[-300:]}")
            except subprocess.TimeoutExpired:
                self._log("  ⚠️ 离线安装超时, 回落在线镜像")

        # 镜像源: 阿里 (王大人 7/3 11:41 测下来稳定) → 清华 → 官方
        mirrors = [
            "https://mirrors.aliyun.com/pypi/simple",  # 王大人 7/3 11:41 阿里成功 (10 分钟)
            "https://pypi.tuna.tsinghua.edu.cn/simple",  # 王大人 7/3 11:39 清华超时 (10 分钟)
            "https://pypi.org/simple",  # 官方
        ]

        last_err = None
        for mirror in mirrors:
            try:
                self._log(f"  尝试镜像: {mirror}")
                cmd = [
                    str(py_exe), "-m", "pip", "install",
                    "-r", str(req_file),
                    "-i", mirror,
                    "--disable-pip-version-check",
                    "--no-warn-script-location",
                ]
                result = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=600,  # 10 分钟超时
                )
                if result.returncode == 0:
                    self._log(f"  ✅ pip install 成功 ({mirror})")
                    self._log(f"  {result.stdout[-500:]}")  # 末 500 字符
                    last_err = None
                    break
                else:
                    last_err = result.stderr[-500:]
                    self._log(f"  ⚠️ 镜像 {mirror} 失败, 切下一个")
            except subprocess.TimeoutExpired:
                last_err = f"pip 超时 (>{600}s)"
                self._log(f"  ⚠️ 镜像 {mirror} 超时, 切下一个")
            except Exception as e:
                last_err = str(e)
                self._log(f"  ⚠️ 镜像 {mirror} 异常: {e}")

        if last_err:
            # ⭐ 改为致命：依赖装不上，服务必然起不来。
            # 之前只打警告继续，结果安装器报"✅ 安装完成"，服务却因
            # ModuleNotFoundError 反复重启 —— 现场根本看不出装失败了。
            raise InstallerError(
                "Step 6",
                f"依赖安装失败，装完服务也起不来，故中止安装。\n"
                f"   最后错误: {last_err}\n\n"
                f"   离线包排查: EXE 内是否带了 wheels（本次找到: {wheels}）\n"
                f"   联网环境可手动补: {py_exe} -m pip install -r {req_file}"
            )

        self._log("✅ Step 6 完成")

    @staticmethod
    def _find_wheels_dir():
        """找内置的离线 wheels 目录；没有返回 None（回落在线镜像）"""
        meipass = Path(getattr(sys, "_MEIPASS", "."))
        here = Path(__file__).resolve().parent
        for d in (meipass / "wheels", Path.cwd() / "wheels", here / "wheels"):
            if d.is_dir() and any(d.glob("*.whl")):
                return d
        return None

    def _ensure_pip(self, py_exe: Path):
        """给 embeddable python 装上 pip

        ⭐ 现场实测教训：内置 get-pip.py 并**不足以**离线装 pip ——
        get-pip.py 只是引导脚本，本身不含 pip，运行时要去 PyPI 下载。
        断网现场它会一直重试到超时（实测卡满 120 秒），随后离线 wheels
        安装因为"No module named pip"连锁失败，最终装出一个起不来的系统。

        正确做法：pip 的 wheel 本身就是可执行 zip，直接从里面运行 pip
        来安装 pip —— 这是官方推荐的无网引导方式，全程不碰网络。
        """
        try:
            r = subprocess.run([str(py_exe), "-m", "pip", "--version"],
                               capture_output=True, text=True, timeout=20)
            if r.returncode == 0:
                self._log("  pip 已就绪")
                return
        except Exception:
            pass

        wheels = self._find_wheels_dir()

        # 方案 A（首选，纯离线）：从 pip 的 wheel 内部运行 pip
        if wheels:
            pip_whls = sorted(wheels.glob("pip-*.whl"))
            if pip_whls:
                boot = pip_whls[-1] / "pip"
                self._log(f"  离线引导 pip: {pip_whls[-1].name}")
                try:
                    r = subprocess.run(
                        [str(py_exe), str(boot), "install", "--no-index",
                         f"--find-links={wheels}", "pip", "setuptools", "wheel",
                         "--disable-pip-version-check", "--no-warn-script-location"],
                        capture_output=True, text=True, timeout=180,
                    )
                    if r.returncode == 0:
                        self._log("  ✅ pip 离线安装成功")
                        return
                    self._log(f"  ⚠️ 离线引导 pip 失败: {r.stderr[-300:]}")
                except Exception as e:
                    self._log(f"  ⚠️ 离线引导 pip 异常: {e}")
            else:
                self._log("  ⚠️ 内置 wheels 里没有 pip-*.whl")

        # 方案 B：get-pip.py（内置副本 + 指向本地 wheels，仍不联网）
        meipass = Path(getattr(sys, "_MEIPASS", "."))
        local = None
        for cand in (meipass / "deploy" / "get-pip.py", meipass / "get-pip.py",
                     Path(__file__).parent / "deploy" / "get-pip.py"):
            if cand.exists():
                local = cand
                break
        if local is None:
            local = self.install_dir / "get-pip.py"
            try:
                import urllib.request
                self._log("  下载 get-pip.py...")
                urllib.request.urlretrieve("https://bootstrap.pypa.io/get-pip.py", str(local))
            except Exception as e:
                self._log(f"  ⚠️ 下载 get-pip.py 失败: {e}")
                return
        cmd = [str(py_exe), str(local), "--no-warn-script-location"]
        if wheels:
            # 关键：带上 --no-index，否则 get-pip 会去连 PyPI 并卡到超时
            cmd += ["--no-index", f"--find-links={wheels}"]
        try:
            self._log(f"  用 get-pip.py 装 pip{'（离线）' if wheels else ''}")
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            if r.returncode != 0:
                self._log(f"  ⚠️ 装 pip 失败: {r.stderr[-300:]}")
        except Exception as e:
            self._log(f"  ⚠️ 装 pip 失败: {e}")

    # ─────────────────────────────────────────
    # Step 7: 创建桌面快捷方式
    # ─────────────────────────────────────────
    def step_7_create_shortcut(self):
        self._emit_progress(90, "[7/8] 创建桌面快捷方式...")
        self._log("Step 7: 创建桌面快捷方式...")

        if platform.system() != "Windows":
            self._log(f"  ⚠️ 非 Windows 平台 ({platform.system()}), 跳过快捷方式")
            return

        # 王大人 2026-07-03 15:28 拍板: 不用 winshell (PyInstaller --windowed 下 crash)
        # 改用纯 pywin32 Dispatch + os.path.expanduser("~/Desktop")
        try:
            from win32com.client import Dispatch
        except ImportError:
            self._log("  ⚠️ pywin32 没装, 跳过快捷方式 (start.bat 已可用)")
            return

        # 加 try/except, 任何错误不闪退
        try:
            desktop = os.path.join(os.path.expanduser("~"), "Desktop")
            os.makedirs(desktop, exist_ok=True)
            shortcut_path = os.path.join(desktop, "摄像头智能巡检.lnk")
            shell = Dispatch("WScript.Shell")
            shortcut = shell.CreateShortCut(shortcut_path)
            # 王大人 2026-07-06 13:41 拍板: 快捷方式指向 deploy/service_monitor_web.cmd (Web 监控)
            # 优先用 AiMonitor 服务 (NSSM, 关掉 cmd 也能用), 如未装 fallback 到 web.cmd
            monitor_cmd = self.install_dir / "deploy" / "service_monitor_web.cmd"
            if monitor_cmd.exists():
                shortcut.Targetpath = str(monitor_cmd)
                shortcut.WorkingDirectory = str(self.install_dir / "deploy")
                shortcut.Description = f"摄像头智能巡检 v{INSTALLER_VERSION} - Web 监控 (http://127.0.0.1:8765)"
            else:
                shortcut.Targetpath = str(self.install_dir / "start.bat")
                shortcut.WorkingDirectory = str(self.install_dir)
                shortcut.Description = f"摄像头智能巡检 v{INSTALLER_VERSION} - 双击启动"
            icon_path = self.install_dir / "assets" / "icon.ico"
            if icon_path.exists():
                shortcut.IconLocation = str(icon_path)
            shortcut.WindowStyle = 7  # Minimized
            shortcut.save()
            self._log(f"  ✅ 桌面快捷方式: {shortcut_path}")
        except Exception as e:
            # 任何错误都不致命, 不让 EXE 闪退
            self._log(f"  ⚠️ 创建快捷方式失败: {e}, 不致命, 继续")

        self._log("✅ Step 7 完成")

    # ─────────────────────────────────────────
    # Step 8: NSSM 注册服务 (可选)
    # ─────────────────────────────────────────
    def step_8_register_service(self):
        if not self.fields.get("register_service"):
            self._emit_progress(98, "[8/8] 跳过服务注册 (用户未勾选)...")
            self._log("Step 8: 跳过服务注册 (用户未勾选)")
            return

        self._emit_progress(95, "[8/8] 注册 Windows 服务...")
        self._log("Step 8: NSSM 注册 Windows 服务...")

        if platform.system() != "Windows":
            self._log(f"  ⚠️ 非 Windows 平台, 跳过服务注册")
            return

        # 延迟导入, 非 Windows 平台不会失败
        try:
            from installer_nssm import register_service
        except ImportError:
            # 同目录导入
            sys.path.insert(0, str(Path(__file__).parent))
            try:
                from installer_nssm import register_service
            except ImportError as e:
                self._log(f"  ⚠️ 找不到 installer_nssm.py: {e}, 跳过")
                return

        # 王大人 2026-07-03 16:00 拍板: 用 _MEIPASS (PyInstaller 临时目录) 找源
        # build.py 用 --add-binary=deploy/nssm.exe;. 打到 _MEIPASS/ 根目录
        meipass = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
        candidates_src = [
            meipass / "deploy",                           # _MEIPASS/deploy (开发模式)
            meipass,                                       # _MEIPASS/ (EXE 内置, 根目录)
            Path(__file__).resolve().parent / "deploy",   # 开发模式: installer/deploy
        ]
        deploy_src = None
        for c in candidates_src:
            if c.exists() and (c / "nssm.exe").exists():
                deploy_src = c
                break
        if deploy_src is None:
            deploy_src = candidates_src[0]  # 兜底, 拷的时候找不到就 log

        deploy_dst = self.install_dir / "deploy"
        deploy_dst.mkdir(parents=True, exist_ok=True)

        # 拷贝 4 个文件, 每个独立 try/except, 失败不中断
        for name in ["nssm.exe", "installer_nssm.py", "installer_constants.py",
                     "uninstall.cmd"]:
            src = deploy_src / name
            dst = deploy_dst / name
            try:
                if src.exists() and not dst.exists():
                    shutil.copy2(src, dst)
                    self._log(f"  ✅ 拷贝 {name} → {dst}")
                elif dst.exists():
                    self._log(f"  ⏭️  {name} 已存在, 跳过")
                else:
                    self._log(f"  ❌ 源文件不存在: {src}")
            except Exception as e:
                self._log(f"  ⚠️ 拷贝 {name} 失败: {e}, 继续")

        try:
            # 跑 NSSM 注册服务
            register_service(self.install_dir)
        except Exception as e:
            # 不致命, 弹警告, 用户可手动跑 (金柱的 installer_nssm.py 优先, 业务包老脚本兜底)
            self._log(f"  ⚠️ NSSM 服务注册失败: {e}")
            # 王大人 2026-07-03 15:09 拍板: 优先金柱的 installer_nssm.py (已拷过去)
            for name in ["installer_nssm.py",
                         "install_windows_service.ps1", "install_windows_service.cmd",
                         "install_windows_service", "service_install.cmd"]:
                fallback = self.install_dir / "deploy" / name
                if fallback.exists():
                    break
            else:
                fallback = self.install_dir / "deploy" / "installer_nssm.py"
            self._log(f"     降级: 用户可手动跑 PowerShell 管理员 → {fallback}")
            self._log(f"     命令: powershell -NoProfile -ExecutionPolicy Bypass -File {fallback}")

        self._log("✅ Step 8 完成")


# ── 独立调试入口 ─────────────────────────────
if __name__ == "__main__":
    """python -m installer.installer_core 测试用"""
    import json
    if len(sys.argv) < 2:
        print("用法: python -m installer.installer_core '<fields_json>'")
        sys.exit(1)
    fields = json.loads(sys.argv[1])
    inst = Installer(fields)
    ok, msg = inst.run()
    print(f"\n{'✅' if ok else '❌'} {msg}")
    sys.exit(0 if ok else 1)


# ─────────────────────────────────────────
# Step 4 helper: 找业务包 config.yaml 模板


# ─────────────────────────────────────────
# Step 4 helper: 找业务包 config.yaml 模板 (王大人 7/3 20:55)
# 全局函数, 在 step_4_write_config 中调用
# ─────────────────────────────────────────
def _find_business_config_template(installer_self):
    """找业务包自带的 config.yaml 模板"""
    p = installer_self.install_dir / "config.yaml"
    if p.exists():
        try:
            content = p.read_text(encoding="utf-8")
            # 判据必须是**现在的 schema 真有的**字段。原来认 inspection_unit —— 
            # 那是 v2.7 删掉的字段，于是模板识别恒为 None，模板 patch 那条路
            # 从 v2.7 起就成了死码，所有装机都悄悄回落到从零重写。
            if "site_name" in content and "ai_provider" in content:
                return p
        except Exception:
            pass
    if hasattr(sys, "_MEIPASS"):
        p = Path(sys._MEIPASS) / "config.yaml.template"
        if p.exists():
            return p
    return None


def _set_scalar(content: str, key: str, value: str, *, indented: bool = True) -> tuple[str, bool]:
    """替换 YAML 里 `key: value` 的值，返回 (新内容, 是否替换成功)

    ⭐ 现场教训：原先每个字段各写一条正则，形如
         r"(^[ \t]*key:[ \t]*[\"']?)([^\"'\n]+)([\"']?[ \t]*$)"
       值后面必须紧跟行尾，**行尾有注释就整条匹配不上**，re.sub 静默什么也不做。
       模板里 `site_name: "松云雅苑"   # 标准地块…` 就这样没被替换，
       结果装到玉龙湾的机器上，site_name 还是开发机的值，
       地块匹配不到 → 启动即失败。

    这里统一处理：保留缩进与行尾注释，只换值；并把"有没有换成功"返回给调用方，
    让 patch 完能验证，而不是继续静默。
    """
    prefix = r"^([ \t]*)" if indented else r"^()"
    pat = re.compile(
        prefix + re.escape(key) + r":[ \t]*(?P<val>\"[^\"\n]*\"|'[^'\n]*'|[^#\n]*?)"
        r"(?P<tail>[ \t]*(?:#[^\n]*)?)$",
        flags=re.MULTILINE,
    )

    def _rep(m: "re.Match") -> str:
        quote = '"' if m.group("val").startswith(('"', "'")) or " " in str(value) else '"'
        return f'{m.group(1)}{key}: {quote}{value}{quote}{m.group("tail")}'

    new, n = pat.subn(_rep, content, count=1)
    return new, n > 0


def _patch_config_template(content: str, site: str, biz_token: str, biz_table: str,
                          base_token: str, table_units: str, table_points: str, table_rules: str,
                          ptype: str, base_url: str, model: str, api_key_env: str,
                          install_dir: Path, sub_plot: str = "") -> str:
    """用 site / biz_token / biz_table / base_token / table_units / table_points / table_rules
    / ptype / base_url / model / api_key_env
    改业务包 config.yaml 模板 (11 个字段)
    BUG 36a (王大人 2026-07-08 14:20 拍板): 新增 ai_provider 4 个嵌套字段 patch,
    否则王大人改大模型版本写到 yaml 还是默认 glm-4.6v
    BUG 37 (王大人 2026-07-10 11:50 拍板): 新增基础表 4 字段 patch (app_token + units/points/rules),
    否则王大人换 base 后 yaml 里还是默认 base (U7BCbPxHeaA9ZLsnXU9cPVSanag)
    v2.6.2: 新增 screenshot.output_dir patch —— 模板里写死 D:\\ai_inspection\\screenshots,
    装到 E 盘的机器上截图目录还指着 D 盘, 程序起来就报"路径不可写"然后反复重启。
    另一条 _write_config_fresh 路径早就用了 install_dir, 偏偏平时不走那条。
    """
    import re
    # v2.7: inspection_unit 整个废弃 —— 身份改成 site_name + sub_plot 两个字段。
    # 老模板里可能还留着这一行，整行删掉，免得升级后 config.yaml 里挂着个死键
    # 让人以为还在起作用。
    content = re.sub(
        r"^[ \t]*inspection_unit:[^\n]*\n",
        "",
        content,
        flags=re.MULTILINE,
    )
    # v2.6: tables.models —— 打开"读远端模型配置"这道闸门。
    # 模板里已有则替换，没有则追加在 orders 那一行之后（保持缩进）。
    # 没有这一行，config.py 里三处 `if not tables.models` 守卫会让整个特性静默关闭。
    _models_tbl = FEISHU_BASE_TABLES["models"]
    if re.search(r"^[ \t]*models:", content, flags=re.MULTILINE):
        content = re.sub(
            r"(^[ \t]*models:[ \t]*[\"']?)([^\"'\n]*)([\"']?[ \t]*$)",
            rf"\g<1>{_models_tbl}\g<3>",
            content,
            flags=re.MULTILINE,
        )
    else:
        content = re.sub(
            r"^([ \t]*)orders:([ \t]*[\"']?[^\"'\n]*[\"']?[ \t]*)$",
            rf'\g<1>orders:\g<2>\n\g<1>models:  "{_models_tbl}"',
            content,
            count=1,
            flags=re.MULTILINE,
        )

    # v2.7: site_name / sub_plot 统一走下面的 _set_scalar 批量替换。
    # 原来 site_name 有一段专用 patch，它的 else 分支把新行追加在 inspection_unit
    # 之后 —— 那个键 v2.7 已经删了，锚点不存在，else 分支必然静默失效。
    content = re.sub(
        r"(^[ \t]*biz_app_token:[ \t]*[\"']?)([^\"'\n]+)([\"']?[ \t]*$)",
        rf"\g<1>{biz_token}\g<3>",
        content,
        flags=re.MULTILINE,
    )
    content = re.sub(
        r"(^[ \t]*records:[ \t]*[\"']?)([^\"'\n]+)([\"']?[ \t]*$)",
        rf"\g<1>{biz_table}\g<3>",
        content,
        flags=re.MULTILINE,
    )
    # BUG 37 (王大人 2026-07-10 11:50 拍板): 基础表 4 字段 patch
    # - app_token: 用 [^"\']+ (飞书 app_token 是 base64 字符串)
    # - units/points/rules: 用 tbl[A-Za-z0-9]+ (飞书 table_id 必 tbl 开头, 强锚定避免误改)
    # ^ + [ \t]* + 字段名: 避免误改 biz_app_token (含 app_token 子串)
    content = re.sub(
        r"(^[ \t]*app_token:[ \t]*[\"']?)([^\"'\n]+)([\"']?[ \t]*$)",
        rf"\g<1>{base_token}\g<3>",
        content,
        flags=re.MULTILINE,
    )
    content = re.sub(
        r"(^[ \t]*units:[ \t]*[\"']?)(tbl[A-Za-z0-9]+)([\"']?[ \t]*$)",
        rf"\g<1>{table_units}\g<3>",
        content,
        flags=re.MULTILINE,
    )
    content = re.sub(
        r"(^[ \t]*points:[ \t]*[\"']?)(tbl[A-Za-z0-9]+)([\"']?[ \t]*$)",
        rf"\g<1>{table_points}\g<3>",
        content,
        flags=re.MULTILINE,
    )
    content = re.sub(
        r"(^[ \t]*rules:[ \t]*[\"']?)(tbl[A-Za-z0-9]+)([\"']?[ \t]*$)",
        rf"\g<1>{table_rules}\g<3>",
        content,
        flags=re.MULTILINE,
    )
    # BUG 36a: 4 个 ai_provider 嵌套字段 (用 unique value pattern 锚定, 避免误改 logging.level 等)
    content = _patch_ai_provider(content, ptype, base_url, model, api_key_env)

    # ⭐ 用统一替换器兜住带行尾注释的字段（site_name / models 都是这么漏掉的），
    # 并逐项校验 —— patch 失败必须报出来，不能像之前那样静默留着模板里的旧值。
    failed = []
    # 用正斜杠: _set_scalar 会给值加双引号, 而 YAML 双引号里的 \a 是非法转义,
    # 直接写 E:\ai_inspection\... 会让整个 config.yaml 解析失败。
    # Windows 认正斜杠, pathlib 也认。
    shot_dir = str(install_dir / "screenshots").replace("\\", "/")
    # sub_plot 允许为空串（多数地块没拆子地块），但**这一行必须存在** ——
    # 缺了它 v2.7 的 check_config 会拦下启动。模板里已经带了 `sub_plot: ""`。
    fields = [("site_name", site), ("sub_plot", sub_plot), ("output_dir", shot_dir)]
    # models / releases / 业务表：为空 = 该特性关闭。这种情况不去改模板，
    # 免得把模板里本来正确的表 ID 覆盖成空串，静默把特性关掉。
    #
    # ⭐ releases 原来不在这个清单里，而 _write_config_fresh 也漏了它 ——
    # 两条路一起漏，结果所有装出来的机器自动升级和版本上报都是关的。
    # 加新表时记得**两边都要加**：这里和 build_tables_dict()。
    for _key, _val in (
        ("models",        FEISHU_BASE_TABLES.get("models")),
        ("releases",      FEISHU_BASE_TABLES.get("releases")),
        ("roster",        FEISHU_BASE_TABLES.get("roster")),
        ("records",       biz_table or _DEFAULT_BIZ_TABLE_RECORDS),
        ("biz_app_token", biz_token or _DEFAULT_BIZ_APP_TOKEN),
    ):
        if _val:
            fields.append((_key, _val))
    for key, want in fields:
        content, ok = _set_scalar(content, key, want)
        if not ok:
            failed.append(key)
    if failed:
        raise InstallerError(
            "Step 4",
            f"config.yaml 模板里这些字段没能写入: {failed}\n"
            f"   业务包模板可能缺少对应的行，请检查 config.yaml。",
        )
    _verify_patched(content, site, shot_dir, sub_plot)
    return content


def _verify_patched(content: str, site: str, shot_dir: str = "", sub_plot: str = "") -> None:
    """解析 patch 后的 config.yaml，确认关键字段真的写进去了

    WHY: patch 全靠正则，任何一条不匹配都是**静默无操作** —— 装出来的
    config.yaml 会保留模板（开发机）的值，而安装器照样报成功。
    现场就是这么装出一台 site_name 还是 '松云雅苑' 的玉龙湾机器的。
    """
    import yaml as _yaml
    try:
        d = _yaml.safe_load(content) or {}
    except Exception as e:
        raise InstallerError("Step 4", f"patch 后的 config.yaml 不是合法 YAML: {e}")
    problems = []
    if str(d.get("site_name") or "").strip() != site:
        problems.append(f"site_name 期望 {site!r}，实际 {d.get('site_name')!r}")
    # v2.7: inspection_unit 已废弃，改校验 sub_plot。
    # 值可以是空串，但**键必须在** —— 缺键说明模板是 v2.6 之前的，
    # 装出来的机器起来会一个点位都拉不到。
    if "sub_plot" not in d:
        problems.append("config.yaml 里没有 sub_plot 键（业务包模板太旧？）")
    elif str(d.get("sub_plot") or "").strip() != sub_plot.strip():
        problems.append(f"sub_plot 期望 {sub_plot!r}，实际 {d.get('sub_plot')!r}")
    if shot_dir:
        got = str((d.get("screenshot") or {}).get("output_dir") or "")
        if got.replace("\\", "/").rstrip("/") != shot_dir.rstrip("/"):
            problems.append(f"screenshot.output_dir 期望 {shot_dir!r}，实际 {got!r}")
    if problems:
        raise InstallerError(
            "Step 4",
            "config.yaml 写入校验失败（装了也起不来，故中止）:\n   "
            + "\n   ".join(problems),
        )


def _patch_ai_provider(content: str, ptype: str, base_url: str, model: str, api_key_env: str) -> str:
    """BUG 36a (王大人 2026-07-08 14:20 拍板): patch ai_provider 4 个嵌套字段.

    4 个字段分别用各自的 unique value pattern 锚定, 避免误改 logging.level 等其他 type 字段.
    - type:         后跟 7 种已知 type 时改 (BUG 38 放宽: zhipu/tongyi/doubao/wenxin/deepseek/openai/custom)
    - base_url:     后跟 http(s):// 时改
    - model:        后跟 glm-/deepseek-/gpt-/qwen- 时改
    - api_key_env:  后跟 ZHIPU_KEY/TONGYI_KEY/WENXIN_KEY/DOUBAO_KEY/OPENAI_KEY/DEEPSEEK_KEY/QWEN_KEY/CUSTOM_KEY 时改

    王大人 2026-07-10 13:52 拍板 (BUG 38): type 限制 7 种, 都靠 BUG 38b custom fallback 跑
    (原只接 5 种, 错: deepseek/qwen/openai/custom 业务代码不支持, 现通过 fallback 都能跑)
    """
    import re
    # type: 匹配 7 种已知 type (zhipu/tongyi/doubao/wenxin + deepseek/openai/custom)
    content = re.sub(
        r"(^[ \t]*type:[ \t]*[\"']?)(zhipu|tongyi|doubao|wenxin|deepseek|openai|custom)([\"']?[ \t]*$)",
        rf"\g<1>{ptype}\g<3>",
        content,
        flags=re.MULTILINE,
    )
    # base_url: 只匹配 http(s):// 开头 (默认模板唯一)
    content = re.sub(
        r"(^[ \t]*base_url:[ \t]*[\"']?)(https?://[^\s\"'\n]+)([\"']?[ \t]*$)",
        rf"\g<1>{base_url}\g<3>",
        content,
        flags=re.MULTILINE,
    )
    # model: 匹配 glm-/deepseek-/gpt-/qwen- 开头 (case-insensitive, 业务包模板有 GLM-4.6V / glm-4.6v 都接)
    content = re.sub(
        r"(^[ \t]*model:[ \t]*[\"']?)([gG][lL][mM]-[a-zA-Z0-9.\-]+|[dD][eE][eE][pP][sS][eE][eE][kK]-[a-zA-Z0-9.\-]+|[gG][pP][tT]-[a-zA-Z0-9.\-]+|[qQ][wW][eE][nN]-[a-zA-Z0-9.\-]+)([\"']?[ \t]*$)",
        rf"\g<1>{model}\g<3>",
        content,
        flags=re.MULTILINE,
    )
    # api_key_env: 匹配 ZHIPU_KEY/TONGYI_KEY/WENXIN_KEY/DOUBAO_KEY/OPENAI_KEY/DEEPSEEK_KEY/QWEN_KEY/CUSTOM_KEY (含 _数字后缀)
    # BUG 38 (王大人 7/10 13:52 拍板): 增 TONGYI/WENXIN/DOUBAO/CUSTOM 4 种, 覆盖 6 厂商
    content = re.sub(
        r"(^[ \t]*api_key_env:[ \t]*[\"']?)(ZHIPU_KEY(?:_\d+)?|TONGYI_KEY(?:_\d+)?|WENXIN_KEY(?:_\d+)?|DOUBAO_KEY(?:_\d+)?|OPENAI_KEY(?:_\d+)?|DEEPSEEK_KEY(?:_\d+)?|QWEN_KEY(?:_\d+)?|CUSTOM_KEY(?:_\d+)?)([\"']?[ \t]*$)",
        rf"\g<1>{api_key_env}\g<3>",
        content,
        flags=re.MULTILINE,
    )
    return content


def _write_config_fresh(installer_self, cfg_path, site, biz_token, biz_table,
                        base_token, table_units, table_points, table_rules,
                        ptype, base_url, model, api_key_env, sub_plot=""):
    """备用: 用 installer 字段重写 config.yaml (尽量不用)
    BUG 37 (王大人 2026-07-10 11:50 拍板): 基础表 4 字段从 UI 读, 不再硬编码 FEISHU_BASE_*
    """
    cfg = {
        "feishu": {
            "app_token": base_token,
            "biz_app_token": biz_token,
            "app_id_env": "FEISHU_APP_ID",
            "app_secret_env": "FEISHU_APP_SECRET",
            "tables": build_tables_dict(table_units, table_points,
                                        table_rules, biz_table),
            "http_timeout_sec": 15,
            "max_retries": 3,
        },
        "site_name": site,                    # v2.7 标准地块
        "sub_plot": sub_plot,                 # v2.7 子地块（空 = 无子地块）
        "ai_provider": {
            "type": ptype, "api_key_env": api_key_env, "base_url": base_url, "model": model,
            "qpm_limit": 60, "max_concurrency": 8, "max_retries": 3,
            "retry_backoff": [1, 2, 4], "request_timeout_sec": 30,
        },
        "screenshot": {
            "source": "camera",
            "output_dir": str(installer_self.install_dir / "screenshots"),
            "quality": 2, "timeout_sec": 10,
            "max_consecutive_failures": 3, "screenshot_region": None,
        },
        "schedule": {
            "interval_minutes": 10, "cycle_window_sec": 60,
            "default_point_freq_sec": 300, "min_point_freq_sec": 10,
        },
        "notifier": {"enabled": False, "webhook_url_env": "FEISHU_WEBHOOK_URL"},
        "logging": {"level": "INFO", "file": "logs/app.log", "max_size_mb": 100, "backup_count": 10},
    }
    with open(cfg_path, "w", encoding="utf-8") as f:
        f.write("# AI 视频智能巡检系统 - 配置文件 (v" + INSTALLER_VERSION + ")\n")
        f.write("# ⚠️ 由安装器自动生成, 如需修改请重新运行 EXE\n\n")
        yaml.safe_dump(cfg, f, allow_unicode=True, sort_keys=False, default_flow_style=False)
