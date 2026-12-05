# -*- coding: utf-8 -*-
"""
摄像头智能巡检 — NSSM 服务注册模块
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

try:
    from installer_constants import APP_VERSION
except ImportError:     # 单独拷到 deploy/ 跑时常量模块可能不在
    APP_VERSION = "3.0.10"


# Windows 服务名
SERVICE_NAME = "AiInspection"
DISPLAY_NAME = "摄像头智能巡检"
DESCRIPTION = f"AI 视频智能巡检系统 v{APP_VERSION} - 24/7 后台"

# 日志滚动: 10MB 单文件, 共保留 5 个
LOG_ROTATE_BYTES = 10485760  # 10MB

# 重启策略
RESTART_DELAY_MS = 5000


def _nssm_path(install_dir: Path) -> Path:
    """找 nssm.exe"""
    candidates = [
        # 先用拷进安装目录的那份（服务的程序路径就是注册时用的 nssm.exe，不能落在临时目录）
        install_dir / "deploy" / "nssm.exe",
        install_dir / "nssm.exe",
        install_dir / "nssm-2.24" / "x64" / "nssm.exe",
        install_dir / "tools" / "nssm.exe",
        # 开发模式: installer/nssm.exe
        Path(__file__).parent / "nssm.exe",
        Path(__file__).parent / "nssm-2.24" / "x64" / "nssm.exe",
    ]
    for p in candidates:
        if p.exists():
            return p
    raise FileNotFoundError(
        f"找不到 nssm.exe, 已查: {[str(p) for p in candidates]}\n"
        f"请把 nssm.exe 放到 {install_dir} 或 installer/ 目录"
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
        print(f"⚠️ 非 Windows 平台 ({platform.system()}), 跳过服务注册")
        return False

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

    # 2. install
    print(f"  [1] nssm install {service_name}")
    # ⭐ 必须经 set_env.py 启动，不能直接跑 main.py：
    # main.py 只读 os.environ，自己不解析 .env；而安装器写的 .env 里
    # FEISHU_APP_SECRET 是 Fernet 密文。set_env.py 负责
    # 读 .env → 解密 → 注入环境变量 → 再拉起 main.py。
    # 直接跑 main.py 会拿不到任何飞书凭证，启动即 ConfigError。
    set_env_py = install_dir / "deploy" / "set_env.py"
    entry = set_env_py if set_env_py.exists() else main_py
    _run_nssm(nssm, ["install", service_name, str(python_exe), str(entry), "--as-service"])

    # 3. set 各种参数
    sets = [
        ["set", service_name, "AppDirectory", str(install_dir)],
        ["set", service_name, "AppParameters", f"{entry.name if entry == main_py else 'deploy/set_env.py'} --as-service"],
        ["set", service_name, "DisplayName", DISPLAY_NAME],
        ["set", service_name, "Description", DESCRIPTION],
        ["set", service_name, "Start", "SERVICE_AUTO_START"],
        ["set", service_name, "AppStdout", str(logs_dir / "service.out.log")],
        ["set", service_name, "AppStderr", str(logs_dir / "service.err.log")],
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

    # v2.7: 把当前服务名落到 deploy/service_name.txt。
    # 升级会把服务装成带版本号的名字（AiInspection_2_7_1），
    # deploy/*.cmd 从这个文件读服务名，全新安装也得写，否则
    # 装完的机器和升过级的机器行为不一致。
    try:
        deploy_dir = install_dir / "deploy"
        deploy_dir.mkdir(parents=True, exist_ok=True)
        (deploy_dir / "service_name.txt").write_text(service_name, encoding="utf-8")
    except OSError as e:
        print(f"  ⚠️ 写 service_name.txt 失败（deploy 脚本会退回默认服务名）: {e}")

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
