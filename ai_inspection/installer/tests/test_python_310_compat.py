# -*- coding: utf-8 -*-
"""
Python 3.10.2 兼容性测试
=========================
角色: 金柱 (全栈开发)
日期: 2026-07-02

王大人 2026-07-02 01:21 拍板改用 Python 3.10.2 (兼容老 OS 小区电脑)
本测试验证: 教程/README/build.py/requirements.txt 的 Python 版本号一致
"""

import re
from pathlib import Path


def test_python_version_compat():
    """验证 README/教程/build.py 的 Python 版本一致"""
    # 读教程
    guide = Path("installer/docs/BUILD_EXE_GUIDE.md").read_text(encoding="utf-8")
    assert "3.10.2" in guide, "教程 BUILD_EXE_GUIDE.md 必须提到 3.10.2"
    # 关键下载链接必须是 3.10.2
    assert "python-3.10.2-embed-amd64.zip" in guide, "教程里下载链接必须是 3.10.2"
    assert "python-3.12-4-embed-amd64.zip" not in guide, "教程不能有 3.12.4 的下载链接"

    # 读 README
    readme = Path("installer/deploy/README.md").read_text(encoding="utf-8")
    assert "3.10.2" in readme, "deploy/README.md 必须提到 3.10.2"
    assert "python-3.10.2-embed-amd64.zip" in readme, "README 里文件路径必须是 3.10.2"
    assert "python-3.12-embed-amd64.zip" not in readme, "README 不能有 3.12 文件名"

    # 读 build.py — 检查关键路径/文件名, 不检查注释
    build = Path("installer/build.py").read_text(encoding="utf-8")
    assert "3.10.2" in build, "build.py 资源文件名必须用 3.10.2"
    # 文件名不能是 3.12
    assert "python-3.12-embed-amd64.zip" not in build, "build.py 不能引用 3.12 资源文件"
    assert "python-3.12-4-embed-amd64.zip" not in build, "build.py 不能引用 3.12.4 资源文件"


def test_requirements_python_310():
    """验证 requirements.txt 锁定 Python 3.10 兼容版本"""
    reqs = Path("installer/requirements.txt").read_text(encoding="utf-8")
    # PyQt5 5.15.10 支持 Python 3.10
    assert "PyQt5==5.15.10" in reqs, "PyQt5 必须锁 5.15.10 (3.10 兼容)"
    # cryptography 42.x 支持 Python 3.10
    assert "cryptography==42.0.5" in reqs, "cryptography 必须锁 42.0.5 (3.10 兼容)"
    # pywin32 仅 Windows, 需 sys_platform 标记
    assert "pywin32" in reqs, "pywin32 必须在 (Windows 集成用)"
    # pyinstaller 3.10 兼容
    assert "pyinstaller" in reqs, "pyinstaller 必须在"
    # 验证 3.10.2 注释
    assert "3.10.2" in reqs, "requirements.txt 需注明验证 3.10.2 兼容"


def test_build_py_version_assertion():
    """验证 build.py 的版本断言使用 (3, 10) 范围检查"""
    build = Path("installer/build.py").read_text(encoding="utf-8")
    # 必须是范围检查 (3, 10) 到 (3, 11), 防止装错 3.11 / 3.12
    assert "sys.version_info >= (3, 10)" in build, "build.py 必须检查 >= 3.10"
    assert "sys.version_info < (3, 11)" in build, "build.py 必须限制 < 3.11 (即 3.10.x)"
    # 不能是单值检查
    assert "== (3, 10)" not in build, "build.py 不能用 == (3, 10), 应是范围检查"


def test_changelog_exists():
    """验证 CHANGELOG.md 存在且记录 3.10.2 变更"""
    changelog = Path("installer/CHANGELOG.md")
    assert changelog.exists(), "CHANGELOG.md 必须存在"
    content = changelog.read_text(encoding="utf-8")
    assert "3.10.2" in content, "CHANGELOG 必须记录 3.10.2 变更"
    assert "0.2.1" in content, "CHANGELOG 必须有 0.2.1 版本号"
