# -*- coding: utf-8 -*-
"""
摄像头智能巡检 — NSSM 服务注册模块 (deploy 侧副本)
==========================================
角色: 金柱 (全栈开发)
日期: 2026-07-01

用 NSSM (Non-Sucking Service Manager) 把 main.py 注册成 Windows 服务
24/7 后台运行, 系统重启自动启动。

NSSM 命令参考:
  nssm install <name> <exe> [args]
  nssm set <name> <option> <value>
  nssm start <name>
  nssm stop <name>
  nssm restart <name>
  nssm status <name>
  nssm remove <name> confirm

坑点 (银柱架构 §10.3 PITFALLS):
  - 不用 wmic (Win10 后期版本失效)
  - Start = SERVICE_AUTO_START (重启自动启)
  - AppRotateFiles = 1 + AppRotateBytes = 10MB 日志轮转
  - AppExit Default Restart + AppRestartDelay 5000 (崩溃自动重启)
"""

import os
import sys
import subprocess
import platform
from pathlib import Path


class InstallerNssmError(Exception):
    """NSSM 注册服务失败 (王大人 2026-07-03 09:30 拍板, 不静默吞错)"""
    pass


# Windows 服务名
SERVICE_NAME = "AiInspection"
DISPLAY_NAME = "摄像头智能巡检"
# 版本号从 installer_constants 取（那边读仓库根的 VERSION）。
# 原来这里硬抄了一份，停在 2.7.0 —— 而这串会写进 Windows 服务描述，
# 在 services.msc 里显示给现场运维看，版本对不上非常误导。
try:
    from installer_constants import APP_VERSION as _APP_VERSION
except ImportError:
    _APP_VERSION = "0.0.0"

DESCRIPTION = f"AI 视频智能巡检系统 v{_APP_VERSION} - 24/7 后台"

# 日志滚动: 10MB 单文件, 共保留 5 个
LOG_ROTATE_BYTES = 10485760  # 10MB

# 重启策略
RESTART_DELAY_MS = 5000


def _nssm_path(install_dir: Path) -> Path:
    """找 nssm.exe (王大人 2026-07-03 15:00 拍板: 多路径, _MEIPASS + 业务包)"""
    import sys
    meipass = Path(getattr(sys, "_MEIPASS", "."))
    here = Path(__file__).resolve().parent
    candidates = [
        # ⭐ 先用拷进安装目录的那份：服务注册在哪个 nssm.exe 上，服务的程序路径就是它。
        # 原来 _MEIPASS 排第一 —— 那是安装器解压的临时目录（C:\Users\…\Temp\_MEIxxxx），
        # 2026-10-09 在观云海查到服务程序路径就指着它，临时目录一被清理软件清掉，
        # 服务下次就起不来。
        install_dir / "deploy" / "nssm.exe",
        # 业务包 install_dir/ 根 (兼容老 EXE)
        install_dir / "nssm.exe",
        install_dir / "nssm-2.24" / "x64" / "nssm.exe",
        install_dir / "tools" / "nssm.exe",
        # EXE 内置 (build.py 把 deploy/nssm.exe 打到 _MEIPASS/.)：安装目录里没有时才用
        meipass / "nssm.exe",
        # 开发模式: installer/nssm.exe
        here / "nssm.exe",
        here / "nssm-2.24" / "x64" / "nssm.exe",
    ]
    for p in candidates:
        if p.exists():
            return p
    raise FileNotFoundError(
        f"找不到 nssm.exe, 已查: {[str(p) for p in candidates]}\n"
        f"请把 nssm.exe 放到 {install_dir}/deploy/ 或 installer/deploy/ 目录"
    )


def _run_nssm(nssm: Path, args: list, check: bool = True) -> subprocess.CompletedProcess:
    """跑一条 nssm 命令, 返回结果"""
    cmd = [str(nssm)] + args
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
            check=check,
        )
    except subprocess.CalledProcessError as e:
        # nssm 失败时 stderr 有详细信息
        raise RuntimeError(
            f"nssm 命令失败: {' '.join(cmd)}\n"
            f"stdout: {e.stdout[:500]}\n"
            f"stderr: {e.stderr[:500]}"
        ) from e


def is_registered(service_name: str = SERVICE_NAME) -> bool:
    """检查服务是否已注册"""
    if platform.system() != "Windows":
        return False
    try:
        result = subprocess.run(
            ["sc", "query", service_name],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return result.returncode == 0
    except Exception:
        return False


def register_service(install_dir: Path, service_name: str = SERVICE_NAME) -> bool:
    """
    注册 Windows 服务, 24/7 后台
    返回 True 成功, False 失败 (不抛异常, 让 installer 走降级)
    """
    if platform.system() != "Windows":
        raise InstallerNssmError(f"非 Windows 平台 ({platform.system()}), 无法注册服务")

    # 王大人 2026-07-03 15:02 拍板: 先检查管理员权限, 没权限 → 明确报错
    try:
        import ctypes
        is_admin = ctypes.windll.shell32.IsUserAnAdmin() != 0
    except Exception:
        is_admin = False
    if not is_admin:
        msg = (
            "当前进程没有管理员权限!\n"
            "NSSM install 需要写入 HKLM\\System\\CurrentControlSet\\Services 注册表.\n"
            "\n"
            "请右键 installer_ui.exe → 以管理员身份运行 (双击不弹 UAC = manifest 失败).\n"
            "或右键 PowerShell → 以管理员身份运行 → 跑 D:\\ai_inspection\\deploy\\installer_nssm.py"
        )
        raise InstallerNssmError(msg)

    try:
        nssm = _nssm_path(install_dir)
    except FileNotFoundError as e:
        print(f"⚠️ {e}")
        return False

    python_exe = install_dir / "python" / "python.exe"
    if not python_exe.exists():
        # 兜底: 业务包可能没嵌 python (开发模式)
        print(f"⚠️ 找不到 {python_exe}, 服务启动会失败, 建议先装 embedded Python")
        return False

    main_py = install_dir / "main.py"
    if not main_py.exists():
        print(f"⚠️ 找不到 {main_py}, 服务启动会失败")
        return False

    # 王大人 7/3 18:03 拍板: 业务包自带 set_env.py, NSSM 用 set_env.py 启
    set_env_py = install_dir / "deploy" / "set_env.py"
    if not set_env_py.exists():
        print(f"⚠️ 找不到 {set_env_py}, 服务启动会失败")
        return False

    logs_dir = install_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    # 1. 如果已存在, 先删 (避免 nssm install 失败)
    if is_registered(service_name):
        print(f"  服务 {service_name} 已存在, 先移除再装")
        try:
            _run_nssm(nssm, ["stop", service_name], check=False)
        except Exception:
            pass
        try:
            _run_nssm(nssm, ["remove", service_name, "confirm"], check=False)
        except Exception:
            pass

    # 2. install (王大人 7/3 18:03 拍板: 用 set_env.py 不用 main.py --as-service)
    print(f"  [1] nssm install {service_name}")
    _run_nssm(nssm, ["install", service_name, str(python_exe), str(set_env_py)])

    # 3. set 各种参数
    sets = [
        ["set", service_name, "AppDirectory", str(install_dir)],
        ["set", service_name, "AppParameters", "set_env.py"],  # 不用 main.py --as-service
        ["set", service_name, "DisplayName", DISPLAY_NAME],
        ["set", service_name, "Description", DESCRIPTION],
        ["set", service_name, "Start", "SERVICE_AUTO_START"],
        ["set", service_name, "AppStdout", str(logs_dir / "service.out.log")],
        ["set", service_name, "AppStderr", str(logs_dir / "service.err.log")],
        ["set", service_name, "AppStdoutCreationDisposition", "4"],  # Append
        ["set", service_name, "AppStderrCreationDisposition", "4"],  # Append
        ["set", service_name, "AppRotateFiles", "1"],
        ["set", service_name, "AppRotateBytes", str(LOG_ROTATE_BYTES)],
        ["set", service_name, "AppRotateDelay", "86400"],  # 1 天检查一次
        # 崩溃自动重启
        ["set", service_name, "AppExit", "Default", "Restart"],
        ["set", service_name, "AppRestartDelay", str(RESTART_DELAY_MS)],
        # 进程优雅退出
        ["set", service_name, "AppStopMethod", "Console"],
        ["set", service_name, "AppStopMethodConsole", "1500"],
        # 环境变量 (让服务能看到 .env)
        ["set", service_name, "AppEnvironmentExtra", f"PYTHONPATH={install_dir}"],
    ]

    for i, args in enumerate(sets, 2):
        print(f"  [{i}] nssm {' '.join(args[:3])} ...")
        try:
            _run_nssm(nssm, args, check=False)
        except Exception as e:
            print(f"    ⚠️ {' '.join(args)} 失败: {e}")

    # 4. start
    print(f"  [{len(sets) + 2}] nssm start {service_name}")
    try:
        result = _run_nssm(nssm, ["start", service_name], check=False)
        if result.returncode == 0:
            print(f"  ✅ 服务 {service_name} 已启动")
        else:
            print(f"  ⚠️ 启动返回非 0: {result.stdout} / {result.stderr}")
    except Exception as e:
        print(f"  ⚠️ 启动失败: {e}")
        return False

    return True


def unregister_service(service_name: str = SERVICE_NAME) -> bool:
    """卸载 Windows 服务"""
    if platform.system() != "Windows":
        return False
    if not is_registered(service_name):
        print(f"  服务 {service_name} 未注册, 跳过")
        return True

    try:
        # 找 nssm
        candidates = [
            Path(r"C:\ai_inspection\nssm.exe"),
            Path(r"D:\ai_inspection\nssm.exe"),
            Path("C:/Windows/System32/nssm.exe"),
        ]
        nssm = None
        for c in candidates:
            if c.exists():
                nssm = c
                break
        if not nssm:
            print("  ⚠️ 找不到 nssm.exe, 用 sc delete 兜底")
            subprocess.run(["sc", "stop", service_name], capture_output=True, timeout=10)
            subprocess.run(["sc", "delete", service_name], capture_output=True, timeout=10)
            return True

        _run_nssm(nssm, ["stop", service_name], check=False)
        _run_nssm(nssm, ["remove", service_name, "confirm"], check=False)
        print(f"  ✅ 服务 {service_name} 已卸载")
        return True
    except Exception as e:
        print(f"  ❌ 卸载失败: {e}")
        return False


def service_status(service_name: str = SERVICE_NAME) -> str:
    """查服务状态"""
    if platform.system() != "Windows":
        return "unknown (非 Windows)"
    try:
        result = subprocess.run(
            ["sc", "query", service_name],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            return "not registered"
        # 解析 STATE: RUNNING / STOPPED / ...
        for line in result.stdout.splitlines():
            if "STATE" in line:
                return line.strip()
        return "unknown"
    except Exception as e:
        return f"error: {e}"


# ── 独立调试入口 ─────────────────────────────
if __name__ == "__main__":
    """python installer_nssm.py [install|uninstall|status] [install_dir]"""
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    install_dir = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(r"D:\ai_inspection")

    if cmd == "install":
        ok = register_service(install_dir)
        sys.exit(0 if ok else 1)
    elif cmd == "uninstall":
        ok = unregister_service()
        sys.exit(0 if ok else 1)
    elif cmd == "status":
        print(f"服务 {SERVICE_NAME}: {service_status()}")
    else:
        print(f"未知命令: {cmd}")
        sys.exit(1)
