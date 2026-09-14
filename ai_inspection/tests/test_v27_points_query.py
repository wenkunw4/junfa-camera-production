"""v2.7 点位查询：标准地块 + 子地块严格配对

核心不变量：**子地块空只配空**。逸天峰拆成 2 地块 / 3 地块两台机器，
模糊匹配会让一台抢走另一台的摄像头 —— 宁可拉空（有响亮的 ERROR 日志）
也不要串地块。
"""
from unittest.mock import MagicMock

import pytest

from src.feishu_business import get_active_points_for_site
from src.feishu_constants import FIELDS


def _row(rid: str, plot: str, sub: str = "", *, status=None, rec_type="截图") -> dict:
    f = {FIELDS.F_POINTS_PLOT: plot, FIELDS.F_POINTS_SUBPLOT: sub}
    if status is not None:
        f[FIELDS.F_POINTS_STATUS] = status
    if rec_type is not None:
        f[FIELDS.F_POINTS_RECORD_TYPE] = rec_type
    return {"record_id": rid, "fields": f}


def _api(rows: list[dict], points_table: str = "tbl_points") -> MagicMock:
    api = MagicMock()
    api._cfg.tables.points = points_table
    api.list_records.return_value = rows
    return api


# ─── 服务端 filter ─────────────────────────────────────────

def test_filter_is_plot_only() -> None:
    """子地块**不进公式** —— 飞书 filter 里 =\"\" 对空单选的行为不可靠，
    而"空对空成立"正是这里的核心语义。"""
    api = _api([_row("p1", "松云雅苑")])
    get_active_points_for_site(api, "松云雅苑", "")
    kwargs = api.list_records.call_args.kwargs
    assert kwargs["filter_expr"] == 'CurrentValue.[标准地块]="松云雅苑"'
    assert "子地块" not in kwargs["filter_expr"]


def test_plot_name_with_quote_falls_back_to_full_scan() -> None:
    """地块名含引号 → 公式没法安全内联 → 降级全表扫 + Python 侧过滤

    不降级的话公式会畸形，飞书回非零 code，点位加载整体抛错 —— 响亮但致命。
    """
    api = _api([_row("p1", '怪"名字'), _row("p2", "别的地块")])
    out = get_active_points_for_site(api, '怪"名字', "")
    assert api.list_records.call_args.kwargs["filter_expr"] is None
    assert [p["record_id"] for p in out] == ["p1"]


# ─── 子地块严格配对（本次改动的核心）────────────────────────

@pytest.mark.parametrize(("cfg_sub", "row_sub", "should_match"), [
    ("", "", True),                       # 空对空 —— 137 个地块里的常态
    ("", "逸天峰2地块", False),            # 没配子地块的机器不该拿到子地块点位
    ("逸天峰2地块", "", False),            # 配了子地块的机器不该拿到"无子地块"点位
    ("逸天峰2地块", "逸天峰2地块", True),
    ("逸天峰2地块", "逸天峰3地块", False),  # 兄弟子地块之间绝不能串
])
def test_sub_plot_exact_pairing(cfg_sub: str, row_sub: str, should_match: bool) -> None:
    api = _api([_row("p1", "逸天峰", row_sub)])
    out = get_active_points_for_site(api, "逸天峰", cfg_sub)
    assert bool(out) is should_match


def test_sub_plot_is_stripped_on_both_sides() -> None:
    api = _api([_row("p1", "逸天峰", "  逸天峰2地块  ")])
    assert len(get_active_points_for_site(api, "逸天峰", "逸天峰2地块 ")) == 1


def test_only_matching_sub_plot_returned() -> None:
    api = _api([
        _row("p1", "逸天峰", "逸天峰2地块"),
        _row("p2", "逸天峰", "逸天峰3地块"),
        _row("p3", "逸天峰", "逸天峰2地块"),
    ])
    out = get_active_points_for_site(api, "逸天峰", "逸天峰2地块")
    assert [p["record_id"] for p in out] == ["p1", "p3"]


# ─── 状态不再过滤；录制类型空值视为通过 ────────────────────

@pytest.mark.parametrize(("status", "kept"), [
    (None, True),      # 字段留空 = 有效（既有约定）
    ("有效", True),
    ("无效", True),
])
def test_inactive_points_remain_in_inspection(status, kept: bool) -> None:
    api = _api([_row("p1", "松云雅苑", status=status)])
    assert bool(get_active_points_for_site(api, "松云雅苑", "")) is kept


@pytest.mark.parametrize(("rec_type", "kept"), [
    (None, True),      # 整列没填也不该把点位全滤掉
    ("截图", True),
    ("视频", False),
])
def test_record_type_filter(rec_type, kept: bool) -> None:
    api = _api([_row("p1", "松云雅苑", rec_type=rec_type)])
    assert bool(get_active_points_for_site(api, "松云雅苑", "")) is kept


# ─── 0 命中的诊断（迁移期最重要的探针）──────────────────────

def test_empty_site_name_returns_empty(caplog: pytest.LogCaptureFixture) -> None:
    assert get_active_points_for_site(_api([]), "", "") == []


def test_zero_rows_logs_table_hint(caplog: pytest.LogCaptureFixture) -> None:
    """一行都没有 → 多半是表 ID 还指着旧表，或地块名对不上"""
    with caplog.at_level("ERROR"):
        get_active_points_for_site(_api([]), "松云雅苑", "")
    assert "tables.points" in caplog.text


def test_rows_but_no_match_blames_sub_plot(caplog: pytest.LogCaptureFixture) -> None:
    """有行但全被过滤掉 → 日志必须点名 sub_plot，这是最常见的漏配"""
    api = _api([_row("p1", "逸天峰", "逸天峰2地块")])
    with caplog.at_level("ERROR"):
        get_active_points_for_site(api, "逸天峰", "")
    assert "sub_plot" in caplog.text
