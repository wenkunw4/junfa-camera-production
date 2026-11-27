# -*- coding: utf-8 -*-
"""
PyInstaller 打包脚本
====================
角色: 金柱 (全栈开发)
日期: 2026-07-01

把 installer_ui.py 打成单文件 EXE (含 PyQt5 + cryptography)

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
  dist/installer_ui.exe                        PyInstaller 原始产物, Inno Setup 的 .iss 认这个名字
  dist/ai_inspection_installer_v<版本>.exe     发给现场的成品, 文件名自带版本号
"""

from __future__ import annotations

import os
import sys
import shutil
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent

sys.path.insert(0, str(HERE))
from installer_constants import APP_VERSION   # noqa: E402  版本号唯一来源

# 发给现场的成品名。带版本号是为了让人拿到文件就知道是哪一版 —— 之前全叫
# installer_ui.exe，现场同时存着几版根本分不清，只能靠文件日期猜。
# 用 ASCII 不用中文: 打包链路上 PyInstaller --name、PowerShell 校验、
# artifact 上传三处都碰这个字符串, 之前已经被 Windows 的 cp1252 坑过一次。
RELEASE_EXE_NAME = f"ai_inspection_installer_v{APP_VERSION}.exe"

# Windows 上 Python 的 stdout 默认走 cp1252/GBK，本文件里的中文 print 会直接
# 抛 UnicodeEncodeError 把打包中断（GitHub Actions runner 上实测如此）。
# 在这里兜住，手动在 Windows 上跑 build.py 时同样有效。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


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


# ── 离线全包资产 ────────────────────────────────────
#
# 两种发布形态共用同一份代码，只差一个 --offline 开关：
#   offline : 业务包 + wheels + ffmpeg 全部塞进 EXE → U 盘拷过去双击即装
#   默认    : 只打安装器 → EXE 小，业务包走 URL 下载
#
# 离线形态下 installer_core 的三级取包会在**第一级**命中内置业务包，
# 完全不尝试 URL —— 这点很关键，URL 超时 300 秒，断网现场会像卡死。

#: 业务包里要带的东西（tests/docs 不进生产包）
#: ⭐ VERSION 必须在：deploy/apply_update.py 会校验包里的 VERSION 与目标版本
#: 一致，缺了它每次远程升级都会在"包里的 VERSION 对不上"这一步被拒。
_BIZ_ITEMS = ["main.py", "VERSION", "config.yaml", "requirements.txt",
              "src", "deploy", "ffmpeg"]

#: 绝不能进包的东西
_BIZ_EXCLUDE_NAMES = {
    ".env", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "venv", ".venv", "logs", "screenshots", "bad_responses",
    "ffprobe.exe",          # 83MB，代码里从未调用过
    "_secrets.py",
}
#: 历史副本保护规则（src/ 中旧副本已清理，保留过滤防止后续误打包）
_BIZ_EXCLUDE_PATTERNS = ("- 副本", "副本.py", ".0626.", " 0629", "inspector1.py",
                         "inspector2.py", "inspector3.py", "inspector4.py",
                         "feishu_api1.py", "feishu_business1.py")


def _biz_files() -> list[tuple[Path, str]]:
    """业务包要收的 (绝对路径, 包内路径) 列表 —— tar 和 zip 两条路共用"""
    out: list[tuple[Path, str]] = []
    for item in _BIZ_ITEMS:
        src = PROJECT_ROOT / item
        if not src.exists():
            print(f"  ⚠️ 业务包缺少 {item}")
            continue
        if src.is_file():
            out.append((src, item))
            continue
        for f in sorted(src.rglob("*")):
            if f.is_dir() or _skip(f):
                continue
            if any(_skip(p) for p in f.relative_to(PROJECT_ROOT).parents if p.name):
                continue
            out.append((f, str(f.relative_to(PROJECT_ROOT))))
    return out


def make_upgrade_zip(dest: Path, version: str | None = None) -> Path:
    """打 v2.7 远程升级包（zip + sha256）

    WHY 是 zip 而不是安装器内置的 tar.gz：
      main._maybe_self_upgrade 用 zipfile 解包，apply_update.cmd 也是。
      两种格式各有各的消费方，别指望一个文件通吃 ——
      tar.gz 给安装器装机用，zip 给远程升级用。

    产物直接就是「版本发布表」那三列要填的东西：
      目标版本 = VERSION 的内容
      安装包URL = 把这个 zip 传到某处后的直链
      SHA256   = 同名 .sha256 文件里的值
    """
    import hashlib
    import zipfile as _zip

    version = version or (PROJECT_ROOT / "VERSION").read_text(encoding="utf-8").strip()
    dest.mkdir(parents=True, exist_ok=True)
    out = dest / f"ai_inspection_{version}.zip"
    if out.exists():
        out.unlink()

    files = _biz_files()
    with _zip.ZipFile(out, "w", _zip.ZIP_DEFLATED, compresslevel=6) as zf:
        for src, arc in files:
            zf.write(src, arcname=arc)

    digest = hashlib.sha256(out.read_bytes()).hexdigest()
    sha_file = out.with_suffix(".zip.sha256")
    sha_file.write_text(f"{digest}  {out.name}\n", encoding="utf-8")

    print(f"  ✅ 升级包: {out.name} "
          f"({out.stat().st_size / 1024 / 1024:.1f} MB, {len(files)} 个文件)")
    print(f"     SHA256: {digest}")
    print(f"     → 填进「版本发布表」: 目标版本={version} / SHA256=上面这串 / "
          f"安装包URL=把 zip 传上去之后的直链")
    return out


def _skip(path: Path) -> bool:
    if path.name in _BIZ_EXCLUDE_NAMES:
        return True
    return any(pat in path.name for pat in _BIZ_EXCLUDE_PATTERNS)


def make_business_tarball(dest: Path) -> Path:
    """把业务代码打成 tar.gz（EXE 内置用）"""
    import tarfile
    from installer_constants import BIZ_PKG_NAME
    dest.mkdir(parents=True, exist_ok=True)
    out = dest / BIZ_PKG_NAME
    if out.exists():
        out.unlink()
    files = _biz_files()
    with tarfile.open(out, "w:gz") as tf:
        for src, arc in files:
            tf.add(src, arcname=arc)
    print(f"  ✅ 业务包: {out.name} "
          f"({out.stat().st_size / 1024 / 1024:.1f} MB, {len(files)} 个文件)")
    return out


def download_wheels(dest: Path) -> Path | None:
    """为目标机器（Windows / CPython 3.10）预下载依赖 wheel

    注意用的是 --platform win_amd64 --python-version 310，所以在 macOS /
    Linux 的构建机上也能准备 Windows 的 wheel。
    """
    dest.mkdir(parents=True, exist_ok=True)
    if any(dest.glob("pip-*.whl")) and len(list(dest.glob("*.whl"))) > 5:
        print(f"  ✅ wheels 已存在: {dest}")
        return dest
    req = PROJECT_ROOT / "requirements.txt"
    base = [sys.executable, "-m", "pip", "download", "-d", str(dest),
            "--platform", "win_amd64", "--python-version", "310",
            "--only-binary=:all:"]
    # ⭐ pip 自身也要带：embeddable python 不含 pip，而 get-pip.py 需要联网
    #    才能取到 pip。pip 的 wheel 本身是可执行 zip，装机时直接从里面
    #    引导即可，全程不碰网络（现场断网实测踩过这个坑）。
    for label, args in (("pip 引导包", ["pip", "setuptools", "wheel"]),
                        ("业务依赖", ["-r", str(req)])):
        print(f"  ⬇️  下载 {label}…")
        r = subprocess.run(base + args, capture_output=True, text=True)
        if r.returncode != 0:
            print(f"  ⚠️ {label} 下载失败，离线安装将回落在线镜像:\n{r.stderr[-400:]}")
            return None
    total = sum(f.stat().st_size for f in dest.glob("*.whl")) / 1024 / 1024
    print(f"  ✅ wheels: {len(list(dest.glob('*.whl')))} 个, {total:.1f} MB")
    return dest


def build(debug: bool = False, onedir: bool = False, offline: bool = False):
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

    if offline:
        print()
        print("=" * 60)
        print("Step 1.5/5: 准备离线全包资产...")
        print("=" * 60)
        make_business_tarball(HERE / "_offline")
        download_wheels(HERE / "_offline" / "wheels")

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

    # add-data 用 src:dst 格式, Windows 是分号, Linux 是冒号
    sep = ";" if os.name == "nt" else ":"

    # 业务包：必须落到 _MEIPASS/ai_inspection/ 下，与 installer_core
    # _find_business_package() 的第一个候选目录对齐（此前两边路径对不上，
    # 内置这条路一直是断的）。
    from installer_constants import BIZ_PKG_NAME
    biz_pkg = HERE / "_offline" / BIZ_PKG_NAME
    if biz_pkg.exists():
        add_data.append(f"{biz_pkg}{sep}ai_inspection")
        print(f"  ✅ 内置业务包: {biz_pkg.name} "
              f"({biz_pkg.stat().st_size / 1024 / 1024:.1f} MB)")
    else:
        print("  ℹ️ 未内置业务包（分离形态）— 装机时走 URL 下载")

    # 版本号唯一来源：打包后 installer_constants._read_app_version() 从
    # _MEIPASS 找它。漏打的话会静默退回硬编码兜底，装出来的包版本号是错的。
    version_file = HERE.parent / "VERSION"
    if version_file.exists():
        add_data.append(f"{version_file}{sep}.")
        print(f"  ✅ 版本号文件: VERSION ({version_file.read_text().strip()})")
    else:
        print("  ⚠️ 找不到 VERSION，安装器将退回硬编码版本号")

    # 离线 wheels
    wheels = HERE / "_offline" / "wheels"
    if wheels.is_dir() and any(wheels.glob("*.whl")):
        add_data.append(f"{wheels}{sep}wheels")
        print(f"  ✅ 内置 wheels: {len(list(wheels.glob('*.whl')))} 个")
    else:
        print("  ℹ️ 未内置 wheels — 装机时 pip 走在线镜像")

    # get-pip.py（embeddable python 缺 pip 时用）
    get_pip = HERE / "deploy" / "get-pip.py"
    if get_pip.exists():
        add_data.append(f"{get_pip}{sep}deploy")
        print(f"  ✅ get-pip.py")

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
        # 仓库里没带 upx，传一个不存在的 --upx-dir 会让 PyInstaller 报警告；
        # 目录不在就直接 --noupx，少一个不确定因素。
        "--noupx" if (debug or not (HERE / "upx").is_dir()) else "--upx-dir=upx",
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

    # 5. 产出带版本号的成品
    print()
    print("=" * 60)
    print("Step 5/5: 产出带版本号的成品...")
    print("=" * 60)

    src_dist = HERE / "dist" / "installer_ui.exe"
    if not src_dist.exists():
        print(f"  ❌ 找不到 {src_dist}")
        sys.exit(1)

    # 保留 installer_ui.exe 原名: installer.iss / AiInspection_Setup.iss 认它,
    # 改名会让那条 Inno Setup 封装链路直接断掉。成品另存一份带版本号的。
    dst_dist = HERE / "dist" / RELEASE_EXE_NAME
    shutil.copy2(src_dist, dst_dist)
    size_mb = dst_dist.stat().st_size / 1024 / 1024
    print(f"  ✅ {dst_dist} ({size_mb:.1f} MB)")
    print(f"  ✅ {src_dist} (原名保留, 给 Inno Setup 用)")
    print()
    print("=" * 60)
    print(f"🎉 打包完成! {dst_dist}")
    print(f"   大小: {size_mb:.1f} MB")
    print("=" * 60)


if __name__ == "__main__":
    # ── v2.7 升级包：只打 zip，不碰 PyInstaller ──────────────
    # 单独一条路是因为它**跨平台**：升级包就是一堆 .py + ffmpeg，
    # mac/Linux 上都能打。而 EXE 必须在 Windows 上打（PyInstaller 不能交叉编译），
    # 把两件事绑在一起会让"发个升级包"也必须找台 Windows 机器。
    if "--upgrade-zip" in sys.argv:
        out_dir = PROJECT_ROOT / "releases"
        make_upgrade_zip(out_dir)
        sys.exit(0)

    # 强制要求 Python 3.10.x (兼容老 OS 小区电脑, 3.12 部分 Win7 装不上)
    assert sys.version_info >= (3, 10) and sys.version_info < (3, 11), (
        f"需要 Python 3.10.x, 当前是 {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    )
    debug = "--debug" in sys.argv
    onedir = "--onedir" in sys.argv
    offline = "--offline" in sys.argv
    build(debug=debug, onedir=onedir, offline=offline)
