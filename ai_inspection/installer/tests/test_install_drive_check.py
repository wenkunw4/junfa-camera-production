# -*- coding: utf-8 -*-
"""安装盘符存在性检查

现场部分机器没有 D 盘，而安装器默认值是 D:\\ai_inspection\\。
之前直接往下走会在 8 步流程里以各种难懂的方式失败（解压失败 / 写配置失败），
现场看不出根因是"盘不存在"。

设计上刻意**不自动改到 C 盘**：装在哪个盘是运维的决定 —— C 盘可能是小容量
SSD、可能有磁盘配额、可能被组策略限制。代码只负责把问题和可选项讲清楚。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

INSTALLER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(INSTALLER_DIR))

import installer_core as ic  # noqa: E402


# ─── 盘符解析（跨平台可测）──────────────────────────────────


@pytest.mark.parametrize("path, expect", [
    ("D:\\ai_inspection\\", "D:"),
    ("D:\\ai_inspection", "D:"),
    ("c:/ai_inspection", "C:"),          # 小写 + 正斜杠都要认
    ("E:\\x\\y", "E:"),
    ("Z:", "Z:"),
])
def test_parse_drive(path: str, expect: str) -> None:
    assert ic.parse_windows_drive(path) == expect


@pytest.mark.parametrize("path", [
    "\\\\server\\share\\ai",   # UNC：有 drive 但不是盘符
    "/opt/ai_inspection",      # POSIX 绝对路径
    "ai_inspection",           # 相对路径
    "",
])
def test_parse_drive_non_drive_paths(path: str) -> None:
    """非盘符路径必须返回空串，交给后续的磁盘空间预检处理"""
    assert ic.parse_windows_drive(path) == ""


def test_parse_drive_uses_windows_semantics_on_any_os() -> None:
    """⭐ 必须用 PureWindowsPath：Path 在 macOS/Linux 上是 PosixPath，
    解析不出 D:\\ 的盘符，会让整个检查在开发机上静默失效、测不出来。"""
    assert ic.parse_windows_drive("D:\\x") == "D:"


# ─── 检查结果 ───────────────────────────────────────────────


def test_non_drive_path_passes_through() -> None:
    """相对路径 / POSIX 路径直接放行，不误拦"""
    ok, drive, _ = ic.check_install_drive("/opt/ai_inspection")
    assert ok is True and drive == ""


@pytest.mark.skipif(os.name == "nt", reason="仅在非 Windows 上验证放行行为")
def test_windows_path_passes_on_non_windows() -> None:
    """在 macOS/Linux 上跑安装器（开发/测试）时不应被盘符检查拦住"""
    ok, drive, _ = ic.check_install_drive("D:\\ai_inspection\\")
    assert ok is True and drive == "D:"


@pytest.mark.skipif(os.name != "nt", reason="仅 Windows")
def test_existing_drive_is_ok_on_windows() -> None:
    ok, drive, avail = ic.check_install_drive("C:\\ai_inspection\\")
    assert ok is True and drive == "C:" and "C:" in avail


@pytest.mark.skipif(os.name != "nt", reason="仅 Windows")
def test_missing_drive_is_blocked_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """盘不存在时必须返回 False，并给出实际可用盘符供用户选择"""
    monkeypatch.setattr(ic.Path, "exists", lambda self: False)
    ok, drive, _ = ic.check_install_drive("Q:\\ai_inspection\\")
    assert ok is False and drive == "Q:"


def test_available_drives_is_empty_off_windows() -> None:
    if os.name != "nt":
        assert ic.list_available_drives() == []


# ─── 顺序不变量 ─────────────────────────────────────────────


def test_drive_check_runs_before_disk_space_check() -> None:
    """⭐ 盘符检查必须排在空间预检之前

    空间预检对异常是"警告但放行"，而盘不存在时 shutil.disk_usage 正好抛异常，
    顺序反了就会一路装到解压那步才失败 —— 正是这次现场踩的坑。
    """
    src = (INSTALLER_DIR / "installer_ui.py").read_text(encoding="utf-8")
    i_drive = src.index("if not self.check_install_drive():")
    i_space = src.index("if not self.check_disk_space():")
    assert i_drive < i_space, "check_install_drive 必须在 check_disk_space 之前调用"


def test_does_not_silently_switch_to_c_drive() -> None:
    """⭐ 明确不自动改盘：装在哪由运维决定，代码只提示"""
    src = (INSTALLER_DIR / "installer_ui.py").read_text(encoding="utf-8")
    block = src[src.index("def check_install_drive(self)"):
                src.index("def check_disk_space(self)")]
    assert "setText(" not in block, "检查方法不应改写用户填的安装目录"


# ─── 崩溃日志落盘（installer_core._global_excepthook）─────────


def test_crash_log_candidates_have_fallbacks() -> None:
    """⭐ D 盘不能是唯一落点

    v2.6.1 起安装目录可以不在 D 盘，而没有 D 盘的机器恰恰最容易装出问题。
    如果崩溃日志只往 D 盘写，mkdir 抛异常后 traceback 就被吞了，现场无从查起。
    """
    cands = ic._crash_log_candidates()
    assert len(cands) >= 2, "至少要有一个非 D 盘的回落位置"
    assert str(cands[0]).replace("\\", "/").startswith("D:/"), "D 盘仍应优先（现场排障习惯）"


def test_crash_log_falls_through_to_writable_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """首选位置写不了时必须继续试下一个，而不是放弃"""
    blocked = tmp_path / "not_a_dir"
    blocked.write_text("我是文件不是目录", encoding="utf-8")   # mkdir 会抛 NotADirectoryError
    good = tmp_path / "good_logs"
    monkeypatch.setattr(ic, "_crash_log_candidates", lambda: [blocked / "logs", good])

    try:
        raise ValueError("模拟未捕获异常")
    except ValueError:
        ic._global_excepthook(*sys.exc_info())

    written = (good / "installer.log").read_text(encoding="utf-8")
    assert "模拟未捕获异常" in written and "UNCAUGHT" in written


def test_crash_log_reports_where_it_landed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """stderr 要说清日志落在哪 —— 否则现场对着空的 D 盘找不到东西"""
    good = tmp_path / "logs"
    monkeypatch.setattr(ic, "_crash_log_candidates", lambda: [good])
    try:
        raise ValueError("boom")
    except ValueError:
        ic._global_excepthook(*sys.exc_info())
    assert str(good / "installer.log") in capsys.readouterr().err


def test_crash_log_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """全部候选都失败也不能抛 —— excepthook 抛异常等于 --windowed 下直接闪退"""
    monkeypatch.setattr(ic, "_crash_log_candidates", lambda: [])
    try:
        raise ValueError("boom")
    except ValueError:
        ic._global_excepthook(*sys.exc_info())   # 不抛即通过


# ─── 卸载脚本（deploy/uninstall.cmd）────────────────────────


UNINSTALL_CMD = INSTALLER_DIR.parent / "deploy" / "uninstall.cmd"


def test_uninstall_derives_install_dir_from_own_location() -> None:
    """⭐ 卸载脚本不能再写死 D:\\ai_inspection

    它被原样拷进 <安装目录>\\deploy\\。写死 D 盘的后果有两种：装在 E: 的机器上
    安装目录留着不删；同时有 D: 和 E: 的机器上，会删掉不相干的 D:\\ai_inspection。
    """
    src = UNINSTALL_CMD.read_text(encoding="utf-8")
    assert "set INSTALL_DIR=D:\\ai_inspection" not in src
    assert '%%~fI' in src and '"%~dp0.."' in src, "应从脚本自身位置推导安装目录"


def test_uninstall_refuses_drive_root() -> None:
    """⭐ 解析成盘根就必须拒绝 —— rd /S /Q E:\\ 会清空整个盘"""
    src = UNINSTALL_CMD.read_text(encoding="utf-8")
    assert '"%AI_UNINST_DIR:~-1%"=="\\"' in src, "缺少盘根保护"
    assert "Refusing to continue" in src


def test_uninstall_steps_out_before_removing() -> None:
    """⭐ rd 之前先 cd 出去：cmd 占着自己的工作目录，删不掉自己所在的目录"""
    src = UNINSTALL_CMD.read_text(encoding="utf-8")
    assert src.index('cd /d "%SystemDrive%\\"') < src.index('rd /S /Q "%INSTALL_DIR%"')


def test_uninstall_reruns_from_temp() -> None:
    """脚本自己也在待删目录里，就地跑会被删掉后 cmd 读不到后续命令"""
    src = UNINSTALL_CMD.read_text(encoding="utf-8")
    assert "%TEMP%\\ai_inspection_uninstall.cmd" in src
    assert "if defined AI_UNINST_DIR goto main" in src, "子进程要跳过重启逻辑，否则无限递归"


def test_uninstall_is_pure_ascii() -> None:
    """历史坑（v2.4.40）：cmd 里出现中文会因代码页解析失败"""
    raw = UNINSTALL_CMD.read_bytes()
    assert all(b < 128 for b in raw), "uninstall.cmd 必须是纯 ASCII"


# ─── 版本号单一来源 ─────────────────────────────────────────


def test_version_has_single_source() -> None:
    """⭐ 安装器各处的版本号必须都出自 installer_constants.APP_VERSION

    2.5.8 那次就是 installer_core / installer_ui / installer_nssm / config.yaml
    各写各的，改的时候漏了几处，结果安装日志、窗口标题、服务描述、快捷方式
    说明四个地方显示的版本各不相同，一路停在 2.5.8 直到 2.6.1 才被发现。
    """
    import installer_constants as C
    import installer_nssm as ns
    assert ic.INSTALLER_VERSION == C.APP_VERSION
    assert C.APP_VERSION in ns.DESCRIPTION


def test_no_hardcoded_version_in_user_facing_strings() -> None:
    """窗口标题 / 服务描述 / 快捷方式说明都不得再写死版本号"""
    import re
    LITERAL = re.compile(r'"[^"\n]*v\d+\.\d+\.\d+[^"\n]*"')
    for name in ("installer_ui.py", "installer_nssm.py"):
        src = (INSTALLER_DIR / name).read_text(encoding="utf-8")
        # 只看代码行，跳过注释和模块 docstring
        code = "\n".join(ln for ln in src.splitlines()
                         if not ln.lstrip().startswith("#"))
        for hit in LITERAL.findall(code):
            assert "APP_VERSION" in hit or "{" in hit, \
                f"{name} 里仍有写死的版本号: {hit}"


# ─── 成品文件名 ─────────────────────────────────────────────


def _load_build_module():
    """build.py 不是包的一部分，按路径加载"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("build", INSTALLER_DIR / "build.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_release_exe_name_carries_version() -> None:
    """成品文件名必须带版本号

    以前全叫 installer_ui.exe，现场同时存着几版根本分不清，只能靠文件日期猜。
    """
    import installer_constants as C
    name = _load_build_module().RELEASE_EXE_NAME
    assert name.endswith(".exe")
    assert C.APP_VERSION in name, f"成品名不含版本号: {name}"


def test_release_exe_name_is_ascii() -> None:
    """⭐ 打包链路上 PyInstaller、PowerShell 校验、artifact 上传三处都碰这个
    字符串，Windows 的 cp1252 已经坑过一次（build.py 里的中文 print 直接把
    打包中断）。文件名保持纯 ASCII。"""
    name = _load_build_module().RELEASE_EXE_NAME
    assert all(ord(ch) < 128 for ch in name), f"成品名含非 ASCII 字符: {name}"


def test_workflow_glob_matches_release_name() -> None:
    """⭐ 工作流找成品用的通配符必须能匹配 build.py 实际产出的文件名

    两边对不上时打包会失败，但那要等 10 分钟跑完 CI 才知道。
    """
    import fnmatch
    name = _load_build_module().RELEASE_EXE_NAME
    wf = (INSTALLER_DIR.parent.parent / ".github" / "workflows"
          / "build-installer.yml").read_text(encoding="utf-8")
    pattern = "ai_inspection_installer_v*.exe"
    assert pattern in wf, "工作流里找不到成品通配符"
    assert fnmatch.fnmatch(name, pattern), f"{name} 匹配不上工作流的 {pattern}"


def test_original_exe_name_kept_for_inno_setup() -> None:
    """installer_ui.exe 原名要保留：两个 .iss 认这个名字，改名会断掉 Inno 链路"""
    src = (INSTALLER_DIR / "build.py").read_text(encoding="utf-8")
    assert '"--name=installer_ui"' in src
    assert 'dist" / "installer_ui.exe"' in src


# ─── 安装目录自动补二级目录 ─────────────────────────────────


@pytest.mark.parametrize("picked, expect", [
    ("E:\\",                  "E:\\ai_inspection\\"),   # 选盘 —— 对话框就返回这个
    ("E:",                    "E:\\ai_inspection\\"),   # 盘相对路径也要补成绝对
    ("E:\\软件",              "E:\\软件\\ai_inspection\\"),
    ("C:\\Program Files",     "C:\\Program Files\\ai_inspection\\"),
])
def test_browse_appends_subdir(picked: str, expect: str) -> None:
    """⭐ 浏览对话框返回的是已存在的目录，选 E 盘就是 "E:\\"

    直接拿它当安装目录会把业务包/python/ffmpeg/logs 全摊在盘根上，
    而且 uninstall.cmd 的盘根保护会拒绝执行 —— 装完卸不掉。
    """
    assert ic.ensure_install_subdir(picked) == expect


@pytest.mark.parametrize("picked", [
    "E:\\ai_inspection",
    "E:\\ai_inspection\\",
    "D:\\AI_Inspection",      # Windows 路径大小写不敏感
])
def test_no_double_append(picked: str) -> None:
    """已经以 ai_inspection 结尾的不重复追加，否则会变成 …\\ai_inspection\\ai_inspection"""
    out = ic.ensure_install_subdir(picked)
    assert out.rstrip("\\").lower().count("ai_inspection") == 1, out


def test_empty_input_unchanged() -> None:
    """空串交回调用方走默认值逻辑，不在这里编一个出来"""
    assert ic.ensure_install_subdir("") == ""


@pytest.mark.parametrize("path, expect", [
    ("E:\\", True), ("E:", True),
    ("E:\\ai_inspection", False), ("E:\\x\\y", False),
    ("/opt/ai", False), ("", False),
])
def test_drive_root_detection(path: str, expect: bool) -> None:
    assert ic.is_windows_drive_root(path) is expect


def test_drive_relative_path_is_made_absolute() -> None:
    """⭐ "E:" 不是 "E:\\" —— 拼出 E:ai_inspection 是盘相对路径，
    装到哪要看进程 cwd，等于把安装位置交给运气。"""
    out = ic.ensure_install_subdir("E:")
    assert out.startswith("E:\\"), out


def test_ui_appends_on_browse_and_drive_root() -> None:
    """UI 两处都要接上：浏览之后、以及手输光秃秃盘符点下一步时"""
    src = (INSTALLER_DIR / "installer_ui.py").read_text(encoding="utf-8")
    browse = src[src.index("def _on_browse_dir"):src.index("def _refresh_next_btn")]
    assert "ensure_install_subdir(d)" in browse, "浏览后没补子目录"
    assert "is_windows_drive_root(install_dir)" in src, "手输盘根没兜住"


# ─── 重启前配置校验（deploy/check_config.py）──────────────


def _load_checker():
    import importlib.util
    path = INSTALLER_DIR.parent / "deploy" / "check_config.py"
    spec = importlib.util.spec_from_file_location("check_config", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("path, expect", [
    ("D:\\ai_inspection\\screenshots", "D:"),
    ("Q:/ai_inspection/screenshots", "Q:"),   # 正斜杠也要认（patch 后就是这种）
    ("logs/app.log", ""),
    ("/opt/x", ""),
])
def test_checker_parses_drive(path: str, expect: str) -> None:
    """⭐ 必须用 PureWindowsPath

    macOS/Linux 上 Path("Q:/x") 是相对路径，mkdir 会建一个名叫 "Q:" 的目录，
    盘符检查等于没做 —— 而且开发机上测不出来。
    """
    assert _load_checker()._windows_drive(path) == expect


def test_checker_blocks_missing_drive(monkeypatch: pytest.MonkeyPatch) -> None:
    """⭐ 配置里的盘不存在时必须拦下，这正是现场那台 E 盘机器踩的坑"""
    c = _load_checker()
    # 只动模块自己的函数。改全局 os.name 会让 pathlib 在 macOS 上尝试构造
    # WindowsPath，直接把 pytest 进程干崩（踩过）。
    monkeypatch.setattr(c, "_is_windows", lambda: True)
    monkeypatch.setattr(c, "_available_drives", lambda: ["C:", "E:"])
    monkeypatch.setattr(c.Path, "exists", lambda self: str(self) in ("C:\\", "E:\\"))
    c.problems.clear(); c.notes.clear()
    c.check_paths({"screenshot": {"output_dir": "D:\\ai_inspection\\screenshots"}})
    assert c.problems and "没有这个盘" in c.problems[0]


def test_checker_flags_empty_site_name() -> None:
    c = _load_checker()
    c.problems.clear()
    c.check_required({"site_name": "  ", "feishu": {}, "ai_provider": {}})
    assert any("site_name" in p for p in c.problems)


def test_restart_cmd_validates_before_restarting() -> None:
    """⭐ 校验必须跑在 nssm stop 之前

    顺序反了这个脚本就没有意义：配置改坏时服务照样被停掉，
    然后起来无限刷「配置加载失败」—— 比不重启还糟。
    """
    src = (INSTALLER_DIR.parent / "deploy" / "restart.cmd").read_text(encoding="utf-8")
    assert src.index("check_config.py") < src.index('stop "%SERVICE_NAME%"')
    assert "Config check FAILED" in src and "NOT restarted" in src


def test_restart_cmd_has_no_hardcoded_drive() -> None:
    """安装目录必须从脚本自身位置推导 —— 现在装哪个盘都有可能"""
    src = (INSTALLER_DIR.parent / "deploy" / "restart.cmd").read_text(encoding="utf-8")
    assert '%%~fI' in src and '"%~dp0.."' in src
    import re
    for hit in re.findall(r"[A-Za-z]:\\\\ai_inspection", src):
        pytest.fail(f"restart.cmd 里有写死的路径: {hit}")


def test_restart_cmd_is_pure_ascii() -> None:
    """历史坑 v2.4.40：cmd 里出现中文会因代码页解析失败"""
    raw = (INSTALLER_DIR.parent / "deploy" / "restart.cmd").read_bytes()
    assert all(b < 128 for b in raw)
