"""v2.7 规则按「规则编码」文本匹配（原来是 link → record_id）

点位表的「巡检规则」现在是查找引用(19)，产出的是规则编码文本。
两边的归一化口径必须一致，否则 "20260624003" 和 20260624003 匹配不上。
"""
from unittest.mock import MagicMock

import pytest

from src.feishu_business import extract_rule_code, get_rules_by_codes
from src.feishu_constants import FIELDS


# ─── extract_rule_code：飞书回参的各种形状 ───────────────────

@pytest.mark.parametrize(("cell", "want"), [
    ([{"number": "20260624003", "sequence": "3"}], "20260624003"),  # 实测最常见
    ([{"text": "20260624002", "type": "text"}], "20260624002"),
    ({"value": [{"number": "20260624001"}]}, "20260624001"),
    ("20260624003", "20260624003"),
    (20260624003, "20260624003"),
    (20260624003.0, "20260624003"),      # 飞书偶尔把自动编号回成浮点
    ("  20260624003  ", "20260624003"),
    (None, ""),
    ([], ""),
    ("", ""),
    ([{}], ""),
])
def test_extract_rule_code_shapes(cell, want: str) -> None:
    assert extract_rule_code(cell) == want


def test_multi_value_takes_first_non_empty() -> None:
    assert extract_rule_code([{}, {"number": "20260624009"}]) == "20260624009"


def test_both_sides_normalize_identically() -> None:
    """点位侧(查找引用) 和 规则侧(自动编号) 必须归一化到同一个字符串"""
    point_cell = [{"number": "20260624003", "sequence": "3"}]
    rule_cell = 20260624003
    assert extract_rule_code(point_cell) == extract_rule_code(rule_cell)


# ─── get_rules_by_codes ────────────────────────────────────

def _rule(code, *, status=None, scene="环境卫生") -> dict:
    f = {FIELDS.F_RULES_AUTO: code, FIELDS.F_RULES_SCENE: scene,
         FIELDS.F_RULES_PROMPT: "p"}
    if status is not None:
        f[FIELDS.F_RULES_STATUS] = status
    return {"record_id": f"rec_{code}", "fields": f}


def _api(rules: list[dict]) -> MagicMock:
    api = MagicMock()
    api._cfg.tables.rules = "tbl_rules"
    api.list_records.return_value = rules
    return api


def test_keyed_by_code_not_record_id() -> None:
    out = get_rules_by_codes(_api([_rule("20260624003")]), {"20260624003"})
    assert set(out) == {"20260624003"}
    assert out["20260624003"]["record_id"] == "rec_20260624003"


def test_numeric_auto_number_still_matches() -> None:
    """规则表的「规则编码」是自动编号，飞书可能回 int 而不是 str"""
    out = get_rules_by_codes(_api([_rule(20260624003)]), {"20260624003"})
    assert "20260624003" in out


def test_unrequested_codes_are_dropped() -> None:
    api = _api([_rule("20260624003"), _rule("20260624002")])
    assert set(get_rules_by_codes(api, {"20260624003"})) == {"20260624003"}


def test_empty_codes_short_circuits() -> None:
    api = _api([_rule("20260624003")])
    assert get_rules_by_codes(api, set()) == {}
    api.list_records.assert_not_called()


# ─── 规则表「状态」──────────────────────────────────────────

def test_explicitly_invalid_rule_is_dropped() -> None:
    """该字段存在的意义就是让运维能停用一条 prompt；
    今天的代码完全无视它，等于停用规则的唯一办法是删行。"""
    api = _api([_rule("20260624003", status="无效")])
    assert get_rules_by_codes(api, {"20260624003"}) == {}


@pytest.mark.parametrize("status", [None, "", "有效", "仅记录违规"])
def test_non_invalid_status_passes(status) -> None:
    """不做"非有效即停用" —— 该字段的选项里混进了 "仅记录违规" 这类脏值，
    从严会把线上正在用的规则误杀。"""
    api = _api([_rule("20260624003", status=status)])
    assert "20260624003" in get_rules_by_codes(api, {"20260624003"})


def test_missing_code_warns_but_does_not_raise(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("WARNING"):
        out = get_rules_by_codes(_api([_rule("20260624003")]), {"20260624003", "9999"})
    assert set(out) == {"20260624003"}
    assert "9999" in caplog.text


# ─── 规则编码单元格形状（自 test_inspector 迁来）──────────────

def test_extract_rule_code_lookup_shape() -> None:
    """v2.7: 点位表「巡检规则」是查找引用，回的是编码文本而非 record_id"""
    from src.feishu_business import extract_rule_code
    assert extract_rule_code([{"number": "20260624003", "sequence": "3"}]) == "20260624003"
    assert extract_rule_code([{"text": "20260624002"}]) == "20260624002"


def test_extract_rule_code_scalar_shapes() -> None:
    from src.feishu_business import extract_rule_code
    assert extract_rule_code("20260624003") == "20260624003"
    assert extract_rule_code(20260624003) == "20260624003"
    # 飞书偶尔把自动编号回成浮点，不去尾就匹配不上规则表
    assert extract_rule_code(20260624003.0) == "20260624003"


def test_extract_rule_code_empty() -> None:
    from src.feishu_business import extract_rule_code
    assert extract_rule_code(None) == ""
    assert extract_rule_code([]) == ""
    assert extract_rule_code("") == ""
