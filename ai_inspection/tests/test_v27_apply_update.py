"""v2.7 更新器：新目录 + 新服务名，两道闸门都在停老服务之前

最重要的不变量：**闸门失败时老服务根本没被碰过**。
装到新目录的全部意义就在这 —— 老服务全程只是"最后被停掉"，
出任何问题都能立刻 start 回去，回滚代价接近零。
"""
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "deploy"))
import apply_update as au  # noqa: E402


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


# ─── 拉黑标记两边都写 ──────────────────────────────────────

def test_block_version_writes_to_both_dirs(tmp_path: Path) -> None:
    """升级失败后可能是老服务继续跑，也可能新的起来了但验证没过 ——
    只写一边的话，另一边启动时照样会再拉一次坏包。"""
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir(); new.mkdir()
    au.block_version(old, new, version="2.7.1", reason="校验失败")
    assert (old / "updates" / "BLOCKED_2.7.1").exists()
    assert (new / "updates" / "BLOCKED_2.7.1").exists()
    assert "校验失败" in (old / "updates" / "BLOCKED_2.7.1").read_text(encoding="utf-8")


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


# ─── 崩溃重启循环的识别 ────────────────────────────────────

def test_wait_version_line_detects_startup(tmp_path: Path) -> None:
    log = tmp_path / "app.log"
    log.write_text("2026-09-10 10:00:00 INFO 启动 v2.7.1 | 配置: config.yaml\n",
                   encoding="utf-8")
    assert au.wait_version_line(log, "2.7.1", timeout=1) is True


def test_wait_version_line_rejects_wrong_version(tmp_path: Path) -> None:
    """只看 sc query 判不出崩溃重启循环 —— NSSM 配了 AppExit Restart，
    一个起来就崩的服务会一直显示 RUNNING。"""
    log = tmp_path / "app.log"
    log.write_text("启动 v2.7.0\n", encoding="utf-8")
    assert au.wait_version_line(log, "2.7.1", timeout=1) is False


def test_wait_version_line_handles_missing_log(tmp_path: Path) -> None:
    assert au.wait_version_line(tmp_path / "nope.log", "2.7.1", timeout=1) is False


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


def _run_main(old: Path, run_results: dict) -> int:
    """跑 apply_update.main()，用 run_results 决定每条命令的 returncode"""
    def fake_run(cmd, timeout=120):
        text = " ".join(str(c) for c in cmd)
        for needle, rc in run_results.items():
            if needle in text:
                return MagicMock(returncode=rc, stdout="", stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")

    argv = ["apply_update.py", "--install-dir", str(old), "--version", "2.7.1"]
    with patch.object(sys, "argv", argv), \
            patch.object(au, "run", side_effect=fake_run) as run_mock, \
            patch.object(au, "sc_state", return_value="RUNNING"), \
            patch.object(au, "wait_state", return_value=True), \
            patch.object(au, "wait_version_line", return_value=True):
        rc = au.main()
    return rc, run_mock


def test_check_config_failure_never_touches_old_service(tmp_path: Path) -> None:
    """⭐ 静态闸门在停老服务之前 —— 失败时老服务毫发无伤"""
    old, _ = _stage(tmp_path)
    rc, run_mock = _run_main(old, {"check_config.py": 1})
    assert rc == 1
    issued = " ".join(" ".join(str(c) for c in call.args[0]) for call in run_mock.call_args_list)
    assert "stop" not in issued, "配置校验没过却停了老服务"
    assert (old / "updates" / "BLOCKED_2.7.1").exists()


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
