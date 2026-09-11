# -*- coding: utf-8 -*-
"""v2.7 远程升级执行器 —— 新目录 + 新服务名，验证通过后停掉老版本服务

由 main._maybe_self_upgrade 以**分离进程**拉起（DETACHED_PROCESS），
在新目录的 logs/update.log 里留全程流水。

为什么是"新目录 + 新服务名"而不是原地覆盖：
    运行中的进程没法覆盖自己正在用的文件（Windows 会直接锁住），
    原地覆盖必须先停服务，一旦后续步骤出错，机器就停在"服务已停、
    新版没起"的状态。装到新目录则**老服务全程没被卸载，只是最后被停掉**，
    回滚 = 重新 start 老服务，代价接近零。

关键顺序（不能改）：
    铺新目录 → 拷配置 → check_config 静态闸门 → --self-check 动态闸门
    → 停老服务 → 注册并启动新服务 → 验证 RUNNING + 版本日志 → 移除老服务

其中两道闸门都在**停老服务之前**跑完：这样绝大多数失败情形下，
老服务根本没被碰过，连回滚都不需要。

--self-check 必须是一次性前台进程，不能并行起一个新服务来验证 ——
新旧两个服务同时在跑会对同一批点位重复巡检、往飞书写重复记录。
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

# 老版本用的服务名（v2.7 之前没有版本后缀）
LEGACY_SERVICE_NAME = "AiInspection"

#: 从旧安装目录搬到新目录的东西。分两类：
#:
#: 1) 本机独有的配置（新包里没有，也不该有）
#:      config.yaml —— 本机地块/子地块/表 ID
#:      .env        —— 飞书凭证（Fernet 密文）
#:      config/     —— install_key.bin（解 .env 的密钥）、ai_provider.cache.json、
#:                     alarm_counters.json（持续报警计数，跨升级要连续）
#:
#: 2) 机器级运行时（v2.7.1 补）
#:      python/     —— 嵌入式 Python
#:      deploy/nssm.exe —— 服务管理器
#:
#: ⭐ 第 2 类是 v2.7 漏掉的，后果很隐蔽：升级包里只有业务代码，不含这两样。
#: 没有 python/ → apply_update 回落用 sys.executable（= **旧目录**的 python），
#: 拿这个路径去注册新服务；没有 nssm.exe → 新目录自己的 restart/stop/uninstall.cmd
#: 全都找不到它（它们找的是 %INSTALL_DIR%\deploy\nssm.exe）。
#: 结果是新目录**硬依赖旧目录**，而日志里却写着"老目录保留（供回滚与取证）"，
#: 听起来像可选 —— 谁哪天清磁盘删了旧目录，服务当场起不来。
#:
#: 不放进升级包而是从旧目录搬，是因为这两样不随业务版本变化：
#: 每次升级重传 15MB 的 Python 纯属浪费，本地拷贝是秒级的。
CARRY_OVER = ("config.yaml", ".env", "config", "python")

#: deploy/ 下要额外搬的文件（deploy 目录本身来自新包，不能整个覆盖）
CARRY_OVER_IN_DEPLOY = ("nssm.exe",)

#: 明确**不搬**的：日志和截图留在旧目录（历史不切断），
#: ffmpeg 新包自带，updates/backup 是升级机制自身的工作区。
_NEVER_CARRY = ("logs", "screenshots", "updates", "backup", "ffmpeg")

STOP_TIMEOUT_SEC = 60
START_TIMEOUT_SEC = 20
LOG_WAIT_SEC = 60

_log_path: Path | None = None


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    if _log_path is not None:
        try:
            with _log_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass


def service_name_for(version: str) -> str:
    """服务名带版本号：AiInspection_2_7_1

    NSSM 的服务名不能带点，全部换成下划线。
    带版本号是为了让新旧两个服务能共存一小会儿 —— 注册新服务时
    老服务还在（只是停了），出问题能立刻 start 回去。
    """
    return "AiInspection_" + re.sub(r"[^0-9A-Za-z]", "_", version)


def run(cmd: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    log(f"  $ {' '.join(str(c) for c in cmd)}")
    return subprocess.run(
        [str(c) for c in cmd], capture_output=True, text=True,
        timeout=timeout, check=False,
    )


def find_nssm(install_dir: Path) -> Path | None:
    for cand in (install_dir / "nssm.exe",
                 install_dir / "deploy" / "nssm.exe",
                 install_dir / "nssm-2.24" / "x64" / "nssm.exe",
                 install_dir / "tools" / "nssm.exe"):
        if cand.exists():
            return cand
    return None


def sc_state(name: str) -> str:
    """sc query 的 STATE 文本；查不到返回 ''"""
    try:
        proc = run(["sc", "query", name], timeout=20)
    except Exception:
        return ""
    m = re.search(r"STATE\s+:\s+\d+\s+(\w+)", proc.stdout or "")
    return m.group(1) if m else ""


def wait_state(name: str, want: str, timeout: int) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if sc_state(name) == want:
            return True
        time.sleep(2)
    return False


def existing_service(nssm: Path) -> str | None:
    """找出当前装着的服务名（老版本叫 AiInspection，v2.7 之后带版本号）"""
    if sc_state(LEGACY_SERVICE_NAME):
        return LEGACY_SERVICE_NAME
    try:
        proc = run(["sc", "query", "state=", "all"], timeout=30)
    except Exception:
        return None
    names = re.findall(r"SERVICE_NAME:\s*(AiInspection\S*)", proc.stdout or "")
    return names[0] if names else None


def wait_version_line(app_log: Path, version: str, timeout: int) -> bool:
    """等新服务在自己的 app.log 里打出「启动 v<版本>」

    只看 sc query 判不出崩溃重启循环：NSSM 配了 AppExit Default Restart +
    5 秒延迟，一个起来就崩的服务会一直显示 RUNNING。必须看它真的把
    启动日志写出来了（main.py 里那行是专门为这道验证加的）。
    """
    needle = f"启动 v{version}"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if needle in app_log.read_text(encoding="utf-8", errors="replace"):
                return True
        except OSError:
            pass
        time.sleep(3)
    return False


def write_result(new_dir: Path, version: str, old_version: str,
                 record_id: str, ok: bool, reason: str = "") -> None:
    """结果落到**新目录**的 updates/<ver>/result.json

    新版本启动时会读它并回写飞书 —— 更新器自己够不到飞书（它正在替换的
    就是 src 树，解 .env 的凭证链在它手上是断的）。
    """
    try:
        d = new_dir / "updates" / version
        d.mkdir(parents=True, exist_ok=True)
        (d / "result.json").write_text(json.dumps({
            "version": version, "from": old_version, "record_id": record_id,
            "ok": ok, "reason": reason, "at": time.time(),
        }, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        log(f"  ⚠️ 写 result.json 失败: {e}")


def block_version(*dirs: Path, version: str, reason: str) -> None:
    """拉黑：老目录和新目录各写一份，哪边起来都不会再重试这个版本

    两边都写：升级失败后可能是老服务继续跑（大多数情况），也可能是新的
    起来了但验证没过 —— 只写一边的话，另一边启动时照样会再拉一次坏包。
    """
    for base in dirs:
        try:
            d = base / "updates"
            d.mkdir(parents=True, exist_ok=True)
            (d / f"BLOCKED_{version}").write_text(
                f"{time.strftime('%Y-%m-%d %H:%M:%S')} {reason}\n", encoding="utf-8",
            )
        except OSError:
            pass


def _find_payload_root(payload: Path) -> Path | None:
    """在解压目录里找业务包根（有的包会多套一层顶层目录）"""
    if not payload.is_dir():
        return None
    for cand in [payload, *[d for d in payload.iterdir() if d.is_dir()]]:
        if (cand / "main.py").exists() and (cand / "src").is_dir():
            return cand
    return None


def main() -> int:
    global _log_path
    ap = argparse.ArgumentParser(description="v2.7 远程升级执行器")
    ap.add_argument("--install-dir", required=True, help="当前（老）安装目录")
    ap.add_argument("--version", required=True, help="目标版本，如 2.7.1")
    args = ap.parse_args()

    old_dir = Path(args.install_dir).resolve()
    version = args.version.strip()
    work = old_dir / "updates" / version
    new_dir = old_dir.parent / f"ai_inspection_{version}"
    new_svc = service_name_for(version)

    _log_path = old_dir / "logs" / "update.log"
    try:
        _log_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        _log_path = None

    pending = {}
    try:
        pending = json.loads((work / "pending.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    old_version = str(pending.get("from") or "?")
    record_id = str(pending.get("record_id") or "")

    log("=" * 60)
    log(f"升级开始: {old_version} → {version}")
    log(f"  老目录: {old_dir}")
    log(f"  新目录: {new_dir}")
    log(f"  新服务: {new_svc}")

    payload_root = _find_payload_root(work / "payload")
    if payload_root is None:
        log("❌ 找不到解压好的业务包，中止（老服务未受影响）")
        return 1

    nssm = find_nssm(old_dir)      # 此刻新目录还没铺好，只能用旧目录的
    if nssm is None:
        log("❌ 找不到 nssm.exe，中止（老服务未受影响）")
        return 1
    old_svc = existing_service(nssm)
    log(f"  老服务: {old_svc or '（未注册）'}")

    # ── 1) 铺新目录 ────────────────────────────────────────
    try:
        if new_dir.exists():
            log(f"  新目录已存在，先清掉: {new_dir}")
            shutil.rmtree(new_dir)
        log("[1/7] 复制新版本到新目录…")
        shutil.copytree(payload_root, new_dir)
    except Exception as e:
        log(f"❌ 铺新目录失败: {e}（老服务未受影响）")
        block_version(old_dir, version=version, reason=f"铺新目录失败: {e}")
        return 1

    # ── 2) 搬本机专属的配置 ────────────────────────────────
    log("[2/7] 搬运本机配置…")
    for name in CARRY_OVER:
        src, dst = old_dir / name, new_dir / name
        if not src.exists():
            log(f"  · {name} 不存在，跳过")
            continue
        try:
            if src.is_dir():
                if dst.exists():
                    shutil.rmtree(dst)
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)
            log(f"  · {name} ✓")
        except Exception as e:
            log(f"❌ 搬 {name} 失败: {e}（老服务未受影响）")
            block_version(old_dir, new_dir, version=version, reason=f"搬 {name} 失败: {e}")
            return 1
    for name in CARRY_OVER_IN_DEPLOY:
        src, dst = old_dir / "deploy" / name, new_dir / "deploy" / name
        if not src.exists():
            log(f"  · deploy/{name} 不存在，跳过")
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            log(f"  · deploy/{name} ✓")
        except Exception as e:
            log(f"❌ 搬 deploy/{name} 失败: {e}（老服务未受影响）")
            block_version(old_dir, new_dir, version=version,
                          reason=f"搬 deploy/{name} 失败: {e}")
            return 1
    # 截图目录：config.yaml 里是绝对路径，指着老目录。**有意不改** ——
    # 新旧版共用同一个截图目录，历史不会被升级切成两半。
    (new_dir / "logs").mkdir(exist_ok=True)

    # 新目录现在有自己的 python（CARRY_OVER 搬过来了）。回落到 sys.executable
    # 只是防御 —— 真走到那一步，新服务会指着旧目录的解释器，旧目录就删不得了。
    python_exe = new_dir / "python" / "python.exe"
    if not python_exe.exists():
        log("  ⚠️ 新目录没有 python/，回落用当前解释器 —— 新装目录将依赖旧目录，勿删旧目录")
        python_exe = Path(sys.executable)

    # ── 3) 静态闸门：check_config ──────────────────────────
    log("[3/7] 静态闸门 check_config.py…")
    proc = run([python_exe, new_dir / "deploy" / "check_config.py"], timeout=120)
    log((proc.stdout or "") + (proc.stderr or ""))
    if proc.returncode != 0:
        log("❌ 配置校验没过，中止（老服务未受影响）")
        block_version(old_dir, new_dir, version=version, reason="check_config 失败")
        write_result(new_dir, version, old_version, record_id, False, "check_config 失败")
        return 1

    # ── 4) 动态闸门：--self-check ──────────────────────────
    log("[4/7] 动态闸门 main.py --self-check…")
    proc = run([python_exe, new_dir / "main.py", "--self-check"], timeout=300)
    log((proc.stdout or "") + (proc.stderr or ""))
    if proc.returncode != 0:
        log("❌ 自检没过（新版本读不到这台机器该有的点位），中止（老服务未受影响）")
        block_version(old_dir, new_dir, version=version, reason="self-check 失败")
        write_result(new_dir, version, old_version, record_id, False, "self-check 失败")
        return 1

    # ── 5) 停老服务 ────────────────────────────────────────
    # 到这里两道闸门都过了，才第一次去碰运行中的服务。
    if old_svc:
        log(f"[5/7] 停老服务 {old_svc}…")
        run([nssm, "stop", old_svc], timeout=90)
        if not wait_state(old_svc, "STOPPED", STOP_TIMEOUT_SEC):
            log(f"❌ {STOP_TIMEOUT_SEC}s 内没停下来，中止（不动任何东西）")
            block_version(old_dir, new_dir, version=version, reason="老服务停不下来")
            write_result(new_dir, version, old_version, record_id, False, "老服务停不下来")
            return 1
    else:
        log("[5/7] 没有在跑的老服务，跳过")

    def rollback(reason: str) -> int:
        log(f"↩️ 回滚: {reason}")
        run([nssm, "stop", new_svc], timeout=90)
        run([nssm, "remove", new_svc, "confirm"], timeout=60)
        if old_svc:
            run([nssm, "start", old_svc], timeout=90)
            if wait_state(old_svc, "RUNNING", START_TIMEOUT_SEC):
                log(f"✅ 老服务 {old_svc} 已恢复运行")
            else:
                log(f"🔥 老服务 {old_svc} 没能起回来 —— 需要人工介入，现场保留不动")
        block_version(old_dir, new_dir, version=version, reason=reason)
        write_result(new_dir, version, old_version, record_id, False, reason)
        return 1

    # ── 6) 注册并启动新服务 ────────────────────────────────
    log(f"[6/7] 注册并启动新服务 {new_svc}…")
    set_env_py = new_dir / "deploy" / "set_env.py"
    entry = set_env_py if set_env_py.exists() else (new_dir / "main.py")
    run([nssm, "install", new_svc, python_exe, entry, "--as-service"], timeout=60)
    run([nssm, "set", new_svc, "AppDirectory", new_dir], timeout=60)
    run([nssm, "set", new_svc, "Start", "SERVICE_AUTO_START"], timeout=60)
    run([nssm, "set", new_svc, "AppStdout", new_dir / "logs" / "service.out.log"], timeout=60)
    run([nssm, "set", new_svc, "AppStderr", new_dir / "logs" / "service.err.log"], timeout=60)
    run([nssm, "set", new_svc, "AppExit", "Default", "Restart"], timeout=60)
    run([nssm, "set", new_svc, "AppRestartDelay", "5000"], timeout=60)
    run([nssm, "set", new_svc, "DisplayName", f"摄像头智能巡检 v{version}"], timeout=60)
    run([nssm, "start", new_svc], timeout=90)

    if not wait_state(new_svc, "RUNNING", START_TIMEOUT_SEC):
        return rollback("新服务起不来")
    if not wait_version_line(new_dir / "logs" / "app.log", version, LOG_WAIT_SEC):
        # RUNNING 但日志里没有启动行 = 崩溃重启循环
        return rollback(f"新服务 {LOG_WAIT_SEC}s 内没打出「启动 v{version}」，疑似崩溃重启")

    # ── 7) 移除老服务 ──────────────────────────────────────
    if old_svc and old_svc != new_svc:
        log(f"[7/7] 新版本已验证通过，移除老服务 {old_svc}…")
        run([nssm, "remove", old_svc, "confirm"], timeout=60)
    else:
        log("[7/7] 无需移除老服务")
    # 老目录**保留不删**：出问题时它是唯一的取证和回滚材料，
    # 磁盘占用由下一次升级去清理更早的那一份。
    try:
        (new_dir / "deploy" / "service_name.txt").write_text(new_svc, encoding="utf-8")
    except OSError:
        pass

    write_result(new_dir, version, old_version, record_id, True)
    log(f"✅ 升级完成: {old_version} → {version}")
    log(f"   新目录 {new_dir} / 新服务 {new_svc}")
    log(f"   老目录 {old_dir} 保留（供回滚与取证）")
    log("=" * 60)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:      # 更新器自己崩了也要留下痕迹
        log(f"🔥 更新器异常退出: {exc!r}")
        sys.exit(1)
