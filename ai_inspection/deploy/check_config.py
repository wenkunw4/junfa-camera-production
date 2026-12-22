# -*- coding: utf-8 -*-
"""重启前校验 config.yaml —— 改坏了就别重启

WHY: 手动改完配置直接重启, 改坏了的表现是"服务启动成功"然后无限刷
     「配置加载失败」, 从 sc query 完全看不出来。现场遇到过一次:
     装到 E 盘的机器 config.yaml 里 output_dir 还指着 D 盘, app.log
     刷了几十屏才有人发现。

     所以校验必须跑在重启**之前** —— 不过就不动服务, 让原来那个继续跑。

退出码: 0 = 可以重启; 1 = 有问题, 别重启
单独跑: <安装目录>\\python\\python.exe <安装目录>\\deploy\\check_config.py
"""
import os
import sys
from pathlib import Path

INSTALL_DIR = Path(__file__).resolve().parent.parent
CONFIG = INSTALL_DIR / "config.yaml"

problems: list = []
notes: list = []


def fail(msg: str) -> None:
    problems.append(msg)


def note(msg: str) -> None:
    notes.append(msg)


def load_yaml():
    """第 1 关: 文件在不在、YAML 能不能解析

    改配置最常见的翻车方式就是缩进弄错或者少个引号, 这一关能报出行号。
    """
    if not CONFIG.exists():
        fail(f"config.yaml 不存在: {CONFIG}")
        return None
    try:
        import yaml
    except ImportError:
        fail("这个 Python 没装 pyyaml，用安装目录下的 python\\python.exe 跑")
        return None
    try:
        return yaml.safe_load(CONFIG.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f"（第 {mark.line + 1} 行，第 {mark.column + 1} 列）" if mark else ""
        fail(f"config.yaml 不是合法的 YAML{where}: {getattr(e, 'problem', e)}")
    except UnicodeDecodeError as e:
        fail(f"config.yaml 不是 UTF-8 编码，用记事本另存为 UTF-8: {e}")
    return None


def check_required(cfg: dict) -> None:
    """第 2 关: 关键字段在不在、空不空"""
    if not str(cfg.get("site_name") or "").strip():
        fail("site_name 是空的 —— 匹配不到地块，起来也拉不到点位")

    # v2.7: sub_plot 允许为空（多数地块本就没拆子地块），但**键必须在** ——
    # 键缺失说明这是 v2.6 之前的配置，新代码起来会一个点位都拉不到。
    # 与其起来后静默空转，不如在这里拦下。
    if "sub_plot" not in cfg:
        fail("配置里没有 sub_plot 键 —— 这是 v2.6 之前的老 config.yaml，"
             "v2.7 需要 site_name + sub_plot 两个字段（无子地块就填空串）")
    elif not isinstance(cfg.get("sub_plot") or "", str):
        fail(f"sub_plot 必须是字符串，实际是 {type(cfg.get('sub_plot')).__name__}")

    if not (cfg.get("hub") or {}).get("enabled", False):
        fs = cfg.get("feishu") or {}
        for key in ("app_token", "biz_app_token"):
            if not str(fs.get(key) or "").strip():
                fail(f"feishu.{key} 是空的")
        tables = fs.get("tables") or {}
        # v2.7: units 表已退出查询链路，不再是必填
        for key in ("points", "rules", "records"):
            if not str(tables.get(key) or "").strip():
                fail(f"feishu.tables.{key} 是空的")

    ai = cfg.get("ai_provider") or {}
    for key in ("type", "base_url", "model"):
        if not str(ai.get(key) or "").strip():
            fail(f"ai_provider.{key} 是空的")


def _windows_drive(path: str) -> str:
    """取出 Windows 盘符（"E:"）；不是盘符路径返回 ''

    必须用 PureWindowsPath: 在 macOS/Linux 上 Path("Q:/x") 是**相对路径**，
    mkdir 会老老实实建一个名叫 "Q:" 的目录, 检查等于没做, 开发机上还测不出来。
    """
    from pathlib import PureWindowsPath
    drive = PureWindowsPath(path).drive
    if len(drive) == 2 and drive[1] == ":" and drive[0].isalpha():
        return drive.upper()
    return ""


def _is_windows() -> bool:
    """抽成函数是为了可测: 直接改全局 os.name 会让 pathlib 在 macOS 上
    尝试构造 WindowsPath 然后炸掉整个进程（实测把 pytest 干崩过）。"""
    return os.name == "nt"


def _available_drives() -> list:
    if not _is_windows():
        return []
    return [f"{ch}:" for ch in "CDEFGHIJKLMNOPQRSTUVWXYZAB" if Path(f"{ch}:\\").exists()]


def check_paths(cfg: dict) -> None:
    """第 3 关: 路径能不能真的建出来

    和 src/config.py 的 _validate 用同一套判断（父目录 mkdir），
    所以这里过了, 服务启动时那一关也会过。
    """
    shot = str((cfg.get("screenshot") or {}).get("output_dir") or "")
    logf = str((cfg.get("logging") or {}).get("file") or "")
    for label, p in (("screenshot.output_dir", shot), ("logging.file", logf)):
        if not p:
            continue
        # 先查盘符 —— 这次现场就栽在这: 装到 E 盘, 配置里 output_dir 还写着
        # D 盘。靠 mkdir 报 WinError 3 也能发现, 但那句报错说不清怎么改。
        drive = _windows_drive(p)
        if drive and _is_windows() and not Path(drive + "\\").exists():
            avail = _available_drives()
            fail(f"{label} 指向 {drive} 盘，但这台电脑上没有这个盘: {p}\n"
                 f"      本机可用盘符: {'  '.join(avail) if avail else '未检测到'}\n"
                 f"      安装目录是 {INSTALL_DIR}，改成同一个盘就行")
            continue
        target = Path(p)
        if not target.is_absolute():
            # 服务的工作目录是安装目录（NSSM AppDirectory），相对路径按它解析
            target = INSTALL_DIR / target
        parent = target.parent if target.suffix else target
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            fail(f"{label} 路径不可写: {p} ({e})\n"
                 f"      本机安装目录是 {INSTALL_DIR}，检查盘符是不是写错了")
            continue
        probe = parent / ".write_probe"
        try:
            probe.write_text("x", encoding="utf-8")
            probe.unlink()
        except OSError as e:
            fail(f"{label} 目录存在但写不进去: {parent} ({e})")


def check_full_load() -> None:
    """第 4 关（尽力而为）: 跑一遍业务代码真正的配置加载

    前三关是我们自己写的检查, 这一关用的是服务启动时同一条代码路径,
    结论最可信。需要 .env 解密成功才能跑, 跑不了就降级, 不算失败。
    """
    env_path = INSTALL_DIR / ".env"
    if not env_path.exists():
        note(f"跳过完整加载校验: 没有 {env_path}")
        return
    sys.path.insert(0, str(INSTALL_DIR))
    sys.path.insert(0, str(INSTALL_DIR / "deploy"))
    try:
        from set_env import parse_env_file
    except Exception as e:
        note(f"跳过完整加载校验: 读不到 set_env.py ({e})")
        return

    env_dict = parse_env_file(env_path)
    fernet = None
    key_path = INSTALL_DIR / "config" / "install_key.bin"
    if key_path.exists():
        try:
            from cryptography.fernet import Fernet
            fernet = Fernet(key_path.read_bytes())
        except Exception as e:
            note(f"Fernet 密钥读不了（{e}），加密字段跳过")
    for key, value in env_dict.items():
        if value.startswith("gAAAAA"):
            if fernet is None:
                continue
            try:
                os.environ[key] = fernet.decrypt(value.encode()).decode()
            except Exception:
                note(f"解密失败: {key}")
        else:
            os.environ[key] = value

    try:
        from src.config import AppConfig
    except Exception as e:
        note(f"跳过完整加载校验: import 不到业务代码 ({e})")
        return
    try:
        AppConfig.load(str(CONFIG))
    except Exception as e:
        fail(f"业务代码加载配置失败（服务起来会是同样的错）:\n      {type(e).__name__}: {e}")
    else:
        note("完整加载校验通过（和服务启动时同一条代码路径）")


def main() -> int:
    print("=" * 56)
    print("  配置校验")
    print(f"  安装目录: {INSTALL_DIR}")
    print(f"  配置文件: {CONFIG}")
    print("=" * 56)

    cfg = load_yaml()
    if cfg is not None:
        check_required(cfg)
        check_paths(cfg)
        if not problems:
            check_full_load()

    print()
    for n in notes:
        print(f"  · {n}")
    if problems:
        print()
        print(f"❌ 发现 {len(problems)} 个问题，不要重启：")
        for i, p in enumerate(problems, 1):
            print(f"  {i}. {p}")
        print()
        print("   改完再跑一次这个脚本。服务没有被动过，还是原来那个在跑。")
        return 1

    print()
    print("✅ 配置没问题，可以重启")
    return 0


if __name__ == "__main__":
    # 远程升级的更新器用管道调本脚本，stdout 是系统代码页（中文 Windows 为 GBK），
    # 编不了 ✅/❌：校验明明通过，打印结论时却崩成 exit=1，升级永远过不了这道闸门。
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    try:
        sys.exit(main())
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f"\n❌ 校验脚本自己出错了: {e}")
        print("   保险起见按失败处理，不重启。")
        sys.exit(1)
