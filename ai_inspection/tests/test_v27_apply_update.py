"""v2.7 更新器：新目录 + 新服务名，两道闸门都在停老服务之前

最重要的不变量：**闸门失败时老服务根本没被碰过**。
装到新目录的全部意义就在这 —— 老服务全程只是"最后被停掉"，
出任何问题都能立刻 start 回去，回滚代价接近零。
"""
import json
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "deploy"))
import apply_update as au  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_service_registry(monkeypatch):
    monkeypatch.setitem(sys.modules, "winreg", MagicMock())


# ─── 服务命名 ──────────────────────────────────────────────

@pytest.mark.parametrize(("ver", "want"), [
    ("2.7.1", "AiInspection_2_7_1"),
    ("2.10.0", "AiInspection_2_10_0"),
])
def test_service_name_has_no_dots(ver: str, want: str) -> None:
    """NSSM 的服务名不能带点"""
    assert au.service_name_for(ver) == want
    assert "." not in au.service_name_for(ver)


# ─── 搬运清单 ──────────────────────────────────────────────

def test_carry_over_has_config_and_runtime() -> None:
    """两类都要搬：本机配置 + 机器级运行时"""
    assert {"config.yaml", ".env", "config"} <= set(au.CARRY_OVER)
    assert "python" in au.CARRY_OVER
    assert "nssm.exe" in au.CARRY_OVER_IN_DEPLOY


def test_new_install_is_self_contained() -> None:
    """⭐ v2.7 的缺陷：升级包里没有 python/ 和 nssm.exe，不搬的话新目录
    会硬依赖旧目录 —— 而日志里写的是"老目录保留供回滚"，听起来像可选，
    谁清磁盘删了旧目录，服务当场起不来。"""
    import zipfile
    from pathlib import Path as _P
    pkgs = sorted(_P(__file__).resolve().parent.parent.glob("releases/ai_inspection_*.zip"))
    if not pkgs:
        import pytest as _pt
        _pt.skip("本地没有升级包，跳过")
    names = zipfile.ZipFile(pkgs[-1]).namelist()
    # 升级包里确实没有这两样 —— 所以必须靠搬
    assert "python/python.exe" not in names
    assert "deploy/nssm.exe" not in names
    assert "python" in au.CARRY_OVER
    assert "nssm.exe" in au.CARRY_OVER_IN_DEPLOY


def test_never_carries_logs_or_screenshots() -> None:
    """日志/截图留在老目录（历史不切断），ffmpeg 新包自带"""
    for name in ("logs", "screenshots", "ffmpeg", "updates", "backup"):
        assert name in au._NEVER_CARRY
        assert name not in au.CARRY_OVER


# ─── payload 根目录识别 ────────────────────────────────────

def test_finds_payload_root_at_top(tmp_path: Path) -> None:
    root = tmp_path / "payload"
    (root / "src").mkdir(parents=True)
    (root / "main.py").touch()
    assert au._find_payload_root(root) == root


def test_finds_payload_root_nested_one_level(tmp_path: Path) -> None:
    """有的包会多套一层顶层目录"""
    root = tmp_path / "payload" / "ai_inspection"
    (root / "src").mkdir(parents=True)
    (root / "main.py").touch()
    assert au._find_payload_root(tmp_path / "payload") == root


def test_rejects_non_package(tmp_path: Path) -> None:
    (tmp_path / "payload").mkdir()
    assert au._find_payload_root(tmp_path / "payload") is None
    assert au._find_payload_root(tmp_path / "nope") is None


# ─── 失败记录两边都写（v3.0.4 起不拉黑，按退避重试）──────────────

def test_record_failure_writes_to_both_dirs_and_counts_up(tmp_path: Path) -> None:
    """升级失败后可能是老服务继续跑，也可能新的起来了但验证没过 —— 两边按同一个次数退避"""
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir(); new.mkdir()
    assert au.record_failure(old, new, version="2.7.1", reason="校验失败", sha256="a" * 64) == 1
    assert au.record_failure(old, new, version="2.7.1", reason="校验失败", sha256="a" * 64) == 2
    for base in (old, new):
        data = json.loads((base / "updates" / "FAILED_2.7.1.json").read_text(encoding="utf-8"))
        assert data["count"] == 2 and data["reason"] == "校验失败"
        assert not (base / "updates" / "BLOCKED_2.7.1").exists()
    # 发布表换了包：从第 1 次重新算
    assert au.record_failure(old, version="2.7.1", reason="x", sha256="b" * 64) == 1


# ─── 结果落盘（新版本启动时读它回写飞书）────────────────────

def test_write_result_shape(tmp_path: Path) -> None:
    au.write_result(tmp_path, "2.7.1", "2.7.0", "rec_1", True)
    data = json.loads((tmp_path / "updates" / "2.7.1" / "result.json").read_text(encoding="utf-8"))
    assert data["ok"] is True
    assert data["version"] == "2.7.1"
    assert data["from"] == "2.7.0"
    assert data["record_id"] == "rec_1"


def test_write_result_carries_failure_reason(tmp_path: Path) -> None:
    au.write_result(tmp_path, "2.7.1", "2.7.0", "rec_1", False, "self-check 失败")
    data = json.loads((tmp_path / "updates" / "2.7.1" / "result.json").read_text(encoding="utf-8"))
    assert data["ok"] is False
    assert data["reason"] == "self-check 失败"


# ─── 闸门顺序：失败时老服务不能被碰 ─────────────────────────

def _stage(tmp_path: Path) -> tuple[Path, Path]:
    """搭一个能跑到闸门那一步的最小现场"""
    old = tmp_path / "ai_inspection"
    work = old / "updates" / "2.7.1"
    payload = work / "payload"
    (payload / "src").mkdir(parents=True)
    (payload / "main.py").touch()
    (payload / "deploy").mkdir()
    (payload / "deploy" / "check_config.py").touch()
    (old / "logs").mkdir(parents=True)
    (old / "nssm.exe").touch()
    (old / "deploy").mkdir(exist_ok=True)
    (old / "deploy" / "nssm.exe").write_bytes(b"NSSM")
    (old / "python").mkdir(exist_ok=True)
    (old / "python" / "python.exe").write_bytes(b"PY")
    (old / "config.yaml").write_text("site_name: X\n", encoding="utf-8")
    work.joinpath("pending.json").write_text(
        json.dumps({"from": "2.7.0", "record_id": "rec_1"}), encoding="utf-8")
    return old, tmp_path / "ai_inspection_2.7.1"


def _run_main(old: Path, run_results: dict, extra: tuple = ()) -> int:
    """跑 apply_update.main()，用 run_results 决定每条命令的 returncode"""
    def fake_run(cmd, timeout=120, *, cwd=None):
        text = " ".join(str(c) for c in cmd)
        for needle, rc in run_results.items():
            if needle in text:
                return MagicMock(returncode=rc, stdout="", stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")

    argv = ["apply_update.py", "--install-dir", str(old), "--version", "2.7.1", "--detached", *extra]
    with patch.object(sys, "argv", argv), \
            patch.object(au, "run", side_effect=fake_run) as run_mock, \
            patch.object(au, "sc_state", return_value="RUNNING"), \
            patch.object(au, "wait_state", return_value=True), \
            patch.object(au, "wait_service_healthy", return_value=True):
        rc = au.main()
    return rc, run_mock


def test_check_config_failure_never_touches_old_service(tmp_path: Path) -> None:
    """⭐ 静态闸门在停老服务之前 —— 失败时老服务毫发无伤"""
    old, _ = _stage(tmp_path)
    rc, run_mock = _run_main(old, {"check_config.py": 1})
    assert rc == 1
    issued = " ".join(" ".join(str(c) for c in call.args[0]) for call in run_mock.call_args_list)
    assert "stop" not in issued, "配置校验没过却停了老服务"
    assert (old / "updates" / "FAILED_2.7.1.json").exists()
    assert not (old / "updates" / "BLOCKED_2.7.1").exists()
    result = json.loads((old / "updates" / "2.7.1" / "result.json").read_text(encoding="utf-8"))
    assert result["retry"].startswith("第1次") and "自动重试" in result["retry"]


def test_self_check_failure_never_touches_old_service(tmp_path: Path) -> None:
    """⭐ 动态闸门也在停老服务之前"""
    old, _ = _stage(tmp_path)
    rc, run_mock = _run_main(old, {"--self-check": 1})
    assert rc == 1
    issued = " ".join(" ".join(str(c) for c in call.args[0]) for call in run_mock.call_args_list)
    assert "stop" not in issued, "自检没过却停了老服务"


def test_happy_path_removes_old_service_last(tmp_path: Path) -> None:
    """成功路径：先验证新服务真的起来了，最后才移除老服务"""
    old, new = _stage(tmp_path)
    rc, run_mock = _run_main(old, {})
    assert rc == 0
    cmds = [[str(c) for c in call.args[0]] for call in run_mock.call_args_list]

    def _idx(verb: str, svc: str) -> int:
        for i, c in enumerate(cmds):
            if verb in c and svc in c:
                return i
        raise AssertionError(f"没有发出 {verb} {svc}：{cmds}")

    start_new = _idx("start", "AiInspection_2_7_1")
    remove_old = _idx("remove", "AiInspection")
    assert start_new < remove_old, "还没验证新服务就把老服务删了"
    # 本机配置搬过去了，日志没搬
    assert (new / "config.yaml").exists()
    assert not (new / "logs" / "app.log").exists()
    # ⭐ 运行时也搬过去了 → 新目录自包含，旧目录可以删
    assert (new / "python" / "python.exe").read_bytes() == b"PY"
    assert (new / "deploy" / "nssm.exe").read_bytes() == b"NSSM"


def test_old_dir_is_kept_for_rollback(tmp_path: Path) -> None:
    """老目录保留：出问题时它是唯一的取证和回滚材料"""
    old, _ = _stage(tmp_path)
    rc, _ = _run_main(old, {})
    assert rc == 0
    assert old.exists()
    assert (old / "config.yaml").exists()


# ─── 中文 Windows 现场才暴露的问题（2.8.5 首次远程升级）──────────

def test_log_survives_gbk_stdout(tmp_path: Path, monkeypatch) -> None:
    """更新器的 stdout 是 GBK，编不了 ✓ —— 2.8.5 在盛唐城G4 就死在这一行，
    而且先打屏后写文件，update.log 里连这行都没有"""
    import io
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(io.BytesIO(), encoding="gbk"))
    monkeypatch.setattr(au, "_log_path", tmp_path / "update.log")
    au.log("  · config.yaml ✓")
    au.log("🔥 更新器异常退出")
    text = (tmp_path / "update.log").read_text(encoding="utf-8")
    assert "config.yaml ✓" in text and "🔥" in text


def test_run_tolerates_undecodable_output() -> None:
    """nssm 输出 UTF-16，按系统代码页严格解码会把成功的命令变成异常"""
    proc = au.run([sys.executable, "-c",
                   "import sys; sys.stdout.buffer.write(b'\\xff\\xfeS\\x00\\x80\\xff')"])
    assert proc.returncode == 0


def test_check_config_survives_gbk_stdout() -> None:
    """check_config 结论行带 ✅/❌；被管道调用、stdout 为 GBK 时原来会崩成 exit=1，
    配置明明没问题，升级也永远过不了这道闸门"""
    import os
    import subprocess
    script = Path(__file__).resolve().parent.parent / "deploy" / "check_config.py"
    proc = subprocess.run([sys.executable, str(script)], capture_output=True, timeout=120,
                          env={**os.environ, "PYTHONIOENCODING": "gbk"})
    assert b"UnicodeEncodeError" not in proc.stderr, proc.stderr.decode("gbk", "replace")


def test_windows_updater_leaves_service_process_tree(tmp_path: Path, monkeypatch) -> None:
    """⭐ nssm stop 按父进程 ID 杀进程树，更新器是老服务拉起的子进程 ——
    不再隔一层的话，[5/7] 停老服务时更新器自己也被杀，机器停在「旧服务已停、新服务没起」"""
    old, _ = _stage(tmp_path)
    monkeypatch.setattr(sys, "platform", "win32")
    argv = ["apply_update.py", "--install-dir", str(old), "--version", "2.7.1"]
    with patch.object(sys, "argv", argv), \
            patch("subprocess.Popen") as popen, \
            patch.object(au, "run") as run_mock:
        rc = au.main()
    assert rc == 0
    child = [str(a) for a in popen.call_args.args[0]]
    assert child[-1] == "--detached"
    assert "--install-dir" in child and "2.7.1" in child
    assert popen.call_args.kwargs["creationflags"] & 0x00000008      # DETACHED_PROCESS
    run_mock.assert_not_called()                                       # 本层什么都不碰


@pytest.fixture
def fake_msvcrt(monkeypatch):
    """在非 Windows 上模拟 msvcrt 文件锁；locked=True 表示锁已被别的进程拿着"""
    import types
    mod = types.SimpleNamespace(LK_NBLCK=2, locked=False)

    def locking(fd, mode, nbytes):
        if mod.locked:
            raise OSError(36, "Resource deadlock avoided")
    mod.locking = locking
    monkeypatch.setitem(sys.modules, "msvcrt", mod)
    monkeypatch.setattr(au, "_instance_lock", None)
    return mod


def test_detached_updater_does_the_work(tmp_path: Path, monkeypatch, fake_msvcrt) -> None:
    """带 --detached 的那一层不再派生，直接走完升级"""
    old, _ = _stage(tmp_path)
    monkeypatch.setattr(sys, "platform", "win32")
    with patch("subprocess.Popen") as popen:
        rc, _ = _run_main(old, {})
    assert rc == 0
    popen.assert_not_called()


def test_second_updater_backs_off(tmp_path: Path, monkeypatch, fake_msvcrt) -> None:
    """老服务崩溃重启后会再拉起一个更新器；锁被占着就什么都不碰，直接退出"""
    old, new = _stage(tmp_path)
    monkeypatch.setattr(sys, "platform", "win32")
    fake_msvcrt.locked = True
    rc, run_mock = _run_main(old, {})
    assert rc == 0
    run_mock.assert_not_called()
    assert not new.exists()
    assert not (old / "updates" / "BLOCKED_2.7.1").exists()



def test_recent_failure_exits_before_touching_anything(tmp_path: Path, monkeypatch, fake_msvcrt) -> None:
    """3.0.3 及以前的老服务不认 FAILED_*，每 30 分钟就拉起更新器 ——
    更新器自己按退避挡住，不每半小时停一次服务、跑一遍闸门"""
    old, new = _stage(tmp_path)
    monkeypatch.setattr(sys, "platform", "win32")
    (old / "updates" / "FAILED_2.7.1.json").write_text(
        json.dumps({"count": 2, "at": time.time() - 1900}), encoding="utf-8")   # 第 2 次要等 1 小时
    rc, run_mock = _run_main(old, {})
    assert rc == 0
    run_mock.assert_not_called()
    assert not new.exists()


def test_new_package_skips_backoff(tmp_path: Path, monkeypatch, fake_msvcrt) -> None:
    """发布表换了包（pending.json 里的 SHA256 和失败记录不同）：不等退避"""
    old, new = _stage(tmp_path)
    monkeypatch.setattr(sys, "platform", "win32")
    pending = old / "updates" / "2.7.1" / "pending.json"
    data = json.loads(pending.read_text(encoding="utf-8")) if pending.exists() else {"from": "2.7.0"}
    data["sha256"] = "b" * 64
    pending.parent.mkdir(parents=True, exist_ok=True)
    pending.write_text(json.dumps(data), encoding="utf-8")
    (old / "updates" / "FAILED_2.7.1.json").write_text(
        json.dumps({"count": 3, "at": time.time() - 60, "sha256": "a" * 64}), encoding="utf-8")
    rc, _ = _run_main(old, {})
    assert rc == 0 and new.exists()


def test_backoff_capped_when_clock_was_ahead(tmp_path: Path) -> None:
    """失败时电脑时间偏快、后来校正回来：最多等一档，不能变成又一次拉黑"""
    (tmp_path / "updates").mkdir()
    (tmp_path / "updates" / "FAILED_2.7.1.json").write_text(
        json.dumps({"count": 1, "at": time.time() + 365 * 86400}), encoding="utf-8")
    assert au.retry_wait_sec(tmp_path, "2.7.1") == 0          # 记录在未来 = 当时时间偏快：不作数，马上试
    (tmp_path / "updates" / "FAILED_2.7.1.json").write_text(
        json.dumps({"count": 1, "at": time.time() - 1700}), encoding="utf-8")
    assert au.retry_wait_sec(tmp_path, "2.7.1") == 0          # 只差不到 5 分钟：这一轮就试


def test_failure_time_counts_from_updater_spawn(tmp_path: Path) -> None:
    """停老服务之前的失败（铺目录、配置闸门）：退避从拉起更新器的时刻算"""
    spawned = time.time() - 2400
    au.record_failure(tmp_path, version="2.7.1", reason="x", at=spawned)
    data = json.loads((tmp_path / "updates" / "FAILED_2.7.1.json").read_text(encoding="utf-8"))
    assert data["at"] == spawned
    assert au.retry_wait_sec(tmp_path, "2.7.1") == 0
    au.record_failure(tmp_path, version="2.7.2", reason="x", at=time.time() + 9999)   # 不合理的时刻：用现在
    data = json.loads((tmp_path / "updates" / "FAILED_2.7.2.json").read_text(encoding="utf-8"))
    assert abs(data["at"] - time.time()) < 5


def test_rollback_failure_counts_from_now(tmp_path: Path) -> None:
    """⭐ 健康检查等了半小时才回滚：按拉起时刻算的话老服务刚起回来就到期，会紧接着再停一次"""
    old, _ = _stage(tmp_path)
    pending = old / "updates" / "2.7.1" / "pending.json"
    pending.parent.mkdir(parents=True, exist_ok=True)
    pending.write_text(json.dumps({"from": "2.7.0", "at": time.time() - 2400}), encoding="utf-8")
    with patch.object(sys, "argv", ["apply_update.py", "--install-dir", str(old), "--version", "2.7.1", "--detached"]), \
            patch.object(au, "run", return_value=MagicMock(returncode=0, stdout="", stderr="")), \
            patch.object(au, "sc_state", return_value="STOPPED"), \
            patch.object(au, "wait_state", return_value=True), \
            patch.object(au, "wait_service_healthy", return_value=False):
        assert au.main() == 1
    data = json.loads((old / "updates" / "FAILED_2.7.1.json").read_text(encoding="utf-8"))
    assert abs(data["at"] - time.time()) < 5
    assert au.retry_wait_sec(old, "2.7.1") > 1700


def test_leftover_new_service_is_refused_before_touching_anything(tmp_path: Path) -> None:
    """上次回滚没删掉的新服务还在：不删目录、不停老服务，报需人工处理"""
    old, new = _stage(tmp_path)
    new.mkdir(exist_ok=True)
    (new / "keep.txt").write_text("残留服务正在用", encoding="utf-8")
    issued = []

    def fake_run(cmd, timeout=120, *, cwd=None):
        text = " ".join(str(c) for c in cmd)
        issued.append(text)
        if text == "sc query AiInspection_2_7_1":
            return MagicMock(returncode=0, stdout="STATE              : 4  RUNNING", stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")

    argv = ["apply_update.py", "--install-dir", str(old), "--version", "2.7.1", "--detached"]
    with patch.object(sys, "argv", argv), patch.object(au, "run", side_effect=fake_run), \
            patch.object(au, "existing_service", return_value="AiInspection_2_7_0"):
        assert au.main() == 1
    assert (new / "keep.txt").exists(), "残留服务的目录被删了"
    assert not any(" stop " in c or " install " in c for c in issued)
    result = json.loads((old / "updates" / "2.7.1" / "result.json").read_text(encoding="utf-8"))
    assert result["reason"].startswith("需人工处理") and "需人工处理" in result["retry"]


def test_failure_past_backoff_is_retried(tmp_path: Path, monkeypatch, fake_msvcrt) -> None:
    old, new = _stage(tmp_path)
    monkeypatch.setattr(sys, "platform", "win32")
    (old / "updates" / "BLOCKED_2.7.1").write_text("老版本写的拉黑标记", encoding="utf-8")
    (old / "updates" / "FAILED_2.7.1.json").write_text(
        json.dumps({"count": 1, "at": time.time() - 1900}), encoding="utf-8")
    rc, _ = _run_main(old, {})
    assert rc == 0 and new.exists()


def test_waits_until_parent_pid_released(monkeypatch) -> None:
    """原父进程号被别的进程（如 ffmpeg）复用时，等它退出再停老服务"""
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(au.os, "getppid", lambda: 4242)
    monkeypatch.setattr(au.time, "sleep", lambda s: None)
    outputs = iter(['"ffmpeg.exe","4242","Services","0","9,000 K"\n'] * 2 + [""])
    with patch.object(au, "run", side_effect=lambda *a, **k: MagicMock(stdout=next(outputs))) as run_mock:
        au.wait_parent_pid_released(timeout=60)
    assert run_mock.call_count == 3
    assert "PID eq 4242" in " ".join(run_mock.call_args.args[0])


def test_parent_pid_check_happens_before_stopping_old_service(tmp_path: Path, monkeypatch, fake_msvcrt) -> None:
    old, _ = _stage(tmp_path)
    monkeypatch.setattr(sys, "platform", "win32")
    rc, run_mock = _run_main(old, {})
    assert rc == 0
    cmds = [" ".join(str(c) for c in call.args[0]) for call in run_mock.call_args_list]
    tasklist = next(i for i, c in enumerate(cmds) if c.startswith("tasklist"))
    stop_old = next(i for i, c in enumerate(cmds) if " stop AiInspection" in c)
    assert tasklist < stop_old


def test_rollback_records_failure_before_restarting_old_service(tmp_path: Path) -> None:
    """⭐ 先记失败再起老服务 —— 反过来的话老服务会立刻重下这个版本、再停一次自己"""
    old, _ = _stage(tmp_path)
    marker = old / "updates" / "FAILED_2.7.1.json"
    seen = {}

    def fake_run(cmd, timeout=120, *, cwd=None):
        text = " ".join(str(c) for c in cmd)
        if "start AiInspection" in text and "AiInspection_2_7_1" not in text:
            seen["blocked_when_old_started"] = marker.exists()
        rc = 1 if "start AiInspection_2_7_1" in text else 0
        return MagicMock(returncode=rc, stdout="", stderr="")

    argv = ["apply_update.py", "--install-dir", str(old), "--version", "2.7.1", "--detached"]
    with patch.object(sys, "argv", argv), \
            patch.object(au, "run", side_effect=fake_run), \
            patch.object(au, "sc_state", return_value="STOPPED"), \
            patch.object(au, "wait_state", return_value=True), \
            patch.object(au, "wait_service_healthy", return_value=True):
        rc = au.main()
    assert rc == 1
    assert seen.get("blocked_when_old_started") is True


def test_relaunch_failure_aborts_before_touching_old_service(tmp_path: Path, monkeypatch) -> None:
    """拉不起独立进程就别往下走：留在进程树里停老服务，等于远程把自己搞挂"""
    old, _ = _stage(tmp_path)
    monkeypatch.setattr(sys, "platform", "win32")
    argv = ["apply_update.py", "--install-dir", str(old), "--version", "2.7.1"]
    with patch.object(sys, "argv", argv), \
            patch("subprocess.Popen", side_effect=OSError("denied")), \
            patch.object(au, "run") as run_mock:
        rc = au.main()
    assert rc == 1
    run_mock.assert_not_called()
    assert not (old / "updates" / "BLOCKED_2.7.1").exists()   # 可重试的故障，不拉黑



def test_self_check_not_ready_aborts_without_blacklisting(tmp_path: Path) -> None:
    """⭐ 飞书表没改好 / 网关抖了一下：只中止这一次，不拉黑 —— 改好后下一轮自动再升"""
    old, _ = _stage(tmp_path)

    def fake_run(cmd, timeout=120, *, cwd=None):
        text = " ".join(str(c) for c in cmd)
        if "--self-check" in text:
            return MagicMock(returncode=au.SELF_CHECK_NOT_READY, stderr="",
                             stdout="2026-10-09 ERROR 自检失败: 巡检记录表缺字段「恢复照片」\n")
        return MagicMock(returncode=0, stdout="", stderr="")

    argv = ["apply_update.py", "--install-dir", str(old), "--version", "2.7.1", "--detached"]
    with patch.object(sys, "argv", argv), patch.object(au, "run", side_effect=fake_run) as run_mock:
        rc = au.main()
    assert rc == 1
    assert not (old / "updates" / "BLOCKED_2.7.1").exists()
    assert not (old / "updates" / "FAILED_2.7.1.json").exists(), "没就绪不算失败，下次检查直接再试"
    issued = " ".join(" ".join(str(c) for c in call.args[0]) for call in run_mock.call_args_list)
    assert " stop " not in issued, "没就绪却停了老服务"
    result = json.loads((old / "updates" / "2.7.1" / "result.json").read_text(encoding="utf-8"))
    assert result["ok"] is False and "巡检记录表缺字段「恢复照片」" in result["reason"]


def test_other_self_check_failures_retry_with_backoff(tmp_path: Path) -> None:
    old, _ = _stage(tmp_path)
    rc, _ = _run_main(old, {"--self-check": 1})
    assert rc == 1 and (old / "updates" / "FAILED_2.7.1.json").exists()
    assert not (old / "updates" / "BLOCKED_2.7.1").exists()



def test_self_check_timeout_is_not_ready(tmp_path: Path) -> None:
    """飞书 / 网关慢到自检跑不完，不是包坏了：中止、不拉黑"""
    import subprocess
    old, _ = _stage(tmp_path)

    def fake_run(cmd, timeout=120, *, cwd=None):
        if "--self-check" in " ".join(str(c) for c in cmd):
            raise subprocess.TimeoutExpired(cmd, timeout)
        return MagicMock(returncode=0, stdout="", stderr="")

    argv = ["apply_update.py", "--install-dir", str(old), "--version", "2.7.1", "--detached"]
    with patch.object(sys, "argv", argv), patch.object(au, "run", side_effect=fake_run):
        assert au.main() == 1
    assert not (old / "updates" / "BLOCKED_2.7.1").exists()
    result = json.loads((old / "updates" / "2.7.1" / "result.json").read_text(encoding="utf-8"))
    assert "300 秒" in result["reason"]



def test_install_failure_reports_nssm_output_and_skips_cleanup(tmp_path: Path) -> None:
    """2.8.6 在观云海：nssm install 返回 5。要把 nssm 自己的报错带进结果，
    新服务根本没注册上时不要去清理它、也不要报「自启动未能关闭」吓人"""
    old, _ = _stage(tmp_path)
    issued = []

    def fake_run(cmd, timeout=120, *, cwd=None):
        text = " ".join(str(c) for c in cmd)
        issued.append(text)
        if " create AiInspection_2_7_1" in text:
            return MagicMock(returncode=5, stdout="", stderr="E\x00r\x00r\x00o\x00r\x00 creating service! 拒绝访问。")
        return MagicMock(returncode=0, stdout="", stderr="")

    states = {"AiInspection": "STOPPED", "AiInspection_2_7_1": ""}
    argv = ["apply_update.py", "--install-dir", str(old), "--version", "2.7.1", "--detached"]
    with patch.object(sys, "argv", argv), \
            patch.object(au, "run", side_effect=fake_run), \
            patch.object(au, "sc_state", side_effect=lambda name: states.get(name, "")), \
            patch.object(au, "wait_state", return_value=True), \
            patch.object(au, "existing_service", return_value="AiInspection"):
        assert au.main() == 1
    result = json.loads((old / "updates" / "2.7.1" / "result.json").read_text(encoding="utf-8"))
    assert "Error creating service! 拒绝访问。" in result["reason"]
    assert "自启动未能关闭" not in result["reason"]
    assert not any(" remove AiInspection_2_7_1" in t or "SERVICE_DISABLED" in t for t in issued)
    assert not any(" stop AiInspection" in t for t in issued)  # 注册失败发生在停旧服务前
