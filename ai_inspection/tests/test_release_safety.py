"""上线闸门：凭证不落日志、自检路径正确、异常回滚及持续心跳。"""
import json
from types import SimpleNamespace
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from cryptography.fernet import Fernet

import main
from tests.test_v27_apply_update import _stage, au
from tests.conftest import make_config, make_point, make_rule


ROOT = Path(__file__).resolve().parent.parent


def test_launcher_loads_credentials_without_logging_values(tmp_path):
    install = tmp_path / "installed"
    (install / "deploy").mkdir(parents=True)
    (install / "config").mkdir()
    shutil.copy2(ROOT / "deploy" / "set_env.py", install / "deploy" / "set_env.py")
    key = Fernet.generate_key()
    secret = "test-short-secret"
    token = Fernet(key).encrypt(secret.encode()).decode()
    (install / "config" / "install_key.bin").write_bytes(key)
    (install / ".env").write_text(
        f"FEISHU_APP_SECRET={token}\nAI_API_KEY=test-plain-key\nINSTALL_FERNET_KEY={key.decode()}\n"
    )
    (install / "main.py").write_text(
        "import os\nfrom pathlib import Path\n"
        "assert os.environ['FEISHU_APP_SECRET'] == 'test-short-secret'\n"
        "assert os.environ['AI_API_KEY'] == 'test-plain-key'\n"
        "assert Path.cwd() == Path(__file__).parent\n"
        "print('child started')\n"
    )
    proc = subprocess.run(
        [sys.executable, str(install / "deploy" / "set_env.py")],
        cwd=tmp_path, capture_output=True, text=True, timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    assert "child started" in proc.stdout
    for value in (secret, "test-plain-key", key.decode(), token):
        assert value[:8] not in proc.stdout + proc.stderr


def test_upgrade_gates_use_new_directory_and_launcher(tmp_path, monkeypatch):
    old, new = _stage(tmp_path)
    payload = old / "updates" / "2.7.1" / "payload"
    # 本机没有 Windows 嵌入式 Python，使用当前解释器运行真实子进程闸门。
    shutil.rmtree(old / "python")
    shutil.copy2(ROOT / "deploy" / "set_env.py", payload / "deploy" / "set_env.py")
    (old / ".env").write_text("AI_GATE_TEST_TOKEN=from-new-env\n")
    (payload / "main.py").write_text(
        "import argparse, os\nfrom pathlib import Path\n"
        "p=argparse.ArgumentParser()\np.add_argument('--self-check', action='store_true')\n"
        "p.add_argument('--config')\na=p.parse_args()\n"
        "assert a.self_check\nassert Path(a.config).is_absolute()\n"
        "assert Path(a.config).parent == Path.cwd() == Path(__file__).parent\n"
        "assert Path(a.config).read_text() == 'site_name: X\\n'\n"
        "assert os.environ['AI_GATE_TEST_TOKEN'] == 'from-new-env'\n"
    )
    (payload / "deploy" / "check_config.py").write_text(
        "from pathlib import Path\nassert Path.cwd() == Path(__file__).resolve().parent.parent\n"
    )
    monkeypatch.chdir(old / "updates" / "2.7.1")
    real_run = au.run
    commands = []
    def run(cmd, timeout=120, *, cwd=None):
        commands.append([str(c) for c in cmd])
        if str(cmd[0]) == sys.executable:
            return real_run(cmd, timeout, cwd=cwd)
        return MagicMock(returncode=0, stdout="", stderr="")
    with patch.object(sys, "argv", ["apply_update.py", "--install-dir", str(old), "--version", "2.7.1"]), \
            patch.object(au, "run", side_effect=run), \
            patch.object(au, "sc_state", return_value="RUNNING"), \
            patch.object(au, "wait_state", return_value=True), \
            patch.object(au, "wait_service_healthy", return_value=True):
        assert au.main() == 0
    self_check = next(c for c in commands if "--self-check" in c)
    assert self_check[1] == str(new / "deploy" / "set_env.py")
    service = next(c for c in commands if "install" in c)
    assert service[4] == self_check[1]
    assert service[-2:] == ["--config", str(new / "config.yaml")]


@pytest.mark.parametrize("operation,failure", [
    (op, f)
    for op in ["stop-old", "install", "set", "start-new", "health"]
    for f in ["timeout", "nonzero"]
    # nssm stop 对已停止的服务返回非零，以最终状态为准，不算失败，
    # 见 test_stopped_old_service_does_not_abort_upgrade；
    # nssm start 返回非零或超时也看服务实际状态（v3.0.5），见 test_slow_start_* / test_start_*
    if (op, f) not in (("stop-old", "nonzero"), ("start-new", "nonzero"), ("start-new", "timeout"))
])
def test_switch_failure_restores_old_service(tmp_path, operation, failure):
    old, new = _stage(tmp_path)
    old_svc, new_svc = "AiInspection", "AiInspection_2_7_1"
    calls = []
    failed = False
    def run(cmd, timeout=120, *, cwd=None):
        nonlocal failed
        cmd = [str(c) for c in cmd]
        calls.append(cmd)
        target = (
            (operation == "stop-old" and cmd[1:3] == ["stop", old_svc])
            or (operation in ("install", "set") and cmd[1] == operation)
            or (operation == "start-new" and cmd[1:3] == ["start", new_svc])
        )
        if target and not failed:
            failed = True
            if failure == "timeout":
                raise subprocess.TimeoutExpired(cmd, timeout)
            return MagicMock(returncode=1, stdout="", stderr="failed")
        return MagicMock(returncode=0, stdout="", stderr="")
    def health(*args):
        if operation == "health":
            if failure == "timeout":
                raise OSError("health read failed")
            return False
        return True
    with patch.object(sys, "argv", ["apply_update.py", "--install-dir", str(old), "--version", "2.7.1"]), \
            patch.object(au, "run", side_effect=run), \
            patch.object(au, "sc_state", return_value="RUNNING"), \
            patch.object(au, "wait_state", return_value=True), \
            patch.object(au, "wait_service_healthy", side_effect=health):
        assert au.main() == 1
    assert any(c[1:3] == ["start", old_svc] for c in calls)
    assert not any(c[1:3] == ["remove", old_svc] for c in calls)
    assert (old / "updates" / "FAILED_2.7.1.json").exists()      # v3.0.4：记失败、按退避重试，不再拉黑
    assert not (old / "updates" / "BLOCKED_2.7.1").exists()
    assert not json.loads((new / "updates" / "2.7.1" / "result.json").read_text())["ok"]
    # 回滚后起来的是老服务，失败结果必须在老目录也有一份，否则永远回写不到飞书
    assert not json.loads((old / "updates" / "2.7.1" / "result.json").read_text())["ok"]


def test_stopped_old_service_does_not_abort_upgrade(tmp_path):
    """老服务本来就停着（崩了/人工停的）：nssm stop 返回非零，但 sc 状态已是 STOPPED，升级要继续。"""
    old, new = _stage(tmp_path)
    calls = []
    def run(cmd, timeout=120, *, cwd=None):
        cmd = [str(c) for c in cmd]
        calls.append(cmd)
        if cmd[1:3] == ["stop", "AiInspection"]:
            return MagicMock(returncode=1, stdout="", stderr="Unexpected status SERVICE_STOPPED")
        return MagicMock(returncode=0, stdout="", stderr="")
    with patch.object(sys, "argv", ["apply_update.py", "--install-dir", str(old), "--version", "2.7.1"]), \
            patch.object(au, "run", side_effect=run), \
            patch.object(au, "sc_state", return_value="RUNNING"), \
            patch.object(au, "wait_state", return_value=True), \
            patch.object(au, "wait_service_healthy", return_value=True):
        assert au.main() == 0
    assert any(c[1:3] == ["install", "AiInspection_2_7_1"] for c in calls)
    assert any(c[1:3] == ["remove", "AiInspection"] for c in calls)
    assert json.loads((new / "updates" / "2.7.1" / "result.json").read_text())["ok"]


def test_same_named_service_is_refused_before_touching_anything(tmp_path):
    """目标版本的服务名已存在 = 同版本原地重装。回滚里的 remove 会删掉唯一的服务，必须在动手前拒绝。"""
    old, new = _stage(tmp_path)
    calls = []
    def run(cmd, timeout=120, *, cwd=None):
        calls.append([str(c) for c in cmd])
        return MagicMock(returncode=0, stdout="", stderr="")
    with patch.object(sys, "argv", ["apply_update.py", "--install-dir", str(old), "--version", "2.7.1"]), \
            patch.object(au, "run", side_effect=run), \
            patch.object(au, "existing_service", return_value="AiInspection_2_7_1"), \
            patch.object(au, "wait_state", return_value=True), \
            patch.object(au, "wait_service_healthy", return_value=True):
        assert au.main() == 1
    assert calls == [], "拒绝必须发生在任何 nssm/sc 命令之前"
    assert not new.exists()
    assert (old / "updates" / "FAILED_2.7.1.json").exists()
    result = json.loads((old / "updates" / "2.7.1" / "result.json").read_text())
    assert result["ok"] is False and result["reason"].startswith("需人工处理") and "需人工处理" in result["retry"]


def test_rollback_disables_autostart_when_new_service_cannot_be_removed(tmp_path):
    """remove 失败时新服务还带着 SERVICE_AUTO_START，下次开机会和老服务一起起来重复巡检。
    必须先禁自启动再 remove，且 remove 失败不能跳过老服务恢复。"""
    old, _ = _stage(tmp_path)
    calls = []
    def run(cmd, timeout=120, *, cwd=None):
        cmd = [str(c) for c in cmd]
        calls.append(cmd)
        if cmd[1:3] == ["remove", "AiInspection_2_7_1"]:
            return MagicMock(returncode=1, stdout="", stderr="busy")
        return MagicMock(returncode=0, stdout="", stderr="")
    with patch.object(sys, "argv", ["apply_update.py", "--install-dir", str(old), "--version", "2.7.1"]), \
            patch.object(au, "run", side_effect=run), \
            patch.object(au, "sc_state", return_value="RUNNING"), \
            patch.object(au, "wait_state", return_value=True), \
            patch.object(au, "wait_service_healthy", return_value=False):
        assert au.main() == 1
    disable = next(i for i, c in enumerate(calls)
                   if c[1:] == ["set", "AiInspection_2_7_1", "Start", "SERVICE_DISABLED"])
    remove = next(i for i, c in enumerate(calls) if c[1:3] == ["remove", "AiInspection_2_7_1"])
    assert disable < remove
    assert any(c[1:3] == ["start", "AiInspection"] for c in calls)
    assert not any(c[1:3] == ["remove", "AiInspection"] for c in calls)
    # 自启动关掉了也得报需人工：残留的新服务会挡住之后每一次升级
    result = json.loads((old / "updates" / "2.7.1" / "result.json").read_text())
    assert result["reason"].startswith("需人工处理") and "移除失败" in result["reason"]
    assert "需人工处理" in result["retry"]


def test_rollback_cleanup_exception_does_not_skip_old_service_start(tmp_path):
    old, _ = _stage(tmp_path)
    calls = []
    def run(cmd, timeout=120, *, cwd=None):
        cmd = [str(c) for c in cmd]
        calls.append(cmd)
        if cmd[1] in ("stop", "remove") and cmd[2] == "AiInspection_2_7_1":
            raise subprocess.TimeoutExpired(cmd, timeout)
        return MagicMock(returncode=0, stdout="", stderr="")
    with patch.object(sys, "argv", ["apply_update.py", "--install-dir", str(old), "--version", "2.7.1"]), \
            patch.object(au, "run", side_effect=run), \
            patch.object(au, "sc_state", return_value="RUNNING"), \
            patch.object(au, "wait_state", return_value=True), \
            patch.object(au, "wait_service_healthy", return_value=False):
        assert au.main() == 1
    assert any(c[1:3] == ["start", "AiInspection"] for c in calls)


@pytest.mark.parametrize("can_stop_new", [True, False])
def test_rollback_falls_back_to_sc_and_never_runs_both_services(tmp_path, can_stop_new):
    old, new = _stage(tmp_path)
    calls = []
    new_stop_checks = 0
    def run(cmd, timeout=120, *, cwd=None):
        calls.append([str(c) for c in cmd])
        return MagicMock(returncode=0, stdout="", stderr="")
    def wait(service, state, timeout):
        nonlocal new_stop_checks
        if service == "AiInspection_2_7_1" and state == "STOPPED":
            new_stop_checks += 1
            if new_stop_checks == 1:
                raise OSError("state query temporarily unavailable")
            return can_stop_new
        return True
    with patch.object(sys, "argv", ["apply_update.py", "--install-dir", str(old), "--version", "2.7.1"]), \
            patch.object(au, "run", side_effect=run), \
            patch.object(au, "sc_state", return_value="RUNNING"), \
            patch.object(au, "wait_state", side_effect=wait), \
            patch.object(au, "wait_service_healthy", return_value=False):
        assert au.main() == 1
    assert ["sc", "stop", "AiInspection_2_7_1"] in calls
    assert any(c[1:3] == ["start", "AiInspection"] for c in calls) == can_stop_new
    # 两个分支都必须关掉新服务的自启动：停不下来时操作员多半会重启机器
    assert any(c[1:] == ["set", "AiInspection_2_7_1", "Start", "SERVICE_DISABLED"] for c in calls)
    if not can_stop_new:
        result = json.loads((new / "updates" / "2.7.1" / "result.json").read_text())
        assert "人工介入" in result["reason"]
        assert "自启动未能关闭" not in result["reason"]


def test_rollback_reports_when_autostart_could_not_be_disabled(tmp_path):
    """禁自启动和 remove 一起失败时，日志与结果不能谎称"不会开机拉起"。"""
    old, new = _stage(tmp_path)
    logs = []
    def run(cmd, timeout=120, *, cwd=None):
        cmd = [str(c) for c in cmd]
        if cmd[1:3] in (["remove", "AiInspection_2_7_1"], ["set", "AiInspection_2_7_1"]) \
                and "SERVICE_AUTO_START" not in cmd:
            return MagicMock(returncode=1, stdout="", stderr="marked for deletion")
        return MagicMock(returncode=0, stdout="", stderr="")
    with patch.object(sys, "argv", ["apply_update.py", "--install-dir", str(old), "--version", "2.7.1"]), \
            patch.object(au, "run", side_effect=run), \
            patch.object(au, "log", side_effect=logs.append), \
            patch.object(au, "sc_state", return_value="RUNNING"), \
            patch.object(au, "wait_state", return_value=True), \
            patch.object(au, "wait_service_healthy", return_value=False):
        assert au.main() == 1
    fire = [m for m in logs if "移除失败" in m]
    assert fire and "自启动也没关掉" in fire[0] and "不会开机拉起" not in fire[0]
    # 远端操作员看的是飞书记录，警告必须进 result.json 的 reason
    assert "自启动未能关闭" in json.loads((old / "updates" / "2.7.1" / "result.json").read_text())["reason"]


def test_self_check_never_publishes_service_health(tmp_path, monkeypatch):
    cfg = make_config()
    cfg.feishu.tables.models = "tbl_models"
    monkeypatch.setattr(main, "_install_dir", lambda: tmp_path)
    with patch.object(sys, "argv", ["main.py", "--self-check"]), \
            patch.object(main.AppConfig, "load", return_value=cfg), \
            patch.object(main, "setup_logging"), \
            patch.object(main, "build_components", return_value=(MagicMock(), MagicMock(), MagicMock(), None)), \
            patch.object(main, "get_active_points_for_site", return_value=[make_point()]), \
            patch.object(main, "check_feishu", return_value=[]), \
            patch.object(main, "check_model", return_value=""), \
            patch.object(main, "run_scheduler") as scheduler, \
            patch.object(main, "_write_service_health") as health:
        assert main.main() == 0
    scheduler.assert_not_called()
    health.assert_not_called()
    assert not (tmp_path / "logs" / "service_health.json").exists()


def test_health_requires_fresh_continuous_heartbeat_from_same_process(tmp_path, monkeypatch):
    path = tmp_path / "health.json"
    clock = [100.0]
    monkeypatch.setattr(au.time, "time", lambda: clock[0])
    monkeypatch.setattr(au.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(au.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(au, "sc_state", lambda service: "RUNNING")
    def heartbeat(_path, **kwargs):
        return json.dumps({"version": "2.7.1", "run_id": "new-run", "pid": 123,
                           "started_at": 100, "heartbeat_at": clock[0]})
    monkeypatch.setattr(Path, "read_text", heartbeat)
    assert au.wait_service_healthy(path, "2.7.1", "svc", 100, timeout=120)
    assert clock[0] >= 100 + au.HEALTH_STABLE_SEC


@pytest.mark.parametrize("scenario", ["static", "old-run", "wrong-version", "restarting", "stopped", "startup-log", "missing"])
def test_health_rejects_false_readiness(tmp_path, monkeypatch, scenario):
    path = tmp_path / "health.json"
    clock = [100.0]
    monkeypatch.setattr(au.time, "time", lambda: clock[0])
    monkeypatch.setattr(au.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(au.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(au, "sc_state", lambda service: "STOPPED" if scenario == "stopped" else "RUNNING")
    def heartbeat(_path, **kwargs):
        if scenario == "missing":
            raise FileNotFoundError()
        if scenario == "startup-log":
            return "启动 v2.7.1\n自检通过\n组件初始化失败"
        return json.dumps({
            "version": "2.7.10" if scenario == "wrong-version" else "2.7.1",
            "run_id": str(int(clock[0] // 6)) if scenario == "restarting" else "run",
            # old-run: 早于本次启动请求且超出时钟回拨容差
            "pid": 123, "started_at": 100 - au.HEALTH_CLOCK_SKEW_SEC - 60 if scenario == "old-run" else 100,
            "heartbeat_at": 100 if scenario == "static" else clock[0],
        })
    monkeypatch.setattr(Path, "read_text", heartbeat)
    # 超时必须大于稳定窗口，否则错误实现也会因为等不够而"恰好"返回 False
    assert not au.wait_service_healthy(path, "2.7.1", "svc", 100, timeout=au.HEALTH_STABLE_SEC * 2)


def test_health_accepts_small_backward_clock_step(tmp_path, monkeypatch):
    """w32time 回拨几十秒不能把健康的新服务判死（started_at 略早于 not_before）。"""
    path = tmp_path / "health.json"
    clock = [100.0]
    monkeypatch.setattr(au.time, "time", lambda: clock[0])
    monkeypatch.setattr(au.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(au.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(au, "sc_state", lambda service: "RUNNING")
    monkeypatch.setattr(Path, "read_text", lambda _p, **kw: json.dumps({
        "version": "2.7.1", "run_id": "run", "pid": 123, "started_at": 100 - 90, "heartbeat_at": clock[0]}))
    assert au.wait_service_healthy(path, "2.7.1", "svc", 100, timeout=200)


def _tick_and_beat(clock, path, run_id="run", started=100.0):
    def tick(seconds):
        clock[0] += seconds
        main._write_service_health(path, run_id, started)
    return tick


def test_health_roundtrip_from_real_writer(tmp_path, monkeypatch):
    """main 的写端 → 真实文件 → apply_update 的读端，锁死字段名契约（改任何一个键名这里就红）。"""
    path = tmp_path / "logs" / "service_health.json"
    clock = [100.0]
    monkeypatch.setattr(au.time, "time", lambda: clock[0])
    monkeypatch.setattr(au.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(au.time, "sleep", _tick_and_beat(clock, path))
    monkeypatch.setattr(au, "sc_state", lambda service: "RUNNING")
    main._write_service_health(path, "run", 100.0)
    assert au.wait_service_healthy(path, main.__version__, "svc", 100.0, timeout=300)
    assert 100 + au.HEALTH_STABLE_SEC <= clock[0] <= 100 + au.HEALTH_STABLE_SEC + 10


def test_health_tolerates_isolated_read_failures(tmp_path, monkeypatch):
    """读文件和服务的原子替换撞车（Windows 共享冲突）只是漏采，不能把已累计的稳定窗口清零。"""
    path = tmp_path / "logs" / "service_health.json"
    clock = [100.0]
    monkeypatch.setattr(au.time, "time", lambda: clock[0])
    monkeypatch.setattr(au.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(au.time, "sleep", _tick_and_beat(clock, path))
    monkeypatch.setattr(au, "sc_state", lambda service: "RUNNING")
    real_read = Path.read_text
    def flaky(self, **kwargs):
        if 120 <= clock[0] < 124:   # 连续两拍读失败，仍在 HEALTH_READ_MISS_LIMIT 之内
            raise PermissionError("sharing violation")
        return real_read(self, **kwargs)
    monkeypatch.setattr(Path, "read_text", flaky)
    main._write_service_health(path, "run", 100.0)
    assert au.wait_service_healthy(path, main.__version__, "svc", 100.0, timeout=300)
    assert clock[0] < 100 + au.HEALTH_STABLE_SEC + 10, "偶发读失败不应重置稳定窗口"


def test_health_writer_publishes_current_process_and_clears_only_own_marker(tmp_path):
    path = tmp_path / "logs" / "service_health.json"
    main._write_service_health(path, "run1", 100)
    data = json.loads(path.read_text())
    assert data["pid"] == os.getpid()
    assert data["version"] == main.__version__
    assert data["heartbeat_at"] >= data["started_at"]
    main._clear_service_health(path, "other-run")
    assert path.exists()
    main._clear_service_health(path, "run1")
    assert not path.exists()


def test_health_job_registers_on_real_scheduler(tmp_path, monkeypatch):
    """MagicMock 抓不住 APScheduler 对 executor 别名/顺序的校验，用真调度器过一遍 start()。"""
    from apscheduler.schedulers.blocking import BlockingScheduler
    inspector = MagicMock()
    inspector._cfg = make_config()
    scheduler = BlockingScheduler(
        timezone="Asia/Shanghai",
        executors={"default": main.APSThreadPoolExecutor(max_workers=2)},
    )
    monkeypatch.setattr(scheduler, "_main_loop", lambda: None)   # start() 注册执行器、派发 STARTED 后立即返回
    monkeypatch.setattr(main, "_install_dir", lambda: tmp_path)
    monkeypatch.setattr(main, "get_active_points_for_site", lambda *args: [make_point()])
    monkeypatch.setattr("src.feishu_business.get_rules_by_codes", lambda *args: {"20260624003": make_rule()})
    monkeypatch.setattr(main, "build_per_point_scheduler", lambda *args: scheduler)
    path = tmp_path / "logs" / "service_health.json"
    seen = {}
    real_clear = main._clear_service_health
    def spy_clear(p, run_id):
        seen["exists_before_clear"] = p.exists()
        real_clear(p, run_id)
    monkeypatch.setattr(main, "_clear_service_health", spy_clear)
    try:
        with patch.object(main.signal, "signal"):
            assert main.run_scheduler(inspector, None, 10) == 0
        job = scheduler.get_job("service_health")
        assert job is not None and job.executor == "service_health"
        assert job.misfire_grace_time == 5
        assert "service_health" in scheduler._executors
        # _process_jobs 派发时就是这一步查执行器，别名对不上这里会 KeyError
        assert scheduler._lookup_executor(job.executor) is not None
    finally:
        scheduler.shutdown(wait=False)
    assert seen["exists_before_clear"], "STARTED 事件应已写出第一拍心跳"
    assert not path.exists()


def test_scheduler_publishes_health_only_after_start_event(tmp_path, monkeypatch):
    inspector = MagicMock()
    inspector._cfg = make_config()
    scheduler = MagicMock()
    monkeypatch.setattr(main, "_install_dir", lambda: tmp_path)
    monkeypatch.setattr(main, "get_active_points_for_site", lambda *args: [make_point()])
    monkeypatch.setattr("src.feishu_business.get_rules_by_codes", lambda *args: {"20260624003": make_rule()})
    monkeypatch.setattr(main, "build_per_point_scheduler", lambda *args: scheduler)
    path = tmp_path / "logs" / "service_health.json"
    def start():
        assert not path.exists()
        listener, event = scheduler.add_listener.call_args.args
        assert event == main.EVENT_SCHEDULER_STARTED
        listener(None)
        assert json.loads(path.read_text())["version"] == main.__version__
    scheduler.start.side_effect = start
    with patch.object(main.signal, "signal"):
        assert main.run_scheduler(inspector, None, 10) == 0
    assert scheduler.add_job.call_args.kwargs["id"] == "service_health"
    assert scheduler.add_job.call_args.kwargs["executor"] == "service_health"
    assert scheduler.add_executor.call_args.kwargs["alias"] == "service_health"
    assert not path.exists()


class _Clock:
    """假时钟：sleep 把时间往前推，服务状态按时间线变化 —— 能抓住「等待上限被改短」这种回退"""
    def __init__(self, monkeypatch):
        import time as real
        self.now = 1_800_000_000.0
        monkeypatch.setattr(au, "time", SimpleNamespace(
            time=lambda: self.now, monotonic=lambda: self.now,
            sleep=lambda s: setattr(self, "now", self.now + s),
            strftime=real.strftime, localtime=real.localtime))


def _fake_service(clock, *, new_running_after=None, new_stopped_after=None, old="RUNNING"):
    """新服务启动后先 START_PENDING，new_running_after 秒后 RUNNING（None = 一直卡着）；
    停止命令只在非 START_PENDING 时生效；taskkill 让它立刻 STOPPED。"""
    st = {"AiInspection": old, "AiInspection_2_7_1": "", "started": None, "killed": False}
    calls = []

    def new_state():
        if st["killed"] or st["AiInspection_2_7_1"] == "STOPPED":
            return "STOPPED"
        if st["started"] is None:
            return st["AiInspection_2_7_1"]
        age = clock.now - st["started"]
        if new_stopped_after is not None and age >= new_stopped_after:
            return "STOPPED"
        if new_running_after is not None and age >= new_running_after:
            return "RUNNING"
        return "START_PENDING"

    def sc_state(name):
        return new_state() if name == "AiInspection_2_7_1" else st["AiInspection"]

    def run(cmd, timeout=120, *, cwd=None):
        cmd = [str(c) for c in cmd]
        calls.append(cmd)
        ok = MagicMock(returncode=0, stdout="", stderr="")
        if cmd[1:3] == ["start", "AiInspection_2_7_1"]:
            st["started"] = clock.now
            clock.now += 3                               # nssm 自己等约 3 秒
            return ok if new_state() == "RUNNING" else MagicMock(returncode=1, stdout="", stderr="SERVICE_START_PENDING")
        if cmd[1:3] == ["stop", "AiInspection_2_7_1"] or cmd[:2] == ["sc", "stop"]:
            if new_state() == "START_PENDING":
                return MagicMock(returncode=1, stdout="", stderr="1061")
            st["AiInspection_2_7_1"] = "STOPPED"
            st["started"] = None
            return ok
        if cmd[:2] == ["sc", "queryex"]:
            return MagicMock(returncode=0, stdout="        PID                : 4242", stderr="")
        if cmd[0] == "taskkill":
            st["killed"] = True
            return ok
        if cmd[1:3] == ["stop", "AiInspection"]:
            st["AiInspection"] = "STOPPED"
        if cmd[1:3] == ["start", "AiInspection"]:
            st["AiInspection"] = "RUNNING"
        return ok
    return sc_state, run, calls


def _upgrade(old, sc_state, run, healthy=True):
    with patch.object(sys, "argv", ["apply_update.py", "--install-dir", str(old), "--version", "2.7.1"]), \
            patch.object(au, "run", side_effect=run), \
            patch.object(au, "sc_state", side_effect=sc_state), \
            patch.object(au, "wait_parent_pid_released", return_value=None), \
            patch.object(au, "wait_service_healthy", return_value=healthy):
        return au.main()


def test_slow_start_pending_is_not_a_failure(tmp_path, monkeypatch):
    """⭐ v3.0.5：慢机器上新服务 START_PENDING 一分钟才起来 —— 等它，不回滚"""
    old, new = _stage(tmp_path)
    clock = _Clock(monkeypatch)
    sc_state, run, calls = _fake_service(clock, new_running_after=60)
    assert _upgrade(old, sc_state, run) == 0
    assert not any(c[1:3] == ["start", "AiInspection"] for c in calls), "慢启动被当失败回滚了"
    assert json.loads((new / "updates" / "2.7.1" / "result.json").read_text())["ok"]


def test_start_pending_past_limit_rolls_back_and_restores_old(tmp_path, monkeypatch):
    """超过 120 秒还没起来才算失败：回滚时先等启动结束再停，老服务要起回来"""
    old, _ = _stage(tmp_path)
    clock = _Clock(monkeypatch)
    sc_state, run, calls = _fake_service(clock, new_running_after=200)
    assert _upgrade(old, sc_state, run) == 1
    stop_new = next(i for i, c in enumerate(calls) if c[1:3] == ["stop", "AiInspection_2_7_1"])
    assert not any(c[0] == "taskkill" for c in calls[:stop_new])
    assert any(c[1:3] == ["start", "AiInspection"] for c in calls[stop_new:])
    result = json.loads((old / "updates" / "2.7.1" / "result.json").read_text())
    assert not result["ok"] and "120 秒内没起来" in result["reason"] and not result["reason"].startswith("需人工")


def test_start_pending_forever_is_killed_and_old_service_restored(tmp_path, monkeypatch):
    """⭐ 一直卡在 START_PENDING（芙蓉苑 10 月）：停止命令全 1061 → 强制结束进程 → 老服务照样起来"""
    old, _ = _stage(tmp_path)
    clock = _Clock(monkeypatch)
    sc_state, run, calls = _fake_service(clock, new_running_after=None)
    assert _upgrade(old, sc_state, run) == 1
    kill = next(i for i, c in enumerate(calls) if c[0] == "taskkill")
    assert any(c[1:3] == ["start", "AiInspection"] for c in calls[kill:]), "新旧都没起来"
    result = json.loads((old / "updates" / "2.7.1" / "result.json").read_text())
    assert not result["reason"].startswith("需人工")


def test_start_then_stopped_fails_fast(tmp_path, monkeypatch):
    """启动中直接掉成 STOPPED（1053）：马上判失败，不白等 120 秒"""
    old, _ = _stage(tmp_path)
    clock = _Clock(monkeypatch)
    sc_state, run, calls = _fake_service(clock, new_stopped_after=10)
    t0 = clock.now
    assert _upgrade(old, sc_state, run) == 1
    assert any(c[1:3] == ["start", "AiInspection"] for c in calls)
    assert clock.now - t0 < 120, "已经 STOPPED 还在等"


def test_old_service_that_cannot_restart_is_reported_as_manual(tmp_path, monkeypatch):
    old, _ = _stage(tmp_path)
    clock = _Clock(monkeypatch)
    sc_state, run, calls = _fake_service(clock, new_stopped_after=5)
    def run_old_dead(cmd, timeout=120, *, cwd=None):
        cmd2 = [str(c) for c in cmd]
        if cmd2[1:3] == ["start", "AiInspection"]:
            calls.append(cmd2)
            return MagicMock(returncode=1, stdout="", stderr="1053")
        return run(cmd, timeout, cwd=cwd)
    assert _upgrade(old, sc_state, run_old_dead) == 1
    assert sum(c[1:3] == ["start", "AiInspection"] for c in calls) == 2      # 再试了一次
    result = json.loads((old / "updates" / "2.7.1" / "result.json").read_text())
    assert result["reason"].startswith("需人工处理：老服务") and "需人工处理" in result["retry"]
    assert result["retry"].startswith("第1次")


def test_old_service_start_timeout_still_waits_for_running(tmp_path, monkeypatch):
    """回滚拉起老服务时 nssm start 卡住超时：看服务实际状态，起来了就不报需人工"""
    import subprocess as sp
    old, _ = _stage(tmp_path)
    clock = _Clock(monkeypatch)
    sc_state, run, calls = _fake_service(clock, new_stopped_after=5)
    def run_old_slow(cmd, timeout=120, *, cwd=None):
        cmd2 = [str(c) for c in cmd]
        if cmd2[1:3] == ["start", "AiInspection"]:
            run(cmd, timeout, cwd=cwd)              # 服务其实起来了
            raise sp.TimeoutExpired(cmd2, timeout)
        return run(cmd, timeout, cwd=cwd)
    assert _upgrade(old, sc_state, run_old_slow) == 1
    result = json.loads((old / "updates" / "2.7.1" / "result.json").read_text())
    assert not result["reason"].startswith("需人工")


def test_taskkill_failure_is_not_reported_as_killed(tmp_path, monkeypatch):
    old, _ = _stage(tmp_path)
    clock = _Clock(monkeypatch)
    sc_state, run, calls = _fake_service(clock, new_running_after=None)
    def run_kill_denied(cmd, timeout=120, *, cwd=None):
        if str(cmd[0]) == "taskkill":
            calls.append([str(c) for c in cmd])
            return MagicMock(returncode=1, stdout="", stderr="拒绝访问")
        return run(cmd, timeout, cwd=cwd)
    assert _upgrade(old, sc_state, run_kill_denied) == 1
    assert not any(c[1:3] == ["start", "AiInspection"] for c in calls), "新服务没停掉却拉起了老服务"
    result = json.loads((old / "updates" / "2.7.1" / "result.json").read_text())
    assert result["reason"].startswith("需人工处理")
