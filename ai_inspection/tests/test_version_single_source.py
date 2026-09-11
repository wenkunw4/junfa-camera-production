"""版本号唯一来源：VERSION 文件

改这个之前先读一遍历史：installer_core / installer_ui / installer_nssm /
config.yaml 一度各写各的版本号，结果全都停在 2.5.8 没人同步。
v2.6 把**安装器那一侧**收到了 installer_constants.APP_VERSION，
但运行时的 src.__version__ 仍然是另一份，而且没有任何地方引用它 ——
跑着的进程连自己的版本号都报不出来。

v2.7 的自动升级要靠版本号做两件事：决定升不升，以及验证新服务真的起来了。
所以这份唯一性现在是**功能前提**，不再只是整洁问题。
"""
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _version_file() -> str:
    return (ROOT / "VERSION").read_text(encoding="utf-8").strip()


def _load(rel: str, name: str):
    """按**文件路径**导入，不走 sys.path

    installer/ 和 deploy/ 下各有一份 installer_constants.py，两者都会被加进
    sys.path，`import installer_constants` 取到哪一份取决于导入顺序 ——
    症状是"单跑这个文件全绿、全量跑就 ImportError"。测试必须点名要哪一份。
    """
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_version_file_is_semver() -> None:
    assert re.fullmatch(r"\d+\.\d+\.\d+", _version_file())


def test_runtime_version_matches_file() -> None:
    from src import __version__
    assert __version__ == _version_file()


@pytest.mark.parametrize("rel", [
    "installer/installer_constants.py",
    "deploy/installer_constants.py",     # 第二份副本，同样必须对得上
])
def test_installer_version_matches_file(rel: str) -> None:
    mod = _load(rel, "_ic_" + rel.split("/")[0])
    assert mod.APP_VERSION == _version_file()


def test_runtime_and_installer_agree() -> None:
    """两侧各有硬编码兜底（打包后路径不同），兜底值也必须同步"""
    from src import __version__
    ic = _load("installer/installer_constants.py", "_ic_installer")
    assert __version__ == ic.APP_VERSION


@pytest.mark.parametrize("rel", [
    "src/__init__.py",
    "installer/installer_constants.py",
    "installer/installer_nssm.py",
])
def test_hardcoded_fallbacks_are_current(rel: str) -> None:
    """兜底常量漂了不会立刻报错，只会在打包后悄悄装出一个版本号错的包"""
    text = (ROOT / rel).read_text(encoding="utf-8")
    ver = _version_file()
    found = re.findall(r'"(\d+\.\d+\.\d+)"', text)
    stale = [v for v in found if v != ver]
    assert not stale, f"{rel} 里有过期的版本号字面量: {stale}（当前 {ver}）"


@pytest.mark.parametrize("rel", [
    "installer/installer.iss",
    "installer/AiInspection_Setup.iss",
    "deploy/service_monitor_web.py",
])
def test_no_stale_versions_in_non_python_artifacts(rel: str) -> None:
    """Inno 脚本和监控页没法 import Python 常量，只能写死 —— 发版时要一起改"""
    text = (ROOT / rel).read_text(encoding="utf-8", errors="replace")
    ver = _version_file()
    # 前后都不能挨着数字或点 —— 这样 127.0.0.1 / 0.0.0.0 这类 IP 不会被
    # 当成版本号，而 v2.5.10 / AppVersion=2.5.10 / _v2.5.10 都能抓到。
    found = re.findall(r"(?<![\d.])(\d+\.\d+\.\d+)(?![\d.])", text)
    stale = [v for v in found if v != ver]
    assert not stale, f"{rel} 里有过期的版本号: {sorted(set(stale))}（当前 {ver}）"


def test_startup_logs_version() -> None:
    """deploy/apply_update.py 的验证靠 grep 「启动 v<版本>」判断新服务
    是不是真起来了（只看 sc query 判不出崩溃重启循环）。这行没了升级就瞎了。"""
    text = (ROOT / "main.py").read_text(encoding="utf-8")
    assert '"启动 v%s' in text
    updater = (ROOT / "deploy" / "apply_update.py").read_text(encoding="utf-8")
    assert 'f"启动 v{version}"' in updater


# ─── 升级包必须自带 VERSION ─────────────────────────────────

def test_version_is_in_business_package_manifest() -> None:
    """deploy/apply_update.py 会校验包里的 VERSION 等于目标版本。
    VERSION 不在 _BIZ_ITEMS 里的话，**每一次远程升级**都会卡在
    「包里的 VERSION 对不上」这一步 —— 而且只有真升级时才会发现。"""
    build = _load("installer/build.py", "_build_mod")
    assert "VERSION" in build._BIZ_ITEMS


def test_upgrade_package_is_zip_not_tarball() -> None:
    """两种格式各有各的消费方，别指望一个文件通吃：
    tar.gz 给安装器装机内置用，zip 给远程升级用（main 和 apply_update.cmd
    都是 zipfile 解包）。"""
    main_py = (ROOT / "main.py").read_text(encoding="utf-8")
    assert "zipfile.ZipFile" in main_py
    cmd = (ROOT / "deploy" / "apply_update.cmd").read_text(encoding="utf-8")
    assert "zipfile" in cmd
    build = _load("installer/build.py", "_build_mod")
    assert hasattr(build, "make_upgrade_zip")
