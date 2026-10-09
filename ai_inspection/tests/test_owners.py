"""责任人解析：花名册按标准地块 + 场景取列，规则职能负责人，模型配置推送群（方案第 5 节）"""
from unittest.mock import MagicMock

import pytest

from src import owners as owners_mod
from src.feishu_constants import FIELDS, SCENE_ENV
from src.owners import OwnerResolver, to_ids

ROSTER, MODELS = "tblRoster", "tblModels"


def _p(pid: str, name: str) -> list[dict]:
    return [{"id": pid, "name": name, "email": ""}]


ROSTER_ROW = {
    FIELDS.F_ROSTER_PLOT: "观云海云中苑",
    FIELDS.F_ROSTER_ENV_SUPERVISOR: _p("ou_env", "肖文娟"),
    FIELDS.F_ROSTER_ORDER_SUPERVISOR: _p("ou_order", "冯敏"),
    FIELDS.F_ROSTER_PROJECT_ENV: _p("ou_penv", "杨波"),
    FIELDS.F_ROSTER_PROJECT_ORDER: _p("ou_porder", "孟云坤"),
    FIELDS.F_ROSTER_DIRECTOR: _p("ou_dir", "主任"),
    FIELDS.F_ROSTER_PROJECT_HEAD: _p("ou_head", "尹兴蕊"),
}


def _resolver(roster_rows=None, model_rows=None, fail=()):
    api = MagicMock()
    api._cfg.tables.roster = ROSTER
    api._cfg.tables.models = MODELS

    def list_records(table, **kw):
        if table in fail:
            raise RuntimeError("飞书 500")
        return {ROSTER: roster_rows if roster_rows is not None else [{"fields": ROSTER_ROW}],
                MODELS: model_rows if model_rows is not None else [{"fields": {
                    FIELDS.F_MODEL_PLOT: "观云海云中苑", FIELDS.F_MODEL_SUBPLOT: "观云海云中苑",
                    FIELDS.F_MODEL_PUSH_GROUP: [{"id": "oc_group", "name": "云中苑巡检群"}],
                }}]}[table]
    api.list_records.side_effect = list_records
    cfg = MagicMock()
    cfg.plot_key.return_value = ("观云海云中苑", "观云海云中苑")
    return OwnerResolver(api, cfg), api


POINT_ENV = {FIELDS.F_POINTS_PLOT: "观云海云中苑", FIELDS.F_POINTS_SCENE_CLASS: SCENE_ENV}
POINT_ORDER = {FIELDS.F_POINTS_PLOT: "观云海云中苑", FIELDS.F_POINTS_SCENE_CLASS: "秩序类"}
RULE = {FIELDS.F_RULES_FUNC_OWNER: _p("ou_func", "刘涛")}


def test_env_scene_uses_env_columns() -> None:
    r, _ = _resolver()
    got = r.fields_for(POINT_ENV, RULE)
    assert got == {
        FIELDS.F_REC_OWNER: [{"id": "ou_env"}],
        FIELDS.F_REC_PROJECT_OWNER: [{"id": "ou_penv"}],
        FIELDS.F_REC_PLOT_DIRECTOR: [{"id": "ou_dir"}],
        FIELDS.F_REC_PROJECT_HEAD: [{"id": "ou_head"}],
        FIELDS.F_REC_FUNC_OWNER: [{"id": "ou_func"}],
        FIELDS.F_REC_PUSH_GROUP: [{"id": "oc_group"}],
    }


@pytest.mark.parametrize("scene", ["秩序类", "监控室类", "门岗类", "商场外围车占道", ""])
def test_other_scenes_use_order_columns(scene) -> None:
    r, _ = _resolver()
    got = r.fields_for({**POINT_ORDER, FIELDS.F_POINTS_SCENE_CLASS: scene}, RULE)
    assert got[FIELDS.F_REC_OWNER] == [{"id": "ou_order"}]
    assert got[FIELDS.F_REC_PROJECT_OWNER] == [{"id": "ou_porder"}]


def test_scene_as_rich_text_cell() -> None:
    r, _ = _resolver()
    point = {**POINT_ENV, FIELDS.F_POINTS_SCENE_CLASS: [{"type": "text", "text": SCENE_ENV}]}
    assert r.fields_for(point, RULE)[FIELDS.F_REC_OWNER] == [{"id": "ou_env"}]


def test_missing_people_are_left_out() -> None:
    row = {FIELDS.F_ROSTER_PLOT: "观云海云中苑", FIELDS.F_ROSTER_PROJECT_HEAD: _p("ou_head", "x")}
    r, _ = _resolver(roster_rows=[{"fields": row}])
    got = r.fields_for(POINT_ENV, {})
    assert set(got) == {FIELDS.F_REC_PROJECT_HEAD, FIELDS.F_REC_PUSH_GROUP}


def test_plot_not_in_roster() -> None:
    r, _ = _resolver()
    got = r.fields_for({**POINT_ENV, FIELDS.F_POINTS_PLOT: "不存在的地块"}, RULE)
    assert FIELDS.F_REC_OWNER not in got and got[FIELDS.F_REC_FUNC_OWNER] == [{"id": "ou_func"}]


def test_push_group_must_match_site_and_sub_plot() -> None:
    other = [{"fields": {FIELDS.F_MODEL_PLOT: "观云海云中苑", FIELDS.F_MODEL_SUBPLOT: "别的子地块",
                         FIELDS.F_MODEL_PUSH_GROUP: [{"id": "oc_x"}]}}]
    r, _ = _resolver(model_rows=other)
    assert FIELDS.F_REC_PUSH_GROUP not in r.fields_for(POINT_ENV, RULE)


def test_column_not_added_yet_means_empty() -> None:
    """模型配置表还没加「推送群」列、规则表还没加「职能负责人」列"""
    rows = [{"fields": {FIELDS.F_MODEL_PLOT: "观云海云中苑", FIELDS.F_MODEL_SUBPLOT: "观云海云中苑"}}]
    r, _ = _resolver(model_rows=rows)
    got = r.fields_for(POINT_ENV, {})
    assert FIELDS.F_REC_PUSH_GROUP not in got and FIELDS.F_REC_FUNC_OWNER not in got


def test_lookups_are_cached(monkeypatch) -> None:
    r, api = _resolver()
    r.fields_for(POINT_ENV, RULE)
    r.fields_for(POINT_ORDER, RULE)
    assert api.list_records.call_count == 2          # 花名册 1 次 + 模型配置 1 次
    clock = [owners_mod.time.monotonic() + owners_mod.CACHE_TTL_SEC + 1]
    monkeypatch.setattr(owners_mod.time, "monotonic", lambda: clock[0])
    r.fields_for(POINT_ENV, RULE)
    assert api.list_records.call_count == 4


def test_feishu_failure_falls_back_to_last_good_or_empty(monkeypatch) -> None:
    r, api = _resolver(fail=(ROSTER, MODELS))
    got = r.fields_for(POINT_ENV, RULE)
    assert got == {FIELDS.F_REC_FUNC_OWNER: [{"id": "ou_func"}]}


def test_missing_warning_logged_once(caplog) -> None:
    r, _ = _resolver(roster_rows=[])
    with caplog.at_level("WARNING"):
        r.fields_for(POINT_ENV, RULE)
        r.fields_for(POINT_ENV, RULE)
    assert sum("的「责任人」取不到" in m for m in caplog.messages) == 1


@pytest.mark.parametrize(("cell", "want"), [
    ([{"id": "ou_1", "name": "a"}, {"id": "ou_2"}], [{"id": "ou_1"}, {"id": "ou_2"}]),
    ([{"name": "没有 id"}], []),
    ("ou_1", []),
    (None, []),
])
def test_to_ids(cell, want) -> None:
    assert to_ids(cell) == want
