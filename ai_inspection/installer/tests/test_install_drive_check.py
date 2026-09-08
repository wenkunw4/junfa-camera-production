# -*- coding: utf-8 -*-
"""安装盘符存在性检查

现场部分机器没有 D 盘，而安装器默认值是 D:\\ai_inspection\\。
之前直接往下走会在 8 步流程里以各种难懂的方式失败（解压失败 / 写配置失败），
现场看不出根因是"盘不存在"。

设计上刻意**不自动改到 C 盘**：装在哪个盘是运维的决定 —— C 盘可能是小容量
SSD、可能有磁盘配额、可能被组策略限制。代码只负责把问题和可选项讲清楚。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

INSTALLER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(INSTALLER_DIR))

import installer_core as ic  # noqa: E402


# ─── 盘符解析（跨平台可测）──────────────────────────────────


@pytest.mark.parametrize("path, expect", [
    ("D:\\ai_inspection\\", "D:"),
    ("D:\\ai_inspection", "D:"),
    ("c:/ai_inspection", "C:"),          # 小写 + 正斜杠都要认
    ("E:\\x\\y", "E:"),
    ("Z:", "Z:"),
])
def test_parse_drive(path: str, expect: str) -> None:
    assert ic.parse_windows_drive(path) == expect


@pytest.mark.parametrize("path", [
    "\\\\server\\share\\ai",   # UNC：有 drive 但不是盘符
    "/opt/ai_inspection",      # POSIX 绝对路径
    "ai_inspection",           # 相对路径
    "",
])
def test_parse_drive_non_drive_paths(path: str) -> None:
    """非盘符路径必须返回空串，交给后续的磁盘空间预检处理"""
    assert ic.parse_windows_drive(path) == ""


def test_parse_drive_uses_windows_semantics_on_any_os() -> None:
    """⭐ 必须用 PureWindowsPath：Path 在 macOS/Linux 上是 PosixPath，
    解析不出 D:\\ 的盘符，会让整个检查在开发机上静默失效、测不出来。"""
    assert ic.parse_windows_drive("D:\\x") == "D:"


# ─── 检查结果 ───────────────────────────────────────────────


def test_non_drive_path_passes_through() -> None:
    """相对路径 / POSIX 路径直接放行，不误拦"""
    ok, drive, _ = ic.check_install_drive("/opt/ai_inspection")
    assert ok is True and drive == ""


@pytest.mark.skipif(os.name == "nt", reason="仅在非 Windows 上验证放行行为")
def test_windows_path_passes_on_non_windows() -> None:
    """在 macOS/Linux 上跑安装器（开发/测试）时不应被盘符检查拦住"""
    ok, drive, _ = ic.check_install_drive("D:\\ai_inspection\\")
    assert ok is True and drive == "D:"


@pytest.mark.skipif(os.name != "nt", reason="仅 Windows")
def test_existing_drive_is_ok_on_windows() -> None:
    ok, drive, avail = ic.check_install_drive("C:\\ai_inspection\\")
    assert ok is True and drive == "C:" and "C:" in avail


@pytest.mark.skipif(os.name != "nt", reason="仅 Windows")
def test_missing_drive_is_blocked_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """盘不存在时必须返回 False，并给出实际可用盘符供用户选择"""
    monkeypatch.setattr(ic.Path, "exists", lambda self: False)
    ok, drive, _ = ic.check_install_drive("Q:\\ai_inspection\\")
    assert ok is False and drive == "Q:"


def test_available_drives_is_empty_off_windows() -> None:
    if os.name != "nt":
        assert ic.list_available_drives() == []


# ─── 顺序不变量 ─────────────────────────────────────────────


def test_drive_check_runs_before_disk_space_check() -> None:
    """⭐ 盘符检查必须排在空间预检之前

    空间预检对异常是"警告但放行"，而盘不存在时 shutil.disk_usage 正好抛异常，
    顺序反了就会一路装到解压那步才失败 —— 正是这次现场踩的坑。
    """
    src = (INSTALLER_DIR / "installer_ui.py").read_text(encoding="utf-8")
    i_drive = src.index("if not self.check_install_drive():")
    i_space = src.index("if not self.check_disk_space():")
    assert i_drive < i_space, "check_install_drive 必须在 check_disk_space 之前调用"


def test_does_not_silently_switch_to_c_drive() -> None:
    """⭐ 明确不自动改盘：装在哪由运维决定，代码只提示"""
    src = (INSTALLER_DIR / "installer_ui.py").read_text(encoding="utf-8")
    block = src[src.index("def check_install_drive(self)"):
                src.index("def check_disk_space(self)")]
    assert "setText(" not in block, "检查方法不应改写用户填的安装目录"
