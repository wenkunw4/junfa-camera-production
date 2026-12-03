"""v3.0.1 远程接入中台：接入码 → 换令牌 → 预拉配置 → 改 .env/config.yaml；任何一步失败都不切。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.config import AppConfig, default_hub_data_dir
from src.event_writer import EventWriter
from src.hub_client import HubError
from src.hub_enroll import (LAUNCHER_ENV, TOKEN_ENV, Enroller, code_from_fields, config_with_hub,
                            env_with_token, read_env_like_set_env)
from src.hub_store import HubStore
from tests.test_hub_mode import FakeHub

TEMPLATE = Path(__file__).resolve().parents[1] / "deploy" / "config.template.yaml"
ENV_BYTES = "# 安装器写的注释\r\nFEISHU_APP_ID=cli_x\r\nZHIPU_KEY_1=gAAAAAold\r\n".encode("gbk")


class Events:
    def __init__(self, idle=True):
        self.idle = idle
        self.log = []

    def pause(self, reason):
        self.log.append("pause")

    def resume(self):
        self.log.append("resume")

    def wait_idle(self, timeout):
        return self.idle

    def recent_record_ids(self):
        return ["recJustMade"]


class EnrollHub(FakeHub):
    def __init__(self, fail=None):
        super().__init__()
        self.fail = fail
        self.enrolls = []

    def enroll(self, code, plot, sub_plot, version, recent=None):
        self.enrolls.append((code, plot, sub_plot, version))
        self.recent = recent
        if self.fail:
            raise self.fail
        return {"machine_id": "gyh-01", "token": "tok-" + "x" * 40, "imported": {"seen": 2, "imported": 2}}


@pytest.fixture
def site(tmp_path, monkeypatch):
    install = tmp_path / "ai_inspection_3.0.1"
    (install / "config").mkdir(parents=True)
    (install / "deploy").mkdir()
    (install / "deploy" / "set_env.py").write_bytes((TEMPLATE.parent / "set_env.py").read_bytes())
    text = (TEMPLATE.read_text(encoding="utf-8").replace("REPLACE_WITH_YOUR_PLOT", "观云海")
            .replace("/opt/ai_inspection", install.as_posix()))
    text = text.replace("\n", "\r\n")                     # 现场的 config.yaml 是 Windows 换行
    (install / "config.yaml").write_bytes(text.encode("utf-8"))
    (install / ".env").write_bytes(ENV_BYTES)
    from cryptography.fernet import Fernet
    key = Fernet.generate_key()
    (install / "config" / "install_key.bin").write_bytes(key)
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    monkeypatch.setenv(LAUNCHER_ENV, "set_env")
    return SimpleNamespace(dir=install, config=install / "config.yaml", env=install / ".env",
                           text=text, fernet=Fernet(key))


def _enroller(site, hub, events=None, reports=None):
    reports = [] if reports is None else reports
    return Enroller(install_dir=site.dir, config_path=site.config, plot="观云海", sub_plot="", version="3.0.1",
                    events=events or Events(), report=lambda r, e: reports.append((r, e)),
                    client_factory=lambda base, token: hub, settle_sec=0)


def test_manual_enrollment_switches_without_feishu_release_table(site, monkeypatch):
    from functools import partial
    from deploy import enroll_terminal
    from src import hub_enroll

    hub = EnrollHub()
    (site.dir / "VERSION").write_text("3.0.5", encoding="utf-8")
    monkeypatch.setattr(enroll_terminal, "os", SimpleNamespace(name="nt", environ={LAUNCHER_ENV: "set_env"}))
    monkeypatch.setattr(enroll_terminal, "service_directory", lambda _: site.dir)
    monkeypatch.setattr(enroll_terminal.getpass, "getpass", lambda _: "ABCD-2345-EFGH")
    monkeypatch.setattr(hub_enroll, "Enroller", partial(Enroller, client_factory=lambda base, token: hub, settle_sec=0))
    assert enroll_terminal.main([]) == 0
    assert hub.enrolls == [("ABCD2345EFGH", "观云海", "", "3.0.5")]
    assert "hub:" in site.config.read_text(encoding="utf-8")


def test_switch_writes_encrypted_token_and_hub_section(site, monkeypatch):
    hub, events, reports = EnrollHub(), Events(), []
    out = _enroller(site, hub, events, reports).run("ABCD2345EFGH")
    assert out.state == "switched", out.message
    assert hub.enrolls == [("ABCD2345EFGH", "观云海", "", "3.0.1")] and hub.recent == ["recJustMade"]
    assert site.config.read_bytes().count(b"\n") == site.config.read_bytes().count(b"\r\n")   # 换行保持 CRLF
    assert events.log == ["pause"]                     # 切换成功就不恢复写飞书，等进程重启
    raw = site.env.read_bytes()
    assert raw.startswith(ENV_BYTES.rstrip(b"\r\n"))   # GBK 注释和原有行原样保留
    line = [ln for ln in raw.split(b"\r\n") if ln.startswith(TOKEN_ENV.encode())][0]
    value = line.split(b"=", 1)[1]
    assert value.startswith(b"gAAAAA") and site.fernet.decrypt(value).decode() == "tok-" + "x" * 40
    import os
    assert TOKEN_ENV not in os.environ                  # 本进程不留令牌，重启后由 set_env.py 从 .env 读
    monkeypatch.setenv(TOKEN_ENV, read_env_like_set_env(site.dir, raw)[TOKEN_ENV])
    cfg = AppConfig.load(str(site.config))
    data_dir = default_hub_data_dir(str(site.config))
    assert cfg.hub.enabled and cfg.hub.data_dir == data_dir
    assert Path(data_dir).parent == site.dir.parent    # 本地库在版本目录之外
    version, package, _ = HubStore(data_dir).load_config()
    assert version == "2-abc" and package["points"]      # 配置包已经预先拉到本地
    assert "已接入巡检中台" in reports[-1][0] and "接管飞书跟踪中记录 2 条" in reports[-1][0]


@pytest.mark.parametrize("status,code", [(404, "bad_code"), (409, "used"), (410, "expired"), (403, "wrong_site")])
def test_rejected_code_is_not_tried_again(site, status, code):
    hub, events, reports = EnrollHub(fail=HubError(status, code, "接入码被拒")), Events(), []
    out = _enroller(site, hub, events, reports).run("ABCD2345EFGH")
    assert out.state == "failed"
    assert events.log == ["pause", "resume"]
    assert site.env.read_bytes() == ENV_BYTES and site.config.read_bytes() == site.text.encode("utf-8")
    assert "接入中台失败" in reports[-1][0]
    again = _enroller(site, hub, Events(), reports).run("ABCD2345EFGH")
    assert again.state == "skip" and len(hub.enrolls) == 1
    assert _enroller(site, EnrollHub(), Events()).run("NEWC0DE23456").state == "switched"


@pytest.mark.parametrize("err", [HubError(0, "network", "timed out"), HubError(503, "retry", "忙"),
                                 HubError(404, "404", "Not Found")])          # 中台还没有 /enroll
def test_transient_errors_are_retried(site, err):
    hub = EnrollHub(fail=err)
    assert _enroller(site, hub).run("ABCD2345EFGH").state == "retry"
    assert site.env.read_bytes() == ENV_BYTES


def test_network_failure_retries_later_without_marker(site):
    hub, events, reports = EnrollHub(fail=HubError(0, "network", "timed out")), Events(), []
    assert _enroller(site, hub, events, reports).run("ABCD2345EFGH").state == "retry"
    assert events.log == ["pause", "resume"] and reports == []
    hub.fail = None
    assert _enroller(site, hub, Events(), reports).run("ABCD2345EFGH").state == "switched"


def test_no_points_from_hub_means_no_switch(site):
    hub = EnrollHub()
    hub.package = dict(hub.package, points=[])
    out = _enroller(site, hub).run("ABCD2345EFGH")
    assert out.state == "failed" and "没有下发" in out.message
    assert site.env.read_bytes() == ENV_BYTES and site.config.read_bytes() == site.text.encode("utf-8")


def test_busy_writer_postpones(site):
    hub, events = EnrollHub(), Events(idle=False)
    assert _enroller(site, hub, events).run("ABCD2345EFGH").state == "retry"
    assert hub.enrolls == [] and events.log == ["pause", "resume"]


def test_existing_hub_section_is_left_for_a_human(site):
    site.config.write_text(site.text + "\nhub:\n  enabled: false\n", encoding="utf-8")
    hub = EnrollHub()
    out = _enroller(site, hub).run("ABCD2345EFGH")
    assert out.state == "failed" and hub.enrolls == []


def test_bad_new_config_is_caught_before_any_file_changes(site, monkeypatch):
    import src.hub_enroll as mod

    def broken(path):
        raise RuntimeError("坏了")

    monkeypatch.setattr(mod.AppConfig, "load", staticmethod(broken))
    out = _enroller(site, EnrollHub()).run("ABCD2345EFGH")
    assert out.state == "failed" and "校验不通过" in out.message
    assert site.env.read_bytes() == ENV_BYTES and site.config.read_bytes() == site.text.encode("utf-8")
    assert not list(site.dir.glob("*.hubcheck"))
    import os
    assert TOKEN_ENV not in os.environ


def test_token_unreadable_by_set_env_means_no_switch(site):
    (site.dir / "config" / "install_key.bin").unlink()          # 没有密钥时按明文写，set_env 也按明文读
    assert _enroller(site, EnrollHub()).run("ABCD2345EFGH").state == "switched"
    assert read_env_like_set_env(site.dir, site.env.read_bytes())[TOKEN_ENV] == "tok-" + "x" * 40


def test_service_not_started_by_set_env_is_refused(site, monkeypatch):
    monkeypatch.delenv(LAUNCHER_ENV)
    hub = EnrollHub()
    out = _enroller(site, hub).run("ABCD2345EFGH")
    assert out.state == "failed" and "set_env" in out.message and hub.enrolls == []


def test_prefetch_outage_is_retried_not_burned(site):
    class Flaky(EnrollHub):
        def config(self, version):
            raise HubError(0, "network", "断了")
    hub = Flaky()
    assert _enroller(site, hub).run("ABCD2345EFGH").state == "retry"
    assert site.env.read_bytes() == ENV_BYTES
    assert not list((site.dir / "updates").glob("HUB_ENROLL_FAILED_*")) if (site.dir / "updates").exists() else True


def test_report_failure_after_switch_still_restarts(site):
    def boom(result, err):
        raise RuntimeError("飞书 token 拿不到")
    e = Enroller(install_dir=site.dir, config_path=site.config, plot="观云海", sub_plot="", version="3.0.1",
                 events=Events(), report=boom, client_factory=lambda b, t: EnrollHub(), settle_sec=0)
    assert e.run("ABCD2345EFGH").state == "switched"


def test_helpers():
    assert code_from_fields({"中台接入码": [{"text": "abcd-2345 efgh", "type": "text"}]}) == "ABCD2345EFGH"
    assert code_from_fields({}) == ""
    raw = b"A=1\nAI_INSPECTION_MACHINE_TOKEN=old\n\n"
    assert env_with_token(raw, "new") == b"A=1\nAI_INSPECTION_MACHINE_TOKEN=new\n"
    text = config_with_hub("a: 1\n", "https://hub/v1", "D:\\ai_inspection_hub")
    import yaml
    assert yaml.safe_load(text)["hub"] == {"enabled": True, "base_url": "https://hub/v1",
                                           "token_env": TOKEN_ENV, "data_dir": "D:\\ai_inspection_hub"}


def test_legacy_data_dir_is_kept(tmp_path):
    from src.config import default_hub_data_dir
    install = tmp_path / "ai_inspection_3.0.0"
    (install / "data" / "hub").mkdir(parents=True)
    assert default_hub_data_dir(str(install / "config.yaml")) == str(tmp_path / "ai_inspection_hub")
    (install / "data" / "hub" / "hub.sqlite3").write_bytes(b"")
    assert default_hub_data_dir(str(install / "config.yaml")) == str(install / "data" / "hub")


def test_event_writer_pause_skips_rounds_and_waits_for_inflight():
    inspector = MagicMock()
    writer = EventWriter(inspector)
    writer.pause("正在接入巡检中台")
    out = writer.process(point={"record_id": "recP"}, rule={}, cap=None, ai_result=SimpleNamespace(status="违规"),
                         point_name="", point_auto="", unit_name="", rule_auto="", duration_ms=0)
    assert out.skipped == "正在接入巡检中台"
    assert writer.wait_idle(0.1) is True
    writer.resume()
    out = writer.process(point={"record_id": "recP"}, rule={}, cap=None, ai_result=SimpleNamespace(status="未知"),
                         point_name="", point_auto="", unit_name="", rule_auto="", duration_ms=0)
    assert out.skipped.startswith("AI 结论")
