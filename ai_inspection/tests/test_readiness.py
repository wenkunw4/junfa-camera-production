"""升级自检的就绪检查：飞书表没改好 / 大模型不通 → 自检失败 → 升级在停旧服务前中止"""
from copy import deepcopy
from unittest.mock import MagicMock, patch

import pytest

import main as main_mod
from src.feishu_constants import FIELDS, REVIEW_TRACKING
from src.readiness import NOT_READY_EXIT, RECORD_FIELDS, check_feishu, check_model
from tests.conftest import TEST_PLOT, make_config

GOOD_RECORDS = [
    *({"field_name": n, "type": t} for n, t in RECORD_FIELDS.items()),
    {"field_name": FIELDS.F_REC_REVIEW, "type": 3, "property": {"options": [
        {"name": "工单"}, {"name": "AI判断恢复正常"}, {"name": REVIEW_TRACKING}]}},
]
GOOD_RULES = [{"field_name": FIELDS.F_RULES_FUNC_OWNER, "type": 11}]
GOOD_MODELS = [{"field_name": FIELDS.F_MODEL_PUSH_GROUP, "type": 23}]
MODEL_ROW = {"fields": {FIELDS.F_MODEL_PLOT: TEST_PLOT, FIELDS.F_MODEL_SUBPLOT: "",
                        FIELDS.F_MODEL_PUSH_GROUP: [{"id": "oc_1", "name": "群"}]}}


def _setup(records=GOOD_RECORDS, rules=GOOD_RULES, models=GOOD_MODELS, rows=(MODEL_ROW,), fail=()):
    cfg = make_config()
    cfg.feishu.tables.models = "tbl_models"
    by_table = {cfg.feishu.tables.records: records, cfg.feishu.tables.rules: rules,
                "tbl_models": models}

    def list_fields(table):
        if table in fail:
            raise RuntimeError("飞书 500")
        return deepcopy(by_table[table])

    api = MagicMock()
    api._cfg = cfg.feishu
    api.list_fields.side_effect = list_fields
    api.list_records.side_effect = lambda table, **kw: deepcopy(list(rows))
    return api, cfg


def test_all_ready() -> None:
    assert check_feishu(*_setup()) == []


@pytest.mark.parametrize("name", list(RECORD_FIELDS))
def test_missing_record_field(name) -> None:
    records = [f for f in GOOD_RECORDS if f["field_name"] != name]
    assert check_feishu(*_setup(records=records)) == [f"巡检记录表缺字段「{name}」"]


def test_owner_still_lookup_field() -> None:
    """「责任人」「推送群组」还没从查找引用改过来"""
    records = [dict(f, type=19) if f["field_name"] in (FIELDS.F_REC_OWNER, FIELDS.F_REC_PUSH_GROUP) else f
               for f in GOOD_RECORDS]
    got = check_feishu(*_setup(records=records))
    assert len(got) == 2 and all("type=19" in p for p in got)


def test_missing_tracking_option() -> None:
    records = [f for f in GOOD_RECORDS if f["field_name"] != FIELDS.F_REC_REVIEW]
    records.append({"field_name": FIELDS.F_REC_REVIEW, "type": 3,
                    "property": {"options": [{"name": "工单"}]}})
    assert check_feishu(*_setup(records=records)) == [f"巡检记录表「复核员判定结果」缺选项「{REVIEW_TRACKING}」"]


def test_rules_column_missing() -> None:
    assert check_feishu(*_setup(rules=[])) == ["巡检规则表缺字段「职能负责人」"]


def test_models_column_missing() -> None:
    assert check_feishu(*_setup(models=[])) == ["模型配置表缺字段「推送群」"]


def test_site_push_group_empty() -> None:
    row = deepcopy(MODEL_ROW)
    del row["fields"][FIELDS.F_MODEL_PUSH_GROUP]
    got = check_feishu(*_setup(rows=(row,)))
    assert len(got) == 1 and "没有填「推送群」" in got[0]


def test_site_missing_from_model_table() -> None:
    assert "没有填「推送群」" in check_feishu(*_setup(rows=()))[0]


def test_records_table_unreadable() -> None:
    api, cfg = _setup()
    api.list_fields.side_effect = RuntimeError("无权限")
    assert check_feishu(api, cfg) == ["读巡检记录表字段失败: 无权限"]


def test_models_table_not_configured() -> None:
    api, cfg = _setup()
    cfg.feishu.tables.models = ""
    assert check_feishu(api, cfg) == ["config.yaml 没有配置模型配置表，取不到推送群"]


# ─── 大模型 ─────────────────────────────────────────────────

def test_model_reachable() -> None:
    cfg = make_config()
    with patch("openai.OpenAI") as client:
        assert check_model(cfg.ai_provider) == ""
    kwargs = client.return_value.chat.completions.create.call_args.kwargs
    assert kwargs["model"] == cfg.ai_provider.model and kwargs["max_tokens"] == 1
    assert client.call_args.kwargs["max_retries"] == 0      # SDK 自带重试会让耗时翻三倍


def test_model_unreachable(monkeypatch) -> None:
    import src.readiness as readiness_mod
    monkeypatch.setattr(readiness_mod.time, "sleep", lambda s: None)
    cfg = make_config()
    with patch("openai.OpenAI") as client:
        client.return_value.chat.completions.create.side_effect = ConnectionError("证书过期")
        msg = check_model(cfg.ai_provider)
    assert "大模型接口不通" in msg and "证书过期" in msg


def test_model_rate_limited_counts_as_reachable(monkeypatch) -> None:
    import src.readiness as readiness_mod
    monkeypatch.setattr(readiness_mod.time, "sleep", lambda s: None)
    cfg = make_config()
    with patch("openai.OpenAI") as client:
        client.return_value.chat.completions.create.side_effect = RuntimeError(
            "Error code: 429 - {'error': {'code': '1302', 'message': '您的账户已达到速率限制，请您控制请求频率'}}")
        assert check_model(cfg.ai_provider) == ""              # KEY 和模型都认了，只是限流：不挡升级
        client.return_value.chat.completions.create.side_effect = RuntimeError("Error code: 401 - 令牌无效")
        assert "大模型接口不通" in check_model(cfg.ai_provider)


def test_model_without_key() -> None:
    ai = MagicMock()
    ai.get_all_keys.return_value = []
    assert check_model(ai) == "大模型没有可用的 API KEY"


# ─── 接进 --self-check ─────────────────────────────────────

def _inspector():
    ins = MagicMock()
    ins._cfg = make_config()
    ins._cfg.feishu.tables.models = "tbl_models"
    return ins


def test_self_check_fails_when_not_ready(monkeypatch) -> None:
    monkeypatch.setattr(main_mod, "get_active_points_for_site", lambda *a: [{"fields": {}}])
    monkeypatch.setattr(main_mod, "check_feishu", lambda *a: ["巡检记录表缺字段「恢复照片」"])
    monkeypatch.setattr(main_mod, "check_model", lambda *a: "")
    assert main_mod._self_check(_inspector()) == NOT_READY_EXIT     # 不拉黑，改好后自动再升


def test_self_check_fails_when_model_unreachable(monkeypatch) -> None:
    monkeypatch.setattr(main_mod, "get_active_points_for_site", lambda *a: [{"fields": {}}])
    monkeypatch.setattr(main_mod, "check_feishu", lambda *a: [])
    monkeypatch.setattr(main_mod, "check_model", lambda *a: "大模型接口不通")
    assert main_mod._self_check(_inspector()) == NOT_READY_EXIT     # 不拉黑，改好后自动再升


def test_self_check_passes_when_ready(monkeypatch) -> None:
    monkeypatch.setattr(main_mod, "get_active_points_for_site", lambda *a: [{"fields": {}}])
    monkeypatch.setattr(main_mod, "check_feishu", lambda *a: [])
    monkeypatch.setattr(main_mod, "check_model", lambda *a: "")
    assert main_mod._self_check(_inspector()) == 0


def test_model_any_working_key_passes(monkeypatch) -> None:
    """运行时在多个 KEY 间轮换：第一个 KEY 坏了不该拦住升级"""
    import src.readiness as readiness_mod
    ai = MagicMock(base_url="https://gw/v1", model="qwen3.5-4b", request_timeout_sec=30)
    ai.get_all_keys.return_value = ["bad", "good"]
    with patch("openai.OpenAI") as client:
        def make(api_key, base_url, **kw):
            c = MagicMock()
            if api_key == "bad":
                c.chat.completions.create.side_effect = PermissionError("401")
            return c
        client.side_effect = make
        assert check_model(ai) == ""


def test_model_blip_is_retried(monkeypatch) -> None:
    import src.readiness as readiness_mod
    slept = []
    monkeypatch.setattr(readiness_mod.time, "sleep", slept.append)
    ai = MagicMock(base_url="https://gw/v1", model="qwen3.5-4b", request_timeout_sec=30)
    ai.get_all_keys.return_value = ["k"]
    calls = iter([ConnectionError("reset"), None])
    with patch("openai.OpenAI") as client:
        def create(**kw):
            e = next(calls)
            if e:
                raise e
        client.return_value.chat.completions.create.side_effect = create
        assert check_model(ai) == ""
    assert slept == [5.0]


def test_not_ready_code_matches_updater() -> None:
    """更新器是独立脚本、不 import src，两边的退出码靠这条对齐"""
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "deploy"))
    import apply_update
    assert apply_update.SELF_CHECK_NOT_READY == NOT_READY_EXIT


def test_self_check_hard_fails_without_model_table(monkeypatch) -> None:
    """没配模型配置表只能现场改 config.yaml：按硬失败（拉黑），不当成「没就绪」每 30 分钟重下一次包"""
    monkeypatch.setattr(main_mod, "get_active_points_for_site", lambda *a: [{"fields": {}}])
    ins = _inspector()
    ins._cfg.feishu.tables.models = ""
    assert main_mod._self_check(ins) == 1


# ─── 飞书临时出错：按没就绪，不拉黑 ────────────────────────────

def test_self_check_points_error_is_not_ready(monkeypatch) -> None:
    """2026-10-09 观云海：拉点位撞上飞书 1254607，旧逻辑判失败、版本被拉黑"""
    def boom(*a):
        raise RuntimeError("飞书 400: 1254607 Data not ready")
    slept = []
    monkeypatch.setattr(main_mod.time, "sleep", slept.append)
    monkeypatch.setattr(main_mod, "get_active_points_for_site", boom)
    assert main_mod._self_check(_inspector()) == NOT_READY_EXIT
    assert slept == list(main_mod._SELF_CHECK_RETRY_WAITS)              # 等过几轮才放弃


# ─── 飞书临时出错先等一会儿再试（10-10 观云海 11:52 自检撞上 1254607 中止一次）────────

def _ready_except(monkeypatch, points=None, feishu=None):
    slept = []
    monkeypatch.setattr(main_mod.time, "sleep", slept.append)
    monkeypatch.setattr(main_mod, "get_active_points_for_site", points or (lambda *a: [{"fields": {}}]))
    monkeypatch.setattr(main_mod, "check_feishu", feishu or (lambda *a: []))
    monkeypatch.setattr(main_mod, "check_model", lambda *a: "")
    return slept


def test_points_blip_retried_then_passes(monkeypatch) -> None:
    calls = []

    def flaky(*a):
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("飞书 400: 1254607 Data not ready")
        return [{"fields": {}}]
    slept = _ready_except(monkeypatch, points=flaky)
    assert main_mod._self_check(_inspector()) == 0
    assert slept == [10, 20]


def test_table_read_blip_retried_then_passes(monkeypatch) -> None:
    answers = [["读巡检记录表字段失败: 飞书 400: 1254607"], []]
    slept = _ready_except(monkeypatch, feishu=lambda *a: answers.pop(0))
    assert main_mod._self_check(_inspector()) == 0
    assert slept == [10]


def test_structural_problem_not_retried(monkeypatch) -> None:
    """缺字段等也没用：不等，直接按没就绪"""
    slept = _ready_except(monkeypatch, feishu=lambda *a: ["巡检记录表缺字段「恢复照片」"])
    assert main_mod._self_check(_inspector()) == NOT_READY_EXIT
    assert slept == []


def test_retry_stays_within_budget(monkeypatch) -> None:
    """每次拉点位耗 20 秒：到自检开始后 120 秒就不再等，再加一次请求也远在更新器 300 秒超时之内"""
    clock = [0.0]
    monkeypatch.setattr(main_mod.time, "monotonic", lambda: clock[0])

    def slow_fail(*a):
        clock[0] += 20
        raise RuntimeError("飞书 400: 1254607 Data not ready")
    slept = _ready_except(monkeypatch, points=slow_fail)
    monkeypatch.setattr(main_mod.time, "sleep", lambda s: (slept.append(s), clock.__setitem__(0, clock[0] + s)))
    assert main_mod._self_check(_inspector()) == NOT_READY_EXIT
    assert slept == [10, 20, 30] and clock[0] <= main_mod._SELF_CHECK_FEISHU_BUDGET_SEC + 20


def test_mixed_transient_and_structural_not_retried(monkeypatch) -> None:
    """读表临时出错 + 缺字段：缺字段等也没用，不等"""
    slept = _ready_except(monkeypatch, feishu=lambda *a: ["读巡检规则表字段失败: 1254607", "巡检记录表缺字段「恢复照片」"])
    assert main_mod._self_check(_inspector()) == NOT_READY_EXIT
    assert slept == []


@pytest.mark.parametrize(("problem", "want"), [
    ("读巡检记录表字段失败: 1254607", True), ("读巡检规则表字段失败: x", True), ("读模型配置表失败: x", True),
    ("巡检记录表缺字段「恢复照片」", False), ("模型配置表本地块（a / b）没有填「推送群」", False),
])
def test_is_transient(problem, want) -> None:
    from src.readiness import is_transient
    assert is_transient(problem) is want


def test_self_check_zero_points_still_hard_fails(monkeypatch) -> None:
    """一个点位都没有是配置对不上（地块名 / 表 ID），不是临时问题：照旧拉黑"""
    monkeypatch.setattr(main_mod, "get_active_points_for_site", lambda *a: [])
    assert main_mod._self_check(_inspector()) == 1


@pytest.mark.parametrize("fail_at", ["build_components", "token"])
def test_self_check_startup_failure_is_not_ready(monkeypatch, tmp_path, fail_at) -> None:
    import sys
    cfg = make_config()
    cfg.feishu.tables.models = "tbl_models"
    feishu = MagicMock()
    if fail_at == "token":
        feishu._get_token.side_effect = RuntimeError("飞书不通")
    build = (MagicMock(side_effect=RuntimeError("读不到远端配置")) if fail_at == "build_components"
             else MagicMock(return_value=(feishu, MagicMock(), MagicMock(), None)))
    monkeypatch.setattr(main_mod, "_install_dir", lambda: tmp_path)
    with patch.object(sys, "argv", ["main.py", "--self-check"]), \
            patch.object(main_mod.AppConfig, "load", return_value=cfg), \
            patch.object(main_mod, "setup_logging"), \
            patch.object(main_mod, "build_components", build):
        assert main_mod.main() == NOT_READY_EXIT
