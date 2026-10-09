"""报警事件化改表脚本（tools/event_migration）：只测「要改什么」的计划，不连飞书"""
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools" / "event_migration"))
import migrate as M  # noqa: E402

APP, TBL = "appX", "tblRec"


def template_fields() -> list[dict]:
    """模板 / 现网业务表巡检记录的现状：责任人、推送群组是查找引用，没有新字段"""
    return [
        {"field_id": "fldOwner", "field_name": "责任人", "type": 19},
        {"field_id": "fldGroup", "field_name": "推送群组", "type": 19},
        {"field_id": "fldReview", "field_name": "复核员判定结果", "type": 3, "property": {"options": [
            {"id": "opt1", "name": "工单", "color": 1}, {"id": "opt2", "name": "已处理", "color": 2}]}},
        {"field_id": "fldCount", "field_name": "持续报警次数", "type": 2},
    ]


def ready_fields() -> list[dict]:
    return [
        {"field_id": "fldOwner", "field_name": "责任人", "type": 11},
        {"field_id": "fldGroup", "field_name": "推送群组", "type": 23},
        {"field_id": "fldReview", "field_name": "复核员判定结果", "type": 3,
         "property": {"options": [{"id": "opt1", "name": "工单"}, {"id": "opt3", "name": "AI跟踪中"}]}},
        *({"field_id": f"fld{n}", "field_name": n, "type": t} for n, t, _ in M.NEW_FIELDS),
    ]


# ─── 巡检记录表 ─────────────────────────────────────────────

def test_record_plan_from_template() -> None:
    ops = M.plan_record_fields(APP, TBL, template_fields())
    assert [(op.kind, op.target) for op in ops] == [
        ("add_field", "恢复照片"), ("add_field", "项目责任人"), ("add_field", "地块主任"),
        ("add_field", "项目总"), ("add_field", "职能负责人"),
        ("add_option", "复核员判定结果"),
        ("convert", "责任人"), ("convert", "推送群组"),
    ]
    convert = {op.target: op for op in ops if op.kind == "convert"}
    # 与 2026-09-30 在模板副本上实测成功的写法一致（不带 ui_type）
    assert convert["责任人"].body == {"field_name": "责任人", "type": 11, "property": {"multiple": True}}
    assert convert["推送群组"].body == {"field_name": "推送群组", "type": 23, "property": {"multiple": True}}
    assert convert["责任人"].path == f"/bitable/v1/apps/{APP}/tables/{TBL}/fields/fldOwner"
    attach = next(op for op in ops if op.target == "恢复照片")
    assert attach.body == {"field_name": "恢复照片", "type": 17} and attach.method == "POST"


def test_add_option_keeps_existing_options() -> None:
    """单选改选项要把原有选项（带 id）一起传回去，否则原选项被清掉、历史记录的值丢失"""
    op = next(op for op in M.plan_record_fields(APP, TBL, template_fields()) if op.kind == "add_option")
    opts = op.body["property"]["options"]
    assert opts[:2] == [{"id": "opt1", "name": "工单", "color": 1}, {"id": "opt2", "name": "已处理", "color": 2}]
    assert opts[2] == {"name": "AI跟踪中"}


def test_record_plan_empty_when_ready() -> None:
    """改完再跑一次应当什么都不做：可以放心重跑"""
    assert M.plan_record_fields(APP, TBL, ready_fields()) == []


@pytest.mark.parametrize(("name", "bad_type"), [("项目总", 1), ("恢复照片", 11)])
def test_same_name_wrong_type_is_conflict(name, bad_type) -> None:
    flds = [f for f in ready_fields() if f["field_name"] != name] + [
        {"field_id": "fldX", "field_name": name, "type": bad_type}]
    [op] = M.plan_record_fields(APP, TBL, flds)
    assert op.kind == "conflict" and op.target == name


def test_owner_field_of_unexpected_type_is_conflict() -> None:
    flds = [f for f in ready_fields() if f["field_name"] != "责任人"] + [
        {"field_id": "fldOwner", "field_name": "责任人", "type": 1}]
    [op] = M.plan_record_fields(APP, TBL, flds)
    assert op.kind == "conflict" and "既不是查找引用" in op.detail


def test_conflicts_block_all_writes(monkeypatch) -> None:
    called = []
    monkeypatch.setattr(M.F, "api", lambda *a, **k: called.append(a))
    ops = [M.Op("add_field", "恢复照片", "", "POST", "/x", {}), M.Op("conflict", "项目总", "类型不对")]
    assert M.show_and_run("t", ops, apply=True) == 2
    assert called == []


def test_dry_run_writes_nothing(monkeypatch) -> None:
    called = []
    monkeypatch.setattr(M.F, "api", lambda *a, **k: called.append(a))
    assert M.show_and_run("t", M.plan_record_fields(APP, TBL, template_fields()), apply=False) == 0
    assert called == []


def test_apply_runs_ops_in_order(monkeypatch) -> None:
    called = []
    monkeypatch.setattr(M.F, "api", lambda method, path, json=None: called.append((method, path)))
    ops = M.plan_record_fields(APP, TBL, template_fields())
    assert M.show_and_run("t", ops, apply=True) == 0
    assert called == [(op.method, op.path) for op in ops]


# ─── 流程 ──────────────────────────────────────────────────

FLOWS = [
    {"workflow_id": "w1", "title": "巡检记录创建工单", "status": "Enable"},
    {"workflow_id": "w2", "title": "巡检异常复判正常", "status": "Enable"},
    {"workflow_id": "w3", "title": "二次报警派单", "status": "Enable"},
    {"workflow_id": "w4", "title": "2.0巡检异常提醒", "status": "Disable"},
]


def test_switch_off_disables_only_the_two_old_flows() -> None:
    ops = M.plan_flows(APP, FLOWS, enable=False)
    assert [(op.target, op.body) for op in ops] == [
        ("巡检异常复判正常", {"status": "Disable"}), ("二次报警派单", {"status": "Disable"})]
    assert ops[0].path == f"/bitable/v1/apps/{APP}/workflows/w2"


def test_rollback_reenables() -> None:
    off = [dict(w, status="Disable") if w["workflow_id"] in ("w2", "w3") else w for w in FLOWS]
    assert [op.body for op in M.plan_flows(APP, off, enable=True)] == [{"status": "Enable"}] * 2


def test_extra_flow_and_missing_flow() -> None:
    ops = M.plan_flows(APP, FLOWS, enable=False, extra=("2.0巡检异常提醒", "不存在的流程"))
    kinds = {op.target: op.kind for op in ops}
    assert "2.0巡检异常提醒" not in kinds                    # 已经是关的
    assert kinds["不存在的流程"] == "conflict"


# ─── 主 base 加列 / 推送群 / 版本发布 ─────────────────────────

def test_columns_plan() -> None:
    ops = M.plan_columns([{"field_name": "厂商", "type": 3}], [{"field_name": "规则编码", "type": 1005}])
    assert [(op.target, op.body["type"]) for op in ops] == [("推送群", 23), ("职能负责人", 11)]
    assert M.plan_columns([{"field_name": "推送群", "type": 23}], [{"field_name": "职能负责人", "type": 11}]) == []


def test_push_group_copied_from_owner_table() -> None:
    owners = [{"fields": {"场景分类": "环境类", "推送群组": [{"id": "oc_1", "name": "群"}]}},
              {"fields": {"场景分类": "秩序类", "推送群组": [{"id": "oc_1", "name": "群"}]}}]
    [op] = M.plan_push_group("观云海云中苑", {"record_id": "recM", "fields": {}}, owners)
    assert op.body == {"fields": {"推送群": [{"id": "oc_1"}]}}
    assert op.path.endswith(f"/tables/{M.T_MODELS}/records/recM")


def test_push_group_already_set_is_noop() -> None:
    owners = [{"fields": {"推送群组": [{"id": "oc_1"}]}}]
    assert M.plan_push_group("x", {"record_id": "r", "fields": {"推送群": [{"id": "oc_1"}]}}, owners) == []


def test_push_group_missing_is_conflict() -> None:
    [op] = M.plan_push_group("x", {"record_id": "r", "fields": {}}, [{"fields": {}}])
    assert op.kind == "conflict"


def test_release_plan() -> None:
    op = M.plan_release("观云海云中苑", {"record_id": "recR"}, "2.9.0", "http://h/p.zip", "ABC", None)
    assert op.body["fields"] == {"是否升级": "是", "目标版本": "2.9.0", "安装包URL": "http://h/p.zip",
                                 "SHA256": "abc", "生效时间": None}


def test_parse_at_local_time() -> None:
    assert M.parse_at("2026-10-12 22:00") == int(datetime(2026, 10, 12, 22, 0).timestamp() * 1000)
    with pytest.raises(ValueError):
        M.parse_at("10-12 22:00")



@pytest.mark.parametrize(("cell", "want"), [
    ({"type": 1005, "value": ["20260624003"]}, {"20260624003"}),          # search 接口
    ([{"number": "20260624003", "sequence": "1"}], {"20260624003"}),       # list 接口
    ([{"text": "20260624002"}], {"20260624002"}),
    ("20260624001", {"20260624001"}),
    (None, set()), ({"type": 1005, "value": []}, set()),
])
def test_rule_codes_cell_shapes(cell, want) -> None:
    assert M.rule_codes(cell) == want


@pytest.mark.parametrize(("cell", "want"), [
    ({"type": 1005, "value": ["20260624003"]}, "20260624003"),
    ([{"text": "观云海"}, {"text": "云中苑"}], "观云海云中苑"),
    ("有效", "有效"), (None, ""),
])
def test_txt_flattens_search_shapes(cell, want) -> None:
    assert M.F.txt(cell) == want



def test_skip_convert_keeps_only_safe_changes() -> None:
    """提前做的只能是加字段和选项：改类型后旧版本新建的记录没有责任人，必须和升级同一晚做"""
    ops = M.without_convert(M.plan_record_fields(APP, TBL, template_fields()))
    assert [op.kind for op in ops] == ["add_field"] * 5 + ["add_option"]
