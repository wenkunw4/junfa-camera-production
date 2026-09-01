# -*- coding: utf-8 -*-
"""
PyInstaller 打包脚本
====================
角色: 金柱 (全栈开发)
日期: 2026-07-01

把 installer_ui.py 打成单文件 EXE (含 PyQt5 + cryptography)
给 Inno Setup 调用, 拷到 dist/installer_ui.exe

打包前准备:
  1. pip install pyinstaller pyqt5 cryptography pywin32
  2. 把 业务包 放到 ../releases/ai_inspection/20260701_final/
  3. 把 python-3.10.2-embed-amd64.zip 放到 deploy/
  4. 把 nssm.exe 放到 deploy/ 或 deploy/nssm-2.24/x64/
  5. 把 icon 放到 assets/installer.ico

打包:
  python build.py        # 默认打 installer_ui.py
  python build.py --debug  # 不压缩, 方便调试

跨平台编译 (Linux → Windows EXE):
  用 Wine 跑 (银柱架构 §10.1 风险点 1):
    wine ~/.wine/drive_c/Python310/python.exe -m pip install pyinstaller pyqt5 ...
    wine ~/.wine/drive_c/Python310/python.exe -m PyInstaller installer.spec

输出:
  dist/installer_ui.exe (单文件, ~30MB, UPX 压后 ~20MB)
"""

import os
import sys
import shutil
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent


# ── 凭证注入（不入版本库）────────────────────────────
#
# WHY: installer_constants.py 在版本库里，硬编码飞书凭证等于明文提交。
#      改为打包时从构建机的环境变量生成 _secrets.py，值只存在于构建机与
#      产出的 exe 内。_secrets.py 已在 .gitignore 中。
_SECRET_ENVS = ("APP_ID", "APP_SECRET")


def write_secrets() -> bool:
    """从环境变量生成 installer/_secrets.py；返回是否拿到了全部凭证"""
    values = {
        name: os.environ.get(f"AI_INSPECTION_{name}", "").strip()
        for name in _SECRET_ENVS
    }
    missing = [n for n, v in values.items() if not v]
    target = HERE / "_secrets.py"
    body = [
        "# -*- coding: utf-8 -*-",
        '"""打包时由 build.py 从环境变量生成 —— 不要提交，不要手改。"""',
        "",
    ]
    for name, val in values.items():
        body.append(f"{name} = {val!r}")
    target.write_text("\n".join(body) + "\n", encoding="utf-8")
    if missing:
        print(f"  ⚠️  未设置环境变量: {', '.join('AI_INSPECTION_' + m for m in missing)}")
        print("      打出的 EXE 里对应字段将留空，需安装人员现场手填。")
        print("      要预填请先: export AI_INSPECTION_APP_ID=... AI_INSPECTION_APP_SECRET=...")
        return False
    print(f"  ✅ 凭证已注入 {target.name}（{', '.join(values)}）")
    return True


def build(debug: bool = False, onedir: bool = False):
    """跑 PyInstaller 打包"""
    # 1. 检查依赖
    print("=" * 60)
    print("Step 1/5: 检查依赖...")
    print("=" * 60)
    try:
        import PyInstaller
        print(f"  ✅ PyInstaller {PyInstaller.__version__}")
    except ImportError:
        print("  ❌ PyInstaller 没装, 请: pip install pyinstaller")
        sys.exit(1)

    write_secrets()

    for mod in ["PyQt5", "cryptography"]:
        try:
            __import__(mod)
            print(f"  ✅ {mod}")
        except ImportError:
            print(f"  ❌ {mod} 没装, 请: pip install {mod}")

    # 2. 准备资源路径
    print()
    print("=" * 60)
    print("Step 2/5: 准备资源路径...")
    print("=" * 60)

    add_data = []

    # 业务包 (add-data 用 src:dst 格式, Windows 是分号, Linux 是冒号)
    sep = ";" if os.name == "nt" else ":"
    business_pkg_dir = PROJECT_ROOT / "releases" / "ai_inspection" / "20260701_final"
    if business_pkg_dir.exists():
        add_data.append(f"{business_pkg_dir}{sep}ai_inspection_20260701_final")
        print(f"  ✅ 业务包: {business_pkg_dir}")
    else:
        print(f"  ⚠️ 业务包目录不存在: {business_pkg_dir}")
        print(f"     打包后会用源码模式 fallback (开发用)")

    # Python embed (3.10.2, 兼容 Win7/8/10/11 老 OS 小区电脑)
    py_embed = HERE / "deploy" / "python-3.10.2-embed-amd64.zip"
    if py_embed.exists():
        add_data.append(f"{py_embed}{sep}python")
        print(f"  ✅ Python embed: {py_embed}")
    else:
        print(f"  ⚠️ Python embed 不存在: {py_embed}")

    # NSSM
    nssm = HERE / "deploy" / "nssm.exe"
    if nssm.exists():
        add_data.append(f"{nssm}{sep}.")
        print(f"  ✅ NSSM: {nssm}")
    else:
        nssm_alt = HERE / "deploy" / "nssm-2.24" / "x64" / "nssm.exe"
        if nssm_alt.exists():
            add_data.append(f"{nssm_alt}{sep}.")
            print(f"  ✅ NSSM: {nssm_alt}")
        else:
            print(f"  ⚠️ NSSM 不存在: {nssm}")

    # 图标
    icon_path = HERE / "assets" / "installer.ico"
    icon_arg = []
    if icon_path.exists():
        icon_arg = [f"--icon={icon_path}"]
        print(f"  ✅ Icon: {icon_path}")
    else:
        print(f"  ⚠️ Icon 不存在: {icon_path}")

    # 3. PyInstaller 参数
    print()
    print("=" * 60)
    print("Step 3/5: 准备 PyInstaller 参数...")
    print("=" * 60)

    args = [
        "pyinstaller",
        str(HERE / "installer_ui.py"),
        "--name=installer_ui",
        "--windowed",
        "--noconfirm",
        "--clean",
        "--noupx" if debug else "--upx-dir=upx",  # 调试时不压
        # 排除大模块, 减小体积
        "--exclude-module=tkinter",
        "--exclude-module=unittest",
        "--exclude-module=pydoc",
        "--exclude-module=doctest",
        "--exclude-module=test",
        # 隐式导入 (PyQt5 / cryptography 经常找不到)
        "--hidden-import=cryptography.hazmat.primitives.kdf",
        "--hidden-import=cryptography.hazmat.primitives.kdf.pbkdf2",
        "--hidden-import=cryptography.fernet",
        "--hidden-import=win32com",
        "--hidden-import=win32com.client",
        "--hidden-import=winshell",
        # _secrets 是 build 时生成的，且在 try/except ImportError 里被引用，
        # PyInstaller 静态分析扫不到，必须显式声明
        "--hidden-import=_secrets",
        # 单独 EXE vs 目录
        "--onefile" if not onedir else "--onedir",
    ] + icon_arg

    for ad in add_data:
        args.append(f"--add-data={ad}")

    print(f"  命令预览: {' '.join(args[:6])} ...")

    # 4. 跑 PyInstaller
    print()
    print("=" * 60)
    print("Step 4/5: 跑 PyInstaller (1-3 分钟)...")
    print("=" * 60)

    try:
        result = subprocess.run(args, cwd=HERE, check=True)
        print(f"  ✅ PyInstaller 返回码: {result.returncode}")
    except subprocess.CalledProcessError as e:
        print(f"  ❌ PyInstaller 失败: {e}")
        sys.exit(1)

    # 5. 复制到 dist/ 给 Inno Setup 用
    print()
    print("=" * 60)
    print("Step 5/5: 复制到 dist/ 给 Inno Setup 用...")
    print("=" * 60)

    src_dist = HERE / "dist" / "installer_ui.exe"
    dst_dist = HERE / "dist" / "installer_ui.exe"
    if src_dist.exists():
        dst_dist.parent.mkdir(parents=True, exist_ok=True)
        if src_dist != dst_dist:
            shutil.copy2(src_dist, dst_dist)
        size_mb = dst_dist.stat().st_size / 1024 / 1024
        print(f"  ✅ {dst_dist} ({size_mb:.1f} MB)")
        print()
        print("=" * 60)
        print(f"🎉 打包完成! {dst_dist}")
        print(f"   大小: {size_mb:.1f} MB")
        print(f"   下一步: 跑 Inno Setup 装 installer.iss")
        print("=" * 60)
    else:
        print(f"  ❌ 找不到 {src_dist}")
        sys.exit(1)


if __name__ == "__main__":
    # 强制要求 Python 3.10.x (兼容老 OS 小区电脑, 3.12 部分 Win7 装不上)
    assert sys.version_info >= (3, 10) and sys.version_info < (3, 11), (
        f"需要 Python 3.10.x, 当前是 {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    )
    debug = "--debug" in sys.argv
    onedir = "--onedir" in sys.argv
    build(debug=debug, onedir=onedir)
