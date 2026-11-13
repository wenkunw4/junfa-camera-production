"""v2.7 远程升级：版本发布表 → 下载校验 → 拉起分离更新器

安全边界集中在这里：能编辑版本发布表的人等于能让机器执行任意二进制，
所以"格式不对"的情况必须全部挡在**下载之前**，SHA256 不匹配必须
彻底放弃而不是重试。
"""
import hashlib
import json
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import main as main_mod
from src.feishu_business import get_release_for_site
from src.feishu_constants import FIELDS

GOOD_SHA = "a" * 64


def _row(**over) -> dict:
    f = {
        FIELDS.F_REL_PLOT: "松云雅苑",
        FIELDS.F_REL_SUBPLOT: "",
        FIELDS.F_REL_ENABLED: "是",
        FIELDS.F_REL_VERSION: "2.7.1",
        FIELDS.F_REL_URL: "https://example.com/pkg.zip",
        FIELDS.F_REL_SHA256: GOOD_SHA,
    }
    f.update(over)
    return {"record_id": "rec_rel_1", "fields": f}


def _api(rows: list[dict], releases: str = "tbl_rel") -> MagicMock:
    api = MagicMock()
    api._cfg.tables.releases = releases
    api.list_records.return_value = rows
    return api


# ─── get_release_for_site 的守卫 ───────────────────────────

def test_feature_off_when_table_unset() -> None:
    assert get_release_for_site(_api([_row()], releases=""), "松云雅苑", "") is None


def test_happy_path() -> None:
    rel = get_release_for_site(_api([_row()]), "松云雅苑", "")
    assert rel["version"] == "2.7.1"
    assert rel["record_id"] == "rec_rel_1"


@pytest.mark.parametrize("enabled", ["否", "", None])
def test_not_enabled_means_no_upgrade(enabled) -> None:
    """「是否升级」默认「否」，只有显式「是」才动 —— 这是运维的开关"""
    over = {} if enabled is None else {FIELDS.F_REL_ENABLED: enabled}
    row = _row(**over)
    if enabled is None:
        row["fields"].pop(FIELDS.F_REL_ENABLED)
    assert get_release_for_site(_api([row]), "松云雅苑", "") is None


def test_sub_plot_must_also_match() -> None:
    """与点位表/模型配置表同一套二元组口径"""
    assert get_release_for_site(_api([_row()]), "松云雅苑", "逸天峰2地块") is None


def test_other_plot_ignored() -> None:
    assert get_release_for_site(_api([_row()]), "别的地块", "") is None


@pytest.mark.parametrize("field", [FIELDS.F_REL_VERSION, FIELDS.F_REL_URL, FIELDS.F_REL_SHA256])
def test_blank_required_field_blocks(field: str) -> None:
    assert get_release_for_site(_api([_row(**{field: ""})]), "松云雅苑", "") is None


@pytest.mark.parametrize("sha", ["abc", "z" * 64, "A" * 63])
def test_bad_sha256_rejected(sha: str) -> None:
    assert get_release_for_site(_api([_row(**{FIELDS.F_REL_SHA256: sha})]), "松云雅苑", "") is None


@pytest.mark.parametrize("url", ["ftp://x/p.zip", "file:///etc/passwd", "/local/p.zip"])
def test_bad_url_scheme_rejected(url: str) -> None:
    assert get_release_for_site(_api([_row(**{FIELDS.F_REL_URL: url})]), "松云雅苑", "") is None


def test_future_effective_time_defers() -> None:
    import time
    future_ms = int((time.time() + 86400) * 1000)
    row = _row(**{FIELDS.F_REL_EFFECTIVE_AT: future_ms})
    assert get_release_for_site(_api([row]), "松云雅苑", "") is None


# ─── 版本比较：只升不降 ────────────────────────────────────

@pytest.mark.parametrize(("v", "want"), [
    ("2.7.1", (2, 7, 1)), ("v2.10.0", (2, 10, 0)), ("bad", ()), ("", ()),
])
def test_parse_version(v: str, want: tuple) -> None:
    assert main_mod._parse_version(v) == want


def test_version_ordering() -> None:
    p = main_mod._parse_version
    assert p("2.7.1") > p("2.7.0")
    assert p("2.10.0") > p("2.9.9")      # 不能按字符串比
    assert not p("2.6.3") > p("2.7.0")


# ─── 下载 + 校验 ───────────────────────────────────────────

class _FakeResp:
    def __init__(self, data: bytes):
        self._d, self._i = data, 0

    def read(self, n: int) -> bytes:
        chunk = self._d[self._i:self._i + n]
        self._i += len(chunk)
        return chunk

    def __enter__(self): return self
    def __exit__(self, *a): return False


def test_download_verifies_sha256(tmp_path: Path) -> None:
    data = b"hello-package"
    sha = hashlib.sha256(data).hexdigest()
    dest = tmp_path / "pkg.zip"
    with patch("urllib.request.urlopen", return_value=_FakeResp(data)):
        assert main_mod._download_and_verify("https://x/p.zip", dest, sha) is True
    assert dest.read_bytes() == data


def test_sha_mismatch_deletes_file_and_fails(tmp_path: Path) -> None:
    """⭐ 哈希不符是发布事故或中间人，不是瞬时故障。
    绝不解压、绝不安装 —— 重试只会每 30 分钟重下一次同一个坏包。"""
    dest = tmp_path / "pkg.zip"
    with patch("urllib.request.urlopen", return_value=_FakeResp(b"tampered")):
        assert main_mod._download_and_verify("https://x/p.zip", dest, GOOD_SHA) is False
    assert not dest.exists()
    assert not dest.with_suffix(".zip.part").exists()


def test_oversize_download_aborts(tmp_path: Path) -> None:
    dest = tmp_path / "pkg.zip"
    huge = b"x" * (main_mod._UPGRADE_MAX_BYTES + 1024)
    with patch("urllib.request.urlopen", return_value=_FakeResp(huge)):
        assert main_mod._download_and_verify("https://x/p.zip", dest, GOOD_SHA) is False
    assert not dest.exists()


# ─── 失败重试（v3.0.4 起不再拉黑）──────────────────────────────

def test_legacy_block_markers_are_removed(tmp_path: Path, monkeypatch) -> None:
    """老版本写的 BLOCKED_* 让版本永不重试（金俊广场断网下载失败就再没动过），3.0.4 启动时删掉"""
    (tmp_path / "updates").mkdir()
    (tmp_path / "updates" / "BLOCKED_2.7.1").write_text("bad sha", encoding="utf-8")
    monkeypatch.setattr(main_mod, "_install_dir", lambda: tmp_path)
    main_mod._clear_legacy_blocks()
    assert not (tmp_path / "updates" / "BLOCKED_2.7.1").exists()


def test_retry_delay_doubles_then_caps() -> None:
    assert [main_mod._retry_delay(n) for n in (1, 2, 3, 4, 5, 9)] == [
        1800, 3600, 7200, 14400, 14400, 14400]


def test_failure_counts_up_and_reports(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(main_mod, "_install_dir", lambda: tmp_path)
    reported = []
    monkeypatch.setattr(main_mod, "report_upgrade_result",
                        lambda feishu, rid, summary, err_log="": reported.append((rid, summary, err_log)) or True)
    rel = {"version": "2.7.1", "sha256": GOOD_SHA, "record_id": "recRel"}
    main_mod._upgrade_failed(_inspector(tmp_path), rel, "下载失败")
    main_mod._upgrade_failed(_inspector(tmp_path), rel, "下载失败")
    data = json.loads((tmp_path / "updates" / "FAILED_2.7.1.json").read_text(encoding="utf-8"))
    assert data["count"] == 2 and data["sha256"] == GOOD_SHA
    assert reported[-1][0] == "recRel" and "第2次" in reported[-1][1] and "自动重试" in reported[-1][1]
    assert reported[-1][2] == "下载失败"
    assert not (tmp_path / "updates" / "BLOCKED_2.7.1").exists()


def test_failure_in_hub_mode_goes_out_with_heartbeat(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(main_mod, "_install_dir", lambda: tmp_path)
    hub = MagicMock()
    ins = _inspector(tmp_path)
    ins.__dict__["_hub"] = hub
    main_mod._upgrade_failed(ins, {"version": "2.7.1", "sha256": GOOD_SHA, "record_id": "recRel"}, "解压失败")
    rid, summary, err = hub.note_upgrade.call_args.args
    assert rid == "recRel" and "第1次" in summary and err == "解压失败"
    hub.maybe_heartbeat.assert_called_once()


def test_retry_wait_capped_and_has_slack(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(main_mod, "_install_dir", lambda: tmp_path)
    (tmp_path / "updates").mkdir()
    path = tmp_path / "updates" / "FAILED_2.7.1.json"
    path.write_text(json.dumps({"count": 1, "at": time.time() + 365 * 86400}), encoding="utf-8")
    assert main_mod._retry_wait_sec("2.7.1", GOOD_SHA) == 0        # 记录在未来 = 当时时间偏快：不作数，马上试
    path.write_text(json.dumps({"count": 1, "at": time.time() - 1600}), encoding="utf-8")
    assert main_mod._retry_wait_sec("2.7.1", GOOD_SHA) == 0        # 只差几分钟（失败记在下载之后）：这一轮就试


def test_startup_cleanup_keeps_only_newer_failures(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(main_mod, "_install_dir", lambda: tmp_path)
    monkeypatch.setattr(main_mod, "__version__", "3.0.4")
    (tmp_path / "updates").mkdir()
    for name in ("BLOCKED_3.0.3", "FAILED_3.0.3.json", "FAILED_3.0.4.json", "FAILED_3.0.5.json"):
        (tmp_path / "updates" / name).write_text("{}", encoding="utf-8")
    main_mod._clear_legacy_blocks()
    assert sorted(p.name for p in (tmp_path / "updates").iterdir()) == ["FAILED_3.0.5.json"]


def test_pending_result_summary_shows_retry(tmp_path: Path, monkeypatch) -> None:
    """更新器那一侧失败：「第N次、几点重试」进「升级结果」一栏，不靠报错日志（会被截掉）"""
    monkeypatch.setattr(main_mod, "_install_dir", lambda: tmp_path)
    d = tmp_path / "updates" / "2.7.1"
    d.mkdir(parents=True)
    (d / "result.json").write_text(json.dumps({
        "version": "2.7.1", "from": "2.7.0", "record_id": "recRel", "ok": False,
        "reason": "配置闸门失败: x" * 100, "retry": "第2次，15:30 后自动重试", "at": time.time()},
        ensure_ascii=False), encoding="utf-8")
    got = []
    monkeypatch.setattr(main_mod, "report_upgrade_result",
                        lambda feishu, rid, summary, err_log="": got.append(summary) or True)
    main_mod._report_pending_upgrade(MagicMock())
    assert got and got[0].endswith("失败（第2次，15:30 后自动重试）")
    assert not (d / "result.json").exists()


def test_retry_wait_follows_backoff_and_resets_on_new_package(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(main_mod, "_install_dir", lambda: tmp_path)
    (tmp_path / "updates").mkdir()
    path = tmp_path / "updates" / "FAILED_2.7.1.json"
    now = time.time()
    path.write_text(json.dumps({"count": 2, "at": now - 3000, "sha256": GOOD_SHA}), encoding="utf-8")
    assert 500 < main_mod._retry_wait_sec("2.7.1", GOOD_SHA) <= 600       # 第 2 次失败等 1 小时
    assert main_mod._retry_wait_sec("2.7.1", "b" * 64) == 0                # 发布表换了包：马上试
    path.write_text(json.dumps({"count": 2, "at": now - 3700, "sha256": GOOD_SHA}), encoding="utf-8")
    assert main_mod._retry_wait_sec("2.7.1", GOOD_SHA) == 0
    path.write_text("坏了", encoding="utf-8")
    assert main_mod._retry_wait_sec("2.7.1", GOOD_SHA) == 0                # 记录读不懂就照常试


# ─── _maybe_self_upgrade 整体 ───────────────────────────────

def _inspector(tmp_path: Path, releases: str = "tbl_rel") -> MagicMock:
    ins = MagicMock()
    ins._cfg.feishu.tables.releases = releases
    ins._cfg.plot_key.return_value = ("松云雅苑", "")
    return ins


@pytest.fixture(autouse=True)
def _reset_ttl():
    main_mod._upgrade_last_check = 0.0
    yield
    main_mod._upgrade_last_check = 0.0


def test_feature_off_short_circuits(tmp_path: Path) -> None:
    assert main_mod._maybe_self_upgrade(_inspector(tmp_path, releases="")) is False


def test_ttl_throttles(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(main_mod, "get_release_for_site", lambda *a: None)
    ins = _inspector(tmp_path)
    assert main_mod._maybe_self_upgrade(ins) is False      # 第一次真查
    with patch.object(main_mod, "get_release_for_site") as g:
        assert main_mod._maybe_self_upgrade(ins) is False  # 第二次被 TTL 挡住
        g.assert_not_called()


def test_downgrade_is_refused(tmp_path: Path, monkeypatch) -> None:
    """自动降级是回滚决策，需要人 —— 老包未必读得懂新表结构"""
    monkeypatch.setattr(main_mod, "get_release_for_site",
                        lambda *a: {"version": "1.0.0", "url": "https://x/p.zip",
                                    "sha256": GOOD_SHA, "record_id": "r"})
    with patch.object(main_mod, "_download_and_verify") as dl:
        assert main_mod._maybe_self_upgrade(_inspector(tmp_path)) is False
        dl.assert_not_called()


def test_same_version_is_noop(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(main_mod, "get_release_for_site",
                        lambda *a: {"version": main_mod.__version__,
                                    "url": "https://x/p.zip", "sha256": GOOD_SHA,
                                    "record_id": "r"})
    with patch.object(main_mod, "_download_and_verify") as dl:
        assert main_mod._maybe_self_upgrade(_inspector(tmp_path)) is False
        dl.assert_not_called()


def test_recent_failure_waits_for_backoff(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(main_mod, "_install_dir", lambda: tmp_path)
    (tmp_path / "updates").mkdir()
    (tmp_path / "updates" / "FAILED_9.9.9.json").write_text(
        json.dumps({"count": 1, "at": time.time() - 60, "sha256": GOOD_SHA}), encoding="utf-8")
    monkeypatch.setattr(main_mod, "get_release_for_site",
                        lambda *a: {"version": "9.9.9", "url": "https://x/p.zip",
                                    "sha256": GOOD_SHA, "record_id": "r"})
    with patch.object(main_mod, "_download_and_verify") as dl:
        assert main_mod._maybe_self_upgrade(_inspector(tmp_path)) is False
        dl.assert_not_called()


def test_download_failure_retries_after_backoff(tmp_path: Path, monkeypatch) -> None:
    """⭐ 下载失败（断网、超时）不拉黑：记一次失败，到点再下"""
    monkeypatch.setattr(main_mod, "_install_dir", lambda: tmp_path)
    monkeypatch.setattr(main_mod, "report_upgrade_result", lambda *a, **k: True)
    monkeypatch.setattr(main_mod, "get_release_for_site",
                        lambda *a: {"version": "9.9.9", "url": "https://x/p.zip",
                                    "sha256": GOOD_SHA, "record_id": "r"})
    calls = []
    monkeypatch.setattr(main_mod, "_download_and_verify", lambda *a: calls.append(a) and False)
    with patch.object(main_mod, "_spawn_updater") as spawn:
        assert main_mod._maybe_self_upgrade(_inspector(tmp_path)) is False
        spawn.assert_not_called()
    assert len(calls) == 1
    failed = tmp_path / "updates" / "FAILED_9.9.9.json"
    assert json.loads(failed.read_text(encoding="utf-8"))["count"] == 1
    assert not (tmp_path / "updates" / "BLOCKED_9.9.9").exists()

    main_mod._upgrade_last_check = 0.0          # 30 分钟后的下一次检查：还在退避期内，不下
    assert main_mod._maybe_self_upgrade(_inspector(tmp_path)) is False
    assert len(calls) == 1

    data = json.loads(failed.read_text(encoding="utf-8"))
    data["at"] -= 1801                          # 退避期过了：重新下载
    failed.write_text(json.dumps(data), encoding="utf-8")
    main_mod._upgrade_last_check = 0.0
    assert main_mod._maybe_self_upgrade(_inspector(tmp_path)) is False
    assert len(calls) == 2
    assert json.loads(failed.read_text(encoding="utf-8"))["count"] == 2


def test_spawn_uses_detached_flags(tmp_path: Path) -> None:
    """分离标志让更新器不挂控制台；脱离进程树靠更新器自己再拉起一层
    （见 test_v27_apply_update 的 relaunch 用例）。"""
    import sys
    with patch("subprocess.Popen") as popen:
        main_mod._spawn_updater(tmp_path / "up.py", tmp_path, "2.7.1")
    kwargs = popen.call_args.kwargs
    argv = popen.call_args.args[0]
    assert "--version" in argv and "2.7.1" in argv
    assert "--install-dir" in argv
    if sys.platform == "win32":
        import subprocess as sp
        assert kwargs["creationflags"] & sp.DETACHED_PROCESS
        assert kwargs["creationflags"] & sp.CREATE_NEW_PROCESS_GROUP


# ─── 结果回写 ──────────────────────────────────────────────

def test_pending_result_reported_and_cleared(tmp_path: Path, monkeypatch) -> None:
    d = tmp_path / "updates" / "2.7.1"
    d.mkdir(parents=True)
    (d / "result.json").write_text(json.dumps({
        "version": "2.7.1", "from": "2.7.0", "record_id": "rec_rel_1",
        "ok": True, "at": 1789000000,
    }), encoding="utf-8")
    monkeypatch.setattr(main_mod, "_install_dir", lambda: tmp_path)
    with patch.object(main_mod, "report_upgrade_result") as rep:
        main_mod._report_pending_upgrade(MagicMock())
    assert rep.called
    assert "2.7.0→2.7.1" in rep.call_args[0][2]
    assert not (d / "result.json").exists(), "回写后应删掉，否则每次启动都写一遍"


def test_failed_result_carries_reason(tmp_path: Path, monkeypatch) -> None:
    d = tmp_path / "updates" / "2.7.1"
    d.mkdir(parents=True)
    (d / "result.json").write_text(json.dumps({
        "version": "2.7.1", "from": "2.7.0", "record_id": "rec_rel_1",
        "ok": False, "reason": "self-check 失败", "at": 1789000000,
    }), encoding="utf-8")
    monkeypatch.setattr(main_mod, "_install_dir", lambda: tmp_path)
    with patch.object(main_mod, "report_upgrade_result") as rep:
        main_mod._report_pending_upgrade(MagicMock())
    assert "失败" in rep.call_args[0][2]
    assert rep.call_args.kwargs["err_log"] == "self-check 失败"



def test_failed_feishu_write_keeps_result_for_retry(tmp_path: Path, monkeypatch) -> None:
    """每轮都会重试回写，写失败就别删文件，否则这次升级结果就永远丢了"""
    d = tmp_path / "updates" / "2.7.1"
    d.mkdir(parents=True)
    (d / "result.json").write_text(json.dumps({
        "version": "2.7.1", "from": "2.7.0", "record_id": "rec_rel_1", "ok": True, "at": 1789000000,
    }), encoding="utf-8")
    monkeypatch.setattr(main_mod, "_install_dir", lambda: tmp_path)
    with patch.object(main_mod, "report_upgrade_result", return_value=False):
        main_mod._report_pending_upgrade(MagicMock())
    assert (d / "result.json").exists()

def test_client_never_writes_the_enable_switch() -> None:
    """「是否升级」是运维的开关，客户端碰它就会和人抢方向盘"""
    src = Path(__file__).resolve().parent.parent / "src" / "feishu_business.py"
    text = src.read_text(encoding="utf-8")
    fn = text[text.index("def report_upgrade_result"):]
    assert "F_REL_ENABLED" not in fn


# ─── 当前版本上报（部署现状看板）──────────────────────────

from src.feishu_business import report_current_version  # noqa: E402


def _api_rw(rows: list[dict], releases: str = "tbl_rel") -> MagicMock:
    api = MagicMock()
    api._cfg.tables.releases = releases
    api.list_records.return_value = rows
    return api


def test_creates_row_when_plot_not_in_table() -> None:
    """机器自己注册进表 —— 不用谁去预先把 198 个组合填一遍"""
    api = _api_rw([])
    assert report_current_version(api, "松云雅苑", "", "2.7.0") is True
    table, fields = api.create_record.call_args[0]
    assert fields[FIELDS.F_REL_PLOT] == "松云雅苑"
    assert fields[FIELDS.F_REL_SUBPLOT] == ""
    assert fields[FIELDS.F_REL_CURRENT] == "2.7.0"


def test_new_row_never_carries_upgrade_intent() -> None:
    """⭐ 新建行不该自带升级意图：「是否升级」留空（空值 = 否）"""
    api = _api_rw([])
    report_current_version(api, "松云雅苑", "", "2.7.0")
    fields = api.create_record.call_args[0][1]
    assert FIELDS.F_REL_ENABLED not in fields


def test_updates_existing_row() -> None:
    api = _api_rw([_row(**{FIELDS.F_REL_CURRENT: "2.6.3"})])
    assert report_current_version(api, "松云雅苑", "", "2.7.0") is True
    table, rid, fields = api.update_record.call_args[0]
    assert rid == "rec_rel_1"
    assert fields[FIELDS.F_REL_CURRENT] == "2.7.0"
    assert isinstance(fields[FIELDS.F_REL_REPORTED_AT], int)   # 飞书日期 = epoch 毫秒


def test_no_write_when_version_unchanged_and_recent() -> None:
    """⭐ 防 NSSM 崩溃自启：服务起来就崩、5 秒后再起，进程内 TTL 每次都是新的
    挡不住，只有看表里的时间戳才拦得下"""
    import time as _t
    just_now = int(_t.time() * 1000)
    api = _api_rw([_row(**{FIELDS.F_REL_CURRENT: "2.7.0",
                           FIELDS.F_REL_REPORTED_AT: just_now})])
    assert report_current_version(api, "松云雅苑", "", "2.7.0") is False
    api.update_record.assert_not_called()
    api.create_record.assert_not_called()


def test_upgrade_switch_is_never_touched_on_update() -> None:
    api = _api_rw([_row(**{FIELDS.F_REL_CURRENT: "2.6.3", FIELDS.F_REL_ENABLED: "是"})])
    report_current_version(api, "松云雅苑", "", "2.7.0")
    assert FIELDS.F_REL_ENABLED not in api.update_record.call_args[0][2]


def test_sub_plot_pairing_applies_here_too() -> None:
    """口径必须和点位/模型两张表一致，否则会给别的子地块那一行写版本号"""
    api = _api_rw([_row(**{FIELDS.F_REL_SUBPLOT: "逸天峰2地块"})])
    report_current_version(api, "松云雅苑", "逸天峰3地块", "2.7.0")
    api.create_record.assert_called_once()      # 没命中 → 新建自己那一行
    api.update_record.assert_not_called()


def test_feature_off_when_table_unset() -> None:
    api = _api_rw([], releases="")
    assert report_current_version(api, "松云雅苑", "", "2.7.0") is False
    api.list_records.assert_not_called()


def test_never_raises_on_feishu_error() -> None:
    """上报失败绝不能挡住启动"""
    from src.utils import FeishuError
    api = _api_rw([])
    api.list_records.side_effect = FeishuError("飞书不可达")
    assert report_current_version(api, "松云雅苑", "", "2.7.0") is False


def test_upgraded_version_syncs_on_next_start() -> None:
    """升级后同步新版本是"自动的"：新版起来走的就是这同一条路，
    更新器不用（也没法）额外做什么 —— 它够不到飞书。"""
    api = _api_rw([_row(**{FIELDS.F_REL_CURRENT: "2.7.0",
                           FIELDS.F_REL_VERSION: "2.7.1",
                           FIELDS.F_REL_ENABLED: "是"})])
    assert report_current_version(api, "松云雅苑", "", "2.7.1") is True
    assert api.update_record.call_args[0][2][FIELDS.F_REL_CURRENT] == "2.7.1"


def test_startup_reports_version() -> None:
    """main 启动流程里必须真的调它，否则表上永远是空的"""
    main_src = (Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8")
    assert "report_current_version(feishu" in main_src


def test_heartbeat_refreshes_when_stale() -> None:
    """版本没变但上次上报已久 → 要刷新，否则「上报时间」等于没用"""
    import time as _t
    long_ago = int((_t.time() - 7200) * 1000)
    api = _api_rw([_row(**{FIELDS.F_REL_CURRENT: "2.7.0",
                           FIELDS.F_REL_REPORTED_AT: long_ago})])
    assert report_current_version(api, "松云雅苑", "", "2.7.0") is True
    assert api.update_record.call_args[0][2][FIELDS.F_REL_REPORTED_AT] > long_ago


def test_version_change_bypasses_throttle() -> None:
    """刚升完级立刻重启，版本变了就必须马上写，不能被节流挡住"""
    import time as _t
    just_now = int(_t.time() * 1000)
    api = _api_rw([_row(**{FIELDS.F_REL_CURRENT: "2.7.0",
                           FIELDS.F_REL_REPORTED_AT: just_now})])
    assert report_current_version(api, "松云雅苑", "", "2.7.1") is True
    assert api.update_record.call_args[0][2][FIELDS.F_REL_CURRENT] == "2.7.1"


def test_missing_or_garbage_timestamp_does_not_block() -> None:
    """老行没有上报时间、或者被人手填成一句话 → 当作"没上报过"照写不误"""
    for bad in (None, "", "刚刚"):
        api = _api_rw([_row(**{FIELDS.F_REL_CURRENT: "2.7.0",
                               FIELDS.F_REL_REPORTED_AT: bad})])
        assert report_current_version(api, "松云雅苑", "", "2.7.0") is True, bad


def test_new_row_carries_timestamp() -> None:
    api = _api_rw([])
    report_current_version(api, "松云雅苑", "", "2.7.0")
    assert isinstance(api.create_record.call_args[0][1][FIELDS.F_REL_REPORTED_AT], int)


def test_heartbeat_is_wired_into_global_tick() -> None:
    """没这一步，「上报时间」就退化成"上次重启时间"，健康机器和死机看着一样"""
    main_src = (Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8")
    assert "_maybe_report_heartbeat(inspector)" in main_src
    tick = main_src[main_src.index("def _safe_global_tick"):]
    tick = tick[:tick.index("\ndef ")]
    assert "_maybe_report_heartbeat" in tick, "心跳没挂进全局兜底 job"



def test_pending_results_reported_from_global_tick() -> None:
    """result.json 是新服务通过健康检查后才写的、闸门失败时老服务也不重启 ——
    只在启动时读一次，升级结果永远回写不了飞书"""
    main_src = (Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8")
    tick = main_src[main_src.index("def _safe_global_tick"):]
    tick = tick[:tick.index("\ndef ")]
    assert "_report_pending_upgrade(" in tick, "升级结果回写没挂进全局兜底 job"

def test_heartbeat_ttl_throttles(monkeypatch) -> None:
    ins = _inspector(Path("/tmp"))
    main_mod._heartbeat_last = 0.0
    calls = []
    monkeypatch.setattr(main_mod, "report_current_version",
                        lambda *a, **k: calls.append(a) or True)
    assert main_mod._maybe_report_heartbeat(ins) is True
    assert main_mod._maybe_report_heartbeat(ins) is False   # TTL 挡住
    assert len(calls) == 1
    main_mod._heartbeat_last = 0.0


def test_heartbeat_off_when_table_unset() -> None:
    ins = _inspector(Path("/tmp"), releases="")
    main_mod._heartbeat_last = 0.0
    assert main_mod._maybe_report_heartbeat(ins) is False
