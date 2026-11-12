# -*- coding: utf-8 -*-
"""
摄像头智能巡检 — .env 加载 + 启动 main.py
================================================
角色: 金柱 (全栈开发)
日期: 2026-07-03

WHY:
  main.py 用 os.environ.get() 直接读, 不读 .env
  installer 写 .env 是 Fernet 加密的 (APP_SECRET / API_KEY), main.py 读不到明文
  → 需要这个 wrapper: 读 .env → Fernet 解密 → 设到 os.environ → subprocess 跑 main.py

王大人 7/3 18:09 拍板: 不用 execvp, 用 NSSM set 启动

用法:
  NSSM AppParameters: D:\ai_inspection\deploy\set_env.py
  启动命令: D:\ai_inspection\python\python.exe D:\ai_inspection\deploy\set_env.py

流程:
  1. 读 config/install_key.bin (Fernet 密钥)
  2. 读 .env, 跳过注释, 解析 KEY=VALUE
  3. FEISHU_APP_SECRET / ZHIPU_KEY_1 / 等加密字段: Fernet 解密后 setenv
  4. FEISHU_APP_ID / INSTALL_FERNET_KEY 等明文字段: 直接 setenv
  5. setenv 完, 用 subprocess.run 在安装目录下跑 main.py 并阻塞等它退出
     (不用 execvp: 替换进程后 NSSM 会误判 PAUSED)
  6. 全程只打印键名, 不打印任何凭证值 —— stdout 会被 NSSM 落到 service.out.log
"""
from __future__ import annotations
import os
import sys
from pathlib import Path


def parse_env_file(env_path: Path) -> dict:
    """读 .env 文件, 返回 {key: value} dict, 跳过注释和空行"""
    env_dict = {}
    if not env_path.exists():
        return env_dict
    # v2.7: errors="replace" 而不是严格解码。
    # 现场的 .env 是 Windows 上生成的，注释行常常是 GBK 中文，严格解码会直接抛
    # UnicodeDecodeError —— 而 check_config.py 是自动升级的前置闸门，
    # 一个注释行的编码就能让整台机器永远升不上去。
    # KEY=VALUE 本身都是 ASCII，注释又是跳过的，替换掉坏字节不影响取值。
    raw = env_path.read_bytes().decode("utf-8", errors="replace")
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        env_dict[key.strip()] = value.strip()
    return env_dict


def main() -> int:
    install_dir = Path(__file__).resolve().parent.parent  # deploy/../
    env_path = install_dir / ".env"
    key_path = install_dir / "config" / "install_key.bin"
    main_py = install_dir / "main.py"
    python_exe = install_dir / "python" / "python.exe"

    print(f"[set_env] install_dir = {install_dir}")
    print(f"[set_env] env_path = {env_path}")
    print(f"[set_env] key_path = {key_path}")
    print(f"[set_env] main_py = {main_py}")

    if not env_path.exists():
        print(f"❌ .env 不存在: {env_path}")
        return 1
    if not main_py.exists():
        print(f"❌ main.py 不存在: {main_py}")
        return 1

    # 读 .env
    env_dict = parse_env_file(env_path)
    print(f"[set_env] .env 解析到 {len(env_dict)} 个变量")

    # 读 Fernet 密钥 (如果存在)
    fernet = None
    if key_path.exists():
        try:
            from cryptography.fernet import Fernet
            fernet = Fernet(key_path.read_bytes())
            print(f"[set_env] Fernet 密钥加载成功")
        except Exception as e:
            print(f"⚠️ Fernet 密钥加载失败: {type(e).__name__}, 加密字段不处理")
    else:
        print(f"⚠️ Fernet 密钥不存在: {key_path}, 加密字段不处理")

    # 逐个 setenv
    for key, value in env_dict.items():
        if key.startswith("INSTALL_") or key.startswith("INSTALLER_"):
            # 明文: 时间戳 / 版本 / Fernet 密钥
            os.environ[key] = value
            print(f"  [已加载] {key}")
        elif value.startswith("gAAAAA"):
            # Fernet 加密, 解密后 setenv
            if fernet is None:
                print(f"  ⚠️ 跳过加密字段 (无 Fernet): {key}")
                continue
            try:
                decrypted = fernet.decrypt(value.encode()).decode()
                os.environ[key] = decrypted
                print(f"  [已解密] {key}")
            except Exception as e:
                print(f"  ❌ 解密失败 {key}: {type(e).__name__}")
        else:
            # 明文
            os.environ[key] = value
            print(f"  [已加载] {key}")

    # v3.0.1：告诉 main.py 环境变量是从 .env 解出来的。远程接入中台只把令牌写进 .env，
    # 不经 set_env 启动的服务（老的 ps1 安装方式）重启后读不到令牌，所以不让它们接入。
    os.environ["AI_INSPECTION_LAUNCHER"] = "set_env"
    print(f"[set_env] starting main.py with subprocess (not execvp, NSSM-friendly)...")
    # 王大人 2026-07-03 18:39 拍板: 用 subprocess 不替换当前进程
    # 原因: os.execvp 替换进程, NSSM 检测原 set_env.py 进程退出, 误判 PAUSED
    # subprocess.run 阻塞, 跑 main.py 完后再退出 set_env.py
    # NSSM 看到 set_env.py 持续运行, 不判定 PAUSED
    import subprocess
    if not python_exe.exists():
        python_exe = Path(sys.executable)
    result = subprocess.run(
        [str(python_exe), str(main_py)] + sys.argv[1:], cwd=str(install_dir),
    )
    print(f"[set_env] main.py exited with code {result.returncode}")
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
