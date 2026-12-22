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
    → 注册手动启动的新服务 → 停老服务 → 启动新服务 → 验证 RUNNING + 持续调度心跳 → 移除老服务

其中两道闸门都在**停老服务之前**跑完：这样绝大多数失败情形下，
老服务根本没被碰过，连回滚都不需要。

--self-check 必须是一次性前台进程，不能并行起一个新服务来验证 ——
新旧两个服务同时在跑会对同一批点位重复巡检、往飞书写重复记录。
"""
from __future__ import annotations

import argparse
import json
import os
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
#:      config/     —— install_key.bin（解 .env 的密钥）、ai_provider.cache.json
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
#: v3.0.5：新服务从 START_PENDING 到 RUNNING 最多等多久。nssm start 自己只等 3 秒左右，
#: 10 月松云雅苑、伊顿 A15、芙蓉苑的慢机器都还在 START_PENDING 就被当失败回滚了
NEW_START_TIMEOUT_SEC = 120
# 首轮截图/AI 分析在调度器启动前执行，较多点位可能需要数分钟。
HEALTH_WAIT_SEC = 1800
# 连续稳定 60s 才算活：能挡住调度器跑起来后很快又崩的重启循环；
# 更慢的循环（跑一分钟以上才崩）这道检查挡不住，靠 NSSM 自动重启兜底。
HEALTH_STABLE_SEC = 60
# 心跳 5s 一次、专用执行器、misfire 宽限 5s → 正常最迟 10s 刷新一次；
# 宽限外的那一拍会被丢弃而不是补跑，20s 允许连丢两拍，死进程的文件只会越来越旧、照样判死
HEALTH_MAX_AGE_SEC = 20
# started_at 与 not_before 分别取自服务进程和更新器的墙钟，容忍时钟回拨
HEALTH_CLOCK_SKEW_SEC = 300
# 读心跳文件偶尔会和服务的原子替换撞车（Windows 共享冲突），
# 单次失败按漏采处理，连续超过这个次数才重新累计稳定时间
HEALTH_READ_MISS_LIMIT = 3
# 停老服务前等原父进程号让出来的上限（ffmpeg 截图一次几秒到几十秒）
PARENT_PID_WAIT_SEC = 90
#: --self-check 的「还没就绪」退出码（与 src/readiness.NOT_READY_EXIT 一致）：飞书表没改好、
#: 大模型暂时不通 —— 只中止这一次、不拉黑版本，老服务下一轮检查（30 分钟后）自动再试
SELF_CHECK_NOT_READY = 3

_log_path: Path | None = None


def log(msg: str) -> None:
    """先落文件、再打屏，打屏失败不能让更新器死掉

    更新器由服务以分离进程拉起，stdout 指向 NUL，编码是系统代码页（中文 Windows 为 GBK），
    编不了 ✓/✅/❌ 这些符号。2.8.5 首次远程升级就死在「[2/7] 搬运本机配置」后的
    第一行 ✓ 上 —— 原先先 print 后写文件，update.log 里连这一行都没留下。
    """
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    if _log_path is not None:
        try:
            with _log_path.open("a", encoding="utf-8", errors="backslashreplace") as fh:
                fh.write(line + "\n")
        except (OSError, ValueError):
            pass
    try:
        print(line, flush=True)
    except (UnicodeError, OSError, ValueError):
        pass


def service_name_for(version: str) -> str:
    """服务名带版本号：AiInspection_2_7_1

    NSSM 的服务名不能带点，全部换成下划线。
    带版本号是为了让新旧两个服务能共存一小会儿 —— 注册新服务时
    老服务还在（只是停了），出问题能立刻 start 回去。
    """
    return "AiInspection_" + re.sub(r"[^0-9A-Za-z]", "_", version)


def run(cmd: list[str], timeout: int = 120, *, cwd: Path | None = None) -> subprocess.CompletedProcess:
    log(f"  $ {' '.join(str(c) for c in cmd)}")
    # errors="replace"：sc / nssm / Python 子进程的输出编码各不相同（GBK、UTF-16），
    # 解不了的字节按严格模式会抛 UnicodeDecodeError，把一条成功的命令变成失败。
    return subprocess.run(
        [str(c) for c in cmd], capture_output=True, text=True, errors="replace",
        timeout=timeout, check=False, cwd=str(cwd) if cwd is not None else None,
    )


def _output(proc: subprocess.CompletedProcess) -> str:
    """命令输出（nssm 的输出是 UTF-16，按系统代码页解出来夹着 NUL，去掉）"""
    parts = [getattr(proc, k, "") for k in ("stdout", "stderr")]
    return "".join(p for p in parts if isinstance(p, str)).replace("\x00", "").strip()


def checked_run(cmd: list[str], timeout: int = 120) -> None:
    """服务控制命令的非零退出码与超时都必须进入回滚。

    失败时把命令输出带进异常：它会写进 update.log 和飞书的「报错日志」——
    2.8.6 在观云海 nssm install 返回 5，当时没记输出，看不出是权限还是重名。
    """
    proc = run(cmd, timeout=timeout)
    if proc.returncode != 0:
        out = _output(proc)
        raise RuntimeError(f"命令失败（exit={proc.returncode}）: {' '.join(str(c) for c in cmd)}"
                           + (f" | 输出: {out[-300:]}" if out else ""))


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


def wait_while_starting(name: str, timeout: int) -> bool:
    """服务处在 START_PENDING 就等它离开这个状态（最多 timeout 秒）；返回是否等过。
    查不到状态（sc query 超时）连续 3 次才放弃，免得负载高时一次没查到就去撞 1061。"""
    waited = False
    blanks = 0
    st = ""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            st = sc_state(name)
        except Exception:
            st = ""
        if not st:
            blanks += 1
            if blanks >= 3:
                break
        elif st != "START_PENDING":
            break
        else:
            blanks = 0
            if not waited:
                log(f"  新服务 {name} 还在启动中（启动中不接受停止命令），等它起完再停，最多 {timeout} 秒")
            waited = True
        time.sleep(2)
    if waited:
        log(f"  等启动结束：{name} 现在是 {st or '查不到'}")
    return waited


def wait_state(name: str, want: str, timeout: int, fail_on: tuple = ()) -> bool:
    """等服务进入 want；途中出现 fail_on 里的状态就提前判失败（例如启动中直接掉成 STOPPED）"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        st = sc_state(name)
        if st == want:
            return True
        if st and st in fail_on:
            return False
        time.sleep(2)
    return False


def start_and_wait(nssm: Path, name: str, timeout: int) -> str:
    """nssm start 并等到 RUNNING；成功返回 ''，失败返回原因。

    v3.0.5：nssm start 自己只等约 3 秒，慢机器上服务还在 START_PENDING 就返回 1
    （10 月松云雅苑、伊顿 A15、芙蓉苑）。返回非零时以服务实际状态为准：
    START_PENDING / RUNNING / 暂时查不到都继续等；其他状态才算失败。"""
    try:
        proc = run([nssm, "start", name], timeout=90)
    except subprocess.TimeoutExpired:
        # nssm 自己只等 3 秒，90 秒还没返回多半是机器卡；服务可能正在起，看状态再说
        log(f"  nssm start {name} 90 秒没返回，按服务实际状态判断")
        proc = None
    if proc is not None and proc.returncode != 0:
        st = sc_state(name)
        if st and st not in ("START_PENDING", "RUNNING"):
            out = _output(proc)
            return (f"命令失败（exit={proc.returncode}，服务状态 {st}）: {nssm} start {name}"
                    + (f" | 输出: {out[-300:]}" if out else ""))
        log(f"  nssm start {name} 退出码 {proc.returncode}，服务是 {st or '暂时查不到'}：慢机器启动要好几秒，继续等")
    if wait_state(name, "RUNNING", timeout, fail_on=("STOPPED",)):
        return ""
    return f"{name} {timeout} 秒内没起来（状态 {sc_state(name) or '查不到'}）"


def kill_service_process(name: str) -> bool:
    """停止命令都不管用时的兜底：按服务 PID 强制结束进程树，Windows 随后会把服务置为 STOPPED"""
    try:
        proc = run(["sc", "queryex", name], timeout=20)
        m = re.search(r"PID\s+:\s+(\d+)", str(proc.stdout or ""))
    except Exception:
        return False
    if not m or m.group(1) == "0":
        return False
    # PID 是刚查的；服务这会儿已经停了的话 PID 可能被别的进程复用，不能再按它杀
    if sc_state(name) not in ("START_PENDING", "RUNNING", "STOP_PENDING", "PAUSED"):
        return False
    try:
        kp = run(["taskkill", "/F", "/T", "/PID", m.group(1)], timeout=30)
    except Exception as e:
        log(f"  taskkill 失败: {e}")
        return False
    if kp.returncode != 0:
        log(f"  taskkill 失败（exit={kp.returncode}）: {_output(kp)[-200:]}")
        return False
    log(f"  强制结束了新服务 {name} 的进程（PID {m.group(1)}）")
    return True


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


def wait_service_healthy(
    health_path: Path, version: str, service: str, not_before: float,
    timeout: int = HEALTH_WAIT_SEC,
) -> bool:
    """验证本次启动、精确版本、RUNNING，以及同一进程持续更新的调度心跳。

    自检不写此文件；启动前清除旧文件，started_at 不得早于本次启动请求
    （容忍 HEALTH_CLOCK_SKEW_SEC 的时钟回拨）。进程重启（run_id/pid 变化）
    或心跳过期会重新累计稳定时间，不接受一行静态就绪标记；
    单次读文件失败按漏采一次处理，连续超过 HEALTH_READ_MISS_LIMIT 才重新累计。
    """
    deadline = time.monotonic() + timeout
    identity = None
    first_heartbeat = 0.0
    misses = 0
    while time.monotonic() < deadline:
        try:
            data = json.loads(health_path.read_text(encoding="utf-8"))
            started = float(data["started_at"])
            heartbeat = float(data["heartbeat_at"])
            current = (str(data["run_id"]), int(data["pid"]), started)
            valid = (
                data["version"] == version and current[0] and current[1] > 0
                and not_before - HEALTH_CLOCK_SKEW_SEC <= started <= heartbeat
                and 0 <= time.time() - heartbeat <= HEALTH_MAX_AGE_SEC
                and sc_state(service) == "RUNNING"
            )
            misses = 0
            if not valid:
                identity = None
            elif current != identity:
                identity, first_heartbeat = current, heartbeat
            elif heartbeat - first_heartbeat >= HEALTH_STABLE_SEC:
                return True
        except (OSError, ValueError, TypeError, KeyError):
            misses += 1
            if misses > HEALTH_READ_MISS_LIMIT:
                identity = None
        time.sleep(2)
    return False


def write_result(new_dir: Path, version: str, old_version: str,
                 record_id: str, ok: bool, reason: str = "",
                 mirror: Path | None = None, retry: str = "") -> None:
    """结果落到 updates/<ver>/result.json，由**起来的那个服务**读它并回写飞书

    更新器自己够不到飞书（它正在替换的就是 src 树，解 .env 的凭证链在它
    手上是断的）。成功时起来的是新服务，写新目录就够；失败/回滚后起来的
    是老服务，必须再镜像一份到老目录，否则失败结果永远没人回写。
    """
    for base in (new_dir, mirror):
        if base is None:
            continue
        try:
            d = base / "updates" / version
            d.mkdir(parents=True, exist_ok=True)
            (d / "result.json").write_text(json.dumps({
                "version": version, "from": old_version, "record_id": record_id,
                "ok": ok, "reason": reason, "at": time.time(),
                "retry": retry,     # v3.0.4「第N次，HH:MM 后自动重试」，主程序拼进「升级结果」，不怕原因太长被截掉
            }, ensure_ascii=False), encoding="utf-8")
        except OSError as e:
            log(f"  ⚠️ 写 result.json 失败 ({base}): {e}")


#: v3.0.4 起失败不拉黑，按次数退避重试（与 main.py 同一套规则、同一个文件 updates/FAILED_<版本>.json）
RETRY_BASE_SEC = 1800
RETRY_MAX_SEC = 4 * 3600
RETRY_SLACK_SEC = 300


def retry_delay(count: int) -> int:
    return min(RETRY_BASE_SEC * 2 ** max(count - 1, 0), RETRY_MAX_SEC)


def read_failure(base: Path, version: str, sha256: str = "") -> dict | None:
    """base 目录下这个版本（这个包）的失败记录；SHA256 对不上（发布表换了包）就当没失败过"""
    try:
        data = json.loads((base / "updates" / f"FAILED_{version}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("sha256") and sha256 and str(data["sha256"]).lower() != sha256.lower():
        return None
    return data


def retry_wait_sec(base: Path, version: str, sha256: str = "") -> float:
    data = read_failure(base, version, sha256)
    if not data:
        return 0.0
    try:
        count, last = int(data.get("count") or 1), float(data.get("at") or 0)
    except (TypeError, ValueError):
        return 0.0
    now = time.time()
    if last > now + RETRY_SLACK_SEC:
        return 0.0      # 记录时电脑时间偏快、后来校正了：这条不作数，这一轮就试（再失败会按校正后的时间重记）
    delay = retry_delay(count)
    wait = last + delay - now
    # 留 5 分钟余量：失败时间记在下载/闸门之后，比检查晚几分钟，不留余量每档会白等一个检查周期
    if wait <= RETRY_SLACK_SEC:
        return 0.0
    return wait


def record_failure(*dirs: Path, version: str, reason: str, sha256: str = "", at: float = 0.0) -> int:
    """记一次失败（不拉黑），返回这是第几次。老目录和新目录各写一份：
    升级失败后多半是老服务继续跑，也可能新的起来了但验证没过，哪边起来都按同一个次数退避。"""
    count = 0
    for base in dirs:
        prev = read_failure(base, version, sha256) or {}
        try:
            count = max(count, int(prev.get("count") or 0))
        except (TypeError, ValueError):
            pass
    count += 1
    now = time.time()
    # 退避从拉起更新器的时刻算（自检、健康检查可能跑半小时以上，从结束时算每档会白等一个检查周期）
    when = at if 0 < at <= now else now
    body = json.dumps({"count": count, "at": when, "sha256": sha256, "reason": reason[:500]},
                      ensure_ascii=False)
    for base in dirs:
        try:
            d = base / "updates"
            d.mkdir(parents=True, exist_ok=True)
            (d / f"FAILED_{version}.json").write_text(body, encoding="utf-8")
        except OSError:
            pass
    return count


def retry_note(count: int, manual: bool = False) -> str:
    at = time.strftime("%H:%M", time.localtime(time.time() + retry_delay(count)))
    if manual:
        return f"第{count}次，需人工处理，{at} 会再检查一次"
    return f"第{count}次，{at} 后自动重试"


def registered_state(name: str) -> str:
    """服务注册了就返回 sc query 的 STATE（RUNNING/STOPPED/…），没注册返回 ''。
    升级前查残留用，单独一份：sc_state 在状态轮询里被大量替换，混用会让这道检查失真。"""
    try:
        proc = run(["sc", "query", name], timeout=20)
        m = re.search(r"STATE\s+:\s+\d+\s+(\w+)", str(proc.stdout or ""))
    except Exception:
        return ""
    return m.group(1) if m else ""


def _find_payload_root(payload: Path) -> Path | None:
    """在解压目录里找业务包根（有的包会多套一层顶层目录）"""
    if not payload.is_dir():
        return None
    for cand in [payload, *[d for d in payload.iterdir() if d.is_dir()]]:
        if (cand / "main.py").exists() and (cand / "src").is_dir():
            return cand
    return None


class _NotReady(Exception):
    """自检报「还没就绪」：中止但不拉黑"""


def _self_check_problems(output: str) -> str:
    """提取当前中台转发自检失败原因，不上报完整日志。"""
    lines = []
    for line in output.splitlines():
        match = re.search(r"(?:转发)?自检失败[:：]\s*(.+)", line)
        if match:
            detail = match.group(1).strip()
        elif "中台模型配置不完整" in line:
            detail = "中台模型配置不完整，请检查状态、接口地址、模型和 Key"
        elif "转发终端与中台登记地块不一致" in line:
            detail = "转发终端与中台登记地块不一致"
        else:
            continue
        detail = re.sub(r"(?i)(?:rtsps?|https?)://\S+", "[地址已隐藏]", detail)
        detail = re.sub(r"(?i)(?:bearer\s+|(?:token|password|api[_ ]?key)\s*[:=]\s*)\S+", "[凭据已隐藏]", detail)
        if detail not in lines:
            lines.append(detail)
    return "；".join(lines[:5])[:400]


def relaunch_detached() -> bool:
    """把自己再拉起一次（带 --detached），由新进程干活，本进程随即退出

    NSSM 停服务时默认连进程树一起杀（AppKillProcessTree=1），按父进程 ID 往下找。
    更新器是老服务的 python 拉起的，父进程就是老服务 —— DETACHED_PROCESS 只是
    不挂控制台，父子关系还在，[5/7] 停老服务时更新器会被一起杀掉，机器停在
    「旧服务已停、新服务没起」。再隔一层：孙进程的父进程（本进程）已经退出，
    NSSM 从老服务往下就找不到它了。

    老服务拉起更新器的方式（2.8.4 及以前的 main.py）远程改不了，只能在更新器这一侧解决。
    """
    flags = (getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
             | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200))
    try:
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:], "--detached"],
            cwd=str(Path.cwd()),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=flags,
        )
    except Exception as e:
        log(f"❌ 无法脱离老服务的进程树: {e}，中止（老服务未受影响）")
        return False
    return True


_instance_lock = None


def acquire_instance_lock(updates: Path) -> bool:
    """同一时刻只允许一个更新器干活（不分目标版本）

    更新器脱离进程树后，老服务崩溃重启不会再连带杀掉它；重启后的老服务不知道
    升级正在进行，会重新下载、再拉起一个更新器 —— 两个更新器同时删建新目录、
    装卸同名服务，互相踩坏。用 Windows 文件字节锁：进程退出（含被杀）时系统自动释放，
    不会留下要人工清理的锁文件。
    """
    global _instance_lock
    if sys.platform != "win32":
        return True
    import msvcrt
    try:
        updates.mkdir(parents=True, exist_ok=True)
        fh = open(updates / "updater.lock", "a+b")
    except OSError:
        return False
    try:
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        fh.close()
        return False
    _instance_lock = fh
    return True


def wait_parent_pid_released(timeout: int = PARENT_PID_WAIT_SEC) -> None:
    """停老服务前，等本进程登记的父进程号不再被别的进程占用

    NSSM 认后代只看「父进程号相同 + 创建时间晚于服务」。本进程的父进程（拉起本进程后
    已退出的那一层）的进程号若恰好被老服务新拉起的 ffmpeg 复用，NSSM 会顺着它找到本进程。
    ffmpeg 一次截图几秒到几十秒，等它让出来再停；等不到也继续 —— 占着号的多半是无关的常驻进程。
    """
    if sys.platform != "win32":
        return
    ppid = os.getppid()
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            proc = run(["tasklist", "/FI", f"PID eq {ppid}", "/NH", "/FO", "CSV"], timeout=20)
        except Exception:
            return
        if f'"{ppid}"' not in (proc.stdout or ""):
            return
        time.sleep(3)
    log(f"  ⚠️ 原父进程号 {ppid} 一直被占用，继续")


def main() -> int:
    global _log_path
    ap = argparse.ArgumentParser(description="v2.7 远程升级执行器")
    ap.add_argument("--install-dir", required=True, help="当前（老）安装目录")
    ap.add_argument("--version", required=True, help="目标版本，如 2.7.1")
    ap.add_argument("--detached", action="store_true", help=argparse.SUPPRESS)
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

    if sys.platform == "win32" and not args.detached:
        if not relaunch_detached():
            return 1
        log(f"更新器已转入独立进程（目标 {version}），本进程退出")
        return 0
    if not acquire_instance_lock(old_dir / "updates"):
        log(f"另一个更新器正在运行，本进程退出（未做任何改动，目标 {version}）")
        return 0
    pending = {}
    try:
        pending = json.loads((work / "pending.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    old_version = str(pending.get("from") or "?")
    record_id = str(pending.get("record_id") or "")
    sha256 = str(pending.get("sha256") or "")      # 3.0.3 及以前的老服务不写，退避就只看时间
    try:
        spawned_at = float(pending.get("at") or 0)
    except (TypeError, ValueError):
        spawned_at = 0.0

    # 3.0.3 及以前的老服务不认 FAILED_*，每 30 分钟就会重下、重拉起更新器 ——
    # 在这里按退避挡住，别每半小时就停一次服务、跑一遍闸门
    wait = retry_wait_sec(old_dir, version, sha256)
    if wait > 0:
        log(f"版本 {version} 上次升级失败，还要等 {int(wait // 60) + 1} 分钟再试，本进程退出（未做任何改动）")
        return 0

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
    if old_svc == new_svc:
        # 目标版本的服务名已经注册（上次回滚 remove 失败后又重推了同一个版本等）。
        # 这不是升级而是同版本原地重装：回滚里 remove 新服务会把这个唯一的服务删掉。
        reason = f"需人工处理：服务 {new_svc} 已存在，同版本原地重装不在自动升级范围内"
        log(f"❌ {reason}（现有服务未受影响）")
        retry = retry_note(record_failure(old_dir, version=version, reason=reason, sha256=sha256, at=spawned_at), manual=True)
        write_result(old_dir, version, old_version, record_id, False, reason, retry=retry)
        return 1
    leftover = registered_state(new_svc)
    if leftover:
        # 上次回滚没删掉的新服务（remove 失败 / 停不下来）。不拦的话会删目录、停老服务，
        # 到 nssm install 才撞上它再回滚；它要是还在跑，删目录等于拆它的家。
        reason = f"需人工处理：上次升级残留的服务 {new_svc}（{leftover}）还在，清理掉再升级"
        log(f"❌ {reason}（现有服务未受影响）")
        retry = retry_note(record_failure(old_dir, version=version, reason=reason, sha256=sha256, at=spawned_at), manual=True)
        write_result(old_dir, version, old_version, record_id, False, reason, retry=retry)
        return 1

    # ── 1) 铺新目录 ────────────────────────────────────────
    try:
        if new_dir.exists():
            log(f"  新目录已存在，先清掉: {new_dir}")
            shutil.rmtree(new_dir)
        log("[1/7] 复制新版本到新目录…")
        shutil.copytree(payload_root, new_dir)
    except Exception as e:
        log(f"❌ 铺新目录失败: {e}（老服务未受影响）")
        reason = f"铺新目录失败: {e}"
        retry = retry_note(record_failure(old_dir, version=version, reason=reason, sha256=sha256, at=spawned_at))
        write_result(old_dir, version, old_version, record_id, False, reason, retry=retry)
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
            reason = f"搬 {name} 失败: {e}"
            retry = retry_note(record_failure(old_dir, new_dir, version=version, reason=reason, sha256=sha256, at=spawned_at))
            write_result(new_dir, version, old_version, record_id, False, reason, mirror=old_dir, retry=retry)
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
            reason = f"搬 deploy/{name} 失败: {e}"
            retry = retry_note(record_failure(old_dir, new_dir, version=version, reason=reason, sha256=sha256, at=spawned_at))
            write_result(new_dir, version, old_version, record_id, False, reason, mirror=old_dir, retry=retry)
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

    set_env_py = new_dir / "deploy" / "set_env.py"
    entry = set_env_py if set_env_py.exists() else (new_dir / "main.py")
    config_args = ["--config", str(new_dir / "config.yaml")]

    # 两道闸门使用新目录；自检走与服务相同的凭证加载入口。
    # 更新器工作目录是旧目录的 updates/<版本>，不能依赖其相对路径。
    try:
        for step, (label, cmd, timeout) in enumerate((
            ("check_config", [python_exe, new_dir / "deploy" / "check_config.py"], 120),
            ("self-check", [python_exe, entry, "--self-check", *config_args], 300),
        ), start=3):
            log(f"[{step}/7] 配置闸门 {label}…")
            try:
                proc = run(cmd, timeout=timeout, cwd=new_dir)
            except subprocess.TimeoutExpired:
                if label == "self-check":
                    # 自检超时：中止这一次、不拉黑
                    raise _NotReady(f"自检超过 {timeout} 秒没跑完") from None
                raise
            output = (proc.stdout or "") + (proc.stderr or "")
            log(output)
            if label == "self-check" and proc.returncode == SELF_CHECK_NOT_READY:
                raise _NotReady(_self_check_problems(output) or "详见 update.log")
            if proc.returncode != 0:
                raise RuntimeError(f"{label} 失败（exit={proc.returncode}）")
    except _NotReady as e:
        reason = f"中台转发自检未通过，保留旧版本，下次检查自动重试。原因：{e}"
        log(f"⏸ {reason}（老服务未受影响）")
        write_result(new_dir, version, old_version, record_id, False, reason, mirror=old_dir)
        return 1
    except Exception as e:
        reason = f"配置闸门失败: {e}"
        log(f"❌ {reason}（老服务未受影响）")
        retry = retry_note(record_failure(old_dir, new_dir, version=version, reason=reason, sha256=sha256, at=spawned_at))
        write_result(new_dir, version, old_version, record_id, False, reason, mirror=old_dir, retry=retry)
        return 1

    old_stop_attempted = False
    new_install_attempted = False
    new_start_attempted = False

    def best_effort(cmd, timeout=90) -> bool:
        try:
            checked_run(cmd, timeout=timeout)
            return True
        except Exception as e:
            log(f"回滚步骤失败，继续处理后续步骤: {e}")
            return False

    def disable_new_autostart() -> bool:
        """不管新服务最后停没停下来，都不能让它下次开机和旧服务一起起来重复巡检。"""
        return best_effort(["sc.exe", "config", new_svc, "start=", "disabled"], timeout=60)

    def wait_during_rollback(service: str, state: str, timeout: int) -> bool:
        try:
            return wait_state(service, state, timeout)
        except Exception as e:
            log(f"回滚状态确认失败 {service}/{state}: {e}")
            return False

    def rollback(reason: str) -> int:
        manual = False
        log(f"↩️ 回滚: {reason}")
        # 清理命令失败不能跳过旧服务恢复。但如果新服务可能仍在运行，
        # 先用 sc 再停一次并确认，避免新旧服务同时向飞书写重复记录。
        stopped = not new_start_attempted
        if new_start_attempted:
            # 还在启动中的服务不接受停止命令（1061），芙蓉苑 10 月就是这样新旧都没起来：先等它起完再停
            wait_while_starting(new_svc, NEW_START_TIMEOUT_SEC)
            best_effort([nssm, "stop", new_svc])
            stopped = wait_during_rollback(new_svc, "STOPPED", STOP_TIMEOUT_SEC)
            if not stopped:
                best_effort(["sc", "stop", new_svc])
                stopped = wait_during_rollback(new_svc, "STOPPED", STOP_TIMEOUT_SEC)
            if not stopped and kill_service_process(new_svc):
                # 两次停止都失败（多半还卡在 START_PENDING）：不兜底的话就是芙蓉苑那样新旧都不起
                stopped = wait_during_rollback(new_svc, "STOPPED", 30)
        if stopped:
            if new_install_attempted and new_svc != old_svc and not sc_state(new_svc):
                # nssm install 本身就失败了：新服务不存在，没有要清理的
                log(f"  新服务 {new_svc} 没注册上，不用清理")
            elif new_install_attempted and new_svc != old_svc:
                # 先关自启动再 remove：remove 失败时也不能留下一个开机会自己起来的服务
                disabled = disable_new_autostart()
                try:
                    checked_run(["sc.exe", "delete", new_svc], timeout=60)
                except Exception as e:
                    hint = ("已禁用自启动，不会开机拉起" if disabled
                            else "自启动也没关掉，开机会和旧服务一起起来，重启前务必手工处理")
                    log(f"🔥 新服务 {new_svc} 移除失败（{hint}），需人工清理: {e}")
                    manual = True
                    # 要进 reason：远端看的是飞书记录，不是这台机器的 update.log
                    reason += f"；新服务 {new_svc} 移除失败，需人工清理"
                    if not disabled:
                        reason += "（新服务自启动未能关闭，重启前务必手工处理）"
        else:
            # 新服务可能还在跑、旧服务已停：操作员多半会重启机器，此时两边都是自启动
            # 就会一起起来。至少把新服务的自启动关掉，让重启后只剩旧服务。
            disabled = new_install_attempted and disable_new_autostart()
            manual = True
            reason += "；无法确认新服务已停止，为避免重复巡检未启动旧服务，需要人工介入"
            if new_install_attempted and not disabled:
                reason += "（新服务自启动未能关闭，重启前务必手工处理）"
            log(f"🔥 {reason}")
        # 先记失败、写结果，再起老服务：老服务起得比这两个文件早，它会立刻重下这个版本、
        # 再停一次自己（3.0.3 及以前还认 BLOCKED_*，这里不再写；退避靠更新器开头那道检查）。
        if manual:
            reason = "需人工处理：" + reason      # 放最前面：报错日志只留前 500 字
        # 回滚的失败按现在算，不按拉起时刻：健康检查可能等了半小时，按拉起时刻算的话
        # 老服务刚起回来就到期了，会紧接着再停一次自己
        count = record_failure(old_dir, new_dir, version=version, reason=reason, sha256=sha256)
        write_result(new_dir, version, old_version, record_id, False, reason, mirror=old_dir,
                     retry=retry_note(count, manual=manual))
        if stopped and old_svc and old_stop_attempted:
            try:
                err = start_and_wait(nssm, old_svc, NEW_START_TIMEOUT_SEC)
                if err and sc_state(old_svc) == "STOPPED":
                    log(f"  老服务第一次没起来（{err}），再试一次")
                    err = start_and_wait(nssm, old_svc, NEW_START_TIMEOUT_SEC)
            except Exception as e:
                err = str(e)
            if not err:
                log(f"✅ 老服务 {old_svc} 已恢复运行")
            else:
                log(f"🔥 老服务 {old_svc} 没能起回来，需要人工介入: {err}")
                # 不管原来是不是已经需人工，都要写进结果：新旧两边都停着，处理优先级最高
                head = f"需人工处理：老服务 {old_svc} 没能起回来（{err[:200]}）；"
                reason = head + reason[len("需人工处理："):] if reason.startswith("需人工处理：") else head + reason
                write_result(new_dir, version, old_version, record_id, False, reason, mirror=old_dir,
                             retry=retry_note(count, manual=True))
        return 1

    # 注册和配置新服务时保留旧服务，切换失败时恢复旧版。
    try:
        import winreg
        wrapper = new_dir / "deploy" / "nssm.exe"
        if not wrapper.is_file():
            raise RuntimeError("新版目录缺少服务管理器")
        log("旧服务仍在运行，开始注册手动启动的新服务")
        checked_run(["sc.exe", "create", new_svc, "binPath=", str(wrapper),
                     "start=", "demand"], timeout=60)
        new_install_attempted = True
        key_path = rf"SYSTEM\CurrentControlSet\Services\{new_svc}\Parameters"
        with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, key_path, 0, winreg.KEY_WRITE) as key:
            winreg.SetValueEx(key, "Application", 0, winreg.REG_EXPAND_SZ, str(python_exe))
            arguments = subprocess.list2cmdline([str(entry), "--as-service", *config_args])
            winreg.SetValueEx(key, "AppParameters", 0, winreg.REG_EXPAND_SZ, arguments)
        for setting in (
            ["AppDirectory", new_dir],
            ["AppStdout", new_dir / "logs" / "service.out.log"],
            ["AppStderr", new_dir / "logs" / "service.err.log"],
            ["AppExit", "Default", "Restart"],
            ["AppRestartDelay", "5000"],
            ["DisplayName", f"摄像头智能巡检 v{version}"],
        ):
            checked_run([nssm, "set", new_svc, *setting], timeout=60)
        if old_svc:
            old_stop_attempted = True
            wait_parent_pid_released()
            log(f"[5/7] 停老服务 {old_svc}…")
            # 老服务本来就停着时 nssm stop 会返回非零，以最终状态为准；超时仍会抛出进回滚
            proc = run([nssm, "stop", old_svc], timeout=90)
            if proc.returncode != 0:
                log(f"  nssm stop 退出码 {proc.returncode}，以 sc 状态为准")
            if not wait_state(old_svc, "STOPPED", STOP_TIMEOUT_SEC):
                raise RuntimeError("老服务停不下来")

        log(f"[6/7] 启动新服务 {new_svc}…")
        health_path = new_dir / "logs" / "service_health.json"
        health_path.unlink(missing_ok=True)
        not_before = time.time()
        new_start_attempted = True
        err = start_and_wait(nssm, new_svc, NEW_START_TIMEOUT_SEC)
        if err:
            raise RuntimeError(f"新服务起不来: {err}")
        if not wait_service_healthy(health_path, version, new_svc, not_before):
            raise RuntimeError(f"新服务 {HEALTH_WAIT_SEC}s 内未通过持续调度心跳检查")
        checked_run(["sc.exe", "config", new_svc, "start=", "auto"], timeout=60)
    except Exception as e:
        return rollback(f"升级切换失败: {e}")

    # 健康检查通过后，新服务已接管。旧服务清理失败保留新服务运行，
    # 不再执行回滚（旧服务删除命令可能已实际生效）。
    if old_svc and old_svc != new_svc:
        log(f"[7/7] 新版本已验证通过，移除老服务 {old_svc}…")
        try:
            checked_run([nssm, "remove", old_svc, "confirm"], timeout=60)
        except Exception as e:
            log(f"⚠️ 新服务已正常接管，旧服务移除失败，请人工清理: {e}")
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
